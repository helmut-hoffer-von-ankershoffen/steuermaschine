"""The machine-wide slot pool of the local checks: how many `sm check` runs share one machine.

The old queue let one check run at a time and made the others wait twenty minutes, then fail with 75. Fifteen builders
that finish at once either stalled for hours or, run without a lock, pushed the load past 500. The pool replaces it:

  check slots      max(4, min(cores // 2, memory GB // 5)) files `<dir>/sm-check.slot.N` (`check_slots`: 9 on 18 cores and
                   48 GB, never under 4), each an exclusive `flock` (kernel-held: a crashed run frees it)
  start bar        no check starts at a load over max(30, 2 * cores) (`start_max_load`)
  wait             a run waits for a free slot at most `WAIT_SECONDS` (60)

A run that gets no slot, or meets the load bar, never times out and is never READY: `pool` yields a `Grant` whose
`deferred` holds the reason, and `sm check` ends with exit 75 (the same command again later). Only a selection of more than
40 test files is left to CI, and that receipt says so. There is no simulator slot: sm check starts none.
A granted run lowers its own priority with `nice` (10): the checks of builders never starve the live services of the machine,
and every child process inherits it. macOS `taskpolicy -b` is not used: it confines a run to the efficiency cores, so
Core's timed guards (120 s sessions, 5 s tests) then fail on time with nothing broken.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from steuermaschine.config import environment

MIN_CHECK_SLOTS = 4
MIN_START_MAX_LOAD = 30.0
WAIT_SECONDS = 60.0
POLL_SECONDS = 1.0
GIB = 1024**3


@dataclass(frozen=True)
class Machine:
    """What the pool's size and start bar follow. 0: not known, and then the floors apply."""

    cores: int
    memory_gb: int


def machine() -> Machine:
    """This machine's logical cores and physical memory."""
    try:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError):
        memory = 0
    return Machine(cores=os.cpu_count() or 0, memory_gb=max(0, memory) // GIB)


def check_slots(host: Machine) -> int:
    """How many checks run at once: one per two cores and per 5 GB of memory, the scarcer of the two, never under 4."""
    return max(MIN_CHECK_SLOTS, min(host.cores // 2, host.memory_gb // 5))


def start_max_load(host: Machine) -> float:
    """No check starts above this 1-minute load: two per core, never under 30."""
    return max(MIN_START_MAX_LOAD, 2.0 * host.cores)


@dataclass(frozen=True)
class Grant:
    """The outcome of asking the pool: a slot number, or the reason the run is deferred to CI."""

    kind: str
    slot: int | None = None
    deferred: str = ""

    @property
    def granted(self) -> bool:
        return self.slot is not None


def lower_priority(commands: Any) -> None:
    """Background priority for this process and, by inheritance, everything it starts. Best effort: a failure changes nothing."""
    if environment().pytest_current_test:  # a test never demotes the pytest process itself (as the process runner refuses a push under pytest)
        return
    with contextlib.suppress(OSError):
        os.nice(10)


def over(load: float, limit: float) -> str:
    """Why the load forbids a start now, or an empty string: a check does not start over the bar."""
    return f"the 1-minute load {load:.0f} is over {limit:g}" if load > limit else ""


def _try(directory: Path, kind: str, slots: int) -> tuple[int, int] | None:
    for n in range(slots):
        fd = os.open(directory / f"sm-{kind}.slot.{n}", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        return n, fd
    return None


@contextmanager
def pool(
    directory: Path,
    kind: str = "check",
    say: Callable[[str], None] = lambda text: None,
    wait: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    load: Callable[[], float] = lambda: os.getloadavg()[0],
    demote: Callable[[], None] | None = None,
    host: Machine | None = None,
) -> Iterator[Grant]:
    """Ask for a slot of `kind`; hold it for the body. A busy pool or a loaded machine yields a deferred Grant, never an error."""
    directory.mkdir(parents=True, exist_ok=True)
    host = host or machine()
    slots, limit = check_slots(host), start_max_load(host)
    started, told = clock(), False
    held: int | None = None
    grant: Grant
    while True:
        if why := over(load(), limit):
            grant = Grant(kind, deferred=f"{why}: a {kind} run starts only at or under {limit:g}")
            break
        got = _try(directory, kind, slots)
        if got is not None:
            grant, held = Grant(kind, slot=got[0]), got[1]
            break
        if clock() - started >= wait:
            grant = Grant(kind, deferred=f"no {kind} slot of {slots} was free within {wait:g} s")
            break
        if not told:
            say(f"sm check: all {slots} {kind} slots of this machine are busy; waiting up to {wait:g} s")
            told = True
        sleep(poll)
    try:
        if grant.granted and demote is not None:
            demote()
        yield grant
    finally:
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_UN)
            os.close(held)
