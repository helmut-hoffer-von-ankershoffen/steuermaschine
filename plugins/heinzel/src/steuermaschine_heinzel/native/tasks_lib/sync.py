"""Keep this Mac's copy of the tracker in step with the shared Dolt remote.

Each Mac holds its own embedded Dolt copy of the one tracker (`.beads/embeddeddolt`), and nothing synchronises the
copies on its own. This module gives `sm work` that missing sync:

- A write (`synced_write`, `TrackerSync.write`) changes this Mac's copy under the sync lock, renews the export
  (`export.take`), the file every reading command reads, and returns. It neither pulls nor pushes.
- A read reads the export. It never waits for the tracker and never syncs.
- The service's tick pulls and pushes (`sm daemon tick`, `TrackerSync.tick`), on the Mac that drives. It pulls at most once
  every `coord_tracker_sync_read_minutes` and pushes, when something changed, at most once every
  `coord_tracker_push_minutes`. When a write or another push has the lock it does nothing; the next tick comes. The push holds the
  tracker itself, so the export is renewed right before it. `sm work sync` does the same by hand. Where no tick comes, a write says
  that it is only here (`tell`).
- Every other Mac has no tick. Its follower job (bin/release_ci.py, every five minutes, in the signed-in session, where GitHub's
  login can be read) runs `sm work sync --unsent` (`TrackerSync.sync_unsent`): with writes the remote lacks it does what
  `--now` does, after failed pushes no sooner than the tick would; else nothing at all, for the driver's mirror (mirror.py) may
  be writing this copy. What the mirror brought, the driver's commits not pushed yet included, is not such a write.
- A write that meets a push says so once, waits at most LOCK_WAIT_SECONDS, then exit 75.
- A push stamps this Mac's sync time in the tracker (`bd kv set sm.sync.<mac> <utc>`) first. Its commits name the
  owner's noreply address: GitHub refuses a private one (GH007).
- A tracker that stays on one Mac is an alarm (`stuck`, alarm_lib/trackersync.py): three failed pushes in a row, a conflict, or a
  write that has waited an hour. On 24 December 2026 GitHub refused every push for four hours, and sm showed bd's last line, a
  hint about something else.
- Before every pull the remote is fetched (`dolt fetch` in the embedded database) and compared with this copy: a row of
  any table (issues, comments, labels, dependencies, config, ...) that both sides changed, with different content, is a
  conflict. `bd dolt pull` alone would settle it silently, the newer edit winning, so the pull does not run. A remote
  that moved between the check and bd's pull is checked again after it; a conflict there undoes the pull.
- A conflict never resolves itself. Writes stop, reads warn, and both name the exact command. This module never passes
  `--strategy` and never force-pushes.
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
from steuermaschine.github.author import masked
from steuermaschine.models import Model
from steuermaschine.protocols import Busy

from ..coord_lib.base import child_env, setting, tracker_dir
from . import export

STATE_KIND, STATE_KEY = "tracker-sync", "this-mac"
LOCK_NAME = "tracker-sync"
MIRRORED = "sm-mirrored-head"  # in the embedded database's .dolt: the driver's head when it copied its tracker here (mirror.py)
KV_PREFIX = "sm.sync."
LOCK_WAIT_SECONDS = 180.0  # a good push takes 20 seconds, a refused one minutes: bd repeats it
PROBE_SECONDS = 10.0  # one question whether the tracker answers at all
HOLDER = "holder"  # the state key that names the push that has the lock
FAILED_PUSHES = 3  # in a row: an alarm
UNSENT_SECONDS = 3600.0  # a write that has waited this long is one too, whatever the reason
BOOKKEEPING = frozenset({"row_lock", "content_hash", "updated_at"})  # differ on every copy that touched a row; not content
HASH = re.compile(r"[a-v0-9]{32}")  # a Dolt commit hash
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")  # a table or column name that may go into a query
HELD_WORDS = ("locked", "workspace gate", "held by")  # bd, about a tracker that another program has open
CONFLICT_WORDS = ("conflict", "cannot merge", "merge failed", "unmerged")
BEHIND_WORDS = ("non-fast-forward", "fast forward", "fast-forward", "rejected", "fetch first", "pull first")
WHY_WORDS = ("remote: error:", "fatal:", "remote rejected", "error:", "remote:")  # the line of a failure that says why, the best first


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
    push_tried_at: float = 0.0  # the last push attempt, failed or not
    failed: int = 0  # pushes that failed in a row


class Outcome(Model):
    ok: bool
    conflict: bool = False
    text: str = ""


class Synced(Model):
    """`sm work sync`: what the sync did."""

    mac: str
    pulled_at: float
    pushed_at: float  # the last push, of this command or before it
    waiting: int = 0  # writes that go with the tick's next push

    def render(self) -> list[str]:
        if self.waiting:
            return [f"tracker synced: {self.mac} pulled at {utc_text(self.pulled_at)}; {self.waiting} write(s) go with the tick's next push (now: sm work sync --now)"]
        return [f"tracker synced: {self.mac} pulled at {utc_text(self.pulled_at)}, last push {utc_text(self.pushed_at) if self.pushed_at else 'never'}"]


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
    stuck: str = ""  # why this Mac's writes do not reach the remote (TrackerSync.stuck)

    @property
    def alarm(self) -> bool:
        return self.enabled and (bool(self.conflict or self.stuck) or any(m.alarm for m in self.macs) or (self.queued > 0 and self.queued_minutes > self.alarm_minutes)
                                 or self.pulled_minutes is None or self.pulled_minutes > self.alarm_minutes)

    def lines(self) -> list[str]:
        if not self.enabled:
            return []  # no remote, or switched off: nothing to sync, nothing to show
        ages = ", ".join(f"{m.mac} {m.age_minutes}m{' (over ' + str(self.alarm_minutes) + 'm)' if m.alarm else ''}" for m in self.macs) or "no Mac has synced yet"
        pulled = "never" if self.pulled_minutes is None else f"{self.pulled_minutes}m ago"
        out = [f"{'ALARM    ' if self.alarm else 'TRACKER  '}tracker sync per Mac: {ages}; {self.mac or 'this Mac'} pulled {pulled}"]
        if self.stuck:
            out.append(f"ALARM    {self.stuck}")
        elif self.queued:
            out.append(f"ALARM    tracker: {self.queued} write(s) on {self.mac} not on the remote for {self.queued_minutes}m" if self.queued_minutes > self.alarm_minutes
                       else f"TRACKER  {self.queued} write(s) on {self.mac} queued for the remote ({self.queued_minutes}m)")
        if self.conflict:
            out.append(f"ALARM    tracker conflict: {self.conflict}")
        elif self.error and not self.stuck:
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
                 enabled: bool = True, retries: int = 3, backoff: float = 2.0, read_minutes: int = 5, push_minutes: int = 10, alarm_minutes: int = 30, read_seconds: float = 10.0,
                 say: Callable[[str], None] | None = None):
        self.commands, self.clock, self.root, self.env = commands, clock, str(root), env
        self.store = store
        self.mac, self.remote, self.wanted = mac or mac_name(), remote, enabled
        self.retries, self.backoff, self.read_minutes, self.alarm_minutes = max(1, retries), backoff, read_minutes, alarm_minutes
        self.push_minutes, self.read_seconds = push_minutes, read_seconds
        self.say = say or (lambda text: None)
        self._enabled: bool | None = None
        self._silent, self._held = "", False  # what bd said when it did not answer, and whether another program holds the tracker

    @classmethod
    def of(cls, rt: Any) -> TrackerSync:
        s = rt.settings
        root = str(tracker_dir(s))
        env = {**child_env(s), "BEADS_DIR": str(Path(root) / ".beads")}
        return cls(rt.providers.commands, rt.providers.clock, root, env, rt.providers.store, remote=str(setting(s, "coord_tracker_remote")),
                   enabled=bool(setting(s, "coord_tracker_sync")), retries=int(setting(s, "coord_tracker_sync_retries")),
                   read_minutes=int(setting(s, "coord_tracker_sync_read_minutes")), push_minutes=int(setting(s, "coord_tracker_push_minutes")),
                   alarm_minutes=int(setting(s, "coord_tracker_sync_alarm_minutes")),
                   read_seconds=float(setting(s, "coord_tracker_read_seconds")),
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
    def bd(self, *args: str, timeout: float = 120, env: dict[str, str] | None = None) -> tuple[int, str]:
        done = self.commands.run(["bd", *args], cwd=self.root, env={**self.env, **(env or {})}, timeout=timeout)
        return int(done.rc), str((done.out or "") + (done.err or "")).strip()

    def enabled(self) -> bool:
        """On when wanted and the tracker copy has the remote."""
        return self.answers() is True

    def answers(self, limit: float = 30) -> bool | None:
        """Whether this copy has the remote, asked once per instance (one bd call); None: the tracker did not answer. bd fails at once
        while another program holds it, so a failure is no answer either."""
        if self._enabled is None:
            if not self.wanted:
                self._enabled = False
            else:
                rc, text = self.bd("dolt", "remote", "list", timeout=limit)
                if rc != 0:
                    self._silent = "" if rc == 124 else cause(text)
                    self._held = rc == 124 or any(word in text.lower() for word in HELD_WORDS)
                    return None
                self._enabled = any(line.split()[:1] == [self.remote] for line in text.splitlines())
        return self._enabled

    def fix(self) -> str:
        """The command that shows what differs; with no embedded database, the pull that reports it."""
        found = self.database()
        if found is None:
            return f"cd {self.root} && bd dolt pull --remote {self.remote}"
        return f"cd {found} && dolt diff main {self.remote}/main"

    @contextlib.contextmanager
    def lock(self, wait: bool = True, patience: float = LOCK_WAIT_SECONDS) -> Iterator[bool]:
        """The sync lock of this Mac's copy: one write or sync at a time. Yields True when held. A write waits up to PATIENCE
        seconds and says once for what, then exit 75; the tick (`wait=False`) tries once and yields False when it is held."""
        if _HELD.get():
            yield True
            return
        deadline, told = self.clock.now() + patience, False
        while True:
            try:
                held = self.store.lock(LOCK_NAME)
                held.__enter__()
                break
            except Busy:
                if not wait:
                    yield False
                    return
                what = self.holder()
                if self.clock.now() >= deadline:
                    raise self.busy(what, patience) from None
                if not told:
                    told = True
                    self.say(f"tracker: waiting at most {minutes(patience)} for {what}")
                self.clock.sleep(1.0)
        token = _HELD.set(True)
        try:
            yield True
        finally:
            _HELD.reset(token)
            held.__exit__(None, None, None)

    def holder(self) -> str:
        """What has the lock, in words: the push when one runs."""
        found = self.store.load(STATE_KIND, HOLDER) or {}
        since = float(found.get("since") or 0.0)
        if found.get("what") and 0 <= self.clock.now() - since < 900:  # older: of a tick that was killed
            return f"{found['what']} (since {time.strftime('%H:%M', time.localtime(since))})"
        return "another sm command that writes to the tracker"

    def busy(self, what: str, waited: float) -> Wait:
        return Wait(f"the tracker is held by {what}{f', for more than {minutes(waited)}' if waited else ''}; nothing was written", "the tracker sync lock",
                    next_cmd="run the same command again in a minute")

    def _try(self, *args: str, attempts: int, timeout: float) -> Outcome:
        """One bd sync command, at most `attempts` times with backoff. A conflict or a moved remote is never retried here."""
        text = ""
        for attempt in range(attempts):
            rc, text = self.bd(*args, timeout=timeout)
            if rc == 0:
                return Outcome(ok=True, text=text)
            if any(w in text.lower() for w in CONFLICT_WORDS):
                return Outcome(ok=False, conflict=True, text=text)
            if behind(text):
                return Outcome(ok=False, text=text)  # the remote moved: the caller pulls first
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

    def rows(self, query: str, timeout: float = 120) -> list[dict[str, Any]] | None:
        rc, text = self.dolt("sql", "-r", "json", "-q", query, timeout=timeout)
        return sql_rows(text) if rc == 0 else None

    def heads(self) -> dict[str, str] | None:
        """This copy's head, the fetched remote head and their merge base (commit hashes); None when unreadable."""
        theirs = f"{self.remote}/main"  # the remote-tracking branch, as dolt functions name it
        found = self.rows(f"select hashof('main') as ours, hashof('{theirs}') as theirs, dolt_merge_base('main', '{theirs}') as base")
        heads = {k: str(v) for k, v in (found or [{}])[0].items()}
        return heads if set(heads) == {"ours", "theirs", "base"} and all(HASH.fullmatch(v) for v in heads.values()) else None

    def ahead(self, limit: float = 120) -> int | None:
        """Commits of this copy the fetched remote lacks: writes not pushed, even when a crash lost the queue count."""
        if self.database() is None:
            return None
        found = self.rows(f"select count(*) as n from dolt_log('main', '--not', '{self.remote}/main')", limit)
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
        edit winning. The tick (`quick`) makes one attempt with a short limit; every attempt is recorded."""
        attempts, timeout = (1, 60.0) if quick else (self.retries, 300.0)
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
                got = Outcome(ok=False, text=f"fetch: {cause(text)}")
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
            state.error = f"pull: {cause(got.text)}"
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
        """Push once; a remote that moved meanwhile is pulled (the checks included) and pushed to once more. The attempt is saved
        before it starts, so a tick that is killed in it does not begin the next one at once."""
        state.push_tried_at = self.clock.now()
        self.save(state)
        self.store.save(STATE_KIND, HOLDER, {"what": "the push of the tracker to GitHub", "since": state.push_tried_at})
        try:
            got = self._push()
            if not got.ok and behind(got.text) and (got := self.pull(state)).ok:
                self.renew()  # what came with it
                got = self._push()
        finally:
            self.store.delete(STATE_KIND, HOLDER)
        if got.ok:
            state.pushed_at, state.queued, state.queued_since, state.error, state.failed = self.clock.now(), 0, 0.0, "", 0
        else:
            state.error, state.failed = f"push: {cause(got.text)}", state.failed + 1
        return got

    def _push(self) -> Outcome:
        rc, text = self.bd("dolt", "push", "--remote", self.remote, "--no-adopt", timeout=300.0, env=self.identity())
        return Outcome(ok=rc == 0, text=text)

    @staticmethod
    def identity() -> dict[str, str]:
        """The author of the push's own commits: the owner's noreply address, as in every commit sm makes. bd runs git in a folder
        of its own, where only this Mac's global address counts, and GitHub refuses a private one (GH007)."""
        from ..queue_lib import hzlib

        return dict(GIT_AUTHOR_NAME=hzlib.OWNER, GIT_AUTHOR_EMAIL=hzlib.OWNER_EMAIL, GIT_COMMITTER_NAME=hzlib.OWNER, GIT_COMMITTER_EMAIL=hzlib.OWNER_EMAIL)

    def stamp(self) -> None:
        """This Mac's sync time in the tracker itself, so every Mac's `sm status` sees it (one kv row per Mac)."""
        self.bd("kv", "set", KV_PREFIX + self.mac, utc_text(self.clock.now()), timeout=60)
        self.bd("dolt", "commit", "-m", f"sm: tracker sync of {self.mac}", timeout=60)  # bd leaves a kv write uncommitted; a push needs the commit

    def conflict_refusal(self, what: str) -> Refuse:
        return Refuse(f"tracker sync stopped: this Mac's copy ({self.mac}) and the remote changed the same rows; nothing was written. "
                      f"{last_line(what)}. Nothing resolves this on its own: compare both sides with the command below, then a person decides: "
                      f"`bd dolt pull` keeps the newer edit of each bead (bd's rule), `bd dolt pull --strategy ours|theirs` keeps one side, "
                      "or re-apply the lost edit by hand after the pull; then `sm work sync --now`", self.fix())

    def stuck(self) -> tuple[str, str] | None:
        """Why this Mac's writes do not reach the remote, in plain words, and the fix; None while all is well: fewer than
        FAILED_PUSHES failed in a row, no conflict, and no write has waited for UNSENT_SECONDS."""
        now, state = self.clock.now(), self.state()
        late = bool(state.queued_since) and now - state.queued_since > UNSENT_SECONDS
        if not self.wanted or not (state.failed >= FAILED_PUSHES or state.conflict or late):
            return None
        since = f"since {when(state.pushed_at, now)}" if state.pushed_at else "yet"
        why, fix = reason(state.error) if state.error else ("the service's tick has not pushed", "sm work sync --now, then sm daemon tick")
        if state.conflict:
            why, fix = f"this Mac and another one changed the same rows ({last_line(state.conflict)})", self.fix()
        return f"The tracker has not reached GitHub {since}: {why}. What was written since is only on this Mac", fix

    def kv(self, limit: float = 30) -> dict[str, str] | None:
        """Each Mac's last sync, from the tracker's kv rows; None when they cannot be read."""
        rc, text = self.bd("kv", "list", "--json", timeout=limit)
        return {key: value for key, value in kv_rows(text).items() if key.startswith(KV_PREFIX)} if rc == 0 else None

    def renew(self, limit: float = export.LIMIT_SECONDS) -> None:
        """A new export after a write or a pull: the caller's next read shows what it wrote. A failure is said, never raised."""
        if why := export.take(self, after=self.clock.now(), wait=min(limit, export.WAIT_SECONDS), limit=limit):
            self.say(f"tracker: the export was not renewed ({why}); the next read or tick tries again")

    # -- the entry points
    @contextlib.contextmanager
    def write(self, patience: float = LOCK_WAIT_SECONDS) -> Iterator[None]:
        """The writes of one command to this Mac's copy, under the lock, then a new export. No pull and no push: the tick does
        both. After a conflict it refuses before any write. The queue count goes up and is saved before the writes, so a command
        killed halfway still leaves its writes queued."""
        if _HELD.get():  # inside a write: that one renews the export
            yield
            return
        until = self.clock.now() + patience
        with self.lock(patience=patience):
            if self.reach(until, patience):
                state = self.state()
                if state.conflict:
                    raise self.conflict_refusal(state.conflict)
                state.queued, state.queued_since = state.queued + 1, state.queued_since or self.clock.now()
                self.save(state)
            try:
                yield
            finally:
                self.renew()
            self.tell(wrote=self.enabled())

    def reach(self, until: float, patience: float) -> bool:
        """Whether this copy syncs. A tracker that another program holds (a `bd dolt push` by hand) is waited for like a push of
        sm, until UNTIL, before anything is written: a write cut off halfway leaves nobody knowing what is in it. Any other failure
        is not waited for: the write itself shows it."""
        told = False
        while (found := self.answers(PROBE_SECONDS)) is None and self._held:
            if self.clock.now() >= until:
                raise self.busy(f"another program{f' (bd: {self._silent})' if self._silent else ''}", patience)
            if not told:
                told = True
                self.say(f"tracker: waiting at most {minutes(patience)} for another program that holds the tracker")
            self.clock.sleep(1.0)
        return found is True

    def unsent(self, state: SyncState) -> int:
        """The writes the remote lacks: the saved count, or the commits, when a crash or a bd call by hand left some uncounted."""
        return max(state.queued, self.ahead() or 0)

    def own(self) -> int:
        """Commits that neither the fetched remote nor the driver's copy has (0 when unreadable: the next run asks again)."""
        db = self.database()
        if db is None:
            return 0
        try:
            mark = (db / ".dolt" / MIRRORED).read_text(encoding="utf-8").strip()
        except OSError:
            mark = ""
        if HASH.fullmatch(mark):
            found = self.rows(f"select count(*) as n from dolt_log('main', '--not', '{self.remote}/main') "
                              f"where commit_hash not in (select commit_hash from dolt_log('{mark}'))")
            if found and str(found[0].get("n", "")).isdigit():
                return int(found[0]["n"])
        return self.ahead() or 0  # no mark, or one this copy does not know

    def sync_unsent(self) -> Synced | None:
        """`sm work sync --unsent`: `--now` when this copy holds writes the remote lacks; else None, with no bd call, no lock and
        no pull. After failed pushes it waits as long as the tick does. While another write or program has the tracker, None too:
        the next run comes."""
        state = self.state()
        if not self.wanted or (state.failed and not self.push_due(state)) or not (state.queued or self.own()):
            return None
        with self.lock(wait=False) as held:
            if not held or (self.answers() is None and self._held):
                return None
            return self.sync(now=True)

    def push_due(self, state: SyncState) -> bool:
        """Whether the ten minutes since the last push are over; after failures twenty and thirty, for a refused push holds the
        tracker for minutes."""
        return self.clock.now() - max(state.pushed_at, state.push_tried_at) >= 60 * self.push_minutes * min(3, 1 + state.failed)

    def tick(self) -> None:
        """The one place that syncs: pull when that is due, push when something changed and that is due. Never blocks and never
        refuses: a held lock leaves it to the next tick; what fails is kept for `sm status` and for the alarm (`stuck`)."""
        if _HELD.get():
            return
        found, state = self.answers(), self.state()
        if found is None:
            return
        if not found:
            if self.wanted and state.pushed_at and not state.queued_since:  # it synced before: nobody would notice
                state.queued_since, state.error = self.clock.now(), f"this copy of the tracker has no remote {self.remote} any more"
                self.save(state)
            return
        pull = self.clock.now() - max(state.pulled_at, state.attempted_at) >= 60 * self.read_minutes
        reachable = pull or state.pulled_at >= state.attempted_at  # after a failed pull the push waits for one that succeeds
        push = reachable and self.push_due(state) and self.unsent(state) > 0
        if pull or push:
            with self.lock(wait=False) as held:
                if held:
                    self.step(self.state(), pull, push)

    def step(self, state: SyncState, pull: bool, push: bool, quick: bool = True) -> Outcome:
        """Pull, renew the export, push, under the lock."""
        got = self.pull(state, quick) if pull else Outcome(ok=not state.conflict, conflict=bool(state.conflict), text=state.conflict)
        self.save(state)
        push = push and got.ok
        if push:
            state.queued_since = state.queued_since or self.clock.now()
            self.stamp()
        self.renew()  # right before the push, which holds the tracker: the reads have what is new meanwhile
        if push:
            got = self.push(state)
            self.save(state)
            self.renew()  # the push changed the database too: it knows what the remote has now
        elif state.queued_since and not state.queued and self.ahead() == 0:  # nothing waits any more: no alarm about it
            state.queued_since = 0.0
            self.save(state)
        return got

    def tell(self, wrote: bool = False) -> None:
        """One line when this Mac's copy and the remote drift apart (`stuck`), and after a write (WROTE) when no tick syncs this Mac."""
        state = self.state()
        tried = max(state.attempted_at, state.pulled_at)
        if found := self.stuck():
            self.say(f"tracker: {found[0]}; fix: {found[1]}")
        elif wrote and self.clock.now() - tried > max(export.LEFT_SECONDS, 180 * self.read_minutes):  # three times over
            since = f"since {when(tried, self.clock.now())}" if tried else "yet"
            self.say(f"tracker: no tick has synced this Mac {since}: this write is only here; fix: sm work sync --now, then sm daemon tick")

    def sync(self, now: bool = False) -> Synced:
        """`sm work sync`: the tick's work at once. NOW: push without waiting for the ten minutes. A conflict refuses; a tracker
        that another program holds is exit 75."""
        found = self.answers()
        if found is None:
            if self._held:
                raise self.busy(f"another program{f' (bd: {self._silent})' if self._silent else ''}", 0)
            raise Refuse(f"tracker sync: the tracker did not answer ({self._silent or 'no output'})", "bd dolt remote list")
        if not found:
            raise Refuse(f"tracker sync is off: no Dolt remote {self.remote!r} in {self.root}, or coord_tracker_sync is false", "bd dolt remote list")
        with self.lock():
            state = self.state()
            push = now or (self.push_due(state) and self.unsent(state) > 0)
            got = self.step(state, True, push, quick=False)
            if got.conflict:
                raise self.conflict_refusal(got.text)
            if not got.ok:
                raise Refuse(f"tracker sync: the {state.error.replace(': ', ' failed: ', 1)}", reason(state.error)[1])
            return Synced(mac=self.mac, pulled_at=state.pulled_at, pushed_at=state.pushed_at, waiting=0 if push else self.unsent(state))

    def view(self) -> SyncView:
        """Status: every Mac's last sync from the kv rows of this copy, plus this Mac's queue (the larger of the saved
        count and the commits the remote lacks) and conflict. From the export; without one, from the tracker itself."""
        now, state = self.clock.now(), self.state()
        found = export.load(self.root) if self.wanted else None  # whatever its age: the lines below say how old each sync is
        if (found.remote if found else self.answers()) is False:  # no answer is no "off": what is known is shown, a conflict above all
            return SyncView(enabled=False)
        rows = (found.kv if found else self.kv()) or {}
        if found and state.pushed_at:  # the push stamps this Mac's row first, and may be newer than the export
            mine = utc_seconds(rows.get(KV_PREFIX + self.mac, "")) or 0.0
            rows = {**rows, KV_PREFIX + self.mac: utc_text(max(mine, state.pushed_at))}
        unpushed = self.ahead() if found is None else 0 if state.pushed_at > found.taken_at else found.unpushed
        macs: list[MacSync] = []
        for key, value in rows.items():
            if key.startswith(KV_PREFIX) and (at := utc_seconds(value)) is not None:
                age = max(0, int((now - at) // 60))
                macs.append(MacSync(mac=key[len(KV_PREFIX):], at=at, age_minutes=age, alarm=age > self.alarm_minutes))
        since = state.queued_since or state.pushed_at or state.pulled_at
        return SyncView(mac=self.mac, macs=sorted(macs, key=lambda m: m.mac), queued=max(state.queued, unpushed or 0),
                        queued_minutes=int((now - since) // 60) if since else 0, conflict=state.conflict, error=state.error,
                        pulled_minutes=int((now - state.pulled_at) // 60) if state.pulled_at else None, alarm_minutes=self.alarm_minutes,
                        stuck=stuck[0] if (stuck := self.stuck()) else "", fix=stuck[1] if stuck else "sm work sync --now")


def behind(text: str) -> bool:
    """Whether a push failed because the remote has moved. `[remote rejected]` is the server's no: a pull changes nothing."""
    low = text.lower()
    return "remote rejected" not in low and any(word in low for word in BEHIND_WORDS)


def cause(text: str) -> str:
    """The line of a failed bd, dolt or git call that says why: what the server said, else the error; never the hints bd ends with,
    and no address in it."""
    lines = [line.strip() for line in masked(text).splitlines() if line.strip()]
    for word in WHY_WORDS:
        for line in lines:
            if (at := line.lower().find(word)) >= 0:
                return line[at:][:200]
    return ([line for line in lines if not line.lower().startswith(("hint:", "done"))] or lines or ["no output"])[-1][:200]


def reason(error: str) -> tuple[str, str]:
    """A saved error in plain words, and what fixes it."""
    low = error.lower()
    if "gh007" in low:
        return "GitHub refuses the private email address", "sm work sync --now (it names the noreply address; a bd dolt push by hand does not)"
    if "could not resolve" in low or "unable to access" in low:
        return "GitHub cannot be reached", "sm work sync --now"
    if "timed out" in low:
        return "the push did not end within 5 minutes", "sm work sync --now"
    return error, "sm work sync --now"


def minutes(seconds: float) -> str:
    whole = round(seconds / 60)
    return f"{whole} minute{'' if whole == 1 else 's'}" if whole else f"{seconds:g} seconds"


def when(at: float, now: float) -> str:
    """AT in this Mac's time: the time alone today, else with the day."""
    same = time.localtime(at)[:3] == time.localtime(now)[:3]
    return time.strftime("%H:%M" if same else "%d %b %H:%M", time.localtime(at))


def last_line(text: str) -> str:
    return (text.strip().splitlines() or ["no output"])[-1][:200]


def utc_text(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_seconds(value: str) -> float | None:
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def sql_rows(text: str) -> list[dict[str, Any]] | None:
    """The rows `dolt sql -r json` printed; None when the text is not that."""
    try:
        found = json.loads(text or "{}")
    except ValueError:
        return None
    return [r for r in (found.get("rows") or []) if isinstance(r, dict)] if isinstance(found, dict) else None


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
    """The sync of one `sm work` command. It starts at the command's first bd call, after the arguments were checked: a write
    takes the lock there and renews the export when the command ends; a read says when the copies drift apart."""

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
            self.sync.tell()


_SESSION: contextvars.ContextVar[Session | None] = contextvars.ContextVar("steuermaschine_tracker_sync_session", default=None)


def writing() -> bool:
    """Whether the running code writes to the tracker, or holds its lock to do so: then it reads the tracker itself."""
    found = _SESSION.get()
    return _HELD.get() or (found is not None and found.write)


def before_bd() -> None:
    """Called by the tracker before each bd call: starts the running command's sync once (none outside `sm work`)."""
    found = _SESSION.get()
    if found is not None:
        found.start()


def _session[F: Callable[..., Any]](fn: F, write: bool, when: str = "") -> F:
    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        from steuermaschine.native import runtime

        if write and (kwargs.get("dry_run") or (when and not kwargs.get(when))):  # a run that writes nothing takes no lock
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
    """Run one `sm work` write command under the tracker's lock, and renew the export after it (TrackerSync.write)."""
    return _session(fn, write=True)


def synced_write_if(option: str) -> Callable[[Any], Any]:
    """`synced_write` for a command that writes only with `option` (`--fix`, `--apply`); without it, no lock at all."""
    return lambda fn: _session(fn, write=True, when=option)


def synced_read[F: Callable[..., Any]](fn: F) -> F:
    """One `sm work` read command: it reads the export, and says when this Mac's copy and the remote drift apart."""
    return _session(fn, write=False)
