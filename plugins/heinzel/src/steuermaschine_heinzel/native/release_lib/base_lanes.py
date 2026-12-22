"""The release PR's base: main's Linux push and macOS lane must be green on it before the release merges.

A Core release candidate runs no macOS E2E. Core's publish admission (scripts/release_latest.py, main_gate) binds the
candidate to main's green Linux and macOS lanes on exactly the release's parent, the latest of up to three attempts. A
merge before that would tag a release whose signing then refuses, so the runner waits here and stops on a red lane.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from ..queue_lib import core_facts, main_lanes

MAX_ATTEMPTS = 3  # as Core's scripts/release_candidate.py: the original attempt and two reruns of failed jobs
SHA = re.compile(r"[0-9a-f]{40}")


class Red(Exception):
    """A lane on the base ended without success, or the evidence is ambiguous: the release must not merge."""


def verdict(base: str, rows: Any) -> str | None:
    """None when both lanes are green on `base`, else what is still missing (wait).

    Raises:
        Red: A lane failed, ran more than MAX_ATTEMPTS attempts, or is ambiguous.
    """
    if not SHA.fullmatch(base) or not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise Red(f"cannot read main's CI runs on the release base {base[:9]}")
    push, lane = main_lanes.split_runs(rows)
    push = [r for r in push if r.get("event") == "push" and r.get("headSha") == base]
    lane = [r for r in lane if r.get("headSha") == base]
    for name, found in (("Linux push", push), ("macOS lane", lane)):
        if not found:
            return f"main's {name} on the release base {base[:9]} has not started"
        if len(found) != 1:
            raise Red(f"main's {name} on the release base {base[:9]} is ambiguous ({len(found)} runs)")
        row = found[0]
        run, attempt = row.get("databaseId"), row.get("attempt")
        if row.get("status") != "completed":
            return f"main's {name} {run} on the release base {base[:9]} is {row.get('status')}"
        if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
            raise Red(f"main's {name} {run} on the release base {base[:9]} is on attempt {attempt}, over {MAX_ATTEMPTS}")
        if row.get("conclusion") != "success":
            again = f"; rerun its failed jobs: gh run rerun {run} --failed" if attempt < MAX_ATTEMPTS else ""
            raise Red(f"main's {name} {run} on the release base {base[:9]} ended {row.get('conclusion')}{again}")
    return None


def base_of(head: str, read: Callable[[str], Any]) -> str:
    """The one parent of the release commit: the main commit the candidate ran on.

    Raises:
        Red: The release commit has not exactly one parent.
    """
    commit = read(f"commits/{head}") if SHA.fullmatch(head or "") else None
    parents = [p.get("sha") for p in (commit or {}).get("parents", []) if isinstance(p, dict)]
    if len(parents) != 1 or not SHA.fullmatch(str(parents[0])):
        raise Red(f"the release commit {str(head)[:9]} has not exactly one parent")
    return str(parents[0])


def rows(base: str, api: Callable[[str], Any]) -> list[dict[str, Any]]:
    """Main's CI runs on `base` from the REST listing, in `gh run list`'s field names.

    Raises:
        Red: The listing is unreadable or truncated.
    """
    if not SHA.fullmatch(base or ""):
        raise Red(f"no valid release base {str(base)[:9]}")
    data = api(f"actions/workflows/{core_facts.ci_file()}/runs?head_sha={base}&per_page=100")
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list) or data.get("total_count") != len(runs) or not all(isinstance(r, dict) for r in runs):
        raise Red(f"cannot read main's CI runs on the release base {base[:9]}")
    return [{"databaseId": r.get("id"), "event": r.get("event"), "displayTitle": r.get("display_title"),
             "headSha": r.get("head_sha"), "status": r.get("status"), "conclusion": r.get("conclusion"),
             "attempt": r.get("run_attempt"), "createdAt": r.get("created_at")} for r in runs if r.get("head_branch") == "main"]


def check(base: str, api: Callable[[str], Any]) -> str | None:
    """verdict() of main's runs on `base`, read through `api` (a REST reader of the Core repository).

    Raises:
        Red: As verdict() and rows().
    """
    return verdict(base, rows(base, api))
