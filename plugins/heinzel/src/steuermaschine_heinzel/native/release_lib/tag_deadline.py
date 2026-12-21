"""The deadline of the tag run after a release PR merges (RCA 2026-12-21, section 3, fix 3).

On 21 Dec 2026 the release drive waited for the tag of 0.9.99rc19 for hours: the Release tag run on its merge had ended
`startup_failure` after two seconds and the tag step polls only for the tag. Now, while the drive waits at `tag`:
- the merge commit's Release tag run must have started (queued, in progress or done) within DEADLINE_SECONDS of the
  merge; else the drive stops (exit 1) with the next command;
- a Release tag run of the merge that ended without success (startup_failure, failure, ...) stops it at once, with the
  run's conclusion and URL, unless another run of the merge is still going or passed.
The recovery named in both texts is `sm release resume VERSION --replace-tag --reason R` (a fresh notes-only candidate on
the fixed main is merged and tagged); a Release tag dispatch for the past merge is never advised.
Reads: the release PR's merge (once) and the release-tag.yml runs of the merge commit, at most every READ_EVERY seconds.

Review unit: this file.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from ..queue_lib import hzlib

WORKFLOW = "release-tag.yml"
DEADLINE_SECONDS = 180
READ_EVERY = 20.0
GOING = ("queued", "in_progress", "waiting", "requested", "pending")


class TagRunFailed(Exception):
    """The tag will not come: the text names the run (or its absence) and the next command."""


def epoch(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def recovery(version: str) -> str:
    return f"sm release resume {version or 'VERSION'} --replace-tag --reason REASON"


def judge(sha: str, merged_at: float, runs: list[dict[str, Any]], now: float, version: str = "") -> str:
    """'' while the tag may still come; else why it will not (with the next command). Pure."""
    mine = [r for r in runs if r.get("head_sha") == sha]
    if any(r.get("status") in GOING or r.get("conclusion") == "success" for r in mine):
        return ""
    ended = sorted((r for r in mine if r.get("status") == "completed"), key=lambda r: int(r.get("id") or 0), reverse=True)
    if ended:
        run = ended[0]
        return (f"Release tag run {run.get('id')} of the release merge {sha[:12]} ended {run.get('conclusion')} "
                f"({run.get('html_url')}): the tag will not come. Next: sm why {run.get('id')}; fix Release tag on main, then "
                f"{recovery(version)}")
    waited = now - merged_at
    if waited < DEADLINE_SECONDS:
        return ""
    return (f"no Release tag run started for the release merge {sha[:12]} within {DEADLINE_SECONDS // 60} min of the merge "
            f"({int(waited)} s ago): the tag will not come by itself. Next: sm why main; fix Release tag on main; once this merge's "
            f"Release tag run has ended without success: {recovery(version)}. If no run ever appears for the merge, sm has no route "
            "(the recovery needs that one ended run): an owner decision")


def merge_of(repo: str, number: int) -> tuple[str, float] | None:
    """(merge commit, merge time) of a merged PR; None while unreadable or not merged."""
    found = hzlib.ghj("pr", "view", str(number), "-R", repo, "--json", "state,mergedAt,mergeCommit", default=None)
    if not isinstance(found, dict) or found.get("state") != "MERGED":
        return None
    sha, at = str((found.get("mergeCommit") or {}).get("oid") or ""), epoch(str(found.get("mergedAt") or ""))
    return (sha, at) if sha and at is not None else None


def runs_of(repo: str, sha: str) -> list[dict[str, Any]] | None:
    listing = hzlib.ghj("api", f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?head_sha={sha}&per_page=20", default=None)
    rows = listing.get("workflow_runs") if isinstance(listing, dict) else None
    return rows if isinstance(rows, list) else None


class Watch:
    """The check of the drive's `tag` step for one release PR (called on every poll, reads rationed)."""

    def __init__(self, repo: str, pr: Any, clock: Any = time.time, version: str = "") -> None:
        self.repo, self.pr, self.clock, self.version = repo, pr, clock, version
        self.merge: tuple[str, float] | None = None
        self.read_at = 0.0

    def __call__(self) -> None:
        now = self.clock()
        if now - self.read_at < READ_EVERY:
            return
        self.read_at = now
        number = self.pr() if callable(self.pr) else self.pr
        if self.merge is None and number:
            self.merge = merge_of(self.repo, int(number))
        if self.merge is None:
            return  # not readable yet: the step's own timeout still holds
        sha, merged_at = self.merge
        rows = runs_of(self.repo, sha)
        if rows is None:
            return  # an unreadable list proves nothing either way
        why = judge(sha, merged_at, rows, now, self.version)
        if why:
            raise TagRunFailed(why)
