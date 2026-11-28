"""Merge-only proof when a later scheduled rerun shadows original main CI."""

from __future__ import annotations

from collections.abc import Callable
from subprocess import SubprocessError
from typing import Any

from . import core_policy, main_capacity, main_checkpoint, main_lanes
from .release_candidate import CandidateError, require, valid_sha

MAX_SCHEDULE_ATTEMPTS = 4
GREEN = {"success", "skipped", "neutral"}
ORIGINAL_GREEN = (1, "completed", "success")


def outcomes(read_jobs: Callable[[int, int], Any], run: int, attempt: int, head: str) -> dict[str, dict[str, Any]]:
    """The job reader already checks the server's total count against the returned page."""
    jobs = read_jobs(run, attempt)
    require(jobs, "missing exact job inventory")
    result = {}
    ids = set()
    for job in jobs:
        name, identifier = job["name"], job.get("id")
        require(
            name not in result and type(identifier) is int and identifier > 0 and identifier not in ids
            and type(job.get("run_id")) is int and job["run_id"] == run
            and type(job.get("run_attempt")) is int and job["run_attempt"] == attempt
            and job.get("head_sha") == head and job.get("status") == "completed"
            and isinstance(job.get("conclusion"), str),
            "ambiguous or incomplete exact job identity",
        )
        result[name] = job
        ids.add(identifier)
    return result


def successes(jobs: dict[str, dict[str, Any]]) -> set[str]:
    require(all(job["conclusion"] in GREEN for job in jobs.values()), "non-green job in main proof")
    return {name for name, job in jobs.items() if job["conclusion"] == "success"}


def recovered_schedule(jobs: dict[str, dict[str, Any]], final: dict[str, dict[str, Any]], aggregate: str, mac_success: set[str]) -> set[str]:
    """Only an aggregate failure caused by jobs that never received a runner may be shadowed."""
    require(jobs.keys() == final.keys(), "scheduled rerun job inventory changed")
    cancelled = set()
    for name, job in jobs.items():
        if name == aggregate or job["conclusion"] == final[name]["conclusion"]:
            continue
        runner = job.get("runner_id")
        require(
            name in mac_success and main_lanes.is_macos_cell(name)
            and final[name]["conclusion"] == "success" and job["conclusion"] == "cancelled"
            and "runner_id" in job and (runner is None or type(runner) is int and runner == 0)
            and "runner_name" in job and job["runner_name"] in (None, "")
            and job.get("steps") == [],
            "later scheduled run contains an executed, missing or unexplained job outcome",
        )
        cancelled.add(name)
    require(jobs[aggregate]["conclusion"] == ("failure" if cancelled else "success"),
            "scheduled aggregate does not match the capacity-only outcome")
    return cancelled


def after_capacity_rerun(pin: dict[str, Any], schedule: dict[str, Any], observations: list[dict[str, Any]],
                         read_jobs: Callable[[int, int], Any], compare: Callable[[str, str], Any],
                         api: Callable[..., Any] = main_checkpoint.get,
                         read_log: Callable[..., Any] = main_capacity.read_aggregate_log) -> bool:
    """Accept one bounded scheduled-run history over an exact first-attempt main pair.

    No state or release proof is written. The original pin's failed job names
    must still have successful exact-tip witnesses. A retired or renamed job
    needs another reviewed recovery route.
    """
    try:
        head, old_head = schedule["headSha"], pin["headSha"]
        attempt, schedule_id = schedule["attempt"], schedule["databaseId"]
        require(
            valid_sha(head) and valid_sha(old_head) and head != old_head
            and type(attempt) is int and 2 <= attempt <= MAX_SCHEDULE_ATTEMPTS
            and type(pin.get("databaseId")) is int and pin["databaseId"] > 0
            and type(pin.get("attempt")) is int and pin["attempt"] > 0
            and pin.get("status") == "completed" and pin.get("conclusion") == "failure",
            "unbound original failure or scheduled rerun",
        )
        require(api("git/ref/heads/main")["object"]["sha"] == head, "main moved")
        # The recent listing detects competing observations on other heads. The
        # head-scoped snapshot below then proves completeness, event and exact tip.
        newest, mac, push = observations[:3]
        require(
            newest == schedule and main_lanes.is_macos_lane(mac) and push.get("event") == "push"
            and all(row["headSha"] == head and (row.get("attempt"), row["status"], row["conclusion"]) == ORIGINAL_GREEN
                    for row in (push, mac)),
            "missing or competing main lane observations",
        )
        push_id, mac_id = push["databaseId"], mac["databaseId"]
        snapshot = main_checkpoint.actual_main_ci(api, head, push_id)
        require(
            set(snapshot) == {push_id, mac_id, schedule_id}
            and snapshot[mac_id][1:5] == ("workflow_dispatch", *ORIGINAL_GREEN)
            and snapshot[schedule_id][1:5] == ("schedule", attempt, "completed", "success")
            and snapshot[push_id][-1] <= snapshot[mac_id][-1] < snapshot[schedule_id][-1],
            "incomplete or ambiguous current-main workflow history",
        )
        require(compare(old_head, head) == "ahead", "main does not descend from the original failure")
        policy = core_policy.at_commit_api(api, head)
        mac_required = {name for name in policy.test_jobs if main_lanes.is_macos_cell(name)}
        linux_required = policy.test_jobs - mac_required
        linux_jobs = outcomes(read_jobs, push_id, 1, head)
        mac_jobs = outcomes(read_jobs, mac_id, 1, head)
        linux_success, mac_success = successes(linux_jobs), successes(mac_jobs)
        require(
            linux_required and mac_required
            and {policy.aggregate, main_lanes.DISPATCH_JOB, *linux_required} <= linux_success
            and {policy.aggregate, *mac_required} <= mac_success,
            "first-attempt pair is missing required successes",
        )

        old_policy = core_policy.at_commit_api(api, old_head)
        old_jobs = outcomes(read_jobs, pin["databaseId"], pin["attempt"], old_head)
        failed = {name for name, job in old_jobs.items() if job["conclusion"] not in GREEN}
        require(
            old_policy.aggregate in failed and old_jobs[old_policy.aggregate]["conclusion"] == "failure"
            and bool(failed - {old_policy.aggregate})
            and failed - {old_policy.aggregate} <= linux_success | mac_success,
            "a failed job from the original pin has no exact-tip success",
        )
        final = outcomes(read_jobs, schedule_id, attempt, head)
        require({policy.aggregate, *policy.test_jobs} <= successes(final), "scheduled rerun lacks required successes")
        dependency = None
        for prior in range(1, attempt):
            jobs = outcomes(read_jobs, schedule_id, prior, head)
            cancelled = recovered_schedule(jobs, final, policy.aggregate, mac_success)
            if cancelled:
                if dependency is None:
                    dependency = main_capacity.dependency_check(api, policy, head)
                main_capacity.check_aggregate(jobs[policy.aggregate], dependency, cancelled, read_log)
        return (
            main_checkpoint.actual_main_ci(api, head, push_id) == snapshot
            and api("git/ref/heads/main")["object"]["sha"] == head
        )
    except (CandidateError, AttributeError, KeyError, OSError, SubprocessError, TypeError, ValueError):
        return False
