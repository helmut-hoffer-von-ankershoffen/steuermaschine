"""What this machine has, and how many checks it runs at once: the check slot pool and the fast lane of the run lock follow it."""

from __future__ import annotations

import os
from dataclasses import dataclass

MIN_CHECK_SLOTS = 4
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
