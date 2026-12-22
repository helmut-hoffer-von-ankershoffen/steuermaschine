"""The ledger of flaky tests seen by the local suite: a test that failed in the full run and passed alone on the same tree.

One JSON line per sighting in `flaky-tests.jsonl` of the state directory: at, test, load, seconds, message, tree, head,
branch. `top` counts the sightings of the last days per test, most first. A line that cannot be read is skipped.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from steuermaschine.models import Model

FILE = "flaky-tests.jsonl"
DAYS = 14
TOP = 5


class FlakyTest(Model):
    test: str
    count: int = 0
    last_at: float = 0.0
    max_load: float = 0.0
    issue: str = ""

    def line(self) -> str:
        return f"{self.count}x {self.test} (highest load {self.max_load:.0f}" + (f", issue {self.issue})" if self.issue else ")")


def append(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(row), sort_keys=True) + "\n")


def rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("test"), str) and isinstance(row.get("at"), int | float):
            found.append(row)
    return found


def top(path: Path, now: float, days: int = DAYS, most: int = TOP) -> list[FlakyTest]:
    found: dict[str, FlakyTest] = {}
    for row in rows(path):
        if now - days * 86400 <= row["at"] <= now:
            seen = found.setdefault(row["test"], FlakyTest(test=row["test"]))
            seen.count += 1
            seen.max_load = max(seen.max_load, float(row.get("load") or 0))
            if row["at"] >= seen.last_at:
                seen.last_at, seen.issue = float(row["at"]), str(row.get("bead") or seen.issue)
    return sorted(found.values(), key=lambda t: (-t.count, -t.last_at, t.test))[:most]
