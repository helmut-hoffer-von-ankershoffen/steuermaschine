"""The flow record: one line per step a change takes, in `flow/YYYY-MM.jsonl` of the state directory (docs/flow.md).

A line is written where the step happens, appended with one write call: a crash loses at most that line, and the next
line starts on its own. Writing never raises and never stops the step it notes: what goes wrong is one line on stderr.
Only this module knows the file; `lines` reads it back and leaves out what is not a whole line."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steuermaschine.native import runtime

from ... import state as statedir

FOLDER = "flow"
# Where a change can be, in this order. The first eight are stations of the view, a line may also say:
#   closed     the issue is closed or the pull request ended without a merge
#   cut, published, accepted, rejected, promoted   what became of a version
#   agent      an agent began in a folder (`seen`)
STATIONS = ("asked", "building", "review", "checks", "queue", "main", "candidate", "released")
VERSION_STEPS = ("cut", "published", "accepted", "rejected", "promoted")
MOST_BYTES = 5_000_000  # about five months of steps
AGENT_BYTES = 1_500_000  # a month as large as this takes no more lines about agents, only steps
# these count only with `verdict`, or `failed_cut` on a rejected one: sm once wrote them from TestFlight's taking of an upload
VERDICTS = ("accepted", "rejected")
STEPS = (*STATIONS[:6], "closed", *VERSION_STEPS, "agent")
PREFIX = re.compile(r"^heinzel-management-")


def folder() -> Path:
    return statedir.root() / FOLDER  # not `path`: it compares the name with every old one, up to 2 ms more in a call of the guard


def file_of(at: float) -> Path:
    return folder() / f"{datetime.fromtimestamp(at, UTC):%Y-%m}.jsonl"


def verdict_file(tag: str) -> Path:
    return folder() / "verdicts" / f"{tag}.json"


def note_verdict(tag: str, accepted: bool, at: str) -> None:
    """Keep the verdict sm read on the release TAG (its acceptance.json), for the next look that fills the record. It never raises."""
    try:
        keep(verdict_file(tag), {"accepted": accepted, "at": at})
    except Exception as error:
        print(f"sm: the verdict of {tag} is not noted: {error!r}", file=sys.stderr)


def short(bead: str) -> str:
    """The id of an issue as people type it; "" for none."""
    bead = PREFIX.sub("", str(bead or "").strip())
    return "" if bead.lower() == "none" else bead


def line_of(step: str, at: float, fields: dict[str, Any]) -> dict[str, Any]:
    """The line of STEP, without what is not known. An empty `holds` is known: a version without a change."""
    if step not in STEPS:
        raise ValueError(f"no step {step!r}")
    known = {name: value for name, value in fields.items() if value not in (None, "", [], {}) or (name == "holds" and value == [])}
    if "bead" in known:
        known["bead"] = short(str(known["bead"]))
    return {"at": round(at, 1), "step": step, **{name: value for name, value in known.items() if value != ""}}


def append(rows: list[dict[str, Any]]) -> None:
    """Add ROWS, each to the file of its month, with one write call per file."""
    by_file: dict[Path, list[str]] = {}
    for row in rows:
        by_file.setdefault(file_of(float(row["at"])), []).append(json.dumps(row, separators=(",", ":"), ensure_ascii=False))
    for path, texts in by_file.items():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            size = os.fstat(handle).st_size
            torn = size > 0 and os.pread(handle, 1, size - 1) != b"\n"  # a crash in the middle of the last line: it alone is lost
            os.write(handle, (("\n" if torn else "") + "\n".join(texts) + "\n").encode())
        finally:
            os.close(handle)


def clock() -> float:
    try:
        return float(runtime().providers.clock.now())
    except (RuntimeError, AttributeError):  # a moved function called outside a command
        return time.time()


def keep(path: Path, data: Any, at: float | None = None) -> None:
    """Write DATA as the private file PATH in one step; AT: its time, when that is not now."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        json.dump(data, file)
    if at is not None:
        os.utime(temporary, (at, at))
    temporary.replace(path)


def write(step: str, at: float | None = None, **fields: Any) -> bool:
    """Note STEP. False when it could not be written: the step itself goes on."""
    try:
        append([line_of(step, clock() if at is None else at, fields)])
        return True
    except Exception as error:
        print(f"sm: the flow record misses the step {step}: {error!r}", file=sys.stderr)
        return False


def lines(since: float = 0.0) -> list[dict[str, Any]]:
    """Every whole line at or after SINCE, oldest first."""
    first = file_of(since).name
    found = [row for path in sorted(folder().glob("????-??.jsonl")) if path.name >= first for row in _whole(path) if row["at"] >= since]
    return sorted(found, key=lambda row: float(row["at"]))


def _whole(path: Path) -> Iterator[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for line in text.split("\n"):  # not `splitlines`: it also cuts at the separators a title can have
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and type(row.get("at")) in (int, float) and row.get("step") in STEPS and _counts(row):
            yield row


def _counts(row: dict[str, Any]) -> bool:
    return row["step"] not in VERDICTS or bool(row.get("verdict") or (row["step"] == "rejected" and row.get("failed_cut")))


def room(at: float) -> bool:
    """Whether the month of AT still takes a line about an agent."""
    try:
        return file_of(at).stat().st_size < AGENT_BYTES
    except OSError:
        return True


def trim(most: int = MOST_BYTES) -> None:
    """Drop the oldest months while the record is larger than MOST; this month and the one before stay (`room` keeps them small)."""
    files = sorted(folder().glob("????-??.jsonl"))
    sizes = {path: path.stat().st_size for path in files}
    for path in files[:-2]:
        if sum(sizes.values()) <= most:
            return
        path.unlink()
        del sizes[path]
