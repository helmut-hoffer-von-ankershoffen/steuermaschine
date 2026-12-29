"""Which of the selected tests run on this machine: the closest to the change first, as many as five minutes hold.

What a test file costs is never guessed here. Core records it for its CI lanes: tests/unit/lane_costs.toml and
tests/integration/lane_costs.toml hold the worker-seconds of each file (the sum of its cases, measured). Until December
2026 the limit was 40 files, whatever they took, and above it only the tests of the changed module ran. Replayed on 25
faults that a unit or integration test had shown in CI, that rule chooses the red test of 12 and this one of 23. On a
Mac at least 11 and 19 of them are red; three show only on Linux (25 December 2026).

A file Core has no number for yet counts by its tests, at twice what a test of the listed files costs on average. As in Core's
lanes, it counted as the median file until 29 December 2026: 40 new files with 700 tests stood for 5 s, ran in one command, and
were cut off at its limit seven times in one day on a good branch.
"""

from __future__ import annotations

import re
import statistics
import sys
import tomllib
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path

WORKERS = 4  # what a fast slot gives one pytest run
SECONDS = 300.0  # the selected tests may take this long by their recorded costs, on WORKERS workers
BATCH_SECONDS = 30.0  # one command of them: a machine four times slower still ends it before cheap.FAST_SECONDS
BATCH_FILES = 40
START_SECONDS = 10.0  # what each command costs beside its tests: start, imports, collection
INTEGRATION = 60.0  # worker-seconds of an integration file without a number: it may start real processes and installations
UNSURE = 2.0  # so much room gets a file whose cost is only counted: those of 26 December took 3 to 4 times it on a busy Mac
TABLES = ("unit", "integration")
TEST = re.compile(r"^[ \t]*(?:async[ \t]+)?def test_", re.MULTILINE)


def tests_in(path: Path) -> int:
    """How many test functions the file at PATH has; 0 when it cannot be read."""
    try:
        return len(TEST.findall(path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return 0


@dataclass(frozen=True)
class Costs:
    """Worker-seconds of Core's test files. A unit file without a number counts by its tests, and at least as the median; an
    integration file without one as INTEGRATION."""

    known: dict[str, float] = field(default_factory=dict)
    unit: float = BATCH_SECONDS * WORKERS / BATCH_FILES
    test: float = 0.0  # what one test of the listed unit files costs on average
    root: Path = Path()  # the checkout the files are in
    counted: dict[str, float] = field(default_factory=dict)  # the files without a number that were read once

    def of(self, file: str) -> float:
        if (cost := self.known.get(file)) is not None:
            return cost
        if file.startswith("tests/integration/"):
            return INTEGRATION
        if file not in self.counted:
            self.counted[file] = max(self.unit, UNSURE * self.test * tests_in(self.root / file) if self.test else 0.0)
        return self.counted[file]

    def minutes(self, files: Collection[str]) -> float:
        """The wall time of FILES on WORKERS workers."""
        return sum(map(self.of, files)) / WORKERS / 60


def read(wt: Path, platform: str = sys.platform) -> Costs:
    """The tables of the checkout; a missing or unreadable one leaves its level without numbers."""
    known: dict[str, float] = {}
    for level in TABLES:
        try:
            table = tomllib.loads((wt / "tests" / level / "lane_costs.toml").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        rows = table.get("macos" if platform == "darwin" else "linux") or table.get("linux")
        if isinstance(rows, dict):
            known |= {f"tests/{name}": float(cost) for name, cost in rows.items() if isinstance(cost, int | float) and not isinstance(cost, bool) and cost >= 0}
    units = {name: cost for name, cost in known.items() if name.startswith("tests/unit/")}
    if not units:
        return Costs(known, root=wt)
    counts = {name: count for name in units if (count := tests_in(wt / name))}
    each = sum(units[name] for name in counts) / sum(counts.values()) if counts else 0.0
    return Costs(known, statistics.median(units.values()), each, wt)


def fitting(files: Sequence[str], costs: Costs, always: Collection[str] = ()) -> tuple[list[str], list[str]]:
    """(what runs here, what is left out), each in the order of FILES. ALWAYS runs in any case and counts first; then each
    file from the top that still fits, so one long file does not shut out the short ones behind it."""
    room = SECONDS * WORKERS - sum(costs.of(file) for file in files if file in always)
    here = set(always)
    for file in files:
        if file not in here and (cost := costs.of(file)) <= room:
            here.add(file)
            room -= cost
    return [file for file in files if file in here], [file for file in files if file not in here]


def batches(files: Sequence[str], costs: Costs) -> list[list[str]]:
    """The commands FILES run in, each of at most BATCH_SECONDS and BATCH_FILES; integration tests after the others."""
    found: list[list[str]] = []
    for integration in (False, True):
        room = 0.0
        for file in files:
            if file.startswith("tests/integration/") != integration:
                continue
            cost = costs.of(file)
            if room < cost or not found or len(found[-1]) == BATCH_FILES:
                found.append([])
                room = BATCH_SECONDS * WORKERS
            found[-1].append(file)
            room -= cost
    return found


def left_out(files: Sequence[str], left: Sequence[str], costs: Costs, most: int = 3) -> str:
    """What CI must run of the selection, in one line; the receipt has every name."""
    named = ", ".join(left[:most]) + (f" and {len(left) - most} more" if len(left) > most else "")
    return f"{len(left)} of {len(files)} selected test files, the least related, about {costs.minutes(left):.0f} min ({named})"
