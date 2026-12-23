"""What was green for a commit is not run again when its check did not get to its end.

The budget of a check is wall time (budget.py). On a machine that our own other work loads, every step takes longer, and the check
ends with nothing failed and no receipt. Run again it began from the start, with the same end in sight: twice on 23 December 2026,
ten minutes each. So each test and type command that passed is remembered, and the next run of the same check goes on from there.

It counts only for exactly the same state: the commit, its base, a clean tree, the same worktree (what is installed there stands in
no commit), the same tools, and not older than an hour, as for a push (`check.RAN_SECONDS`). A command is known by its words: one
with a report of its own names a new file each time, so its caller always gets a real run. What failed is never remembered.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KIND = "heinzel.check.parts"  # state: per commit, the commands that passed
WORTH = frozenset({"pytest", "vitest", "mypy", "pyright", "tsc"})  # what takes long and leaves nothing behind that a later step needs
REPORTS = ("--junitxml", "--junit-xml", "--outputFile")

Gate = Callable[..., tuple[int, str]]


@dataclass
class Parts:
    """The green commands of the commit HEAD in STATE (base, worktree, tools)."""

    store: Any
    now: Callable[[], float]
    say: Callable[[str], None]
    head: str
    state: dict[str, Any]
    seconds: float
    on: Callable[[], bool] = lambda: True  # asked at each command: the first step finds out whether the tree is clean
    repeats: Callable[[], int] = lambda: 0  # how many commands of this run passed only on their repeat
    green: dict[str, float] = field(init=False, default_factory=dict)  # command -> when it passed
    used: list[float] = field(init=False, default_factory=list)  # when the ones of this run passed that did not run again

    def __post_init__(self) -> None:
        found = self.store.load(KIND, self.head)
        rows = found.get("green") if isinstance(found, dict) and found.get("state") == self.state else None
        if isinstance(rows, dict):
            self.green = {str(name): float(at) for name, at in rows.items() if isinstance(at, (int, float)) and 0 <= self.now() - at <= self.seconds}

    @staticmethod
    def name(cmd: Sequence[object], cwd: object, env: dict[str, str] | None) -> str:
        """How the command is known; '' when it is none to remember."""
        words = [str(word) for word in cmd]
        if not WORTH & {Path(word).name for word in words} or any(word.startswith(REPORTS) for word in words):
            return ""
        return json.dumps([words, str(cwd or ""), sorted((env or {}).items())])

    def kept(self, gate: Gate) -> Gate:
        """GATE without the commands that passed already."""

        def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
            name = self.name(cmd, cwd, env) if self.on() else ""
            if (at := self.green.get(name)) is not None:
                self.used.append(at)
                note = f"passed {(self.now() - at) / 60:.0f} min ago for this very commit; not run again"
                self.say(f"sm check: {' '.join(str(word) for word in cmd)[:90]}: {note}")
                return 0, note
            before = self.repeats()
            rc, out = gate(cmd, cwd=cwd, env=env)
            if rc == 0 and name and self.repeats() == before:  # the receipt says why something ran twice: such a pass is not taken over without it
                self.green[name] = self.now()
            return rc, out

        return run

    def save(self) -> None:
        """Remember what passed. Only at the end of a run, when commit and tree are proven to be the same as at its begin: a test
        that ran while somebody edited a file says nothing about the commit."""
        if self.green and self.on():
            self.store.save(KIND, self.head, {"state": self.state, "green": self.green})

    @property
    def oldest(self) -> float:
        """Since when what this run says holds: the oldest part it took over, else now."""
        return min(self.used, default=self.now())
