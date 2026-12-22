"""Two layers around the gate of `sm check`, so that a loaded machine costs one repeat and not a stop.

  covered    a pytest file that the full suite of this very tree already ran is not run again: a suite with 29,556 green
             tests was followed, two minutes later, by a check that failed on one of the same tests at its 4 s limit
  repeated   a test command that only the machine's load failed (a test over its time limit, a crashed worker) runs once
             more by itself when the load is lower; the run lock records the reason, as for `--rerun-flaky`

Neither hides a fault: `covered` needs the receipt of exactly this tree, and a second failure is the result.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

from steuermaschine.runlock import BY_LOAD

Gate = Callable[..., tuple[int, str]]
TEST_FILE = re.compile(r"tests/[\w/]+_test\.py")
LEFT_OUT = ("--deselect", "--ignore")
TIMES = re.compile(r"\bTimeout \(?>|\+{3,} Timeout|session-timeout: .* exceeded|subprocess\.TimeoutExpired|TimeoutError|timed out after \d|"
                   r"worker '?gw\d+'? crashed|node down: Not properly terminated")
LOWER = 0.75  # of the load of the failure: a second run at the same load says nothing
WAIT_SECONDS = 600.0
POLL_SECONDS = 5.0


def ran(receipt: Mapping[str, Any], file: str, worktree: Path) -> bool:
    """Whether the suite of RECEIPT ran every test of FILE that a check would run."""
    command = [str(word) for word in receipt.get("command") or []]
    values = {value for flag, value in pairwise(command) if flag in LEFT_OUT}
    roots = [word for word in command if word.startswith("tests/") and word not in values]
    if file in (receipt.get("left_to_ci") or []) or not any(Path(file).is_relative_to(root) for root in roots):
        return False
    try:
        return "mark.perf" not in (worktree / file).read_text(encoding="utf-8")  # the suite leaves the performance tests out
    except (OSError, UnicodeError):
        return False


def covered(gate: Gate, receipt: Mapping[str, Any], worktree: Path, say: Callable[[str], None]) -> Gate:
    """GATE without the test files the suite of this tree ran. A command that asks for its own report runs as it is: its
    caller named the tests and reads their results."""

    def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        words = [str(word) for word in cmd]
        files = [word for word in words if TEST_FILE.fullmatch(word)]
        if "pytest" not in words or any(word.startswith(("--junitxml", "--junit-xml")) for word in words):
            return gate(cmd, cwd=cwd, env=env)
        done = {file for file in files if ran(receipt, file, worktree)}
        if not done:
            return gate(cmd, cwd=cwd, env=env)
        note = f"{len(done)} test file(s) not run again: the suite receipt of tree {str(receipt.get('tree'))[:12]} covers them"
        say(f"sm check: {note}")
        if done == set(files):
            return 0, note
        return gate([word for word in words if word not in done], cwd=cwd, env=env)

    return run


def repeated(gate: Gate, again: Callable[[str], Gate], load: Callable[[], float], usual: float, clock: Any, say: Callable[[str], None],
             credit: Callable[[float], None] = lambda seconds: None, record: Callable[[str], None] = lambda reason: None, hint: str = "") -> Gate:
    """GATE, and once more through AGAIN(reason) for a test command the load failed: its output names a time limit or a
    crashed worker, and the load was over USUAL. It waits for a lower load first; that wait is no part of the budget."""

    def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        before = load()
        rc, out = gate(cmd, cwd=cwd, env=env)
        words = [str(word) for word in cmd]
        cause = TIMES.search(out) if rc not in (0, 75, 124) and {"pytest", "vitest"} & set(words) and not out.startswith("sm gate: refusing") else None
        high = max(before, load()) if cause else 0.0
        if cause is None or high <= usual:
            return rc, out
        say(f"sm check: a test failed by its time limit or a crashed worker at load {high:.0f} ({cause.group(0)}); it runs once more under load {high * LOWER:.0f}")
        started = clock.now()
        while load() > high * LOWER and clock.now() - started < WAIT_SECONDS:
            clock.sleep(POLL_SECONDS)
        credit(clock.now() - started)
        if (low := load()) > high * LOWER:
            return rc, f"{out}\nsm check: the load did not fall below {high * LOWER:.0f} within {WAIT_SECONDS:g} s, so nothing ran again; when it is lower: {hint}"
        reason = f"{BY_LOAD}{cause.group(0)} at load {high:.0f}, again at {low:.0f}"
        second, text = again(reason)(cmd, cwd=cwd, env=env)
        if text.startswith("sm gate: refusing"):
            return rc, f"{out}\n{text}"
        record(reason)
        return second, text

    return run
