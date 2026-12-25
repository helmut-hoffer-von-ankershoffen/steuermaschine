"""How many agents and virtual machines are at work, and how many were: no other record of this machine remembers it.

The queue's loop notes it for `sm flow --history` in `flow/at-work-YYYY-MM.jsonl`: a line when a number changed, at most every
five minutes, else one an hour. A longer silence means that nobody looked, which is a gap and no zero."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

from . import machines, record, seen

DAY = 86400.0
BUSY = 600.0  # an agent seen this recently works
STALE_MACHINES = 1200.0  # what was read of the machines longer ago says nothing about now
EVERY, STILL = 300.0, 3600.0  # seconds between two lines: of numbers that changed, of the same numbers
HOLDS = STILL + 2 * EVERY  # a line speaks for this long at most
MONTHS = 5  # the files kept: ninety days lie in at most five months
KINDS = ("agents", "vms")
Row = dict[str, Any]


def agents(found: Sequence[Row], now: float) -> int | None:
    """How many of the agents FOUND, those of the last day, work at NOW; None when none was seen: then it is not known."""
    return sum(1 for row in found if now - float(row["seen"]) <= BUSY) if found else None


def vms(kept: Row, now: float) -> int | None:
    """How many virtual machines run a job, from what `sm status --runners` read last; None when that is too old."""
    return sum(1 for job in kept.get("jobs") or [] if isinstance(job, dict)) if now - float(kept.get("at") or 0) <= STALE_MACHINES else None


def file_of(at: float) -> Path:
    return record.folder() / f"at-work-{datetime.fromtimestamp(at, UTC):%Y-%m}.jsonl"


def note(now: float) -> bool:
    """Add a line about NOW when it is time for one. It never raises: the look that calls it goes on."""
    try:
        return _note(now)
    except Exception as error:
        print(f"sm: who is at work is not noted: {error!r}", file=sys.stderr)
        return False


def _note(now: float) -> bool:
    from .catch_up import read  # here: it calls this module

    path = file_of(now)
    row = {"agents": agents(seen.agents(now, DAY), now), "vms": vms(read(record.folder() / machines.FILE), now)}
    before = _last(path)
    quiet = now - float(before["at"]) if before else STILL
    if quiet < (STILL if before and all(before.get(kind) == row[kind] for kind in KINDS) else EVERY):
        return False
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        # the line break comes first: a line torn by a crash is lost alone
        os.write(handle, ("\n" + json.dumps({"at": round(now, 1), **row}, separators=(",", ":"))).encode())
    finally:
        os.close(handle)
    for old in sorted(record.folder().glob("at-work-*.jsonl"))[:-MONTHS]:
        old.unlink()
    return True


def _whole(text: str) -> list[Row]:
    found = []
    for line in text.split("\n"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and type(row.get("at")) in (int, float) and all(type(row.get(kind)) in (int, type(None)) for kind in KINDS):
            found.append(row)
    return found


def _last(path: Path) -> Row:
    """The last whole line of PATH, {} for none."""
    try:
        with path.open("rb") as file:
            file.seek(max(0, file.seek(0, os.SEEK_END) - 400))
            return next(reversed(_whole(file.read().decode("utf-8", "replace"))), {})
    except OSError:
        return {}


def lines(since: float) -> list[Row]:
    """Every line that says something about the time from SINCE on, the oldest first."""
    first = file_of(since - HOLDS).name
    found = []
    for path in sorted(record.folder().glob("at-work-*.jsonl")):
        if path.name >= first:
            try:
                found += _whole(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    return sorted((row for row in found if row["at"] >= since - HOLDS), key=lambda row: float(row["at"]))


def average(rows: Sequence[Row], kind: str, since: float, until: float) -> float | None:
    """How many of KIND were at work on average; None when less than half of the time is known: that would be a guess."""
    known = total = 0.0
    for row, after in pairwise([*rows, {"at": until}]):
        start, end = max(float(row["at"]), since), min(float(after["at"]), float(row["at"]) + HOLDS, until)
        if end > start and row[kind] is not None:
            known += end - start
            total += (end - start) * row[kind]
    return round(total / known, 1) if known * 2 >= until - since and known else None
