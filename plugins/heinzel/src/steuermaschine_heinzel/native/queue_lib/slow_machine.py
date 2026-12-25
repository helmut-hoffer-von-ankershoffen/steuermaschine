"""too slow: a CI job whose test sessions ran out of their time while no test had failed (bead 1ed54).

Incident 2026-12-25: a batch and three pull requests got a red Mac job that way in one morning, on machines that ran two jobs
at a time. The sessions had stopped themselves at their limit with 43 to 85% of their tests done; the same tests take about a
third of the limit on a fast machine. Nothing had failed because of the changes, and each run waited for a person.

A job is too slow only when ALL of this is read (fails closed):
- it completed `failure`, and every step that failed ended with one session's "session-timeout: N sec exceeded";
- no other command of those steps failed (Core's scripts/steps.py marks each with a cross);
- its log names no failing test and counts none, in any step.

Such a run is repeated once (unacquired.py, a queued pull request's first attempt). Every test must pass on the second
attempt, within the same limits: a change that makes the tests too slow is red twice and stays so. Core repeats it by the
same rule for a pull request outside the queue (scripts/release_rerun.py); main is repeated there already.
"""

from __future__ import annotations

import re
from typing import Any

from . import setup_failure

CAUSE = "too slow"
OUT_OF_TIME = re.compile(r"!{3,} (?:xdist\.dsession\.Interrupted: )?session-timeout: ([\d.]+) sec exceeded !{3,}")  # a serial session says no Interrupted
COMMAND_FAILED = "✗ "
FAILING = re.compile(r"\b(?:TEST|E2E) failure |^\s*(?:FAILED|ERROR) |\b[1-9]\d* (?:failed|errors?)\b")
RED = ("failure", "cancelled", "timed_out")


def too_slow(job: dict[str, Any], log: str) -> str:
    """'its tests ran past 660 s, none had failed' when JOB only ran out of time by its LOG; '' otherwise."""
    lines = setup_failure.lines_of(log)
    limits = [found.group(1) for line in lines if (found := OUT_OF_TIME.search(line))]
    broken = [step for step in job.get("steps") or [] if isinstance(step, dict) and step.get("conclusion") in RED]
    ends = [line for line in lines if setup_failure.EXIT.search(line)]
    if job.get("conclusion") != "failure" or not limits or not len(limits) == len(broken) == len(ends):
        return ""
    if sum(line.startswith(COMMAND_FAILED) for line in lines) > len(limits) or any(FAILING.search(line) for line in lines):
        return ""
    return f"its tests ran past {', '.join(f'{float(limit):g}' for limit in dict.fromkeys(limits))} s, none had failed"
