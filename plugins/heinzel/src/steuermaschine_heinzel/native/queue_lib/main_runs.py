"""Main's CI runs at one exact commit, read from GitHub: the complete inventory, bound to the push run that proves it."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Callable
from datetime import datetime

from steuermaschine.github.logs import api_words

from . import core_policy, hzlib, wire
from . import release_candidate as rc


def require(condition, reason):
    if not condition:
        raise rc.CandidateError(reason)


def get(path: str):
    value = hzlib.ghj("api", f"repos/{hzlib.CORE}/{path}", default=None)
    require(value is not None, "GitHub evidence unavailable")
    return value


def download(path: str, limit: int) -> bytes:
    """Bound binary output while gh follows the authenticated artifact redirect."""
    with tempfile.TemporaryFile() as output:
        process = wire.run(
            ["gh", *api_words(f"repos/{hzlib.CORE}/{path}")],
            stdout=output,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
        require(
            process.returncode == 0 and output.tell() <= limit,
            "the download is unavailable or oversized",
        )
        output.seek(0)
        return output.read(limit + 1)


def main_ci_inventory(api: Callable, head: str) -> dict:
    """Read the complete canonical CI run inventory for an exact main SHA."""
    policy = core_policy.at_commit_api(api, head)
    data = api(f"{policy.workflow_runs}?branch=main&head_sha={head}&per_page=100")
    require(isinstance(data, dict), "invalid actual-main CI response")
    rows = data.get("workflow_runs")
    require(
        isinstance(rows, list)
        and type(data.get("total_count")) is int
        and 0 < len(rows) == data["total_count"] <= 100,
        "incomplete actual-main CI run inventory",
    )
    runs = {}
    seen = set()
    for row in rows:
        require(isinstance(row, dict), "invalid actual-main CI run")
        identifier, event = row.get("id"), row.get("event")
        repository, source = row.get("repository"), row.get("head_repository")
        require(
            type(identifier) is int and identifier > 0 and identifier not in seen
            and row.get("head_sha") == head and row.get("head_branch") == "main"
            and row.get("path") == policy.workflow
            and isinstance(repository, dict) and repository.get("full_name") == rc.REPOSITORY,
            "mismatched actual-main CI run identity",
        )
        seen.add(identifier)
        if event == "pull_request":
            continue  # A PR can have a source branch called main.
        workflow, attempt = row.get("workflow_id"), row.get("run_attempt")
        status, conclusion, created = row.get("status"), row.get("conclusion"), row.get("created_at")
        require(
            event in ("push", "schedule", "workflow_dispatch")
            and isinstance(source, dict) and source.get("full_name") == rc.REPOSITORY
            and type(workflow) is int and workflow > 0 and type(attempt) is int and attempt > 0
            and status in ("completed", "queued", "in_progress", "waiting", "requested", "pending")
            and (isinstance(conclusion, str) if status == "completed" else conclusion is None)
            and isinstance(created, str),
            "invalid actual-main CI run metadata",
        )
        created_at = datetime.fromisoformat(created)
        require(created_at.utcoffset() is not None, "actual-main CI run timestamp has no timezone")
        runs[identifier] = (workflow, event, attempt, status, conclusion, created_at)
    return runs


def actual_main_ci(api: Callable, head: str, push_id: int) -> dict:
    """Bind the actual-main CI runs across events to the canonical push proof."""
    runs = main_ci_inventory(api, head)
    require(push_id in runs, "canonical push absent from actual-main CI")
    workflow, event, attempt, status, conclusion, push_created = runs[push_id]
    require(
        (event, attempt, status, conclusion) == ("push", 1, "completed", "success")
        and all(run[0] == workflow for run in runs.values()),
        "actual-main CI disagrees with the canonical push",
    )
    for identifier, (_, event, _, status, conclusion, run_created) in runs.items():
        require(
            run_created < push_created or (status, conclusion) == ("completed", "success"),
            f"actual-main CI run {identifier} ({event}) at or after the canonical push is {conclusion or status}",
        )
    return runs
