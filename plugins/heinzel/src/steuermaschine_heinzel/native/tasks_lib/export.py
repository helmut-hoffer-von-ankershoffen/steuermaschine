"""One file with every bead, next to sm's state: what every reading command reads, so that no read waits for the tracker.

The tracker's database has one lock, and a sync with GitHub holds it for minutes. A read alone takes under a second; queued
behind a sync it took over a minute, and the alarms of the queue's tick ended at their limit. So sm keeps `tracker.json` in
the state directory (docs/tracker-export.md):

- `take` writes it: after every write sm makes, after every sync, and on the tick of the queue and of the daemon when it is
  older than KEEP_SECONDS. One process at a time takes one; the others go on with what is there. It is private (0600), written
  beside its place and renamed, and never leaves this Mac.
- It names the state of the database it was made from (`state`). A read that finds another one knows that something was written
  since, by whatever program, and reads the database (`beads.Tracker.export`). Where the state cannot be read, the age counts: a
  read says it from SAY_SECONDS on, and from LEFT_SECONDS on (no tick renews the file, or the tracker is held all the time) one
  read in KEEP_SECONDS tries to renew it (`retry`), with a short limit.
- Without a file, with an unreadable one or with one of another tracker, a read asks the tracker itself, with a short limit.
- What a command writes it decides on the tracker itself, under the lock, never on this file (`beads.Tracker`). Neither does the gate
  of a release (`release_promote.open_bugs`).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse
from steuermaschine.github.author import masked
from steuermaschine.protocols import Busy

from ... import state as statedir
from ..coord_lib.base import setting, tracker_dir
from . import schema

FILE = "tracker.json"
FORMAT = 1
LOCK = "tracker-export"
KEEP_SECONDS = 120.0  # a tick takes a new one when it is older
SAY_SECONDS = 300.0  # a read says the age from here on
LEFT_SECONDS = 900.0  # the ticks come every five to eight minutes: older than this, nobody renews it here
LIMIT_SECONDS = 60.0  # for the tracker's answer while one is taken
WAIT_SECONDS = 30.0  # a writer waits this long for another process that is taking one
NOT_LISTED = ("closed", "pinned")  # what a plain `bd list` leaves out

_said: set[tuple[str, float]] = set()  # the exports whose age this process has said


@dataclass(frozen=True)
class Export:
    taken_at: float  # when the tracker was asked: every write that ended before it is in here
    beads: list[dict[str, Any]]  # as `bd export` prints them (with comments), in the order of `bd list`
    ready: list[str] | None = None  # the ids of `bd ready`, in its order; None: not read
    kv: dict[str, str] | None = None  # the tracker's kv rows (each Mac's last sync); None: not read
    remote: bool | None = False  # this copy of the tracker has the remote sm syncs with; None: it did not say
    unpushed: int | None = None  # commits the remote lacks; None: not counted
    digest: str = ""  # of the beads: the same digest, the same content
    state: str = ""  # of the database when it was asked (`state`)

    def bead(self, full: str) -> dict[str, Any] | None:
        return next((row for row in self.beads if row.get("id") == full), None)

    def select(self, status: str | None = None) -> list[dict[str, Any]]:
        """The beads of `bd list`: STATUS is one status, several with commas, `all`, or None (what is not closed or pinned)."""
        if status == "all":
            return list(self.beads)
        if status is None:
            return [row for row in self.beads if row.get("status") not in NOT_LISTED]
        wanted = set(status.split(","))
        return [row for row in self.beads if row.get("status") in wanted]

    def startable(self) -> list[dict[str, Any]] | None:
        """The beads of `bd ready` in the order we work in; None when the export does not know them."""
        if self.ready is None:
            return None
        known = {row["id"]: row for row in self.beads}
        return schema.work_order([known[full] for full in self.ready if full in known])


def path() -> Path:
    return statedir.path(FILE)


def state(root: str | Path) -> str:
    """The state of the embedded database of the tracker in ROOT: the root hash its manifest names. Every write changes it (a comment, a
    label, a kv row, a push), no read does. "" when there is none to read."""
    beads = Path(root) / ".beads"
    try:
        name = json.loads((beads / "metadata.json").read_text(encoding="utf-8")).get("dolt_database")
        return (beads / "embeddeddolt" / str(name) / ".dolt" / "noms" / "manifest").read_text(encoding="utf-8").split(":")[3]
    except (OSError, ValueError, AttributeError, IndexError):
        return ""


def stamp(at: float) -> str:
    """AT as ISO 8601 UTC, cut (not rounded) to the millisecond: never later than the moment it names."""
    whole = datetime.fromtimestamp(int(at * 1000) / 1000, UTC)
    return whole.strftime("%Y-%m-%dT%H:%M:%S.") + f"{whole.microsecond // 1000:03d}Z"


def load(root: str | Path) -> Export | None:
    """The export of the tracker in ROOT, whatever its age; None when there is none that can be read."""
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
        if data["format"] != FORMAT or data["tracker"] != str(root):
            return None
        rows, ready, kv, unpushed = data["beads"], data.get("ready"), data.get("kv"), data.get("unpushed")
        if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows):
            return None
        return Export(taken_at=datetime.fromisoformat(data["taken_at"]).timestamp(), beads=rows, ready=[str(x) for x in ready] if isinstance(ready, list) else None,
                      kv={str(k): str(v) for k, v in kv.items()} if isinstance(kv, dict) else None, remote=data.get("remote", False),
                      unpushed=unpushed if isinstance(unpushed, int) else None, digest=str(data.get("digest") or ""),
                      state=str(data.get("state") or ""))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Refuse):  # Refuse: this Mac's state is not migrated yet
        return None


def bugs(settings: Any) -> str:
    """The BUGS line of bare `sm`, from the export alone (no tracker call); "" without one."""
    try:
        found = load(tracker_dir(settings))
    except Refuse:  # no tracker is configured
        return ""
    return schema.bug_line(found.beads, schema.load(), str(setting(settings, "coord_bead_prefix"))) if found else ""


def tell_age(found: Export, now: float, say: Callable[[str], None]) -> None:
    """Say how old FOUND is when it is older than SAY_SECONDS, once per process."""
    age, key = now - found.taken_at, (str(path()), found.taken_at)
    if age <= SAY_SECONDS or key in _said:
        return
    _said.add(key)
    at = datetime.fromtimestamp(found.taken_at).astimezone().strftime("%H:%M")
    say(f"tracker: the beads as of {at}, {int(age // 60)} minutes ago; what was written since is missing (`sm work sync` renews them)")


def parsed(text: str) -> list[dict[str, Any]]:
    """The beads of `bd export`, one JSON object per line, in the order of `bd list`: priority, then the newest first.
    Raises ValueError for anything else."""
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("a line of the export is no bead")
        if row.pop("_type", "issue") != "issue":
            continue
        above = next((d.get("depends_on_id") for d in row.get("dependencies") or [] if d.get("type") == "parent-child"), None)
        if above:  # `bd list` names it, the export only has the dependency
            row.setdefault("parent", above)
        rows.append(row)
    rows.sort(key=lambda row: str(row["id"]))
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    rows.sort(key=lambda row: row["priority"] if isinstance(row.get("priority"), int) else 9)
    return rows


def take(sync: Any, after: float = 0.0, wait: float = 0.0, limit: float = LIMIT_SECONDS) -> str:
    """Write a new export of the tracker of SYNC (`sync.TrackerSync`); why there is none, or "" when there is. AFTER: one that has the
    database's present state will do, or, where that cannot be read, one that another process began after this moment. Another
    process taking one is waited for WAIT seconds, which count for LIMIT too. Never raises: a write to the tracker has happened,
    whether or not the reads can show it yet."""
    began = sync.clock.now()
    while True:
        try:
            with sync.store.lock(LOCK):
                now, waited = state(sync.root), sync.clock.now() - began
                if after and (found := load(sync.root)) and (found.state == now if now else after < found.taken_at <= began + waited):
                    return ""
                return _write(sync, max(1.0, limit - waited))
        except Busy:
            if sync.clock.now() - began >= wait:
                return "another process is renewing it"
            sync.clock.sleep(0.2)
        except (OSError, Refuse) as error:
            return f"{type(error).__name__}: {error}"[:200]


def _write(sync: Any, limit: float) -> str:
    began, made_from = sync.clock.now(), state(sync.root)

    def left() -> float:  # LIMIT is for all calls together
        return max(1.0, limit - float(sync.clock.now() - began))

    done = sync.commands.run(["bd", "export"], cwd=sync.root, env=sync.env, timeout=limit)
    if done.rc != 0:  # never a word of its output: that is the beads
        return (masked(str(done.err or "")).strip().splitlines() or [f"bd export ended with exit {done.rc}"])[-1][:200]
    try:
        rows = parsed(str(done.out or ""))
    except (ValueError, AttributeError):
        return "bd export printed something else than beads"
    if not rows:
        return "bd export printed no bead"  # a new or a wrong database: never a list to work with
    body = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    remote = sync.answers(left())
    data = {"format": FORMAT, "taken_at": stamp(began), "state": made_from, "tracker": sync.root, "digest": hashlib.sha256(body.encode()).hexdigest(),
            "remote": remote, "unpushed": None if remote is False else sync.ahead(left()), "kv": None if remote is False else sync.kv(left()), "ready": _ready(sync, left())}
    place = path()
    draft = place.with_name(FILE + ".new")  # one name: only the holder of the lock writes it, and a killed one leaves no second
    draft.unlink(missing_ok=True)
    with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False)[:-1] + ', "beads":' + body + "}\n")
    draft.replace(place)
    return ""


def _ready(sync: Any, limit: float) -> list[str] | None:
    """The ids `bd ready` names, in the order we work in. Which bead waits for another is the tracker's own rule, so it is asked."""
    done = sync.commands.run(["bd", "ready", "--json", "--limit", "0"], cwd=sync.root, env=sync.env, timeout=limit)
    try:
        rows = json.loads(done.out) if done.rc == 0 else None
    except ValueError:
        return None
    return [str(row["id"]) for row in schema.work_order([row for row in rows if isinstance(row, dict) and row.get("id")])] if isinstance(rows, list) else None


def retry(sync: Any, limit: float) -> None:
    """A read's own renewal of an export that no tick renews: at most one try in KEEP_SECONDS on this Mac, for LIMIT seconds."""
    tried = (sync.store.load(LOCK, "retry") or {}).get("at") or 0.0
    if sync.clock.now() - tried >= KEEP_SECONDS:
        sync.store.save(LOCK, "retry", {"at": sync.clock.now()})
        refresh(sync, limit=limit)


def refresh(sync: Any, older: float = KEEP_SECONDS, limit: float = LIMIT_SECONDS) -> str:
    """A tick's renewal: take one when there is none, something was written since, it is older than OLDER seconds, or the clock was set
    back. Returns why it failed, or ""."""
    found = load(sync.root)
    if found and 0 <= sync.clock.now() - found.taken_at <= older and found.state == state(sync.root):
        return ""
    return take(sync, limit=limit)
