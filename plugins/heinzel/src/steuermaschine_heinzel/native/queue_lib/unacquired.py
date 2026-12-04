"""Rerun a Core CI run that is red only because jobs were never given a hosted runner.

A run qualifies when EVERY job of its latest attempt that did not pass, the aggregate aside, failed or was cancelled
without executing a step and carries GitHub's not-acquired annotation. Two runs are looked at: main's newest completed
push and macOS-lane runs, and the CI run of a queued PR's pinned head. At most LIMIT reruns per run id; each is
recorded in the queue state BEFORE the request is sent, so an attempt is never asked for twice, whatever the outcome.
Anything else, or anything unreadable, changes nothing. What counts as green is decided elsewhere and is unchanged.

`q` is the queue module (state, log, readers).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from ..release_lib import candidate_capacity
from . import core_facts, hzlib, main_lanes

LIMIT = 2
SETTLE_SECONDS = 600  # GitHub may still show the old failed checks this long after a request
STATE = "unacquired_reruns"
RED = ("failure", "cancelled", "timed_out", "startup_failure")
PASSED = ("success", "skipped", "neutral")
SHA = re.compile(r"[0-9a-f]{40}")


def _read(path: str) -> Any:
    value = hzlib.ghj("api", f"repos/{hzlib.CORE}/{path}", default=None)
    if value is None:
        raise ValueError(f"{path} unreadable")
    return value


def _not_acquired(job: dict[str, Any]) -> bool:
    if job.get("conclusion") not in ("failure", "cancelled") or job.get("steps") != []:
        return False
    rows = candidate_capacity.annotations(job, api=_read)
    failures = [row.get("message") for row in rows if row.get("annotation_level") == "failure"]
    return bool(failures) and all(message == candidate_capacity.NOT_ACQUIRED for message in failures)


def never_acquired_jobs(q: Any, run_id: int, attempt: int, sha: str) -> list[str]:
    """The names of the jobs that did not pass, when every one of them was never acquired; [] otherwise."""
    jobs = q.attempt_jobs(run_id, attempt)
    if not jobs or any(job.get("status") != "completed" or job.get("head_sha") != sha for job in jobs):
        return []
    aggregate = core_facts.aggregate()
    failed = [job for job in jobs if job["name"] != aggregate and job.get("conclusion") not in PASSED]
    return [str(job["name"]) for job in failed] if failed and all(_not_acquired(job) for job in failed) else []


def request(q: Any, run_id: int, sha: str, what: str, guard: Callable[[], str] = lambda: "") -> bool:
    """Send one rerun of RUN_ID when it qualifies. True while a rerun of this run is sent and its result is not in."""
    records = q.load().get(STATE, {})
    record = records.get(str(run_id), {"attempts": [], "at": 0})
    attempts = record["attempts"]
    recent = bool(attempts) and time.time() - record["at"] < SETTLE_SECONDS
    run = _read(f"actions/runs/{run_id}")
    if run.get("id") != run_id or run.get("head_sha") != sha or type(run.get("run_attempt")) is not int:
        return False
    if run.get("status") != "completed":
        return recent
    attempt = run["run_attempt"]
    if attempt in attempts:
        return recent
    if len(attempts) >= LIMIT or run.get("conclusion") not in RED:
        return False
    names = never_acquired_jobs(q, run_id, attempt, sha)
    if not names or guard():
        return False
    q.update(**{STATE: {**records, str(run_id): {"attempts": [*attempts, attempt], "sha": sha, "at": int(time.time())}}})
    code, _ = hzlib.gh("run", "rerun", str(run_id), "--failed", "-R", hzlib.CORE)
    outcome = "requested" if code == 0 else f"request outcome uncertain (exit {code}), not sent again"
    line = (f"unacquired-rerun {len(attempts) + 1}/{LIMIT}: {what} run {run_id} at {sha[:8]}, never acquired: "
            f"{', '.join(names)}; {outcome}")
    q.log(line)
    hzlib.note(f"sm queue: {line}")
    return True


def main_runs(q: Any) -> None:
    """Main's newest completed push run and macOS-lane run, when red and no newer run of the same kind is unfinished
    (a rerun would compete with it)."""
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", core_facts.ci_file(), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt", default=None)
    if not isinstance(rows, list) or not rows or not all(q.valid_main_run(row) for row in rows):
        return
    for stream in main_lanes.split_runs(rows):
        if stream and stream[0]["status"] == "completed" and stream[0]["conclusion"] in RED:
            request(q, stream[0]["databaseId"], stream[0]["headSha"], "main", q.release_active)


def pr_run(q: Any, item: dict[str, Any]) -> int:
    """The CI run of ITEM's pinned and still current head, when a rerun of it is under way; 0 otherwise. A release PR is left alone:
    the release judges its first attempt itself."""
    head = item.get("reviewed_head") or item.get("guarded_head")
    if item.get("repo") != hzlib.CORE or not isinstance(head, str) or not SHA.fullmatch(head):
        return 0
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", core_facts.ci_file(), "--commit", head, "-L", "20",
                     "--json", "databaseId,headSha,event,status,conclusion", default=None)
    if not isinstance(rows, list):
        return 0
    runs = [row for row in rows if row.get("event") == "pull_request" and row.get("headSha") == head]
    if not runs:
        return 0
    newest = max(runs, key=lambda row: row["databaseId"])
    run_id = int(newest["databaseId"])
    if newest.get("conclusion") not in RED and str(run_id) not in q.load().get(STATE, {}):
        return 0
    view = hzlib.ghj("pr", "view", item["pr"], "-R", hzlib.CORE, "--json", "state,headRefOid,headRefName", default=None)
    if not isinstance(view, dict) or view.get("state") != "OPEN" or view.get("headRefOid") != head:
        return 0
    branch = view.get("headRefName")
    if not isinstance(branch, str) or branch.startswith("release/"):
        return 0
    return run_id if request(q, run_id, head, f"#{item['pr']}") else 0


def holds(q: Any, item: dict[str, Any], bad: list[dict[str, Any]]) -> bool:
    """ITEM's failed checks BAD all stem from a run that is being rerun: wait instead of `needs work`."""
    try:
        run_id = pr_run(q, item)
        if not run_id:
            return False
        posted = core_facts.api_checks()  # judged again after the rerun
        return all(f"/runs/{run_id}/" in str(check.get("detailsUrl") or "") or check.get("name") in posted for check in bad)
    except Exception as error:  # noqa: BLE001 - unreadable evidence keeps the ordinary verdict
        q.log(f"{item.get('key')}: unacquired-rerun check failed: {error!r}")
        return False


def tick(q: Any) -> None:
    """Main, then every queued Core PR. A failure of one never stops the others."""
    try:
        main_runs(q)
    except Exception as error:  # noqa: BLE001 - unreadable evidence reruns nothing and never stops merges
        q.log(f"unacquired-rerun of main failed: {error!r}")
    for item in q.load()["items"]:
        if item["status"] != "queued":
            continue
        try:
            pr_run(q, item)
        except Exception as error:  # noqa: BLE001 - one unreadable PR must not stop the others
            q.log(f"{item['key']}: unacquired-rerun failed: {error!r}")
