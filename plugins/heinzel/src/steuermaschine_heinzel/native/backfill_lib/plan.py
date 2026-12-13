"""Pure decisions of `sm ci backfill` (no I/O): which backfill runs yield to real jobs, and which short validating
units start on idle self-hosted VMs.

A GitHub Actions job cannot be pre-empted on its runner, so backfill uses three rules:
- short units: one focused job (a few test ids repeated, or one e2e lane), at most 20 minutes (focused-job.yml);
- a reserve: `reserve` idle VMs always stay free for a real job, and a VM counts as idle only after `idle_minutes`;
- yielding: while a real job waits, every queued backfill run is cancelled, and in-progress ones (newest first) as
  many as there are real jobs without a free VM. A cancelled job frees its VM; the supervisor boots a fresh one.
Caps: the GitHub API budget (`api_floor`), the load of this host per core, units per day, units in flight.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from steuermaschine import window

STAMP = re.compile(r"-(\d{8}-\d{6})$")  # ghr-HOST-SLOT-YYYYmmdd-HHMMSS, the VM's start in its host's local time
DAY = 86400.0


@dataclass(frozen=True)
class Runner:
    name: str
    online: bool
    busy: bool


@dataclass(frozen=True)
class Unit:
    """One short validating job: test ids repeated, or one e2e lane, on the tip `sha` of `source`."""

    key: str
    kind: str  # flaky | main-lane | candidate
    source: str
    sha: str
    priority: int
    suite: str | None = None
    tests: tuple[str, ...] = ()
    repeat: int = 1
    cooldown_hours: float = 24.0

    def validation_branch(self) -> str:
        return window.throwaway_branch(self.source, self.sha)


@dataclass(frozen=True)
class InFlight:
    run: int
    key: str
    branch: str
    status: str  # queued | in_progress (anything active)
    at: float


@dataclass(frozen=True)
class Limits:
    idle_minutes: float = 5.0
    reserve: int = 1
    max_in_flight: int = 3
    api_floor: int = 1500
    max_units_per_day: int = 120
    max_load_per_core: float = 1.5


@dataclass(frozen=True)
class Facts:
    now: float
    runners: tuple[Runner, ...]
    real_queued: int
    in_flight: tuple[InFlight, ...] = ()
    api_remaining: int | None = None
    load_per_core: float = 0.0
    units_today: int = 0
    done: Mapping[str, float] = field(default_factory=dict)  # key -> when it last finished
    made: frozenset[str] = frozenset()  # validation branches backfill made that still exist


@dataclass
class Decision:
    cancel: list[int] = field(default_factory=list)
    start: list[Unit] = field(default_factory=list)
    hold: str = ""
    idle: int = 0
    eligible: int = 0

    def lines(self) -> list[str]:
        out = [f"idle VMs {self.idle}, idle long enough beyond the reserve {self.eligible}"]
        out += [f"cancel backfill run {run}: a real job waits" for run in self.cancel]
        out += [f"start {u.key} ({u.kind}, priority {u.priority})" for u in self.start]
        if self.hold:
            out.append(f"hold: {self.hold}")
        return out


def started_at(name: str) -> float | None:
    """The VM's start from its runner name, in this host's local time; None for a name without the stamp."""
    found = STAMP.search(name)
    if not found:
        return None
    try:
        return datetime.strptime(found.group(1), "%Y%m%d-%H%M%S").timestamp()
    except ValueError:
        return None


def idle_runners(runners: Iterable[Runner]) -> list[Runner]:
    return [r for r in runners if r.online and not r.busy]


def yield_to(facts: Facts) -> list[int]:
    """Backfill runs to cancel while real jobs wait: every queued one, then in-progress ones, newest first, one per real
    job that finds no idle VM."""
    if facts.real_queued <= 0:
        return []
    queued = [f.run for f in facts.in_flight if f.status != "in_progress"]
    short = max(0, facts.real_queued - len(idle_runners(facts.runners)))
    running = sorted((f for f in facts.in_flight if f.status == "in_progress"), key=lambda f: f.at, reverse=True)
    return queued + [f.run for f in running[:short]]


def eligible(facts: Facts, limits: Limits) -> tuple[int, int]:
    """(idle VMs, VMs backfill may take): idle at least idle_minutes, and the reserve left free."""
    idle = idle_runners(facts.runners)
    long_idle = sum(1 for r in idle if (t := started_at(r.name)) is not None and facts.now - t >= limits.idle_minutes * 60)
    return len(idle), max(0, min(long_idle, len(idle) - limits.reserve))


def due(unit: Unit, facts: Facts) -> bool:
    last = facts.done.get(unit.key)
    return last is None or facts.now - last >= unit.cooldown_hours * 3600


def decide(facts: Facts, candidates: Iterable[Unit], limits: Limits) -> Decision:
    out = Decision()
    out.idle, out.eligible = eligible(facts, limits)
    if facts.real_queued > 0:
        out.cancel = yield_to(facts)
        out.hold = f"{facts.real_queued} real job(s) wait for a VM: backfill yields"
        return out
    active = len(facts.in_flight)
    holds = (
        (facts.api_remaining is None, "the GitHub API budget is unknown"),
        (facts.api_remaining is not None and facts.api_remaining < limits.api_floor,
         f"GitHub API budget {facts.api_remaining} below the floor {limits.api_floor}"),
        (facts.load_per_core > limits.max_load_per_core, f"load {facts.load_per_core:.2f} per core above {limits.max_load_per_core}"),
        (facts.units_today >= limits.max_units_per_day, f"{facts.units_today} units today, the cap is {limits.max_units_per_day}"),
        (active >= limits.max_in_flight, f"{active} backfill runs in flight (max {limits.max_in_flight})"),
        (out.eligible <= 0, f"no VM idle for {limits.idle_minutes:g} min beyond the reserve of {limits.reserve}"),
    )
    if why := next((text for hit, text in holds if hit), ""):
        out.hold = why
        return out
    room = min(out.eligible, limits.max_in_flight - active, limits.max_units_per_day - facts.units_today)
    busy_keys = {f.key for f in facts.in_flight}
    new_sources: set[str] = set()  # a source without its validation branch: one unit makes it, the next tick reuses it
    for unit in sorted(candidates, key=lambda u: (u.priority, u.key)):
        if len(out.start) >= room:
            break
        if unit.key in busy_keys or not due(unit, facts):
            continue
        branch = unit.validation_branch()
        if branch not in facts.made:
            if branch in new_sources:
                continue
            new_sources.add(branch)
        out.start.append(unit)
    if not out.start:
        out.hold = "nothing due: every unit ran within its cooldown or is in flight"
    return out
