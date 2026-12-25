"""cut-off: a CI job that ended from outside: by its own time limit, a fault of GitHub's machines (bead 6pbmb), or because the
self-hosted machine it ran on had to stop and told GitHub so (bead wrls5).

Incident 2026-12-22: one job of main's run 51186032485 reached its limit of 15 minutes, no test had failed, and the run
ended `cancelled`. Nothing reran it, main's state stayed unknown, and the queue held every PR for an hour and a half.

A job is cut off only when ALL of this is read (fails closed):
- it completed `cancelled`, or `failure` for a fault of GitHub's, and none of its steps failed;
- its check-run annotations, bound to the same job id, are readable, and the rows at level `failure` name exactly such a
  cause, each as GitHub writes its own rows (path `.github`, no title); beside it only the rows that follow from it;
- for the time limit, the job did run that long;
- for a machine that stopped, the job is `failure` on a self-hosted runner, the step that ran is `cancelled`, and the one row is
  "The operation was canceled.". GitHub's runner sets this pair only when it is itself told to stop (StepsRunner.cs: a job that a
  person or a newer commit cancels is `cancelled`; seen so in five public runs of December 2026). The log must say it too (`doubt`).
Whether such a job may run again by itself is a second question, `doubt`, and its log answers it. A test that had failed before
the end came, or one that never came back, must not be repeated away: a green second attempt makes main green. Core runs
its sessions with `-q`, so a failure is only an `F` in the progress line; the summary with the name is never printed.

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
CANCELED = "The operation was canceled."
STOPPED = "its machine stopped"
SIGNAL = "The runner has received a shutdown signal."  # only in the log: the annotation does not name it
FOLLOWS = (CANCELED, "The request was canceled due to the configured HttpClient.Timeout")  # what GitHub adds to a job it ends


STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) (.*)$")
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
PROGRESS = re.compile(r"[.sxXFER]*[FE][.sxXFER]*(?:\s+\[\s*\d+%\])?")
FAILURE = re.compile(r"\b(?:FAILED|ERROR|FAIL)\b")
END = "##[error]The operation was canceled."
SILENT = 180.0  # seconds: the longest silence of the recorded run was 107 s, a test may take 60


def doubt(log: str, evidence: str) -> str:
    """Why a job that was cut off for EVIDENCE must not simply run again: its LOG cannot be read, shows a failure before the end,
    or, at a time limit, went silent long before it, as when something hangs; '' when nothing speaks against it."""
    lines = [found.groups() for line in log.lstrip("\ufeff").splitlines() if (found := STAMP.match(line))]
    if not lines:
        return "its log cannot be read"
    end = next((n for n, (_, text) in enumerate(lines) if text.startswith(END)), None)
    for at, text in lines[:end]:
        said = COLOUR.sub("", text).strip()
        if PROGRESS.fullmatch(said) or FAILURE.search(said):
            return f"its log shows a failure at {at[11:19]}: {said[:80]}"
    if evidence.startswith(STOPPED) and not any(SIGNAL in text for _, text in lines):
        return "its log does not say that its runner was told to stop"
    if not evidence.startswith("its limit"):
        return ""
    if not end:
        return "its log does not show the end"
    silent = (datetime.fromisoformat(lines[end][0]) - datetime.fromisoformat(lines[end - 1][0])).total_seconds()
    return f"it printed nothing in its last {silent / 60:.0f} min, as when something hangs" if silent > SILENT else ""


def _seconds(job: dict[str, Any]) -> float:
    try:
        return (datetime.fromisoformat(str(job["completed_at"])) - datetime.fromisoformat(str(job["started_at"]))).total_seconds()
    except (KeyError, ValueError, TypeError):
        return 0.0


def cut_off(job: dict[str, Any], annotations: list[dict[str, Any]] | None) -> str:
    """'its limit of 15 min at TIME', 'its machine stopped at TIME' or GitHub's fault when JOB was cut off by these ANNOTATIONS;
    '' otherwise."""
    steps = job.get("steps")
    if (annotations is None or job.get("conclusion") not in ("cancelled", "failure") or not isinstance(steps, list)
            or any(isinstance(step, dict) and step.get("conclusion") == "failure" for step in steps)):
        return ""
    rows = [row for row in annotations if isinstance(row, dict) and row.get("annotation_level") == "failure"]
    texts = [str(row.get("message") or "") for row in rows if row.get("path") == ".github" and not row.get("title")]
    causes = [text for text in texts if not text.startswith(FOLLOWS)]
    when = job.get("completed_at") or "an unknown time"
    if texts == [CANCELED] and len(rows) == 1 and runner_lost.shape(job) and any(step.get("conclusion") == "cancelled" for step in steps):
        return f"{STOPPED} at {when}"
    if len(texts) != len(rows) or len(causes) != 1:
        return ""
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
