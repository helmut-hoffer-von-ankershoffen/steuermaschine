"""Does the web or daemon process of a host keep growing? Read from the history of performance samples, no sampler of its own.

Only one life of a process counts: the same pid and start time and the same hz version, up to the host's newest sample. A
restart, an update or a stopped service ends it, and the judgement starts again. Within a life:
- the first hour is left out;
- the footprint counts when the life has any. It includes compressed memory and hardly depends on what else the Mac does, so
  samples under high load count too. Without a footprint resident memory counts, which macOS squeezes under pressure: then
  samples under high load (or of unknown load) are left out;
- a step between two samples counts only when they are close in time: a jump across a gap (sleep, host off, a stretch of
  high load) is no evidence, and its hours are not measured hours.

A leak is a rise over a whole window of measured hours: the window is cut in four, each quarter's median must lie above the
one before by more than the noise and by at least half of the mean rise (a plateau or a cache that fills does not), and the
growth must be large, absolutely and against the start, both measured and between the real first and last values.
"""

from __future__ import annotations

from itertools import pairwise
from statistics import median
from typing import Any

from .history import DAY, at
from .probe import SERVICES

HOUR = 3600
WINDOWS = ((72, 100.0), (24, 100.0), (8, 200.0))  # (measured hours, least growth in MB): the longest that shows a leak is named
LEAST_SHARE = 0.2  # of the value at the start of the window
WARM_UP = HOUR
CLOSE = 2 * HOUR  # two samples further apart have a gap between them; more when the interval is long
FRESH = DAY  # a host silent for longer gives no verdict
ENOUGH_HOURS = 8  # measured hours a day a host needs, else it counts as not watched
KEPT_DAYS = 7  # how far back a life is read: 72 measured hours, with gaps
PER_QUARTER = 3
FOOTPRINT, RESIDENT = "footprint", "resident memory"


def life(rows: list[dict[str, Any]], service: str) -> list[dict[str, Any]]:
    """The samples of the process that runs now, oldest first, from one host's `rows` (oldest first)."""
    newest = rows[-1] if rows else {}
    identity = _identity(newest, service)
    if not identity:
        return []
    version, out = str(newest.get("hz_version") or ""), []
    for row in reversed(rows):
        found, its = _identity(row, service), str(row.get("hz_version") or "")
        if (found and found != identity) or (its and version and its != version):
            break
        version = version or its
        if found:  # a sample that could not read the process says nothing about it
            out.append(row)
    return out[::-1]


def _identity(row: dict[str, Any], service: str) -> str:
    process = (row.get("processes") or {}).get(service)
    return str(process.get("id") or "") if isinstance(process, dict) else ""


def points(rows: list[dict[str, Any]], service: str) -> tuple[str, list[tuple[float, float]]]:
    """(what was measured, [(time, MB)]) of the usable samples of one life."""
    if not rows:
        return RESIDENT, []
    usable = [row for row in rows if at(row) >= at(rows[0]) + WARM_UP]
    for name, measure in ((f"{service}_footprint_mb", FOOTPRINT), (f"{service}_rss_mb", RESIDENT)):
        if any(row.get(name) for row in rows):
            return measure, [(at(row), float(row[name])) for row in usable if row.get(name) and counts(row, service, measure)]
    return RESIDENT, []


def counts(row: dict[str, Any], service: str, measure: str = "") -> bool:
    """Whether the sample can say anything about the memory of the service."""
    footprint = bool(row.get(f"{service}_footprint_mb"))
    if measure == FOOTPRINT:
        return footprint
    return (footprint and not measure) or bool(row.get(f"{service}_rss_mb") and row.get("high_load") is False)


def process(rows: list[dict[str, Any]], service: str) -> str:
    """The life that runs now, as one word: pid, start and hz version; "" when the newest sample shows no process."""
    alive = life(rows, service)
    version = next((str(row["hz_version"]) for row in reversed(alive) if row.get("hz_version")), "")
    return f"{_identity(alive[-1], service)} {version}" if alive else ""


def of_host(rows: list[dict[str, Any]], host: str, now: float, days: float = KEPT_DAYS) -> list[dict[str, Any]]:
    return [row for row in rows if row["host"] == host and at(row) >= now - days * DAY]


def blind(rows: list[dict[str, Any]], now: float, hosts: list[str], interval_minutes: int = 30) -> dict[str, str]:
    """The hosts whose memory nobody watches, with the reason: known, but silent for a day; or sampled for hours, with fewer than
    eight measured hours in the last day that say anything about a process that runs there."""
    out = {}
    close = max(CLOSE, 2.5 * 60 * interval_minutes)
    for host in hosts:
        known, day = of_host(rows, host, now), of_host(rows, host, now, 1)
        if known and not day:
            out[host] = "no sample for 24 hours"
        for service in SERVICES:
            runs = [row for row in day if _identity(row, service)]
            good = [row for row in runs if counts(row, service)]
            seen, usable = (measured([(at(row), 0.0) for row in part], close) for part in (runs, good))
            if seen and seen[-1][2] >= ENOUGH_HOURS and (not usable or usable[-1][2] < ENOUGH_HOURS):
                out[host] = f"{len(runs) - len(good)} of {len(runs)} samples of the last day say nothing about the hz {service} process (high load, no footprint)"
    return out


def measured(found: list[tuple[float, float]], close: float) -> list[tuple[float, float, float, float]]:
    """(time, value, measured hours so far, growth in them): the steps across gaps add neither hours nor growth."""
    out: list[tuple[float, float, float, float]] = []
    hours = growth = 0.0
    for before, (when, value) in zip([None, *found], found, strict=False):
        if before and when - before[0] <= close:
            hours += (when - before[0]) / HOUR
            growth += value - before[1]
        out.append((when, value, hours, growth))
    return out


def slope(line: list[tuple[float, float]]) -> float:
    """The median slope of all pairs (Theil-Sen): single outliers do not move it."""
    steps = [(b[1] - a[1]) / (b[0] - a[0]) for i, a in enumerate(line) for b in line[i + 1:] if b[0] > a[0]]
    return median(steps) if steps else 0.0


def grows(line: list[tuple[float, float, float, float]], hours: float, least: float) -> dict[str, Any] | None:
    """The growth over the last `hours` measured hours, or None."""
    window = [p for p in line if p[2] >= line[-1][2] - hours]
    start, span = window[0][2], window[-1][2] - window[0][2]
    if span < 0.9 * hours:
        return None
    quarters = [[p for p in window if n == min(3, int((p[2] - start) / span * 4))] for n in range(4)]
    if min(map(len, quarters)) < PER_QUARTER:
        return None
    rate = slope([(p[2], p[3]) for p in window])
    offset = median(p[3] - rate * p[2] for p in window)
    noise = median(abs(p[3] - rate * p[2] - offset) for p in window)
    levels = [median(p[3] for p in quarter) for quarter in quarters]
    rises = [after - before for before, after in pairwise(levels)]
    first, last = median(p[1] for p in quarters[0]), median(p[1] for p in quarters[3])
    needed = max(least, LEAST_SHARE * first)
    if rate * span < needed or last - first < needed / 2 or min(rises) <= max(noise, sum(rises) / 6):
        return None
    return {"mb_per_hour": round(rate, 1), "since": window[0][0], "hours": round(span, 1), "from_mb": round(first), "to_mb": round(last)}


def find(rows: list[dict[str, Any]], now: float, interval_minutes: int = 30) -> list[dict[str, Any]]:
    """The leaks that hold now, by host and service, from the whole history (oldest first)."""
    out = []
    close = max(CLOSE, 2.5 * 60 * interval_minutes)
    for host in sorted({str(row["host"]) for row in rows}):
        own = of_host(rows, host, now)
        if not own or at(own[-1]) < now - FRESH:
            continue
        for service in SERVICES:
            alive = life(own, service)
            measure, values = points(alive, service)
            line = measured(values, close)
            found = next((f for hours, least in WINDOWS if line and (f := grows(line, hours, least))), None)
            if found:
                out.append({"host": host, "service": service, "hz_version": str(alive[-1].get("hz_version") or ""), "measure": measure, "process": process(own, service), **found})
    return out
