"""Keep this Mac's copy of the tracker in step with the shared Dolt remote.

Each Mac holds its own embedded Dolt copy of the one tracker (`.beads/embeddeddolt`), and nothing synchronises the
copies on its own. This module gives `sm work` that missing sync:

- A write (`synced_write`) takes the sync lock, pulls, runs the command's bd writes, stamps this Mac's sync time in the
  tracker (`bd kv set sm.sync.<mac> <utc>`) and pushes. Both pull and push retry a bounded number of times.
- A read (`fresh`) pulls at most once every `coord_tracker_sync_read_minutes`, and also pushes writes still queued.
- Before every pull the remote is fetched (`dolt fetch` in the embedded database) and compared with this copy: a bead
  that both sides changed, with different content, is a conflict. `bd dolt pull` alone would settle it silently, the
  newer edit winning, so the pull does not run.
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
CONTENT_COLUMNS = ("title", "description", "design", "acceptance_criteria", "notes", "status", "priority", "issue_type", "assignee", "owner", "closed_at",
                   "close_reason", "metadata", "due_at", "defer_until", "pinned", "external_ref")  # not row_lock, content_hash, updated_at: bookkeeping
CONFLICT_WORDS = ("conflict", "cannot merge", "merge failed", "unmerged")
BEHIND_WORDS = ("non-fast-forward", "fast forward", "fast-forward", "rejected", "fetch first", "pull first")


class SyncState(Model):
    """This Mac's view of its sync, kept between runs."""

    pulled_at: float = 0.0  # the last pull that succeeded
    pushed_at: float = 0.0  # the last push that succeeded
    queued: int = 0  # write commands whose bd writes are in the local copy but not on the remote yet
    queued_since: float = 0.0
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
        return f"cd {found} && dolt diff main {self.remote}/main issues"

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """The sync lock of this Mac's copy: one pull-write-push at a time. A holder past LOCK_WAIT_SECONDS: exit 75."""
        if _HELD.get():
            yield
            return
        deadline = self.clock.now() + LOCK_WAIT_SECONDS
        while True:
            try:
                held = self.store.lock(LOCK_NAME)
                held.__enter__()
                break
            except Busy:
                if self.clock.now() >= deadline:
                    raise Wait("another sm command is syncing the tracker; nothing was written", "the tracker sync lock",
                               next_cmd="run the same command again in a minute") from None
                self.clock.sleep(1.0)
        token = _HELD.set(True)
        try:
            yield
        finally:
            _HELD.reset(token)
            held.__exit__(None, None, None)

    def _try(self, *args: str) -> Outcome:
        """One bd sync command with bounded retries. A conflict is never retried."""
        text = ""
        for attempt in range(self.retries):
            rc, text = self.bd(*args)
            if rc == 0:
                return Outcome(ok=True, text=text)
            if any(w in text.lower() for w in CONFLICT_WORDS):
                return Outcome(ok=False, conflict=True, text=text)
            if any(w in text.lower() for w in BEHIND_WORDS):
                return Outcome(ok=False, text=text)  # the remote moved: the caller pulls before it pushes again
            if attempt + 1 < self.retries:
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

    def dolt(self, *args: str, timeout: float = 300) -> tuple[int, str]:
        done = self.commands.run(["dolt", *args], cwd=str(self.database()), env=self.env, timeout=timeout)
        return int(done.rc), str(done.out or "").strip() if done.rc == 0 else str((done.out or "") + (done.err or "")).strip()

    def rows(self, query: str) -> list[dict[str, Any]] | None:
        rc, text = self.dolt("sql", "-r", "json", "-q", query, timeout=120)
        if rc != 0:
            return None
        try:
            found = json.loads(text or "{}")
        except ValueError:
            return None
        return [r for r in (found.get("rows") or []) if isinstance(r, dict)] if isinstance(found, dict) else None

    def both_changed(self) -> Outcome:
        """Fetch the remote and list the beads both this copy and the remote changed since their merge base, with
        different content. bd's own pull settles those silently (the newer edit of a bead wins), so they stop here:
        dropping either side is a decision for a person. Without an embedded database there is nothing to check."""
        if self.database() is None:
            return Outcome(ok=True, text="no embedded database: not checked")
        got = Outcome(ok=False)
        for attempt in range(self.retries):
            rc, text = self.dolt("fetch", self.remote)
            got = Outcome(ok=rc == 0, text=text)
            if got.ok:
                break
            if attempt + 1 < self.retries:
                self.clock.sleep(self.backoff * (2 ** attempt))
        if not got.ok:
            return got
        theirs = f"{self.remote}/main"  # the remote-tracking branch, as dolt functions name it
        base = self.rows(f"select dolt_merge_base('main', '{theirs}') as base, hashof('{theirs}') as theirs")
        if not base:
            return Outcome(ok=False, conflict=True, text="cannot compare this copy with the remote (dolt merge base unreadable)")
        if base[0].get("base") == base[0].get("theirs"):
            return Outcome(ok=True, text="the remote has nothing new")
        same = " and ".join(f"o.to_{c} <=> t.to_{c}" for c in CONTENT_COLUMNS)
        b = str(base[0]["base"])
        found = self.rows(f"select coalesce(o.to_id, o.from_id) as id from dolt_diff('{b}', 'WORKING', 'issues') o join dolt_diff('{b}', '{theirs}', 'issues') t "
                          f"on coalesce(o.to_id, o.from_id) = coalesce(t.to_id, t.from_id) where not ({same}) order by 1")
        if found is None:
            return Outcome(ok=False, conflict=True, text="cannot compare this copy with the remote (dolt diff unreadable)")
        ids = [str(r.get("id")) for r in found]
        if ids:
            shown = ", ".join(ids[:10]) + (f" and {len(ids) - 10} more" if len(ids) > 10 else "")
            return Outcome(ok=False, conflict=True, text=f"{len(ids)} bead(s) changed on both sides: {shown}")
        return Outcome(ok=True)

    def pull(self, state: SyncState) -> Outcome:
        got = self.both_changed()
        if got.ok:
            got = self._try("dolt", "pull", "--remote", self.remote)
        now = self.clock.now()
        if got.ok:
            state.pulled_at, state.conflict, state.conflict_at, state.error = now, "", 0.0, ""
        elif got.conflict:
            state.conflict, state.conflict_at = last_line(got.text), now
        else:
            state.error = f"pull: {last_line(got.text)}"
        return got

    def push(self, state: SyncState) -> Outcome:
        """Push; a remote that moved meanwhile is pulled once more (a conflict stops) and pushed again, within retries."""
        got = Outcome(ok=False)
        for _ in range(self.retries):
            got = self._try("dolt", "push", "--remote", self.remote, "--no-adopt")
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
        return Refuse(f"tracker sync stopped: this Mac's copy ({self.mac}) and the remote changed the same beads; nothing was written, nothing was pulled. "
                      f"{last_line(got.text)}. Nothing resolves this on its own: compare both sides with the command below, then a person decides: "
                      f"`bd dolt pull` keeps the newer edit of each bead (bd's rule), `bd dolt pull --strategy ours|theirs` keeps one side, "
                      "or re-apply the lost edit by hand after the pull", self.fix())

    def warn_queue(self, state: SyncState) -> None:
        if state.queued:
            since = time.strftime("%H:%M", time.localtime(state.queued_since)) if state.queued_since else "?"
            self.say(f"tracker: {state.queued} write(s) since {since} are only on {self.mac}, not on the remote ({state.error or 'offline'}); "
                     "the next sm work command or `sm work sync` pushes them")

    # -- the two entry points
    @contextlib.contextmanager
    def write(self) -> Iterator[None]:
        """Pull, the command's writes, stamp, push; under the lock. A conflict refuses before any write."""
        if _HELD.get() or not self.enabled():
            yield
            return
        with self.lock():
            state = self.state()
            got = self.pull(state)
            self.save(state)
            if got.conflict:
                raise self.conflict_refusal(got)
            if not got.ok:
                self.say(f"tracker: pull failed ({state.error}); writing to this Mac's copy only, queued for the remote")
            try:
                yield
            finally:
                state.queued, state.queued_since = state.queued + 1, state.queued_since or self.clock.now()
                self.save(state)
                if got.ok:
                    self.stamp()
                    pushed = self.push(state)
                    self.save(state)
                    if pushed.conflict:
                        self.say(f"tracker: the push stopped on a conflict, the write is only on {self.mac}: {self.fix()}")
                self.warn_queue(state)

    def fresh(self) -> None:
        """Before a read: pull when the last pull is older than read_minutes, and push queued writes. Never refuses:
        the local copy is still readable; a conflict or failure is said on stderr and kept for `sm status`."""
        if _HELD.get():
            return
        state = self.state()
        due = self.clock.now() - state.pulled_at >= 60 * self.read_minutes
        if not (due or state.queued) or not self.enabled():
            return
        with self.lock():
            state = self.state()
            got = self.pull(state)
            if got.ok and state.queued:
                self.stamp()
                self.push(state)
            self.save(state)
        if got.conflict:
            self.say(f"tracker: CONFLICT with the remote, reads show this Mac's copy only; writes stop until it is resolved: {self.fix()}")
        elif not got.ok:
            self.say(f"tracker: could not pull ({state.error}); reads show this Mac's copy")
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
        """Status: every Mac's last sync from the kv rows of this copy, plus this Mac's queue and conflict."""
        if not self.enabled():
            return SyncView(enabled=False)
        now, state = self.clock.now(), self.state()
        rc, text = self.bd("kv", "list", "--json", timeout=30)
        macs: list[MacSync] = []
        for key, value in (kv_rows(text) if rc == 0 else {}).items():
            if key.startswith(KV_PREFIX) and (at := utc_seconds(value)) is not None:
                age = max(0, int((now - at) // 60))
                macs.append(MacSync(mac=key[len(KV_PREFIX):], at=at, age_minutes=age, alarm=age > self.alarm_minutes))
        return SyncView(mac=self.mac, macs=sorted(macs, key=lambda m: m.mac), queued=state.queued,
                        queued_minutes=int((now - state.queued_since) // 60) if state.queued_since else 0, conflict=state.conflict, error=state.error,
                        pulled_minutes=int((now - state.pulled_at) // 60) if state.pulled_at else None, alarm_minutes=self.alarm_minutes,
                        fix=self.fix() if state.conflict else "sm work sync")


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


def _session[F: Callable[..., Any]](fn: F, write: bool) -> F:
    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        from steuermaschine.native import runtime

        if write and kwargs.get("dry_run"):  # a dry run writes nothing, so it neither pulls nor pushes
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


def synced_read[F: Callable[..., Any]](fn: F) -> F:
    """Pull before one `sm work` read command when the last pull is older than the read interval (TrackerSync.fresh)."""
    return _session(fn, write=False)
