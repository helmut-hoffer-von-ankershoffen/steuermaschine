"""runner-lost: a CI job whose self-hosted runner lost communication with GitHub (bead iu93k).

Incident 2026-12-17: both Air runners of Core's main macOS lane dropped in the same second; the two jobs ended `failure`
with no failed step and no log, and the only evidence was the check-run annotation GitHub writes for it. `sm why` called
it UNKNOWN, nothing reran it, and a release stood still for 5 hours.

A job is runner-lost only when ALL of this is read, never from a missing log alone (fails closed):
- it completed with conclusion `failure` and none of its steps failed (the step that ran was cancelled);
- it ran on a self-hosted runner (`self-hosted` among its labels, a runner name): a hosted runner is GitHub's own;
- its check-run annotations, bound to the same job id, are readable, and every one at level `failure` is GitHub's
  lost-communication message (at least one).
The evidence names the runner and the time the job ended. `run_lost` holds a run's failed jobs: every job that did not
pass, the aggregate aside, must be runner-lost, else nothing is (a real failure beside a lost runner is never rerun).

The once-per-run bound is shared by its two users (the queue's infra rerun, unacquired.py, and the release driver's main
gate): a rerun is sent only for attempt 1 of a run; a second loss on the rerun is reported, never rerun.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

CAUSE = "runner-lost"
MESSAGE = "The self-hosted runner lost communication with the server."
PASSED = ("success", "skipped", "neutral")
ONCE = 1  # the only run attempt whose runner-lost jobs are rerun

Api = Callable[[str], Any]  # one REST read of a full path (repos/...), None or an exception when unreadable


def shape(job: dict[str, Any]) -> bool:
    """The job fields allow a runner loss: failed, completed, no failed step, a self-hosted runner. No annotation read."""
    steps = job.get("steps")
    labels = job.get("labels")
    return (job.get("conclusion") == "failure" and job.get("status", "completed") == "completed"
            and isinstance(steps, list) and not any(isinstance(s, dict) and s.get("conclusion") == "failure" for s in steps)
            and isinstance(labels, list) and "self-hosted" in labels and bool(job.get("runner_name")))


def lost(job: dict[str, Any], annotations: list[dict[str, Any]] | None) -> str:
    """'runner NAME lost at TIME' when JOB is runner-lost by these ANNOTATIONS; '' otherwise or when they are None."""
    if annotations is None or not shape(job):
        return ""
    failures = [row.get("message") for row in annotations if isinstance(row, dict) and row.get("annotation_level") == "failure"]
    if not failures or not all(isinstance(message, str) and message.startswith(MESSAGE) for message in failures):
        return ""
    return f"runner {job['runner_name']} lost at {job.get('completed_at') or 'an unknown time'}"


def read_annotations(job: dict[str, Any], repo: str, api: Api) -> list[dict[str, Any]] | None:
    """The check-run annotations of JOB, bound to the same job id; None when unreadable or unbounded."""
    if type(job.get("id")) is not int or job.get("check_run_url") != f"https://api.github.com/repos/{repo}/check-runs/{job['id']}":
        return None
    try:
        rows = api(f"repos/{repo}/check-runs/{job['id']}/annotations?per_page=100")
    except Exception:  # noqa: BLE001 - unreadable annotations are no evidence of a lost runner
        return None
    if not isinstance(rows, list) or len(rows) >= 100:
        return None
    return rows


def job_lost(job: dict[str, Any], repo: str, api: Api) -> str:
    """The evidence that JOB (a REST job of REPO) lost its self-hosted runner, or ''."""
    return lost(job, read_annotations(job, repo, api)) if shape(job) else ""


def run_lost(jobs: list[dict[str, Any]], repo: str, api: Api, aggregate: str = "") -> dict[str, str]:
    """{job name: evidence} when every job of one attempt that did not pass, AGGREGATE aside, is runner-lost; {} otherwise."""
    bad = [job for job in jobs if job.get("conclusion") not in PASSED and job.get("name") != aggregate]
    found: dict[str, str] = {}
    for job in bad:
        evidence = job_lost(job, repo, api)
        if not evidence:
            return {}
        found[str(job.get("name"))] = evidence
    return found


def attempt_jobs(repo: str, run_id: int, attempt: int, api: Api) -> list[dict[str, Any]] | None:
    """Every job of one attempt of a run, or None when the list is unreadable or incomplete."""
    try:
        payload = api(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    except Exception:  # noqa: BLE001 - unreadable: no evidence
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list) or payload.get("total_count") != len(payload["jobs"]):
        return None
    return [job for job in payload["jobs"] if isinstance(job, dict)] or None


def summary(found: dict[str, str]) -> str:
    """'runner-lost: JOB (runner R lost at T); ...' for a log line or a STOPPED line."""
    return f"{CAUSE}: " + "; ".join(f"{name} ({evidence})" for name, evidence in found.items())
