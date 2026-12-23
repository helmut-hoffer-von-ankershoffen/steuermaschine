"""One journal per subject: everything the tool knows about one pull request, version, branch or bead, as dated events
appended to `<home>/journals/<kind>/<subject>.jsonl`. Nothing is rewritten in place; the newest event of a name wins.

    j = Journals(home / "journals")
    j.append("pr", "890", "queue", {"status": "queued"}, now)       # one line; the same data again is not repeated
    j.latest("pr", "890", "queue")                                 # {"status": "queued", ...} or None
    j.keys("version")                                              # every version with a journal

A journal only grows, and one of them reached 98 MB. So a process reads each part of a journal once: `Journals` remembers per
file how far it has read and the newest line of every event, and looks at the size first. Only a line that is asked for is
parsed; its event is read from its end, where `append` always puts it.

`JournalStore` keeps the pipeline runs (`runs.<pipeline>`) in these journals instead of one state file each: a release
run in the journal of its version, a head run in the journal of its branch. `go` reads them from there, so there is
one place per subject and a run that is history is visibly history (its last event says so).
"""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import json
import os
import re
import shutil
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from .defaults import FileStore

KINDS = ("pr", "version", "branch", "bead")
SAFE = re.compile(r"[^A-Za-z0-9._-]+")
DIR = "journals"


def safe(key: str) -> str:
    """A subject key as a file name: `fix/topic` -> `fix--topic`; anything else outside [A-Za-z0-9._-] -> `_`."""
    return SAFE.sub("_", str(key).replace("/", "--")).strip("_") or "_"


def unsafe(name: str) -> str:
    return name.replace("--", "/")


EVENT = re.compile(rb'"event": "([^"\\]+)"\}\s*\Z')  # the end of a line `append` wrote (its keys are sorted)


def _event(line: bytes) -> str:
    """The event of one line of a journal, "" when it has none; the line is parsed only when `append` did not write it."""
    if found := EVENT.search(line[-300:]):
        return found[1].decode()
    row = next(_rows(line.decode("utf-8", "replace")), {})
    return str(row.get("event") or "")


@dataclass
class _Seen:
    """What this process knows of one journal: the file, how far it was read, the newest line of each event."""

    file: tuple[int, int]
    size: int = 0
    newest: dict[str, bytes] = field(default_factory=dict)


class Journals:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._seen: dict[Path, _Seen] = {}
        self._reading = threading.Lock()  # `sm why` reads in several threads

    def _look(self, path: Path, handle: IO[bytes]) -> _Seen:
        """Read what was appended to the journal behind HANDLE since this process last looked. A line without its end is
        being written, or was torn by a crash: it is left for the next look."""
        with self._reading:
            info = os.fstat(handle.fileno())
            seen = self._seen.get(path)
            if seen is None or seen.file != (info.st_dev, info.st_ino) or info.st_size < seen.size:  # new, replaced or cut
                seen = self._seen[path] = _Seen((info.st_dev, info.st_ino))
            if info.st_size > seen.size:
                handle.seek(seen.size)
                for line in handle:
                    if not line.endswith(b"\n"):
                        break
                    seen.size += len(line)
                    if event := _event(line):
                        seen.newest[event] = line
            return seen

    def _newest(self, path: Path, handle: IO[bytes], event: str) -> Any:
        """The data of the newest EVENT, None when there is none."""
        line = self._look(path, handle).newest.get(event)
        if line is None:
            return None
        try:
            return json.loads(line).get("data")
        except ValueError:  # two lines in one, after a torn write: the newest line that can be read counts
            handle.seek(0)
            rows = [row for row in _rows(handle.read().decode("utf-8", "replace")) if row.get("event") == event]
            return rows[-1].get("data") if rows else None

    def path(self, kind: str, key: str) -> Path:
        if kind not in KINDS:
            raise ValueError(f"no subject kind {kind!r}: one of {', '.join(KINDS)}")
        return self.root / kind / f"{safe(key)}.jsonl"

    def append(self, kind: str, key: str, event: str, data: dict[str, Any], now: float, *, repeat: bool = False) -> bool:
        """Append one event; an event whose data equals the newest one of the same name is skipped unless `repeat`.
        Returns whether a line was written. The file lock makes concurrent appends whole lines."""
        path = self.path(kind, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"at": now, "event": event, "data": data}, sort_keys=True, default=str) + "\n"
        while True:
            with path.open("a+b") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                if not path.exists() or not os.path.samestat(os.fstat(handle.fileno()), path.stat()):
                    continue  # `rewrite` put another file here while this one waited for the lock
                if not repeat and self._newest(path, handle, event) == json.loads(line)["data"]:
                    return False
                handle.seek(0, os.SEEK_END)
                handle.write(line.encode())
                return True

    def names(self, kind: str, key: str) -> list[str]:
        """Every event the journal of this subject has."""
        path = self.path(kind, key)
        try:
            with path.open("rb") as handle:
                return sorted(self._look(path, handle).newest)
        except FileNotFoundError:
            return []

    def lines(self, kind: str, key: str) -> Iterator[tuple[str, bytes]]:
        """(event, line as it is in the file) of a whole journal, for `rewrite`."""
        with contextlib.suppress(FileNotFoundError), self.path(kind, key).open("rb") as handle:
            for line in handle:
                yield _event(line), line

    def rewrite(self, kind: str, key: str, lines: Iterable[bytes], keep: str) -> None:
        """Replace one journal by LINES, only while nobody else writes (`sm self migrate-state`). The file as it was stays
        beside it, compressed, under the name KEEP; one that is there already is not written again."""
        path = self.path(kind, key)
        fresh = path.with_name(f".{path.name}.{os.getpid()}")
        with path.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                if not (kept := path.with_name(keep)).exists():
                    with gzip.open(fresh, "wb", compresslevel=1) as copy:
                        shutil.copyfileobj(handle, copy, 1 << 20)
                    fresh.replace(kept)
                with fresh.open("wb") as out:
                    out.writelines(lines)
                    out.flush()
                    os.fsync(out.fileno())
                fresh.replace(path)
            finally:
                fresh.unlink(missing_ok=True)

    def events(self, kind: str, key: str, event: str = "") -> list[dict[str, Any]]:
        """Every event of one subject, oldest first; with EVENT only those (the lines of the others are not parsed)."""
        try:
            with self.path(kind, key).open("rb") as handle:
                return [row for line in handle if not event or _event(line) == event for row in _rows(line.decode("utf-8", "replace"))]
        except FileNotFoundError:
            return []

    def latest(self, kind: str, key: str, event: str) -> Any:
        path = self.path(kind, key)
        try:
            with path.open("rb") as handle:
                return self._newest(path, handle, event)
        except FileNotFoundError:
            return None

    def latest_at(self, kind: str, key: str, event: str) -> float | None:
        """When the newest EVENT was written (its `at`); None when there is none or its line cannot be read."""
        path = self.path(kind, key)
        try:
            with path.open("rb") as handle:
                line = self._look(path, handle).newest.get(event)
            return float(json.loads(line)["at"]) if line is not None else None
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            return None

    def keys(self, kind: str) -> list[str]:
        folder = self.root / kind
        return sorted(unsafe(p.stem) for p in folder.glob("*.jsonl")) if folder.is_dir() else []

    def all(self, kind: str, event: str = "") -> Iterator[tuple[str, list[dict[str, Any]]]]:
        for key in self.keys(kind):
            yield key, self.events(kind, key, event)


def _rows(text: str) -> Iterator[dict[str, Any]]:
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


# ----------------------------------------------------------------------------- pipeline runs in the journals
RUN = "run"  # the event of a run's state; data: {"pipeline", "key", "state"}; state None: the run was deleted
FOCUS = "focus"  # an entry of the declared focus list; data: {"key", "entry"}; entry None: taken off
ACKS = "acks"  # the acknowledged alarm keys, in the journal of main
MAIN = ("branch", "main")
VERSION = re.compile(r"v?\d+\.\d+\.\d+")


def focus_subject(key: str, entry: Any) -> tuple[str, str]:
    """A focus entry's subject: a version, else the branch it names, else the worktree path."""
    if VERSION.fullmatch(key):
        return "version", key.removeprefix("v")
    branch = entry.get("branch") if isinstance(entry, dict) else None
    return "branch", str(branch or key)


def subject_of(pipeline: str, key: str, state: dict[str, Any] | None) -> tuple[str, str]:
    """Where a run lives: a release run in its version's journal, a head run in its branch's (the first word of its label)."""
    if pipeline.startswith("release."):
        return "version", key
    label = str((state or {}).get("label") or "").split()
    return "branch", label[0] if label else key


class JournalStore(FileStore):
    """A FileStore that keeps the kinds `runs.*` (pipeline runs) in the subject journals. Every other kind, the
    receipts and the locks stay files."""

    def __init__(self, root: Path):
        super().__init__(root)
        self.journals = Journals(Path(root) / DIR)

    def _runs(self, pipeline: str) -> dict[str, tuple[str, str, dict[str, Any] | None]]:
        """key -> (kind, subject, newest state or None) of every run of `pipeline` in the journals."""
        out: dict[str, tuple[str, str, dict[str, Any] | None]] = {}
        for kind in ("version", "branch"):
            for subject, rows in self.journals.all(kind, RUN):
                for row in rows:
                    data = row.get("data") or {}
                    if data.get("pipeline") == pipeline:
                        out[str(data.get("key"))] = (kind, subject, data.get("state"))
        return out

    # ------------------------------------------------------------------ the focus list and the alarm acks
    def _focus(self) -> dict[str, Any]:
        """The focus list from the focus events of every subject: key -> entry; an entry None was taken off."""
        out: dict[str, Any] = {}
        for kind in ("version", "branch"):
            for _, rows in self.journals.all(kind, FOCUS):
                for row in rows:
                    data = row.get("data") or {}
                    out[str(data.get("key"))] = (row.get("at") or 0.0, data.get("entry"))
        return {k: entry for k, (_, entry) in sorted(out.items(), key=lambda kv: kv[1][0]) if entry is not None}

    def _save_focus(self, entries: dict[str, Any]) -> None:
        import time

        now = time.time()
        known = self._focus()
        for key, entry in entries.items():
            if known.get(key) != entry:
                self.journals.append(*focus_subject(key, entry), FOCUS, {"key": key, "entry": entry}, now, repeat=True)
        for key in set(known) - set(entries):
            self.journals.append(*focus_subject(key, known[key]), FOCUS, {"key": key, "entry": None}, now, repeat=True)

    def load(self, kind: str, key: str) -> dict[str, Any] | None:
        if (kind, key) == ("focus", "list"):
            found = self._focus()
            return found if found or self.journals.keys("branch") or self.journals.keys("version") else super().load(kind, key)
        if (kind, key) == ("alarms", "acks"):
            acks = self.journals.latest(*MAIN, ACKS)
            return dict(acks) if acks is not None else super().load(kind, key)
        if not kind.startswith("runs."):
            return super().load(kind, key)
        run = self._runs(kind.removeprefix("runs.")).get(key)
        return dict(run[2]) if run and run[2] is not None else None

    def save(self, kind: str, key: str, data: dict[str, Any]) -> None:
        if (kind, key) == ("focus", "list"):
            return self._save_focus(dict(data))
        if (kind, key) == ("alarms", "acks"):
            import time

            self.journals.append(*MAIN, ACKS, dict(data), time.time())
            return None
        if not kind.startswith("runs."):
            return super().save(kind, key, data)
        pipeline = kind.removeprefix("runs.")
        self._save_run(pipeline, key, data, self._runs(pipeline).get(key))

    def _save_run(self, pipeline: str, key: str, data: dict[str, Any],
                  known: tuple[str, str, dict[str, Any] | None] | None) -> tuple[str, str]:
        kind, subject = (known[0], known[1]) if known else subject_of(pipeline, key, data)
        self.journals.append(kind, subject, RUN, {"pipeline": pipeline, "key": key, "state": data}, _now(data), repeat=False)
        return kind, subject

    def keys(self, kind: str) -> list[str]:
        if not kind.startswith("runs."):
            return super().keys(kind)
        return sorted(k for k, (_, _, state) in self._runs(kind.removeprefix("runs.")).items() if state is not None)

    def states(self, kind: str) -> list[dict[str, Any]]:
        """Every state of KIND in key order, from one read of the journals: `keys` and `load` per key read every journal
        once per call (424 reads of 54 MB took `sm status` 90 s)."""
        if not kind.startswith("runs."):
            return [found for key in self.keys(kind) if (found := self.load(kind, key)) is not None]
        return [state for _, state in self.run_items(kind)]

    def run_items(self, kind: str) -> list[tuple[str, dict[str, Any]]]:
        """Keep the journal key separate from the payload, including for old states without a key field."""
        runs = self._runs(kind.removeprefix("runs."))
        return [(key, dict(state)) for key, (_, _, state) in sorted(runs.items()) if state is not None]

    def delete(self, kind: str, key: str) -> None:
        if not kind.startswith("runs."):
            return super().delete(kind, key)
        known = self._runs(kind.removeprefix("runs.")).get(key)
        if known is not None and known[2] is not None:
            self.journals.append(known[0], known[1], RUN, {"pipeline": kind.removeprefix("runs."), "key": key, "state": None}, 0.0, repeat=True)
        return None

    def kinds(self) -> list[str]:
        files = [p.name for p in (self.root / "state").iterdir() if p.is_dir() and not p.name.startswith("runs.")] if (self.root / "state").is_dir() else []
        runs = {f"runs.{(row.get('data') or {}).get('pipeline')}" for kind in ("version", "branch") for _, rows in self.journals.all(kind, RUN)
                for row in rows}
        return sorted(set(files) | runs)


def _now(state: dict[str, Any]) -> float:
    import time

    try:
        return time.mktime(time.strptime(str(state.get("updated") or ""), "%Y-%m-%dT%H:%M:%S%z"))
    except ValueError:
        return time.time()


def migrate_runs(root: Path) -> list[str]:
    """Move every run state file of an earlier release (`state/runs.*/KEY.json`) into its subject journal, then remove the
    file. Returns one line per file. Idempotent: a file that is gone is not moved twice. A file older than the state in
    the journal is only removed: a switch that gave up after `unmigrate_runs` left it, and the run went on since."""
    store = JournalStore(root)
    done = []
    for folder in sorted((Path(root) / "state").glob("runs.*")):
        # Under the exclusive writer lock each filename occurs once. Reuse subject locations
        # only within this folder, including those of previously deleted runs.
        pipeline = folder.name.removeprefix("runs.")
        runs = None
        for file in sorted(folder.glob("*.json")):
            try:
                state = json.loads(file.read_text())
            except ValueError:
                continue
            if isinstance(state, dict):
                if runs is None:
                    runs = store._runs(pipeline)
                known = runs.get(file.stem)
                if known is not None and _older(state, known[2]):
                    done.append(f"{folder.name}/{file.name}: dropped, {DIR} holds a newer state")
                else:
                    kind, subject = store._save_run(pipeline, file.stem, state, known)
                    done.append(f"{folder.name}/{file.name} -> {DIR}/{kind}/{safe(subject)}.jsonl")
            file.unlink()
        if not any(folder.iterdir()):
            folder.rmdir()
    return done


def _older(copy: dict[str, Any], kept: dict[str, Any] | None) -> bool:
    """Whether the run state COPY is an earlier one than KEPT. Within one second the journal's counts. Without both times
    (states before they had one) the copy counts, as it always did."""
    if kept is None or copy == kept:
        return False
    try:
        copied, known = (datetime.strptime(str(state.get("updated") or ""), "%Y-%m-%dT%H:%M:%S%z") for state in (copy, kept))
    except ValueError:
        return False
    return copied <= known


def _newest(store: JournalStore, event: str) -> float:
    """When the newest EVENT of any subject was written; 0.0 when there is none."""
    return max((float(row.get("at") or 0.0) for kind in ("version", "branch") for _, rows in store.journals.all(kind, event)
                for row in rows), default=0.0)


def migrate_singletons(root: Path) -> list[str]:
    """Move the focus list and the alarm acks of an earlier release (state/focus/list.json, state/alarms/acks.json) into
    the journals. As with the runs, a file written before the newest entry of the journals is only removed."""
    store, done = JournalStore(root), []
    for kind, key, event in (("focus", "list", FOCUS), ("alarms", "acks", ACKS)):
        file = Path(root) / "state" / kind / f"{key}.json"
        try:
            data, written = json.loads(file.read_text()), file.stat().st_mtime
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data != store.load(kind, key) and written < _newest(store, event):
            done.append(f"{kind}/{key}.json: dropped, {DIR} holds a newer one")
        elif isinstance(data, dict):
            store.save(kind, key, data)
            done.append(f"{kind}/{key}.json -> {DIR}")
        file.unlink()
    return done


def unmigrate_runs(root: Path) -> list[str]:
    """For a rollback to a release that reads state files: write the newest state of every run back to
    `state/runs.<pipeline>/KEY.json`. The journals stay."""
    store = JournalStore(root)
    done = []
    for kind in store.kinds():
        if kind.startswith("runs."):
            for key, state in store.run_items(kind):
                FileStore.save(store, kind, key, state)
                done.append(f"{DIR} -> state/{kind}/{key}.json")
    for kind, key in (("focus", "list"), ("alarms", "acks")):
        found = store.load(kind, key)
        if found:
            FileStore.save(store, kind, key, found)
            done.append(f"{DIR} -> state/{kind}/{key}.json")
    return done
