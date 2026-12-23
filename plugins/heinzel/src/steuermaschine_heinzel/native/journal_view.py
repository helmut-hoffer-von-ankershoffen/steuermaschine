"""The state of the merge queue, the release train and the alarms, in the subject journals (steuermaschine.subjects).

The queue loop, the release runner and the train write their own working files (queue.json, release.json,
release/vX.Y.Z.json, train/vX.Y.Z.json, alarm.json, the hold files); those programs are not changed here. Every command
that runs them (`daemon queue`, `daemon train`, `queue add|drop|hold|unhold`, `head ship`, `release resume`,
`sm release drive VERSION`) and `sm self migrate-state` call `mirror`: what changed goes into the journal of its subject:

    pr/<N>            queue    the queue entry of the PR (status, detail, added, wait reason)
    version/<X.Y.Z>   train    the train of that version; tail: its release tail; receipt: the receipt in flight
    branch/main       queue    the queue as a whole (which PRs, blocked, last batch, main's failure and reruns)
                      freeze, holds, releases (accepted, dropped), trains, tails, receipt
                      alarm:<KEY>   one alarm, when it changed ({}: it is gone)

`go` reads only these journals and GitHub (`view(...)` gives the old readers' shapes back), so a NEXT never comes from a
file no command keeps current.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from steuermaschine.subjects import Journals

from .go_lib import legacy

MAIN = ("branch", "main")
FOLDERS = ("", "release", "train", "release-holds")  # of the state directory: where the files are that `mirror` reads
MOVING = ("last", "notified")  # of an alarm: when it was seen and told again, no change of the alarm
ALARM = "alarm:"  # + the key: the event of one alarm
ALARMS = "alarms"  # the event before: a copy of all alarms whenever one of them moved, 3026 copies and 95 MB in 12 days
_mirrored: dict[Path, Any] = {}  # state directory -> `stamp` of the files as this process mirrored them last
ITEMS = "items"


def stamp(state_dir: Path) -> tuple[Any, ...] | None:
    """Which files `mirror` would read and how they are: name, inode, size and time of each; None when that cannot be said."""
    found: list[Any] = []
    for folder in FOLDERS:
        try:
            with os.scandir(state_dir / folder) as entries:
                for entry in entries:
                    if entry.name.endswith((".log", ".lock", ".jsonl")) or entry.is_dir(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    found.append((folder, entry.name, info.st_ino, info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            found.append((folder, "", 0, 0, 0))
        except OSError:
            return None
    return tuple(sorted(found))


def alarm_changes(before: dict[str, Any], alarms: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """(key, alarm) of each alarm that is not in BEFORE as it is in ALARMS now; {}: it is gone."""
    for key, row in alarms.items():
        alarm = {name: value for name, value in row.items() if name not in MOVING} if isinstance(row, dict) else {"value": row}
        if before.get(key) != alarm:
            yield key, alarm
    for key, alarm in before.items():
        if alarm and key not in alarms:
            yield key, {}


def journaled_alarms(journals: Journals) -> dict[str, Any]:
    """key -> the newest state of every alarm that has its own event ({}: gone)."""
    return {name.removeprefix(ALARM): journals.latest(*MAIN, name) or {} for name in journals.names(*MAIN) if name.startswith(ALARM)}


def compact(journals: Journals | None) -> list[str]:
    """Turn the copies of all alarms in the journal of main into the changes between them, each alarm by itself with its time.
    The newest copy stays: a release before this one reads it. Only while no other command writes."""
    if journals is None:
        return []
    copies = [n for n, (event, _) in enumerate(journals.lines(*MAIN)) if event == ALARMS]
    if len(copies) < 2:
        return []

    def lines() -> Iterator[bytes]:
        known: dict[str, Any] = {}
        for n, (event, line) in enumerate(journals.lines(*MAIN)):
            try:
                row = json.loads(line) if event == ALARMS or event.startswith(ALARM) else {}
            except ValueError:  # what cannot be read stays as it is
                row = {}
            if event == ALARMS and isinstance(row.get("data"), dict):
                for key, alarm in list(alarm_changes(known, row["data"])):
                    known[key] = alarm
                    yield json.dumps({"at": row.get("at"), "data": alarm, "event": f"{ALARM}{key}"}, sort_keys=True).encode() + b"\n"
                if n != copies[-1]:
                    continue
            elif event.startswith(ALARM) and row:
                known[event.removeprefix(ALARM)] = row.get("data") or {}
            yield line

    path = journals.path(*MAIN)
    size = path.stat().st_size
    journals.rewrite(*MAIN, lines(), keep="main.with-alarm-copies.jsonl.gz")
    return [f"{MAIN[0]}/{MAIN[1]}: {len(copies)} copies of the alarm list became the changes between them, {size / 1e6:.0f} MB -> {path.stat().st_size / 1e6:.0f} MB"]


def mirror(journals: Journals | None, state_dir: Path, now: float) -> list[str]:
    """Append every changed piece of the working files to its journal. Returns the subjects that changed. Never
    raises for a file that cannot be read: that piece is skipped (the journal keeps the last good one)."""
    if journals is None:
        return []
    changed: list[str] = []

    def put(kind: str, key: str, event: str, data: Any) -> None:
        if journals.append(kind, key, event, data if isinstance(data, dict) else {"value": data}, now):
            changed.append(f"{kind}/{key} {event}")

    queue = legacy.queue_state(state_dir)
    keys = []
    for item in queue[ITEMS]:
        if isinstance(item, dict) and item.get("key") is not None:
            keys.append(str(item["key"]))
            put("pr", str(item["key"]), "queue", item)
    put(*MAIN, "queue", {**{k: v for k, v in queue.items() if k != ITEMS}, "keys": keys})
    put(*MAIN, "freeze", {"on": legacy.merge_frozen(state_dir)})
    put(*MAIN, "holds", {"files": legacy.hold_files(state_dir), "release": legacy.release_holds(state_dir)})
    for name, read in (("trains", lambda: legacy.active_trains(state_dir)), ("tails", lambda: legacy.release_tails(state_dir)),
                       ("receipt", lambda: legacy.release_receipt(state_dir)), (ALARMS, lambda: legacy.alarm_state(state_dir))):
        try:
            value = read()
        except (OSError, ValueError):
            continue
        if name == "trains":
            for train in value:
                put("version", str(train.get("version")), "train", train)
            put(*MAIN, "trains", {"versions": [str(t.get("version")) for t in value]})
        elif name == "tails":
            for version, data in value:
                put("version", version, "tail", data)
            put(*MAIN, "tails", {"versions": [v for v, _ in value]})
        elif name == "receipt":
            if isinstance(value, dict) and value.get("version"):
                put("version", str(value["version"]), "receipt", value)
            put(*MAIN, "receipt", {"version": str(value.get("version")) if isinstance(value, dict) and value.get("version") else ""})
        else:
            for key, alarm in list(alarm_changes(journaled_alarms(journals), value)):
                put(*MAIN, f"{ALARM}{key}", alarm)
    put(*MAIN, "releases", {"accepted": legacy.accepted_versions(state_dir), "dropped": legacy.dropped_candidates(state_dir)})
    return changed


class View:
    """The old readers (go_lib.legacy) over the journals: the same shapes, read from journal events only."""

    def __init__(self, journals: Journals):
        self.j = journals

    def main(self, event: str, default: Any = None) -> Any:
        found = self.j.latest(*MAIN, event)
        return default if found is None else found

    def queue_state(self) -> dict[str, Any]:
        top = self.main("queue")
        if top is None:
            return {"items": [], "last_batch": 0, "blocked": "", "batch": {}, "red_batch": {}, "main_failure": {}, "main_reruns": {},
                    "main_restored": {}, "main_rerun_last": "", "readable": False}
        items = [found for key in top.get("keys", []) if (found := self.j.latest("pr", key, "queue")) is not None]
        return {**{k: v for k, v in top.items() if k != "keys"}, "items": items}

    def merge_frozen(self) -> bool:
        return bool(self.main("freeze", {}).get("on"))

    def hold_files(self) -> list[str]:
        return list(self.main("holds", {}).get("files", []))

    def release_holds(self) -> list[str]:
        return list(self.main("holds", {}).get("release", []))

    def active_trains(self) -> list[dict[str, Any]]:
        return [t for v in self.main("trains", {}).get("versions", []) if (t := self.j.latest("version", v, "train")) is not None]

    def release_tails(self) -> list[tuple[str, dict[str, Any]]]:
        return [(v, t) for v in self.main("tails", {}).get("versions", []) if (t := self.j.latest("version", v, "tail")) is not None]

    def release_receipt(self) -> dict[str, Any] | None:
        version = self.main("receipt", {}).get("version")
        return self.j.latest("version", version, "receipt") if version else None

    def accepted_versions(self) -> list[str]:
        return list(self.main("releases", {}).get("accepted", []))

    def dropped_candidates(self) -> list[str]:
        return list(self.main("releases", {}).get("dropped", []))

    def alarm_state(self) -> dict[str, Any]:
        names = [name for name in self.j.names(*MAIN) if name.startswith(ALARM)]
        copy = self.main(ALARMS, {})  # the copy of all alarms: what a release before this one writes
        if names:
            copied, moved = self.j.latest_at(*MAIN, ALARMS), max((self.j.latest_at(*MAIN, name) or 0.0 for name in names), default=0.0)
            kept = journaled_alarms(self.j)
            # a copy younger than every alarm event that says something else was written by an older sm beside this one: it is the newer word
            if not isinstance(copy, dict) or copied is None or copied <= moved or not any(True for _ in alarm_changes(kept, copy)):
                return {key: alarm for key, alarm in kept.items() if alarm}
        return copy if isinstance(copy, dict) else {}  # no command of this release has mirrored yet, or an older one wrote after it


def mirror_now() -> list[str]:
    """`mirror` inside a native command: the runtime's journals and the plugin's state directory. A loop that passes every
    second mirrors only when one of the files changed since it last did.

    One mirror at a time on a machine, from the look at the files to the last write: a command that had read before a change
    and wrote after the loop left the older state in the journal, and no later pass saw a changed file to repair it."""
    from steuermaschine.native import runtime

    from .. import state as statedir

    rt = runtime()
    folder, journals = statedir.dashboard_dir(rt.settings), getattr(rt.providers.store, "journals", None)
    if journals is None or ((now := stamp(folder)) is not None and _mirrored.get(folder) == now):  # an idle pass takes no lock
        return []
    lock = journals.root.with_name(f"{journals.root.name}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        now = stamp(folder)  # before the files are read: a change meanwhile is seen by the next pass
        changed = mirror(journals, folder, rt.providers.clock.now())
        _mirrored[folder] = now
    return changed


class Files:
    """The same readers over the working files: only where no journals exist (a store without them, as in tests of
    the old readers). A real run always has journals."""

    def __init__(self, state_dir: Path):
        self.root = state_dir

    def __getattr__(self, name: str) -> Any:
        read = getattr(legacy, name)
        return lambda: read(self.root)


def source(w: Any) -> View | Files:
    journals = getattr(w, "journals", None)
    return View(journals) if journals is not None else Files(w.state_dir)


def mirrored(fn: Any) -> Any:
    """For a command that runs one of the programs that write the working files: after it, `mirror_now()`. A failing
    mirror never changes the command's result; it says so on stderr and the next command mirrors again."""
    import functools

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        finally:
            try:
                mirror_now()
            except Exception as error:
                import sys

                print(f"sm: the subject journals were not updated ({type(error).__name__}: {error})", file=sys.stderr)

    run.__annotations__ = dict(getattr(fn, "__annotations__", {}))  # Python 3.14+: wraps copies __annotate__, which a set __annotations__ voids
    return run
