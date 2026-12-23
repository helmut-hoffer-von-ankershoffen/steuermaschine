"""Two layers around the gate of `sm check`, so that a loaded machine costs one repeat and not a stop.

  covered    a pytest file that the full suite of this very tree already ran is not run again: a suite with 29,556 green
             tests was followed, two minutes later, by a check that failed on one of the same tests at its 4 s limit
  repeated   when every test that failed was failed by the machine's load (it went over its time limit, its worker
             crashed, or Core's time guard says that it only waited), those tests run once more by themselves when the load
             is lower

Neither hides a fault. `covered` needs the receipt of exactly this tree. `repeated` judges each failed test by the reason
in the JUnit report, never by the output: one failure for another reason, and nothing runs again. A session that was cut
short (`-x`, a session limit) runs again as a whole, for the tests it never reached. What passed only on the repeat is
named, goes to the ledger of flaky tests and into the receipt, and the run lock records the reason, as for `--rerun-flaky`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

from steuermaschine.runlock import BY_LOAD

from . import suite

Gate = Callable[..., tuple[int, str]]
TEST_FILE = re.compile(r"tests/[\w/]+_test\.py")
LEFT_OUT = ("--deselect", "--ignore")
BY_THE_LOAD = re.compile(r"""(?:failed\ on\ (?:setup|teardown)\ with\ ")?  # how pytest reports an error around the test
    (?:Failed:\ Timeout\ |subprocess\.TimeoutExpired:|(?:\w+\.)*TimeoutError\b|worker\ '?gw\d+'?\ crashed)""", re.VERBOSE)
# Core's time guard (heinzel.testing) judges a test that passed, after its teardown, by a run and a repeat of its own: "Waits too
# long" when only the wall time went over the limit, "Too slow" when the CPU time did. The second is the test's own fault.
WAITED = re.compile(r'''(?:failed on teardown with ")?(?:Waits too long|Over the limit of \d+(?:\.\d+)? s): ''')
CLOCK = re.compile(r" s of wall time with (\d+\.\d+) s of CPU time")
LIMIT = re.compile(r"limit (?:is|of) (\d+(?:\.\d+)?) s\b")
LITTLE = 0.5  # of the limit: a test that used more CPU time than this may be slow itself
REFUSED = "sm gate: refusing"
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


def usual(cores: int, clamped: bool) -> float:
    """The load up to which nothing is blamed on it: one per core, and half of that for a check that runs below the runner VMs
    (check_low_priority): they take the processor first, so it starves at a load that is usual for the machine."""
    return cores / 2 if clamped else cores


def by_load(message: str) -> bool:
    """Whether the reason of a failure is the machine's load alone."""
    if BY_THE_LOAD.match(message):
        return True
    limit = LIMIT.search(message) if WAITED.match(message) else None
    used = [float(cpu) for cpu in CLOCK.findall(message)]
    return limit is not None and bool(used) and max(used) <= float(limit[1]) * LITTLE


def judged(failures: Sequence[suite.Failure]) -> tuple[list[suite.Failure], list[suite.Failure]]:
    """(the failures by the load, the others): by how the reason of each begins, not by what it mentions."""
    load = [failure for failure in failures if by_load(failure.message)]
    return load, [failure for failure in failures if failure not in load]


def _names(failures: Sequence[suite.Failure], most: int = 3) -> str:
    return ", ".join(failure.test for failure in failures[:most]) + (f" and {len(failures) - most} more" if len(failures) > most else "")


def _read(report: Path) -> tuple[suite.Failure, ...] | None:
    try:
        return suite.read(report).failures
    except (OSError, ValueError, SyntaxError):  # ET.ParseError is a SyntaxError
        return None


@dataclass
class Repeat:
    """What `repeated` needs of its run. `again(reason)` is the gate that lifts the run lock's refusal of a repeat once;
    `passed(cmd, cwd, env, reason, failures, load)` records failures that passed on the repeat."""

    again: Callable[[str], Gate]
    load: Callable[[], float]
    usual: float
    reports: Path
    now: Callable[[], float]
    sleep: Callable[[float], None]
    say: Callable[[str], None]
    credit: Callable[[float], None]
    passed: Callable[..., None]
    hint: str = ""


def repeated(gate: Gate, r: Repeat) -> Gate:
    """GATE, and for a pytest command whose every failure is the load's (over `usual`) those tests once more, under a lower
    load. The wait for it is no part of the budget."""

    def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        words = [str(word) for word in cmd]
        if "pytest" not in words:
            return gate(cmd, cwd=cwd, env=env)
        own = next((word.partition("=")[2] for word in words if word.startswith(("--junitxml=", "--junit-xml="))), "")
        report = Path(own) if own else r.reports / f"{hashlib.sha256(json.dumps([str(cwd), words]).encode()).hexdigest()[:24]}.xml"  # one name per command: the run lock knows a repeat by its words
        reported = ["-o", "junit_family=legacy", f"--junit-xml={report}"]  # xunit1 by its other name: a command with a report of its own is told by the first
        if not own:
            words += reported
        report.parent.mkdir(parents=True, exist_ok=True)
        report.unlink(missing_ok=True)
        before = r.load()
        rc, out = gate(words, cwd=cwd, env=env)
        if rc in (0, 75, 124) or out.startswith(REFUSED) or (failures := _read(report)) is None:
            return rc, out
        stopped = found.group(1) if (found := suite.STOPPED.search(out)) else ""
        load, others = judged(failures)
        if others or not (load or "session-timeout" in stopped):
            return rc, out + (f"\nsm check: nothing ran again: {_names(others)} did not fail by the load" if load else "")
        high = max(before, r.load())
        if high <= r.usual:
            return rc, out
        what = _names(load) or "the tests the session limit cut off"
        r.say(f"sm check: failed by the load ({high:.0f}), and only by it: {what}; once more under load {high * LOWER:.0f}")
        started = r.now()
        while r.load() > high * LOWER and r.now() - started < WAIT_SECONDS:
            r.sleep(POLL_SECONDS)
        r.credit(r.now() - started)
        if (low := r.load()) > high * LOWER:
            return rc, f"{out}\nsm check: the load did not fall below {high * LOWER:.0f} within {WAIT_SECONDS:g} s, so nothing ran again; when it is lower: {r.hint}"
        reason = f"{BY_LOAD}{what} at {high:.0f}, again at {low:.0f}"
        whole = bool(own or stopped or rc != 1)  # its caller reads the report, or there are tests that never ran
        second, text = r.again(reason)(words if whole else [*words[:words.index("pytest") + 1], "-q", "-p", "no:cacheprovider", *reported,
                                                            *(failure.test for failure in load)], cwd=cwd, env=env)
        if text.startswith(REFUSED):
            return rc, f"{out}\n{text}"
        if second:
            return second, f"{text}\nsm check: this was the repeat; at load {high:.0f} failed: {what}"
        r.say(f"sm check: passed on the repeat at load {low:.0f}: {what}")
        r.passed(None if whole else words, cwd, env, reason, load, high)
        return 0, text

    return run
