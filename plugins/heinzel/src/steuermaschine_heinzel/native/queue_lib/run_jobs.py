"""Every job of one run or run attempt, read in pages GitHub still answers.

GitHub takes over 10 seconds for 100 jobs of a repeated run and then answers 502; 30 take 3 to 5 seconds (measured
30 December 2026, a run of 90 jobs). Core's scripts/release_candidate.py asks for the same size.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

PAGE = 30
MOST = 1000
COMPLETED = ("success", "failure", "neutral", "cancelled", "skipped", "timed_out", "action_required", "startup_failure", "stale")


def read(get: Callable[[str], Any], run: str) -> dict[str, Any] | None:
    """{"total_count", "jobs"} with every job of RUN, `[repos/OWNER/NAME/]actions/runs/ID[/attempts/N]` (without an
    attempt: the latest), as one answer. None when a page is unreadable or the pages are not one complete list."""
    jobs: list[Any] = []
    total: int | None = None
    for page in range(1, math.ceil(MOST / PAGE) + 1):
        data = get(f"{run}/jobs?per_page={PAGE}&page={page}")
        if not isinstance(data, dict) or type(data.get("total_count")) is not int or not isinstance(data.get("jobs"), list):
            return None
        total = data["total_count"] if total is None else total
        jobs += data["jobs"]
        if data["total_count"] != total or len(jobs) > total:
            return None
        if len(jobs) == total:
            return {"total_count": total, "jobs": jobs} if page == 1 or _one_list(jobs) else None
        if not data["jobs"]:
            return None
    return None


def _one_list(jobs: list[Any]) -> bool:
    """No job twice, and all of the same attempt: a run repeated between two pages gives a page of each. A row that is
    no job is left to the caller, as in an answer of one page."""
    rows = [job for job in jobs if isinstance(job, dict)]
    return len({row.get("id") for row in rows}) == len(rows) and len({row.get("run_attempt") for row in rows}) <= 1


def valid_attempt(jobs: list[Any], run_id: int, attempt: int) -> bool:
    """Complete rows from an exact-attempt endpoint. Old responses can omit IDs, but cannot contradict the endpoint."""
    ids = set()
    for job in jobs:
        if (not isinstance(job, dict) or not isinstance(job.get("name"), str) or not job["name"]
                or job.get("status") != "completed" or job.get("conclusion") not in COMPLETED):
            return False
        for field, expected in (("run_id", run_id), ("run_attempt", attempt)):
            value = job.get(field)
            if value is not None and (type(value) is not int or value != expected):
                return False
        jid = job.get("id")
        if jid is not None:
            if type(jid) is not int or jid < 1 or jid in ids:
                return False
            ids.add(jid)
    return bool(jobs)
