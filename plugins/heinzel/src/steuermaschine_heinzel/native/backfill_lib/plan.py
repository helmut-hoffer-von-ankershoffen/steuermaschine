"""Pure decisions of `sm ci backfill` (no I/O): which backfill runs yield to real jobs, and which short validating
units start on idle self-hosted VMs.

A GitHub Actions job cannot be pre-empted on its runner, so backfill uses three rules:
- short units: one focused job (a few test ids repeated, or one e2e lane), at most 20 minutes (focused-job.yml);
- a reserve: `reserve` idle VMs always stay free for a real job, a VM counts as idle only after `idle_minutes`, and a
  backfill run that has not taken a VM yet counts as taking one;
- yielding: while a real job waits, every queued backfill run is cancelled, and in-progress ones (newest first) as
  many as there are real jobs no idle VM with their labels can take. While an exclusive run (a release push) waits for
  this host's run lock or holds it, every backfill run is cancelled and none starts: its VMs' load kept the release
  above the start bar until it gave up (l0mt7). A cancelled job frees its VM; the supervisor
  boots a fresh one. The cancel comes with the next tick: a real job may wait up to one tick interval plus a VM boot.
Each unit runs on a branch of its own: Core's focused-job.yml lets one run per ref (its concurrency group), so units
that shared a ref would queue behind and cancel each other.
Caps: the GitHub API budget (`api_floor`), the load of this host per core, units per day, units in flight.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from steuermaschine import window

STAMP = re.compile(r"-(\d{8}-\d{6})$")  # ghr-HOST-SLOT-YYYYmmdd-HHMMSS, the VM's start in its host's local time
DAY = 86400.0
FINISHED = frozenset({"success", "failure"})  # a unit with any other end (cancelled, timed out, skipped, none) is due again


@dataclass(frozen=True)
class Runner:
    name: str
    online: bool
    busy: bool
    labels: frozenset[str] = frozenset()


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
        """validation/backfill-<kind>-<hash of the key>-<sha8>: one ref per unit and tip."""
        digest = hashlib.sha256(self.key.encode()).hexdigest()[:10]
        return window.throwaway_branch(f"backfill-{self.kind}-{digest}", self.sha)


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
    reserve: int = 2
    max_in_flight: int = 2
    api_floor: int = 1500
    max_units_per_day: int = 120
    max_load_per_core: float = 1.5


@dataclass(frozen=True)
class Facts:
    now: float
    runners: tuple[Runner, ...]
    real_jobs: tuple[frozenset[str], ...] | None  # the labels of each real job waiting for a VM; None: not readable
    in_flight: tuple[InFlight, ...] = ()
    api_remaining: int | None = None
    load_per_core: float | None = 0.0
    units_today: int = 0
    done: Mapping[str, float] = field(default_factory=dict)  # key -> when it last finished (or when it may retry)
    self_hosted: bool = True  # Core's SELF_HOSTED_MAC: off sends focused macOS jobs to hosted runners
    exclusive: str = ""  # what an exclusive run (a release push) claims on this host's run lock; empty: none holds or waits

    @property
    def real_queued(self) -> int:
        return len(self.real_jobs or ())


@dataclass
class Decision:
    cancel: list[int] = field(default_factory=list)
    start: list[Unit] = field(default_factory=list)
    hold: str = ""
    idle: int = 0
    eligible: int = 0
    cancel_why: str = "a real job waits"

    def lines(self) -> list[str]:
        out = [f"idle VMs {self.idle}, idle long enough beyond the reserve and the backfill runs without a VM {self.eligible}"]
        out += [f"cancel backfill run {run}: {self.cancel_why}" for run in self.cancel]
        out += [f"start {u.key} ({u.kind}, priority {u.priority}) on {u.validation_branch()}" for u in self.start]
        if self.hold:
            out.append(f"hold: {self.hold}")
        return out


def started_at(name: str) -> float | None:
    """The VM's start from its runner name, in this host's local time; None for a name without the stamp. A VM runs
    one job and is deleted, so its start is also when it last became idle."""
    found = STAMP.search(name)
    if not found:
        return None
    try:
        return datetime.strptime(found.group(1), "%Y%m%d-%H%M%S").timestamp()
    except ValueError:
        return None


def idle_runners(runners: Iterable[Runner]) -> list[Runner]:
    return [r for r in runners if r.online and not r.busy]


def unserved(jobs: Iterable[frozenset[str]], runners: Iterable[Runner]) -> int:
    """Real jobs no idle VM can take: each job needs a distinct idle runner that carries all of its labels."""
    free = list(idle_runners(runners))
    missing = 0
    for labels in jobs:
        fit = next((r for r in free if labels <= r.labels), None)
        if fit is None:
            missing += 1
        else:
            free.remove(fit)
    return missing


def yield_to(facts: Facts) -> list[int]:
    """Backfill runs to cancel while real jobs wait: every queued one, then in-progress ones, newest first, one per real
    job that finds no idle VM with its labels."""
    if not facts.real_jobs:
        return []
    queued = [f.run for f in facts.in_flight if f.status != "in_progress"]
    short = unserved(facts.real_jobs, facts.runners)
    running = sorted((f for f in facts.in_flight if f.status == "in_progress"), key=lambda f: f.at, reverse=True)
    return queued + [f.run for f in running[:short]]


def eligible(facts: Facts, limits: Limits) -> tuple[int, int]:
    """(idle VMs, VMs backfill may take): idle at least idle_minutes, the reserve left free, and a VM for each
    backfill run that has not taken one yet."""
    idle = idle_runners(facts.runners)
    long_idle = sum(1 for r in idle if (t := started_at(r.name)) is not None and facts.now - t >= limits.idle_minutes * 60)
    waiting = sum(1 for f in facts.in_flight if f.status != "in_progress")
    return len(idle), max(0, min(long_idle, len(idle) - limits.reserve) - waiting)


def due(unit: Unit, facts: Facts) -> bool:
    last = facts.done.get(unit.key)
    return last is None or facts.now - last >= unit.cooldown_hours * 3600


def decide(facts: Facts, candidates: Iterable[Unit], limits: Limits) -> Decision:
    out = Decision()
    out.idle, out.eligible = eligible(facts, limits)
    if facts.exclusive:  # a release waits for this machine or holds it: backfill load must not keep it waiting
        out.cancel, out.cancel_why = [f.run for f in facts.in_flight], facts.exclusive
        out.hold = f"{facts.exclusive}: backfill yields"
        return out
    if facts.real_jobs:
        out.cancel = yield_to(facts)
        out.hold = f"{facts.real_queued} real job(s) wait for a VM: backfill yields"
        return out
    active = len(facts.in_flight)
    holds = (
        (facts.real_jobs is None, "the waiting jobs could not be read"),
        (not facts.self_hosted, "SELF_HOSTED_MAC is off: a focused macOS job would go to a hosted runner"),
        (facts.api_remaining is None, "the GitHub API budget is unknown"),
        (facts.api_remaining is not None and facts.api_remaining < limits.api_floor,
         f"GitHub API budget {facts.api_remaining} below the floor {limits.api_floor}"),
        (facts.load_per_core is None, "this host's load could not be read"),
        (facts.load_per_core is not None and facts.load_per_core > limits.max_load_per_core,
         f"load {facts.load_per_core or 0:.2f} per core above {limits.max_load_per_core}"),
        (facts.units_today >= limits.max_units_per_day, f"{facts.units_today} units today, the cap is {limits.max_units_per_day}"),
        (active >= limits.max_in_flight, f"{active} backfill runs in flight (max {limits.max_in_flight})"),
        (out.eligible <= 0, f"no VM idle for {limits.idle_minutes:g} min beyond the reserve of {limits.reserve}"),
    )
    if why := next((text for hit, text in holds if hit), ""):
        out.hold = why
        return out
    room = min(out.eligible, limits.max_in_flight - active, limits.max_units_per_day - facts.units_today)
    busy_keys = {f.key for f in facts.in_flight}
    for unit in sorted(candidates, key=lambda u: (u.priority, u.key)):
        if len(out.start) >= room:
            break
        if unit.key not in busy_keys and due(unit, facts):
            out.start.append(unit)
    if not out.start:
        out.hold = "nothing due: every unit ran within its cooldown or is in flight"
    return out
