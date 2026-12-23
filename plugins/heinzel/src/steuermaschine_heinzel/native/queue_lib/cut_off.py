"""cut-off: a CI job that GitHub ended itself, by the job's own time limit or a fault of GitHub's machines (bead 6pbmb).

Incident 2026-12-22: one job of main's run 51186032485 reached its limit of 15 minutes, no test had failed, and the run
ended `cancelled`. Nothing reran it, main's state stayed unknown, and the queue held every PR for an hour and a half.

A job is cut off only when ALL of this is read (fails closed):
- it completed `cancelled`, or `failure` for a fault of GitHub's, and none of its steps failed;
- its check-run annotations, bound to the same job id, are readable, and the rows at level `failure` name exactly such a
  cause, each as GitHub writes its own rows (path `.github`, no title); beside it only the rows that follow from it;
- for the time limit, the job did run that long.
So a run a person cancelled ("The run was canceled by @...") or a newer commit replaced ("Canceling since ...") never
counts: their rows are none of these. The once-per-run bound is that of `runner_lost`, and is kept by unacquired.py.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from . import runner_lost

CAUSE = "cut off"
TIME_LIMIT = re.compile(r"The job has exceeded the maximum execution time of (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
GITHUB_FAULTS = ("GitHub Actions has encountered an internal error when running your job.", "The hosted runner lost communication with the server.")
FOLLOWS = ("The operation was canceled.", "The request was canceled due to the configured HttpClient.Timeout")  # what GitHub adds to a job it ends


def _seconds(job: dict[str, Any]) -> float:
    try:
        return (datetime.fromisoformat(str(job["completed_at"])) - datetime.fromisoformat(str(job["started_at"]))).total_seconds()
    except (KeyError, ValueError, TypeError):
        return 0.0


def cut_off(job: dict[str, Any], annotations: list[dict[str, Any]] | None) -> str:
    """'its limit of 15 min at TIME' or GitHub's fault when JOB was cut off by these ANNOTATIONS; '' otherwise."""
    steps = job.get("steps")
    if (annotations is None or job.get("conclusion") not in ("cancelled", "failure") or not isinstance(steps, list)
            or any(isinstance(step, dict) and step.get("conclusion") == "failure" for step in steps)):
        return ""
    rows = [row for row in annotations if isinstance(row, dict) and row.get("annotation_level") == "failure"]
    texts = [str(row.get("message") or "") for row in rows if row.get("path") == ".github" and not row.get("title")]
    causes = [text for text in texts if not text.startswith(FOLLOWS)]
    if len(texts) != len(rows) or len(causes) != 1:
        return ""
    when = job.get("completed_at") or "an unknown time"
    if causes[0].startswith(GITHUB_FAULTS):
        return f"{causes[0].partition('.')[0]} at {when}"
    limit = TIME_LIMIT.fullmatch(causes[0])
    seconds = sum(int(part or 0) * unit for part, unit in zip(limit.groups(), (3600, 60, 1), strict=True)) if limit else 0
    if job["conclusion"] != "cancelled" or not 0 < seconds <= _seconds(job):
        return ""
    return f"its limit of {seconds / 60:g} min at {when}"


def job_cut_off(job: dict[str, Any], repo: str, api: Callable[[str], Any]) -> str:
    """The evidence that GitHub cut JOB off, or ''."""
    if job.get("conclusion") not in ("cancelled", "failure") or not job.get("steps"):
        return ""
    return cut_off(job, runner_lost.read_annotations(job, repo, api))
