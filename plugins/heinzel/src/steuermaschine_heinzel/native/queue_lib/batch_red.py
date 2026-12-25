"""A red batch: whether its failure is proven before the last job ends, and which member it points to.

A batch is judged by its checks, and `queue_daemon.assess` waits until every one has ended: right for a merge, too late
for a red one. On 25 December 2026 one red test kept four other PRs waiting for jobs that could no longer help them.
So `early` reads the failed jobs of a run that still goes on. Only a job that names a failing test counts: a lost runner,
a failed download or a job cut off names none, and those the queue reruns once the run has ended (`unacquired`).

`culprits` names the members to leave out. Narrow on purpose: every failing test file was changed by exactly one member.
Anything else, or anything unreadable, names nobody, and the batch is split in halves as before.
"""

from __future__ import annotations

import re
from typing import Any

from steuermaschine.github.logs import job_log

from . import hzlib

JOB = re.compile(r"/actions/runs/\d+/job/(\d+)")
TEST_FILE = re.compile(r"\b(tests/[^\s:,]+)::")


def early(q: Any, rollup: list[dict[str, Any]]) -> str:
    """What `assess` would say of these checks once they all ended ("checks NAME; tests ID"), '' while nothing is proven."""
    advisory = hzlib.advisory_checks(hzlib.CORE)
    gating = [c for c in hzlib.latest_checks(rollup) if not hzlib.non_blocking(c.get("name"), advisory)]
    if all(c.get("status") == "COMPLETED" for c in gating):
        return ""  # nothing left to wait for: the arms judge it as every other PR
    jobs, tests = [], []
    for check in gating:
        match = JOB.search(str(check.get("detailsUrl") or ""))
        if check.get("status") != "COMPLETED" or check.get("conclusion") != "FAILURE" or not match:
            continue
        code, log = hzlib.gh(*job_log(hzlib.CORE, match.group(1)))
        if code == 0 and (found := q.FAILED_TEST.findall(log)):
            jobs.append(str(check["name"]))
            tests += found
    return f"checks {', '.join(jobs)}; tests {', '.join(dict.fromkeys(tests))}" if tests else ""


def _files(pr: str) -> set[str] | None:
    """The paths PR changes, a renamed file by both names; None when they cannot be read."""
    pages = hzlib.ghj("api", "--paginate", "--slurp", f"repos/{hzlib.CORE}/pulls/{pr}/files?per_page=100", default=None)
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return None
    return {str(row[name]) for page in pages for row in page for name in ("filename", "previous_filename") if row.get(name)}


def culprits(members: list[dict[str, Any]], detail: str) -> dict[str, str]:
    """{member key: the failing test file only it changes}, {} when the failures in DETAIL do not point to members."""
    failing = list(dict.fromkeys(TEST_FILE.findall(detail)))
    if not failing:
        return {}
    changed = {member["key"]: _files(member["pr"]) for member in members}
    if any(files is None for files in changed.values()):
        return {}
    found: dict[str, str] = {}
    for test in failing:
        by = [key for key, files in changed.items() if files and test in files]
        if len(by) != 1:
            return {}
        found.setdefault(by[0], test)
    return found
