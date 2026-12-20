"""Keep this Mac's copy of the tracker in step with the shared Dolt remote.

Each Mac holds its own embedded Dolt copy of the one tracker (`.beads/embeddeddolt`), and nothing synchronises the
copies on its own. This module gives `sm work` that missing sync:

- A write (`synced_write`) takes the sync lock, pulls, runs the command's bd writes, stamps this Mac's sync time in the
  tracker (`bd kv set sm.sync.<mac> <utc>`) and pushes. Both pull and push retry a bounded number of times.
- A read (`fresh`) tries a pull at most once every `coord_tracker_sync_read_minutes` (a failed attempt counts too), with
  one attempt and a short timeout, never waits for the lock, and also pushes writes still queued.
- Before every pull the remote is fetched (`dolt fetch` in the embedded database) and compared with this copy: a row of
  any table (issues, comments, labels, dependencies, config, ...) that both sides changed, with different content, is a
  conflict. `bd dolt pull` alone would settle it silently, the newer edit winning, so the pull does not run. A remote
  that moved between the check and bd's pull is checked again after it; a conflict there undoes the pull.
- A conflict never resolves itself. The command stops (a write) or warns (a read) and names the exact command. This module
  never passes `--strategy` and never force-pushes.
- Offline: a write still lands in the local copy and is queued. Every later `sm work` command says so on stderr and
  tries to push; `sm work sync` pushes on demand. `sm status` shows the queue.
- `sm status` shows each Mac's last sync age, read from the tracker's kv rows. Past
  `coord_tracker_sync_alarm_minutes` the line is an ALARM.

The per-Mac state (last pull, last push, queued writes, last conflict) and the sync lock are in the project's store
(kind `tracker-sync`). Sync is off when the tracker has no Dolt remote named
`coord_tracker_remote`, or when `coord_tracker_sync` is false.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import re
import socket
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse, Wait
from steuermaschine.models import Model
from steuermaschine.protocols import Busy

from ..coord_lib.base import child_env, setting, tracker_dir

STATE_KIND, STATE_KEY = "tracker-sync", "this-mac"
LOCK_NAME = "tracker-sync"
KV_PREFIX = "sm.sync."
LOCK_WAIT_SECONDS = 60.0
BOOKKEEPING = frozenset({"row_lock", "content_hash", "updated_at"})  # differ on every copy that touched a row; not content
HASH = re.compile(r"[a-v0-9]{32}")  # a Dolt commit hash
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")  # a table or column name that may go into a query
CONFLICT_WORDS = ("conflict", "cannot merge", "merge failed", "unmerged")
BEHIND_WORDS = ("non-fast-forward", "fast forward", "fast-forward", "rejected", "fetch first", "pull first")


class SyncState(Model):
    """This Mac's view of its sync, kept between runs."""

    pulled_at: float = 0.0  # the last pull that succeeded
    pushed_at: float = 0.0  # the last push that succeeded
    queued: int = 0  # write commands whose bd writes are in the local copy but not on the remote yet
    queued_since: float = 0.0
    attempted_at: float = 0.0  # the last pull attempt, failed or not: reads back off from it
    error: str = ""  # the last failure that was not a conflict (offline, remote refused)
    conflict: str = ""  # the last conflict, until a pull succeeds again
    conflict_at: float = 0.0


class Outcome(Model):
    ok: bool
    conflict: bool = False
    text: str = ""


class Synced(Model):
    """`sm work sync`: what the sync did."""

    mac: str
    pulled_at: float
    pushed_at: float

    def render(self) -> list[str]:
        return [f"tracker synced: {self.mac} pulled and pushed at {datetime.fromtimestamp(self.pushed_at, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}"]


class MacSync(Model):
    mac: str
    at: float  # epoch seconds of its last sync, from the tracker's kv rows
    age_minutes: int
    alarm: bool


class SyncView(Model):
    """What `sm status` shows of the tracker sync."""

    enabled: bool = True
    mac: str = ""
    macs: list[MacSync] = []
    queued: int = 0
    queued_minutes: int = 0
    conflict: str = ""
    error: str = ""
    pulled_minutes: int | None = None
    alarm_minutes: int = 30
    fix: str = ""

    @property
    def alarm(self) -> bool:
        return self.enabled and (bool(self.conflict) or any(m.alarm for m in self.macs) or (self.queued > 0 and self.queued_minutes > self.alarm_minutes)
                                 or self.pulled_minutes is None or self.pulled_minutes > self.alarm_minutes)

    def lines(self) -> list[str]:
        if not self.enabled:
            return []  # no remote, or switched off: nothing to sync, nothing to show
        ages = ", ".join(f"{m.mac} {m.age_minutes}m{' (over ' + str(self.alarm_minutes) + 'm)' if m.alarm else ''}" for m in self.macs) or "no Mac has synced yet"
        pulled = "never" if self.pulled_minutes is None else f"{self.pulled_minutes}m ago"
        out = [f"{'ALARM    ' if self.alarm else 'TRACKER  '}tracker sync per Mac: {ages}; {self.mac or 'this Mac'} pulled {pulled}"]
        if self.queued:
            out.append(f"ALARM    tracker: {self.queued} write(s) on {self.mac} not on the remote for {self.queued_minutes}m" if self.queued_minutes > self.alarm_minutes
                       else f"TRACKER  {self.queued} write(s) on {self.mac} queued for the remote ({self.queued_minutes}m)")
        if self.conflict:
            out.append(f"ALARM    tracker conflict: {self.conflict}")
        elif self.error:
            out.append(f"TRACKER  last sync error: {self.error}")
        if self.alarm and self.fix:
            out.append(f"         fix: {self.fix}")
        return out


def mac_name() -> str:
    """This Mac's name in the hosts file, else its short hostname."""
    try:
        from .. import driver

        found = driver.this_host()
        if found and found.name:
            return found.name
    except Exception:  # the hosts file is optional; the hostname always works
        pass
    return socket.gethostname().split(".")[0].lower()


_HELD: contextvars.ContextVar[bool] = contextvars.ContextVar("steuermaschine_tracker_sync_held", default=False)


class TrackerSync:
    """The sync of one tracker copy. `commands` runs bd; `clock` gives now and sleep; `store` holds state and lock."""

    def __init__(self, commands: Any, clock: Any, root: str | Path, env: dict[str, str], store: Any, *, mac: str = "", remote: str = "origin",
                 enabled: bool = True, retries: int = 3, backoff: float = 2.0, read_minutes: int = 5, alarm_minutes: int = 30,
                 say: Callable[[str], None] | None = None):
        self.commands, self.clock, self.root, self.env = commands, clock, str(root), env
        self.store = store
        self.mac, self.remote, self.wanted = mac or mac_name(), remote, enabled
        self.retries, self.backoff, self.read_minutes, self.alarm_minutes = max(1, retries), backoff, read_minutes, alarm_minutes
        self.say = say or (lambda text: None)
        self._enabled: bool | None = None

    @classmethod
    def of(cls, rt: Any) -> TrackerSync:
        s = rt.settings
        root = str(tracker_dir(s))
        env = {**child_env(s), "BEADS_DIR": str(Path(root) / ".beads")}
        return cls(rt.providers.commands, rt.providers.clock, root, env, rt.providers.store, remote=str(setting(s, "coord_tracker_remote")),
                   enabled=bool(setting(s, "coord_tracker_sync")), retries=int(setting(s, "coord_tracker_sync_retries")),
                   read_minutes=int(setting(s, "coord_tracker_sync_read_minutes")), alarm_minutes=int(setting(s, "coord_tracker_sync_alarm_minutes")),
                   say=getattr(rt, "say", None))

    # -- state
    def state(self) -> SyncState:
        try:
            return SyncState.model_validate(self.store.load(STATE_KIND, STATE_KEY) or {})
        except ValueError:
            return SyncState()

    def save(self, state: SyncState) -> None:
        self.store.save(STATE_KIND, STATE_KEY, state.model_dump())

    # -- bd
    def bd(self, *args: str, timeout: float = 120) -> tuple[int, str]:
        done = self.commands.run(["bd", *args], cwd=self.root, env=self.env, timeout=timeout)
        return int(done.rc), str((done.out or "") + (done.err or "")).strip()

    def enabled(self) -> bool:
        """On when wanted and the tracker copy has the remote; asked once per instance (one bd call)."""
        if self._enabled is None:
            if not self.wanted:
                self._enabled = False
            else:
                rc, text = self.bd("dolt", "remote", "list", timeout=30)
                self._enabled = rc == 0 and any(line.split()[:1] == [self.remote] for line in text.splitlines())
        return self._enabled

    def fix(self) -> str:
        """The command that shows what differs; with no embedded database, the pull that reports it."""
        found = self.database()
        if found is None:
            return f"cd {self.root} && bd dolt pull --remote {self.remote}"
        return f"cd {found} && dolt diff main {self.remote}/main"

    @contextlib.contextmanager
    def lock(self, wait: bool = True) -> Iterator[bool]:
        """The sync lock of this Mac's copy: one pull-write-push at a time. Yields True when held. A write waits up to
        LOCK_WAIT_SECONDS, then exit 75; a read (`wait=False`) tries once and yields False when another command holds it."""
        if _HELD.get():
            yield True
            return
        deadline = self.clock.now() + LOCK_WAIT_SECONDS
        while True:
            try:
                held = self.store.lock(LOCK_NAME)
                held.__enter__()
                break
            except Busy:
                if not wait:
                    yield False
                    return
                if self.clock.now() >= deadline:
                    raise Wait("another sm command is syncing the tracker; nothing was written", "the tracker sync lock",
                               next_cmd="run the same command again in a minute") from None
                self.clock.sleep(1.0)
        token = _HELD.set(True)
        try:
            yield True
        finally:
            _HELD.reset(token)
            held.__exit__(None, None, None)

    def _try(self, *args: str, attempts: int, timeout: float) -> Outcome:
        """One bd sync command, at most `attempts` times with backoff. A conflict or a moved remote is never retried here."""
        text = ""
        for attempt in range(attempts):
            rc, text = self.bd(*args, timeout=timeout)
            if rc == 0:
                return Outcome(ok=True, text=text)
            if any(w in text.lower() for w in CONFLICT_WORDS):
                return Outcome(ok=False, conflict=True, text=text)
            if any(w in text.lower() for w in BEHIND_WORDS):
                return Outcome(ok=False, text=text)  # the remote moved: the caller pulls before it pushes again
            if attempt + 1 < attempts:
                self.clock.sleep(self.backoff * (2 ** attempt))
        return Outcome(ok=False, text=text)

    def database(self) -> Path | None:
        """The embedded Dolt database of this copy (.beads/embeddeddolt/<dolt_database>), or None (another mode)."""
        beads = Path(self.root) / ".beads"
        try:
            name = str(json.loads((beads / "metadata.json").read_text(encoding="utf-8")).get("dolt_database") or "")
        except (OSError, ValueError):
            return None
        found = beads / "embeddeddolt" / name
        return found if name and (found / ".dolt").is_dir() else None

    def dolt(self, *args: str, timeout: float = 120) -> tuple[int, str]:
        done = self.commands.run(["dolt", *args], cwd=str(self.database()), env=self.env, timeout=timeout)
        return int(done.rc), str(done.out or "").strip() if done.rc == 0 else str((done.out or "") + (done.err or "")).strip()

    def rows(self, query: str) -> list[dict[str, Any]] | None:
        rc, text = self.dolt("sql", "-r", "json", "-q", query)
        if rc != 0:
            return None
        try:
            found = json.loads(text or "{}")
        except ValueError:
            return None
        return [r for r in (found.get("rows") or []) if isinstance(r, dict)] if isinstance(found, dict) else None

    def heads(self) -> dict[str, str] | None:
        """This copy's head, the fetched remote head and their merge base (commit hashes); None when unreadable."""
        theirs = f"{self.remote}/main"  # the remote-tracking branch, as dolt functions name it
        found = self.rows(f"select hashof('main') as ours, hashof('{theirs}') as theirs, dolt_merge_base('main', '{theirs}') as base")
        heads = {k: str(v) for k, v in (found or [{}])[0].items()}
        return heads if set(heads) == {"ours", "theirs", "base"} and all(HASH.fullmatch(v) for v in heads.values()) else None

    def ahead(self) -> int | None:
        """Commits of this copy the fetched remote lacks: writes not pushed, even when a crash lost the queue count."""
        if self.database() is None:
            return None
        found = self.rows(f"select count(*) as n from dolt_log('main', '--not', '{self.remote}/main')")
        return int(found[0]["n"]) if found and str(found[0].get("n", "")).isdigit() else None

    def changed_on_both(self, ours: tuple[str, str], theirs: tuple[str, str]) -> list[str] | None:
        """Rows of any table that both ranges of commits changed, to different content (bookkeeping columns aside):
        `table key`. None when it cannot be read (the caller stops: unknown is not clean)."""
        tables = [self.rows(f"select coalesce(to_table_name, from_table_name) as t from dolt_diff_summary('{a}', '{b}') where data_change") for a, b in (ours, theirs)]
        if tables[0] is None or tables[1] is None:
            return None
        both = sorted({str(r["t"]) for r in tables[0]} & {str(r["t"]) for r in tables[1]})
        out: list[str] = []
        for table in both:
            if not NAME.fullmatch(table):
                return None
            cols = self.rows(f"select c.column_name as c, (k.column_name is not null) as pk from information_schema.columns c left join "
                             f"information_schema.key_column_usage k on k.table_schema = c.table_schema and k.table_name = c.table_name and "
                             f"k.column_name = c.column_name and k.constraint_name = 'PRIMARY' where c.table_schema = database() and c.table_name = '{table}'")
            if not cols:
                return None
            keys = [str(r["c"]) for r in cols if r.get("pk") in (1, True, "1", "true")]
            content = [str(r["c"]) for r in cols if str(r["c"]) not in keys and str(r["c"]) not in BOOKKEEPING]
            if not keys or not all(NAME.fullmatch(c) for c in keys + content):
                return None
            key = ", ".join(f"coalesce(o.`to_{k}`, o.`from_{k}`)" for k in keys)
            join = " and ".join(f"coalesce(o.`to_{k}`, o.`from_{k}`) <=> coalesce(t.`to_{k}`, t.`from_{k}`)" for k in keys)
            same = " and ".join([f"o.`to_{c}` <=> t.`to_{c}`" for c in content] + [f"(o.`to_{keys[0]}` is null) <=> (t.`to_{keys[0]}` is null)"])
            found = self.rows(f"select concat_ws(' ', {key}) as k from dolt_diff('{ours[0]}', '{ours[1]}', '{table}') o "
                              f"join dolt_diff('{theirs[0]}', '{theirs[1]}', '{table}') t on {join} where not ({same})")
            if found is None:
                return None
            out += [f"{table} {r['k']}" for r in found]
        return out

    def checked(self, ours: tuple[str, str], theirs: tuple[str, str]) -> Outcome:
        found = self.changed_on_both(ours, theirs)
        if found is None:
            return Outcome(ok=False, conflict=True, text="cannot compare this copy with the remote (dolt diff unreadable)")
        if found:
            shown = ", ".join(found[:10]) + (f" and {len(found) - 10} more" if len(found) > 10 else "")
            return Outcome(ok=False, conflict=True, text=f"{len(found)} row(s) changed on both sides: {shown}")
        return Outcome(ok=True)

    def pull(self, state: SyncState, quick: bool = False) -> Outcome:
        """Fetch, stop on rows both sides changed, `bd dolt pull`, then make sure the pull merged no more than was
        checked: when the remote moved in between, what it added is checked too, and a conflict there undoes the pull
        (`dolt reset --hard` to this copy's head before it). bd's own pull would settle all of these silently, the newer
        edit winning. A read (`quick`) makes one attempt with a short timeout; every attempt is recorded."""
        attempts, timeout = (1, 30.0) if quick else (self.retries, 300.0)
        state.attempted_at = self.clock.now()
        db = self.database()
        before: dict[str, str] | None = None
        got = Outcome(ok=True)
        if db is not None:
            rc, text = 1, ""
            for attempt in range(attempts):
                rc, text = self.dolt("fetch", self.remote, timeout=timeout)
                if rc == 0:
                    break
                if attempt + 1 < attempts:
                    self.clock.sleep(self.backoff * (2 ** attempt))
            if rc != 0:
                got = Outcome(ok=False, text=f"fetch: {last_line(text)}")
            else:
                if self.rows("select * from dolt_status"):  # uncommitted bd writes: committed first, so a reset can never lose them
                    self.bd("dolt", "commit", "-m", f"sm: tracker sync of {self.mac}", timeout=60)
                before = self.heads()
                if before is None:
                    got = Outcome(ok=False, conflict=True, text="cannot compare this copy with the remote (dolt merge base unreadable)")
                elif before["base"] != before["theirs"]:
                    got = self.checked((before["base"], before["ours"]), (before["base"], before["theirs"]))
        if got.ok:
            got = self._try("dolt", "pull", "--remote", self.remote, attempts=attempts, timeout=timeout)
            if got.ok and before is not None:
                got = self.after_pull(before)
        now = self.clock.now()
        if got.ok:
            state.pulled_at, state.conflict, state.conflict_at, state.error = now, "", 0.0, ""
        elif got.conflict:
            state.conflict, state.conflict_at = last_line(got.text), now
        else:
            state.error = f"pull: {last_line(got.text)}"
        return got

    def after_pull(self, before: dict[str, str]) -> Outcome:
        """The remote head bd pulled must be the one checked; if it moved, its new rows are checked against this copy's."""
        now = self.heads()
        if now is None:
            return Outcome(ok=False, conflict=True, text="cannot read the heads after the pull")
        if now["theirs"] == before["theirs"]:
            return Outcome(ok=True)
        got = self.checked((before["base"], before["ours"]), (before["theirs"], now["theirs"]))
        if not got.ok:
            rc, text = self.dolt("reset", "--hard", before["ours"])
            undone = "the pull was undone" if rc == 0 else f"UNDOING THE PULL FAILED ({last_line(text)})"
            return Outcome(ok=False, conflict=True, text=f"the remote moved during the pull; {undone}; {got.text}")
        return Outcome(ok=True)

    def push(self, state: SyncState) -> Outcome:
        """Push; a remote that moved meanwhile is pulled once more (the checks included) and pushed again, within retries."""
        got = Outcome(ok=False)
        for _ in range(self.retries):
            got = self._try("dolt", "push", "--remote", self.remote, "--no-adopt", attempts=self.retries, timeout=300.0)
            if got.ok or not any(w in got.text.lower() for w in BEHIND_WORDS):
                break
            again = self.pull(state)
            if not again.ok:
                return again
        if got.ok:
            state.pushed_at, state.queued, state.queued_since, state.error = self.clock.now(), 0, 0.0, ""
        else:
            state.error = f"push: {last_line(got.text)}"
        return got

    def stamp(self) -> None:
        """This Mac's sync time in the tracker itself, so every Mac's `sm status` sees it (one kv row per Mac)."""
        self.bd("kv", "set", KV_PREFIX + self.mac, datetime.fromtimestamp(self.clock.now(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), timeout=60)
        self.bd("dolt", "commit", "-m", f"sm: tracker sync of {self.mac}", timeout=60)  # bd leaves a kv write uncommitted; a push needs the commit

    def conflict_refusal(self, got: Outcome) -> Refuse:
        return Refuse(f"tracker sync stopped: this Mac's copy ({self.mac}) and the remote changed the same rows; nothing was written. "
                      f"{last_line(got.text)}. Nothing resolves this on its own: compare both sides with the command below, then a person decides: "
                      f"`bd dolt pull` keeps the newer edit of each bead (bd's rule), `bd dolt pull --strategy ours|theirs` keeps one side, "
                      "or re-apply the lost edit by hand after the pull", self.fix())

    def warn_queue(self, state: SyncState) -> None:
        if state.queued:
            since = time.strftime("%H:%M", time.localtime(state.queued_since)) if state.queued_since else "?"
            self.say(f"tracker: {state.queued} write(s) since {since} are only on {self.mac}, not on the remote ({state.error or 'offline'}); "
                     "the next sm work command or `sm work sync` pushes them")

    # -- the entry points
    @contextlib.contextmanager
    def write(self) -> Iterator[None]:
        """Pull, the command's writes, stamp, push; under the lock. A conflict refuses before any write. The queue
        count goes up and is saved before the writes, so a command killed halfway still leaves its writes queued."""
        if _HELD.get():
            yield
            return
        with self.lock():
            if not self.enabled():
                yield
                return
            state = self.state()
            got = self.pull(state)
            self.save(state)
            if got.conflict:
                raise self.conflict_refusal(got)
            if not got.ok:
                self.say(f"tracker: pull failed ({state.error}); writing to this Mac's copy only, queued for the remote")
            state.queued, state.queued_since = state.queued + 1, state.queued_since or self.clock.now()
            self.save(state)
            try:
                yield
            finally:
                if got.ok:
                    self.stamp()
                    pushed = self.push(state)
                    self.save(state)
                    if pushed.conflict:
                        self.say(f"tracker: the push stopped on a conflict, the write is only on {self.mac}: {self.fix()}")
                self.warn_queue(state)

    def fresh(self) -> None:
        """Before a read: pull when the last attempt is older than read_minutes, and push queued writes. Never blocks
        and never refuses: one quick attempt; a held lock, a failure or a conflict leaves the read on this Mac's copy,
        said on stderr and kept for `sm status`; a failed attempt counts, so reads back off while offline."""
        if _HELD.get():
            return
        state = self.state()
        due = self.clock.now() - max(state.pulled_at, state.attempted_at) >= 60 * self.read_minutes
        if not due or not self.enabled():
            if state.conflict or state.error:  # the last attempt failed: this read is on a stale copy, and says so
                self.say(f"tracker: last sync failed ({state.conflict or state.error}); this read shows {self.mac}'s copy as of its last pull"
                         f"{ago(self.clock.now(), state.pulled_at)}")
            self.warn_queue(state)
            return
        with self.lock(wait=False) as held:
            if not held:
                self.say(f"tracker: another sm command is syncing; this read shows {self.mac}'s copy as of its last pull{ago(self.clock.now(), state.pulled_at)}")
                return
            state = self.state()
            got = self.pull(state, quick=True)
            self.save(state)
            if got.ok and (state.queued or self.ahead()):
                self.stamp()
                self.push(state)
                self.save(state)
        if got.conflict:
            self.say(f"tracker: CONFLICT with the remote, reads show this Mac's copy only; writes stop until it is resolved: {self.fix()}")
        elif not got.ok:
            self.say(f"tracker: could not pull ({state.error}); this read shows {self.mac}'s copy as of its last pull{ago(self.clock.now(), state.pulled_at)}")
        self.warn_queue(state)

    def sync(self) -> Synced:
        """`sm work sync`: pull, stamp, push now. A conflict refuses."""
        if not self.enabled():
            raise Refuse(f"tracker sync is off: no Dolt remote {self.remote!r} in {self.root}, or coord_tracker_sync is false", "bd dolt remote list")
        with self.lock():
            state = self.state()
            got = self.pull(state)
            self.save(state)
            if got.conflict:
                raise self.conflict_refusal(got)
            if not got.ok:
                raise Refuse(f"tracker sync: the pull failed ({state.error}); nothing was pushed", "sm work sync")
            self.stamp()
            pushed = self.push(state)
            self.save(state)
            if not pushed.ok:
                raise Refuse(f"tracker sync: the push failed ({state.error})", "sm work sync")
            return Synced(mac=self.mac, pulled_at=state.pulled_at, pushed_at=state.pushed_at)

    def view(self) -> SyncView:
        """Status: every Mac's last sync from the kv rows of this copy, plus this Mac's queue (the larger of the saved
        count and the commits the remote lacks) and conflict."""
        if not self.enabled():
            return SyncView(enabled=False)
        now, state = self.clock.now(), self.state()
        rc, text = self.bd("kv", "list", "--json", timeout=30)
        macs: list[MacSync] = []
        for key, value in (kv_rows(text) if rc == 0 else {}).items():
            if key.startswith(KV_PREFIX) and (at := utc_seconds(value)) is not None:
                age = max(0, int((now - at) // 60))
                macs.append(MacSync(mac=key[len(KV_PREFIX):], at=at, age_minutes=age, alarm=age > self.alarm_minutes))
        since = state.queued_since or state.pushed_at or state.pulled_at
        return SyncView(mac=self.mac, macs=sorted(macs, key=lambda m: m.mac), queued=max(state.queued, self.ahead() or 0),
                        queued_minutes=int((now - since) // 60) if since else 0, conflict=state.conflict, error=state.error,
                        pulled_minutes=int((now - state.pulled_at) // 60) if state.pulled_at else None, alarm_minutes=self.alarm_minutes,
                        fix=self.fix() if state.conflict else "sm work sync")


def ago(now: float, then: float) -> str:
    return f" ({int((now - then) // 60)}m ago)" if then else " (never pulled)"


def last_line(text: str) -> str:
    return (text.strip().splitlines() or ["no output"])[-1][:200]


def utc_seconds(value: str) -> float | None:
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def kv_rows(text: str) -> dict[str, str]:
    """`bd kv list --json`: an object, or a list of {key, value} rows."""
    try:
        found = json.loads(text)
    except ValueError:
        return {}
    if isinstance(found, dict):
        return {str(k): str(v) for k, v in found.items()}
    if isinstance(found, list):
        return {str(r.get("key")): str(r.get("value")) for r in found if isinstance(r, dict) and "key" in r}
    return {}


class Session:
    """The sync of one `sm work` command. It starts at the command's first bd call, after the arguments were checked:
    a write takes the lock and pulls there, and stamps, pushes and unlocks when the command ends; a read pulls there."""

    def __init__(self, sync: TrackerSync, write: bool):
        self.sync, self.write, self.started = sync, write, False
        self.stack = contextlib.ExitStack()

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        if self.write:
            self.stack.enter_context(self.sync.write())
        else:
            self.sync.fresh()


_SESSION: contextvars.ContextVar[Session | None] = contextvars.ContextVar("steuermaschine_tracker_sync_session", default=None)


def before_bd() -> None:
    """Called by the tracker before each bd call: starts the running command's sync once (none outside `sm work`)."""
    found = _SESSION.get()
    if found is not None:
        found.start()


def _session[F: Callable[..., Any]](fn: F, write: bool, when: str = "") -> F:
    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        from steuermaschine.native import runtime

        if write and (kwargs.get("dry_run") or (when and not kwargs.get(when))):  # a run that writes nothing neither pulls nor pushes
            return fn(*args, **kwargs)
        session = Session(TrackerSync.of(runtime()), write)
        token = _SESSION.set(session)
        try:
            return fn(*args, **kwargs)
        finally:
            _SESSION.reset(token)
            session.stack.close()

    return run  # type: ignore[return-value]


def synced_write[F: Callable[..., Any]](fn: F) -> F:
    """Run one `sm work` write command between a pull and a push of the tracker (TrackerSync.write)."""
    return _session(fn, write=True)


def synced_write_if(option: str) -> Callable[[Any], Any]:
    """`synced_write` for a command that writes only with `option` (`--fix`, `--apply`); without it, no sync at all."""
    return lambda fn: _session(fn, write=True, when=option)


def synced_read[F: Callable[..., Any]](fn: F) -> F:
    """Pull before one `sm work` read command when the last pull is older than the read interval (TrackerSync.fresh)."""
    return _session(fn, write=False)
