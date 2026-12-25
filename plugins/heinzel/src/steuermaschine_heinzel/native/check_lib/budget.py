"""The budget of a local check: local is a signal, CI is the gate.

A local `sm check` looks at the changed files only and has `BUDGET_SECONDS` (120) of wall time in total, however many
commands that takes. Extended focused mode allows up to 600 s for those same commands, and so does a loaded machine: there every
step takes longer without a fault of its own. On 25 December 2026 61 commands were cut off at 120 s with 53 s of work left
(median; 265 s at most), and were green 278 s later, asked for again. What ends a hanging command is its own limit, as ever.

If the wall budget expires before a step starts or stops a command, the remaining steps do not run. The check
exits 75 and writes no receipt unless a previous step failed, in which case it reports failure. A command that hits
its own limit (124) or cannot get a slot (75) fails (sm #57, #59). The selected tests bring their own time with them
(`allow`), at most five minutes by their recorded costs; a complete check can reach READY while leaving the rest of a
large selection to PR CI (`closest.py`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

BUDGET_SECONDS = 120.0  # about 60 of them are the repository's own rules, at a load of 33 on 18 cores
EXTENDED_SECONDS = 600.0
TIMED_OUT = 124


class OverBudget(Exception):
    """The wall budget of the local check is spent: the step that was about to run is deferred to CI."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Budget:
    """`seconds` of wall time from the moment it is made, read from `clock`."""

    clock: Callable[[], float]
    seconds: float = BUDGET_SECONDS
    note: str = ""  # why this run is slower than the machine's load says (the priority clamp), named with the reason
    busy: Callable[[], str] = lambda: ""  # what loads the machine now, in words; '' when nothing does
    say: Callable[[str], None] = lambda _text: None
    started: float = field(init=False)
    tests: float = 0.0  # the time of the selected tests, on top

    def __post_init__(self) -> None:
        self.started = self.clock()

    def left(self) -> float:
        return self.seconds + self.tests - (self.clock() - self.started)

    def credit(self, seconds: float) -> None:
        """Time that does not count: a command queued in the run lock."""
        self.started += seconds

    def allow(self, seconds: float) -> None:
        """Time for the selected tests, known only once they are chosen."""
        self.tests = seconds

    def spent(self) -> bool:
        return self.left() <= 0

    def reason(self) -> str:
        return f"the local budget of {self.seconds + self.tests:.0f} s is spent" + (f" ({self.note})" if self.note else "")

    def ensure(self) -> None:
        """Before each step and command. On a loaded machine the run goes on with the extended time, and says so once."""
        if self.seconds < EXTENDED_SECONDS and (why := self.busy()):
            self.say(f"sm check: {why} slows every step down: this run goes on up to {EXTENDED_SECONDS:g} s instead of {self.seconds:g} s")
            self.seconds = EXTENDED_SECONDS
        if self.spent():
            raise OverBudget(self.reason())


class NoSlot(OverBudget):
    """A command was not admitted by the run lock within the run's wait: the run ends here, exit 75."""


def gated(budget: Budget, make: Callable[[int], Callable[..., tuple[int, str]]], limit: int) -> Callable[..., tuple[int, str]]:
    """A heavy command through the run lock, inside the budget: it never starts after the budget's end, is stopped at
    it, and a stop at the budget's end is a deferral (a stop at the command's own limit stays exit 124, a failure).
    `make(seconds)` builds the lock call with that time limit."""

    def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        budget.ensure()
        rc, out = make(max(1, min(limit, int(budget.left()) + 1)))(cmd, cwd=cwd, env=env)
        if rc == TIMED_OUT and budget.spent():
            raise OverBudget(budget.reason())
        return rc, out

    return run

