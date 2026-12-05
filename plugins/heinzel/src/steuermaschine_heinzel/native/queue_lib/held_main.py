"""One rerun of main's failed jobs when that red run holds a queued Core PR whose checks are green.

Main's newest completed push run and macOS-lane run are looked at. A run is rerun once, only on its first attempt and only
for `failure` or `timed_out`, never while a release is active, never when a focused job did not pass (Core accepts their
first attempt only) and never behind a newer run of its kind. The request is recorded in the queue state BEFORE it is
sent, and the log names each failed job with its failing tests. Whether a green second attempt lifts the hold is decided
by the existing red-main rules, which are unchanged.

`q` is the queue module (state, log, readers).
"""

from __future__ import annotations

import time
from typing import Any

from . import core_facts, hzlib, main_lanes

STATE = "held_main_reruns"
HELD = "not armed: main's latest run is not green"
RED = ("failure", "timed_out")
PASSED = ("success", "skipped", "neutral")
SHOWN = 3  # failing tests named per job


def red_runs(q: Any) -> list[dict[str, Any]]:
    """Main's newest push run and newest macOS-lane run, each only when it completed red."""
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", core_facts.ci_file(), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt", default=None)
    if not isinstance(rows, list) or not rows or not all(q.valid_main_run(row) for row in rows):
        return []
    return [stream[0] for stream in main_lanes.split_runs(rows)
            if stream and stream[0]["status"] == "completed" and stream[0]["conclusion"] in RED]


def _green(item: dict[str, Any]) -> bool:
    view = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "state,headRefOid,statusCheckRollup", default=None)
    if not isinstance(view, dict) or view.get("state") != "OPEN" or view.get("headRefOid") != item.get("guarded_head", item.get("reviewed_head")):
        return False
    advisory = hzlib.advisory_checks(item["repo"])
    rollup = [c for c in hzlib.latest_checks(view.get("statusCheckRollup") or []) if not hzlib.non_blocking(c.get("name"), advisory)]
    return bool(rollup) and all(c.get("status") == "COMPLETED" and str(c.get("conclusion")).lower() in PASSED for c in rollup)


def rerun(q: Any, run: dict[str, Any], held: str) -> bool:
    """Send the one rerun of RUN when it qualifies; HELD names the PRs it holds."""
    run_id, key = run["databaseId"], str(run["databaseId"])
    records = q.load().get(STATE, {})
    if run.get("attempt") != 1 or key in records or key in q.load().get("main_reruns", {}):
        return False
    jobs = q.attempt_jobs(run_id, 1)
    if not jobs or any(job.get("status") != "completed" or job.get("head_sha") != run["headSha"] for job in jobs):
        return False
    aggregate = core_facts.aggregate()
    failed = [job for job in jobs if job["name"] != aggregate and job.get("conclusion") not in PASSED]
    if not failed or q.rerun_refusing_jobs(failed, {}):
        return False
    named = "; ".join(f"{job['name']} [{', '.join(q.failed_tests(job)[:SHOWN]) or 'no failing test in the log'}]" for job in failed)
    q.update(**{STATE: {**records, key: {"sha": run["headSha"], "at": int(time.time()), "jobs": named}}})
    code, _ = hzlib.gh("run", "rerun", key, "--failed", "-R", hzlib.CORE)
    outcome = "requested" if code == 0 else f"request outcome uncertain (exit {code}), not sent again"
    line = f"held-main-rerun: main run {run_id} at {run['headSha'][:8]} holds green {held}; failed: {named}; {outcome}"
    q.log(line)
    hzlib.note(f"sm queue: {line}")
    return True


def tick(q: Any) -> None:
    held = [i for i in q.load()["items"]
            if i.get("status") == "queued" and i.get("repo") == hzlib.CORE and str(i.get("detail") or "").startswith(HELD)]
    green = [f"#{i['pr']}" for i in held if _green(i)]
    if not green or q.release_active():
        return
    for run in red_runs(q):
        rerun(q, run, ", ".join(green))
