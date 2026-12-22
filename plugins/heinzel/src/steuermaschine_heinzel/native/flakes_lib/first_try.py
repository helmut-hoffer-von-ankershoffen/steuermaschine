"""PR checks (runs of the core repository's CI) that were green at the first try, per day, and why the others were not.

A run counts when its first attempt ended: green on attempt 1 is a first-try pass; red on attempt 1 (also when a rerun
passed later) is not. A run cancelled on attempt 1 (a newer push replaced it) says nothing. The cause of a red first
attempt, the first that fits:

  outside  every failing job is an outside service's (setting status_first_try_outside_jobs: Sonar and the like), or no job ran
  flaky    a rerun of the same run passed, or every failing test is in the local ledger of flaky tests
  ci-only  no failing job is one this machine can repeat (setting status_first_try_here_jobs), or its tests passed here on the
           same commit (a suite receipt)
  own      the rest: a mistake `sm check` and the full suite would have shown
  unread   its jobs were not read yet (at most READS new runs per answer) or cannot be read

One read lists the runs; jobs and logs are read once per red run and kept for good (`reads.Reads.attempt`). Pure but for `collect`.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from steuermaschine.models import Model

CAUSES = ("own", "flaky", "outside", "ci-only", "unread")
READS = 8  # red runs whose jobs and logs are read in one answer
SHOWN = 5  # failing tests named per case
READERS = 4  # at once: a failed log takes seconds
DAYS = 7
HERE = ("tests/unit/", "tests/integration/")


class FirstTryCase(Model):
    """One PR run that was not green at the first try: what a reader opens behind the number."""

    run_id: int
    branch: str = ""
    cause: str
    jobs: list[str] = []
    tests: list[str] = []
    suite_left_to_ci: str = ""  # the reason, when the local suite was left to CI for this commit


class FirstTryDay(Model):
    day: str  # Europe/Berlin, as every measurement counts days
    runs: int = 0
    green: int = 0
    causes: dict[str, int] = {}
    suite_left_to_ci: int = 0  # runs whose local suite was left to CI (`sm ship --suite ci`), green or not
    cases: list[FirstTryCase] = []

    def line(self) -> str:
        why = ", ".join(f"{count} {cause}" for cause in CAUSES if (count := self.causes.get(cause, 0)))
        return (f"{self.day}  {self.green} of {self.runs}" + (f"  ({why})" if why else "")
                + (f"  suite left to CI: {self.suite_left_to_ci}" if self.suite_left_to_ci else ""))


def matches(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def cause(run: dict[str, Any], found: dict[str, Any] | None, *, aggregate: str, outside: Sequence[str], here: Sequence[str],
          flaky: Collection[str], proven: Collection[str]) -> str:
    """The cause of one red first attempt. FOUND: its failing jobs and tests (None: not read); PROVEN: heads with a suite receipt."""
    if found is None:
        return "unread"
    jobs = [str(job) for job in found.get("jobs") or [] if job != aggregate]
    tests = [str(test).split(" ")[0] for test in found.get("tests") or []]
    if all(matches(job, outside) for job in jobs):  # also when no job failed: nothing of the change ran red
        return "outside"
    if (int(run.get("attempt") or 1) > 1 and run.get("conclusion") == "success") or (tests and all(test in flaky for test in tests)):
        return "flaky"
    if not any(matches(job, here) for job in jobs):
        return "ci-only"
    if run.get("headSha") in proven and tests and all(test.startswith(HERE) for test in tests):
        return "ci-only"
    return "own"


def first_try(run: dict[str, Any]) -> bool | None:
    """Green at the first try; None: the first attempt says nothing (still running, or cancelled)."""
    attempt = run.get("attempt")
    if type(attempt) is not int:
        return None
    if attempt > 1:
        return False
    return {"success": True, "failure": False, "timed_out": False, "startup_failure": False}.get(str(run.get("conclusion") or "")) if run.get("status") == "completed" else None


def berlin_day(created: str) -> str:
    try:
        return datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%d")
    except ValueError:
        return created[:10]


def since(now: float, days: int = DAYS) -> str:
    return (datetime.fromtimestamp(now, UTC) - timedelta(days=days - 1)).strftime("%Y-%m-%d")


def collect(runs: list[dict[str, Any]], attempt_of: Callable[[int, int], dict[str, Any]], cached: Callable[[int, int], bool], *, reads: int = READS,
            left: Mapping[str, str] | None = None, **rules: Any) -> list[FirstTryDay]:
    """RUNS newest first. ATTEMPT_OF reads the jobs and tests of an attempt, CACHED says it costs nothing.
    LEFT: the commits whose local suite was left to CI, with the reason."""
    days: dict[str, FirstTryDay] = {}
    red = [run["databaseId"] for run in runs if first_try(run) is False]
    fresh = [rid for rid in red if not cached(rid, 1)][:reads]
    wanted = [rid for rid in red if rid in fresh or cached(rid, 1)]
    with ThreadPoolExecutor(READERS) as pool:
        answers = dict(zip(wanted, pool.map(lambda rid: attempt_of(rid, 1), wanted), strict=True))
    for run in runs:
        passed = first_try(run)
        if passed is None:
            continue
        date = berlin_day(str(run.get("createdAt") or ""))
        day = days.setdefault(date, FirstTryDay(day=date))
        day.runs += 1
        reason = (left or {}).get(str(run.get("headSha") or ""), "")
        day.suite_left_to_ci += bool(reason)
        if passed:
            day.green += 1
            continue
        rid = run["databaseId"]
        found = answers.get(rid) if cached(rid, 1) else None  # an answer that was not kept was no answer
        why = cause(run, found, **rules)
        day.causes = {**day.causes, why: day.causes.get(why, 0) + 1}
        day.cases = [*day.cases, FirstTryCase(run_id=rid, branch=str(run.get("headBranch") or ""), cause=why, suite_left_to_ci=reason, tests=list((found or {}).get("tests") or [])[:SHOWN],
                                              jobs=[job for job in (found or {}).get("jobs") or [] if job != rules["aggregate"]])]
    return sorted(days.values(), key=lambda d: d.day, reverse=True)


def headline(days: Sequence[FirstTryDay]) -> str:
    runs, green = sum(d.runs for d in days), sum(d.green for d in days)
    if not runs:
        return ""
    total = {name: sum(d.causes.get(name, 0) for d in days) for name in CAUSES}
    return (f"PR checks green at the first try: today {days[0].green} of {days[0].runs}, " if len(days) > 1 else "PR checks green at the first try: ") + \
        f"{len(days)} day(s) {green} of {runs} ({green / runs:.0%}); not: " + (", ".join(f"{count} {name}" for name, count in total.items() if count) or "none")
