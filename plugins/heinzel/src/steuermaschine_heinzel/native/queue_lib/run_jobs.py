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
