# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Bind one full release-candidate CI run to its exact source tree and complete first-attempt job inventory.

A final always shows the full inventory. A release candidate (rc) whose diff to its base stays inside the release
files may show Core's focused inventory (`focused_jobs` of its policy) instead, admitted only when the base's own
Linux push run and macOS lane ran the policy's focused base jobs with success and the diff is the bump by content, the
same rule as Core's (the policy carries the job lists and the scope). Any doubt keeps the full inventory required.
"""

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from .core_policy import Policy

REPOSITORY = "helmut-hoffer-von-ankershoffen/heinzel"
ARTIFACT = "release-candidate-source"
PROOF_FILE = "release-candidate.json"
# [0-9], not \d: \d matches any Unicode digit; ASCII-only like Core scripts/release_candidate.py
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:rc[1-9][0-9]*)?")  # NOSONAR
"""A release PR's version: the final X.Y.Z or its release candidate X.Y.ZrcN (N from 1, no leading zero), as Core's."""
RC_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)rc[1-9][0-9]*")  # NOSONAR
"""A release candidate's version X.Y.ZrcN: the only kind that may show the focused inventory (Core's RC_VERSION)."""
RELEASE_FILES = frozenset({"CHANGELOG.md", "agent-skills/.claude-plugin/plugin.json", "copier.yml", "pyproject.toml",
                           "scripts/acceptance/run_acceptance.py", "uv.lock"})
"""Every file a release commit may change."""
RELEASE_BUMP = frozenset({"pyproject.toml", "uv.lock"})
"""The version and the lock: every release diff changes both (Core's RELEASE_BUMP)."""
MAX_COMPARE_FILES = 300  # GitHub lists at most 300 files of a comparison: a full list is shorter
SHA = re.compile(r"[0-9a-f]{40}")
MAX_JOBS = 1000
MAX_PROOF = 64 * 1024


class CandidateError(ValueError):
    """Candidate evidence is incomplete, changed or outside the reviewed release contract."""


def require(condition: object, message: str) -> None:
    """Refuse unknown evidence instead of inferring a successful test execution.

    Raises:
        CandidateError: The supplied evidence does not satisfy the contract.
    """
    if not condition:
        raise CandidateError(message)


@dataclass(frozen=True, slots=True)
class ExpectedCandidate:
    """The coordinator's exact run, open PR and reviewed source head to verify."""

    run_id: int
    pr_number: int
    head: str
    tree: str


def valid_sha(value: object) -> bool:
    """Recognize a complete immutable Git identity at an untyped API boundary."""
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def release_version(event: str, repository: str, ref: str, payload: dict[str, Any]) -> str | None:
    """Select full CI only for canonical release branches in the owner repository; this grants no merge authority."""
    if repository != REPOSITORY:
        return None
    if event == "pull_request":
        pr = payload.get("pull_request", {})
        if (
            pr.get("head", {}).get("repo", {}).get("full_name") != REPOSITORY
            or pr.get("base", {}).get("repo", {}).get("full_name") != REPOSITORY
            or pr.get("base", {}).get("ref") != "main"
        ):
            return None
        ref = pr.get("head", {}).get("ref", "")
    elif event != "workflow_dispatch":
        return None
    version = ref.removeprefix("release/v") if ref.startswith("release/v") else ""
    if not VERSION.fullmatch(version):
        return None
    if event == "pull_request" and payload["pull_request"].get("title") != f"chore(release): v{version}":
        return None
    return version


@dataclass(frozen=True, slots=True)
class Focus:
    """What admits an rc's focused inventory: its diff to its base and main's lanes on that base."""

    files: dict[str, str] | None  # path -> GitHub compare status; None when the diff is unreadable
    base: str | None  # None when main's Linux push run and macOS lane ran Core's focused base jobs; else why not
    content: str | None = "the release content was not read"  # None when the diff is the version bump by content
    scope: frozenset[str] = frozenset()  # the policy's focused_scope: the files the diff may touch


def release_files_only(files: object, scope: frozenset[str]) -> bool:
    """Whether a diff (path -> status) is the release bump alone: files of Core's focused scope modified in place, version
    and lock among them (Core's release_files_only). The scope never reaches beyond sm's own release files."""
    return (
        isinstance(files, dict)
        and bool(files)
        and all(status == "modified" for status in files.values())
        and bool(scope)
        and set(files) <= scope & RELEASE_FILES
        and set(files) >= RELEASE_BUMP
    )


def release_diff(get: Callable[[str], Any], base: str, head: str) -> dict[str, str] | None:
    """Path -> status of `head` against `base` from GitHub's compare; None when unreadable, truncated or not ahead."""
    if not (valid_sha(base) and valid_sha(head)):
        return None
    try:
        data = get(f"compare/{base}...{head}")
    except Exception:  # noqa: BLE001 - any read failure keeps the full inventory required, never fails open
        return None
    if not (
        isinstance(data, dict)
        and data.get("status") == "ahead"
        and data.get("behind_by") == 0
        and isinstance(data.get("files"), list)
        and 0 < len(data["files"]) < MAX_COMPARE_FILES
        and all(isinstance(row, dict) and isinstance(row.get("filename"), str) for row in data["files"])
    ):
        return None
    return {row["filename"]: str(row.get("status")) for row in data["files"]}


def missing_workload(jobs: list[dict[str, Any]], names: frozenset[str], what: str) -> str | None:
    """Why `jobs` (one run's latest attempt) did not run every name of `names` to completed success; None when all did."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for job in jobs:
        by_name.setdefault(str(job.get("name")), []).append(job)
    short = sorted(
        n for n in names
        if not by_name.get(n) or not all(j.get("status") == "completed" and j.get("conclusion") == "success" for j in by_name[n])
    )
    if short:
        return f"{what} did not run the full workload with success ({len(short)} jobs, e.g. {short[:3]})"
    return None


RED = ("failure", "timed_out", "startup_failure")


def base_runs(get: Callable[[str], Any], base: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Main's green Linux push run and macOS lane on `base`, from one read of its CI runs, when no run of main there is red.

    Any event counts: a daily or dispatched full run can fail in a job neither the candidate nor the base's own two runs
    ran. One being rerun counts as red until it ends. A cancelled one is red when a job of it failed or timed out; a cancelled macOS lane is main_lanes.split_runs's.

    Raises:
        Exception: A run is red, one of the two is missing or not green, or the runs cannot be read (CandidateError, Red).
    """
    from ..release_lib import base_lanes  # release_lib imports queue_lib: a module-level import would be a cycle
    from . import main_lanes

    rows = base_lanes.rows(base, get)
    waiting = base_lanes.verdict(base, rows)
    require(waiting is None, str(waiting))
    for row in rows:
        ended, attempt = row.get("conclusion"), row.get("attempt")
        require(row.get("status") == "completed" or attempt == 1,  # its earlier attempt ended red or cancelled
                f"main's {row.get('event')} run {row.get('databaseId')} on the release base {base[:9]} is being rerun (attempt {attempt})")
        if ended == "cancelled" and not main_lanes.is_macos_lane(row):
            require(type(row.get("databaseId")) is int and type(attempt) is int, "a cancelled run on the release base cannot be read")
            if any(job.get("conclusion") in RED for job in job_inventory(get, row["databaseId"], attempt)):
                ended = "cancelled after a failed job"
        require(ended not in (*RED, "cancelled after a failed job"),
                f"main's {row.get('event')} run {row.get('databaseId')} on the release base {base[:9]} ended {ended}")
    push, lane = main_lanes.split_runs(rows)
    push = [r for r in push if r.get("event") == "push" and r.get("headSha") == base]
    lane = [r for r in lane if r.get("headSha") == base]
    require(len(push) == 1 and len(lane) == 1, "the deciding runs on the release base are not unique")
    return push[0], lane[0]


def base_tested(get: Callable[[str], Any], base: str, policy: Policy | None = None) -> str | None:
    """None when main's Linux push run and macOS lane on `base` itself ran Core's focused base jobs with success; else why.

    base_runs only means the two runs ended green and no other run there red (jobs skipped count): a docs-only base's push run is green with
    every test job skipped. So the jobs of the deciding runs are read too, by name: every name of the policy's
    `focused_base_push_jobs` in the push run and of `focused_base_macos_jobs` in the macOS lane needs completed success,
    exactly Core's `focused_base`. Nothing beneath the base is read: its own runs tested its whole tree. Anything
    unreadable, and a policy without the base lists, refuses.
    """
    try:
        push, lane = base_runs(get, base)
        require(policy is not None and policy.focused_base, "the policy names no focused base jobs")
        wanted = policy.focused_base  # type: ignore[union-attr]
        for what, row, names in (("main's Linux push run", push, wanted["push"]), ("main's macOS lane", lane, wanted["macos"])):
            require(type(row.get("databaseId")) is int and type(row.get("attempt")) is int, f"cannot read {what}")
            why = missing_workload(job_inventory(get, row["databaseId"], row["attempt"]), names, what)
            if why is not None:
                return why
        return None
    except Exception as error:  # noqa: BLE001 - red, ambiguous or unreadable: the full inventory stays required
        return str(error) or type(error).__name__


ACCEPTANCE = "scripts/acceptance/run_acceptance.py"
BUMP_LINES = {
    "pyproject.toml": r'(?:version|current_version) = "{v}"',
    "uv.lock": r'version = "{v}"',
    "agent-skills/.claude-plugin/plugin.json": r'\s*"version": "{v}",?',
}
"""Per versioned release file, the only line form a bump may change (Core's BUMP_LINES)."""
LOCK_PROJECT = 'name = "heinzel"'
"""The project's own entry in uv.lock: its version line follows this line; no other package's version may move."""
PROJECT_VERSION = re.compile(r'^version = "([^"\n]+)"$', re.MULTILINE)
ACCEPTANCE_ENTRY = re.compile(r'(\s*)"([^"]+)": (.+)')


def bump_only(path: str, before: str, after: str, old: str, new: str) -> bool:
    """Whether one release file changed by the version bump alone, from `old` to `new` (Core's bump_only, literally).

    CHANGELOG.md may change freely; a versioned file only on its version lines (BUMP_LINES; in uv.lock only the
    project's own entry); run_acceptance.py by exactly one added mapping line for `new`, shaped like the line above it.
    Lines split on "\\n" alone, so a carriage return or a dropped final newline is a change.
    """
    if path == "CHANGELOG.md":
        return True
    lines, changed = before.split("\n"), after.split("\n")
    if path == ACCEPTANCE:
        index = next((i for i, (a, b) in enumerate(zip(lines, changed, strict=False)) if a != b), len(lines))
        if len(changed) != len(lines) + 1 or index == 0 or changed[:index] + changed[index + 1 :] != lines:
            return False
        above, added = ACCEPTANCE_ENTRY.fullmatch(changed[index - 1]), ACCEPTANCE_ENTRY.fullmatch(changed[index])
        return bool(above and added and added[2] == new and (added[1], added[3]) == (above[1], above[3]))
    pattern = BUMP_LINES.get(path)
    if pattern is None or len(lines) != len(changed) or lines == changed:
        return False
    form = re.compile(pattern.replace("{v}", re.escape(old)))
    return all(
        form.fullmatch(line)
        and after_line == line.replace(f'"{old}"', f'"{new}"')
        and (path != "uv.lock" or (index > 0 and lines[index - 1] == LOCK_PROJECT))
        for index, (line, after_line) in enumerate(zip(lines, changed, strict=True))
        if line != after_line
    )


def bump_refusal(files: dict[str, str], blob: Callable[[str, str], str], version: str, scope: frozenset[str]) -> str | None:
    """Why a diff is not the release bump to `version` alone; None when it is (Core's release_bump_only, plus the version).

    `blob(path, side)` reads one file at "base" or "head"; the versions are the project versions of pyproject.toml.
    """
    if not release_files_only(files, scope):
        return f"the diff is more than the release files: {sorted(files)[:5]}"
    found = [PROJECT_VERSION.search(blob("pyproject.toml", side)) for side in ("base", "head")]
    if found[0] is None or found[1] is None or found[0][1] == found[1][1]:
        return "pyproject.toml carries no version bump"
    old, new = found[0][1], found[1][1]
    if new != version:
        return "pyproject version is not the release version"
    for path in sorted(files):
        if not bump_only(path, blob(path, "base"), blob(path, "head"), old, new):
            return f"{path} changes more than the version bump"
    return None


CONTENT_UNREADABLE = "release content unreadable: "


def release_content(
    get: Callable[[str], Any], base: str, head: str, version: str, files: dict[str, str], scope: frozenset[str]
) -> str | None:
    """Judge the release diff by what it changes, not by file names: None when it is the version bump alone, else why not.

    The files are read through the contents API at `base` and `head`; a file unreadable at either commit refuses.
    """
    def blob(path: str, side: str) -> str:
        data = contents_bytes(get, path, base if side == "base" else head, f"{path} unreadable")
        require(data is not None, f"{path} is missing at the base or the head")
        return data.decode("utf-8")  # type: ignore[union-attr]

    try:
        return bump_refusal(files, blob, version, scope)
    except Exception as error:  # noqa: BLE001 - unreadable evidence never reads as a bump
        return f"{CONTENT_UNREADABLE}{error}"


def release_focus(get: Callable[[str], Any], base: str, head: str, version: str, policy: Policy) -> Focus:
    """Everything that admits the focused inventory, read once: the diff, its content and the base's own runs."""
    files, scope = release_diff(get, base, head), policy.focused_scope
    content = "the diff to its base is unreadable" if files is None else release_content(get, base, head, version, files, scope)
    return Focus(files, base_tested(get, base, policy), content, scope)


def focus_refusal(version: object, focus: Focus | None) -> str | None:
    """Why an rc may not show the focused inventory; None when it may. A final never may."""
    if not (isinstance(version, str) and RC_VERSION.fullmatch(version)):
        return f"v{version} is a final: it runs the full inventory"
    if not isinstance(focus, Focus):
        return "no release diff or base evidence was read"
    if focus.files is None:
        return "the diff to its base is unreadable"
    if not release_files_only(focus.files, focus.scope):
        return f"the diff to its base is more than the release bump: {sorted(focus.files)[:5]}"
    if focus.content is not None:
        return f"the diff to its base is not the version bump by content: {focus.content}"
    if focus.base is not None:
        return f"its base is not tested by main's own runs: {focus.base}"
    return None


def candidate_inventory(
    policy: Policy, event: str, names: set[object], version: object, focus: Focus | None
) -> tuple[dict[str, str], bool]:
    """The inventory the candidate's jobs (`names`, lanes removed) must meet, and whether it is the focused one.

    The full inventory unless the jobs are exactly the policy's focused set and focus_refusal admits it.

    Raises:
        CandidateError: The jobs show the focused set but the version, the diff or the base refuses it.
    """
    full, focused = policy.expected_jobs(event), policy.focused_jobs(event)
    if not focused or names == set(full) or names != set(focused):
        return full, False
    why = focus_refusal(version, focus)
    require(why is None, f"focused candidate inventory refused, the full one is required: {why}")
    return focused, True


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse a source artifact that hides repeated provenance fields behind duplicate JSON keys."""
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate candidate source JSON key")
        result[key] = value
    return result


def quarantine_lane(jobs: list[dict[str, Any]], run_id: object, head: str, policy: Policy) -> list[dict[str, Any]]:
    """Check the quarantine lane's jobs and return the others for the exact inventory.

    The lane (tests/quarantine.toml, scripts/quarantine.py) is absent from a workflow that predates it. Otherwise the
    required registry check passed, and the non-blocking plan and lane jobs ran on this run's first attempt: both OS
    jobs, whatever their tests did, or the one skipped placeholder when nothing is quarantined. A lane failure never
    refuses a candidate; a missing, extra or rerun lane job does.

    Raises:
        CandidateError: The lane's jobs are incomplete, duplicated, rerun or the registry check did not pass.
    """
    lane_jobs = policy.quarantine
    names = {lane_jobs.registry, lane_jobs.plan, lane_jobs.idle, *lane_jobs.runs}
    lane = [job for job in jobs if job.get("name") in names]
    if not lane:
        return jobs
    found = sorted(str(job.get("name")) for job in lane)
    require(
        found
        in (
            sorted({lane_jobs.registry, lane_jobs.plan, *lane_jobs.runs}),
            sorted({lane_jobs.registry, lane_jobs.plan, lane_jobs.idle}),
        ),
        "missing, extra or duplicated quarantine lane jobs",
    )
    for job in lane:
        # A lane job that hit its time limit ends cancelled; it still never blocks the candidate.
        allowed = {"success"} if job["name"] == lane_jobs.registry else {"success", "failure", "skipped", "cancelled"}
        if job["name"] == lane_jobs.idle:
            allowed = {"skipped"}
        require(
            job.get("run_id") == run_id
            and job.get("run_attempt") == 1
            and job.get("head_sha") == head
            and job.get("status") == "completed"
            and job.get("conclusion") in allowed,
            "quarantine lane job failed its registry check, changed or reran",
        )
    return [job for job in jobs if job.get("name") not in names]


BROWSER_JOURNEY = "Browser journey (Xvfb)"
"""Core's hosted Xvfb browser journey (scripts/release_candidate.py, bead 9h8l): a non-blocking candidate lane."""


def nonblocking_lane(
    jobs: list[dict[str, Any]], run_id: object, head: str, names: Iterable[str] = (BROWSER_JOURNEY,)
) -> list[dict[str, Any]]:
    """Check Core's non-blocking candidate jobs and return the others for the exact inventory.

    `names` come from Core's policy at the candidate commit (`nonblocking_jobs`; a policy that predates the field
    names the browser journey only). Each job is absent from a workflow that predates it; otherwise at most one job,
    on this run's first attempt and exact head, completed with any conclusion. It never blocks the candidate.

    Raises:
        CandidateError: A non-blocking job ran twice, was rerun or belongs to another run or head.
    """
    wanted = frozenset(names)
    for name in sorted(wanted):
        found = [job for job in jobs if job.get("name") == name]
        require(len(found) <= 1, f"duplicated non-blocking job {name}")
        for job in found:
            require(
                job.get("run_id") == run_id
                and job.get("run_attempt") == 1
                and job.get("head_sha") == head
                and job.get("status") == "completed"
                and job.get("conclusion") in {"success", "failure", "skipped", "cancelled"},
                f"non-blocking job {name} changed or reran",
            )
    return [job for job in jobs if job.get("name") not in wanted]


def browser_journey_lane(jobs: list[dict[str, Any]], run_id: object, head: str) -> list[dict[str, Any]]:
    """The browser journey alone as a non-blocking lane (sm #117; kept for callers of the older name)."""
    return nonblocking_lane(jobs, run_id, head, (BROWSER_JOURNEY,))


def job_inventory(get: Callable[[str], Any], run_id: int, attempt: int = 1) -> list[dict[str, Any]]:
    """Exhaust the job pages of one attempt and refuse inconsistent totals or duplicate IDs.

    Raises:
        CandidateError: The complete bounded inventory cannot be collected.
    """
    rows: list[Any] = []
    total = None
    for page in range(1, 11):
        data = get(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}")
        require(
            isinstance(data, dict) and type(data.get("total_count")) is int and isinstance(data.get("jobs"), list),
            "malformed candidate job page",
        )
        if total is None:
            total = data["total_count"]
        require(data["total_count"] == total and 0 < total <= MAX_JOBS, "candidate job count changed or exceeds bound")
        rows.extend(data["jobs"])
        require(len(rows) <= total, "extra jobs beyond declared inventory")
        if len(rows) == total:
            require(all(isinstance(row, dict) and type(row.get("id")) is int for row in rows), "malformed job identity")
            require(len({row["id"] for row in rows}) == total, "duplicate candidate job IDs")
            return rows
        require(data["jobs"], "truncated candidate job inventory")
    message = "candidate job pagination exceeded bound"
    raise CandidateError(message)


def check_jobs(
    jobs: list[dict[str, Any]], run: dict[str, Any], head: str, version: object, focus: Focus | None, policy: Policy
) -> tuple[list[dict[str, Any]], bool]:
    """The candidate's blocking jobs of the run's latest attempt, and whether they are the focused inventory.

    Raises:
        CandidateError: A job is missing, extra, failed, skipped out of turn or of another run, head or attempt.
    """
    attempt = run["run_attempt"]  # the lanes and the job check below read the latest attempt as "the" attempt
    jobs = [job | {"run_attempt": 1 if job.get("run_attempt") == attempt else 0} for job in jobs]
    jobs = quarantine_lane(jobs, run["id"], head, policy)
    jobs = nonblocking_lane(jobs, run["id"], head, policy.nonblocking)
    inventory, focused = candidate_inventory(policy, run["event"], {job.get("name") for job in jobs}, version, focus)
    require(
        len(jobs) == len(inventory) and {job.get("name") for job in jobs} == set(inventory),
        "missing, extra or short-matrix candidate jobs",
    )
    require(len({job.get("id") for job in jobs}) == len(jobs), "duplicate candidate job IDs")
    for job in jobs:
        require(
            job.get("run_id") == run["id"]
            and job.get("run_attempt") == 1
            and job.get("head_sha") == head
            and job.get("status") == "completed"
            and job.get("conclusion") == inventory[job["name"]],
            "candidate job failed, changed or skipped workload",
        )
        if inventory[job["name"]] == "success":
            require(
                type(job.get("runner_id")) is int and job["runner_id"] > 0 and job.get("steps"),
                "candidate workload never acquired a runner",
            )
    return jobs, focused


def validate(evidence: dict[str, Any], expected: ExpectedCandidate, policy: Policy) -> dict[str, Any]:
    """Consume the completed evidence of the run's latest attempt (a rerun counts, owner 2026-12-02), without aliasing checks or replacing any main gate.

    Every fact of Core's CI (the workflow, the job inventory) comes from `policy`, the reviewed manifest read at the
    exact release head (core_policy), never from this plugin. The commit and its review verdict bind it, no checksum."""
    run, jobs, proof, pr, source, head = (evidence[key] for key in ("run", "jobs", "proof", "pr", "source", "head"))
    expected_head = expected.head
    expected_tree = expected.tree
    require(
        valid_sha(expected_head) and valid_sha(expected_tree),
        "invalid expected head or tree",
    )
    require(
        policy.commit == expected_head and policy.repository == REPOSITORY,
        "candidate policy is not the release head's",
    )
    require(
        type(run.get("id")) is int
        and run["id"] == expected.run_id
        and run["id"] > 0
        and type(run.get("run_attempt")) is int
        and run["run_attempt"] >= 1,
        "candidate run identity differs",
    )
    require(
        run.get("repository", {}).get("full_name") == REPOSITORY
        and run.get("head_repository", {}).get("full_name") == REPOSITORY
        and run.get("path") == policy.workflow,
        "wrong candidate repository or workflow",
    )
    require(
        run.get("status") == "completed" and run.get("conclusion") == "success",
        "candidate is not completed successfully",
    )
    event = run.get("event")
    require(event in ("pull_request", "workflow_dispatch"), "candidate event is not a PR or explicit dispatch")
    require(run.get("head_sha") == expected_head, "candidate run is not the exact expected head")
    require(
        pr.get("number") == expected.pr_number
        and pr.get("state") == "open"
        and pr.get("draft") is False
        and pr.get("head", {}).get("sha") == expected_head,
        "release PR is no longer the expected open head",
    )
    version = release_version("pull_request", REPOSITORY, "", {"pull_request": pr})
    require(version and run.get("head_branch") == f"release/v{version}", "candidate branch/title is not canonical")
    require(
        proof.get("schema") == 1
        and proof.get("repository") == REPOSITORY
        and proof.get("event") == event
        and proof.get("run_id") == run["id"]
        and type(proof.get("run_attempt")) is int
        and 1 <= proof["run_attempt"] <= run["run_attempt"]
        and proof.get("head") == expected_head
        and proof.get("tree") == expected_tree
        and proof.get("version") == version,
        "candidate source artifact differs from reviewed run or release identity",
    )
    require(proof.get("base") == pr.get("base", {}).get("sha"), "release base changed after candidate execution")
    require(
        head.get("sha") == expected_head and head.get("commit", {}).get("tree", {}).get("sha") == expected_tree,
        "live release head tree differs",
    )
    require(
        source.get("sha") == proof.get("source_commit")
        and source.get("commit", {}).get("tree", {}).get("sha") == expected_tree,
        "tested checkout tree differs",
    )
    if event == "pull_request":
        require(
            proof.get("pr") == pr.get("number")
            and [p.get("sha") for p in source.get("parents", [])] == [proof["base"], expected_head],
            "PR merge source does not bind its exact base and head",
        )
    else:
        require(
            proof.get("pr") is None and proof.get("source_commit") == expected_head,
            "dispatch source differs from the exact release head",
        )
    attempt = run["run_attempt"]
    jobs, focused = check_jobs(jobs, run, expected_head, version, evidence.get("focus"), policy)
    created, finished = run.get("created_at"), run.get("updated_at")
    require(isinstance(created, str) and isinstance(finished, str), "candidate timestamps missing")
    duration = (datetime.fromisoformat(finished) - datetime.fromisoformat(created)).total_seconds()
    require(duration >= 0, "candidate timestamps reversed")
    return {
        "schema": 1,
        "run_id": run["id"],
        "run_attempt": attempt,
        "event": event,
        "head": expected_head,
        "tree": expected_tree,
        "base": proof["base"],
        "source_commit": proof["source_commit"],
        "job_count": len(jobs),
        "created_at": created,
        "updated_at": finished,
        "workflow_wall_seconds": duration,
        "policy_commit": policy.commit,
    } | ({"inventory": "focused"} if focused else {})


def discover(get: Callable[[str], Any], expected_head: str, policy: Policy) -> int:
    """Require one CI run on this exact head, at whatever attempt; never choose between competing runs.

    Raises:
        CandidateError: Run identity is ambiguous, incomplete or outside the bounded listing.
    """
    require(valid_sha(expected_head), "invalid release head for candidate discovery")
    rows = []
    total = None
    for page in range(1, 11):
        data = get(f"{policy.workflow_runs}?head_sha={expected_head}&per_page=100&page={page}")
        require(
            isinstance(data, dict)
            and type(data.get("total_count")) is int
            and isinstance(data.get("workflow_runs"), list),
            "malformed candidate run listing",
        )
        if total is None:
            total = data["total_count"]
        require(data["total_count"] == total and 0 < total <= MAX_JOBS, "candidate run listing changed or is empty")
        rows.extend(data["workflow_runs"])
        require(len(rows) <= total, "extra candidate runs beyond listing total")
        if len(rows) == total:
            require(
                len(rows) == 1
                and type(rows[0].get("id")) is int
                and rows[0]["id"] > 0
                and rows[0].get("head_sha") == expected_head
                and type(rows[0].get("run_attempt")) is int
                and rows[0]["run_attempt"] >= 1,
                "ambiguous or changed candidate; retain all original runs",
            )
            return int(rows[0]["id"])
        require(data["workflow_runs"], "truncated candidate run listing")
    message = "candidate run listing exceeded bound"
    raise CandidateError(message)


def contents_bytes(get: Callable[[str], Any], path: str, ref: str, missing: str) -> bytes | None:
    """One file at an exact commit through the contents API; None when the API has no file there.

    A file over the contents API's 1 MB limit comes back without content (encoding "none"); it is then read as the git
    blob the same answer names, by its id (the id is the content's own hash).
    """
    data = get(f"contents/{path}?ref={ref}")
    if not isinstance(data, dict) or data.get("type") != "file":
        return None
    if data.get("encoding") == "none" and data.get("content") == "" and isinstance(data.get("sha"), str) and SHA.fullmatch(data["sha"]):
        data = get(f"git/blobs/{data['sha']}")
        require(isinstance(data, dict) and data.get("encoding") == "base64", missing)
    require(data.get("encoding") == "base64" and isinstance(data.get("content"), str), missing)
    return base64.b64decode("".join(data["content"].split()), validate=True)


def source_bytes(get: Callable[[str], Any], path: str, ref: str, pinned: Iterable[str]) -> bytes:
    """Decode an exact official source blob, never a moving branch or an unchecked path (only a `pinned` one)."""
    require(path in tuple(pinned) and SHA.fullmatch(ref), "invalid reviewed source request")
    blob = contents_bytes(get, path, ref, "source blob missing")
    require(blob is not None, "source blob missing")
    return blob  # type: ignore[return-value]


def verify(
    get: Callable[[str], Any],
    download: Callable[[int], bytes],
    expected: ExpectedCandidate,
    policy: Policy,
) -> dict[str, Any]:
    """Read every job of the latest attempt and the unique same-run source artifact, then re-fetch the terminal run identity."""
    run_id, pr_number, expected_head = expected.run_id, expected.pr_number, expected.head
    require(
        type(run_id) is int
        and run_id > 0
        and type(pr_number) is int
        and pr_number > 0
        and valid_sha(expected_head)
        and valid_sha(expected.tree),
        "invalid expected candidate identity",
    )
    run = get(f"actions/runs/{run_id}")
    require(isinstance(run, dict) and run.get("status") == "completed", "candidate run is not terminal")
    inventory = job_inventory(get, run_id, run.get("run_attempt", 1))
    data = get(f"actions/runs/{run_id}/artifacts?per_page=100")
    require(
        isinstance(data, dict) and data.get("total_count") == len(data.get("artifacts", [])),
        "truncated artifact inventory",
    )
    matches = [a for a in data["artifacts"] if a.get("name") == ARTIFACT]
    require(len(matches) == 1 and matches[0].get("expired") is False, "candidate source artifact absent or duplicated")
    artifact = matches[0]
    require(
        artifact.get("workflow_run", {}).get("id") == run_id
        and artifact.get("workflow_run", {}).get("head_sha") == expected_head,
        "artifact belongs to another run or head",
    )
    require(type(artifact.get("id")) is int and artifact["id"] > 0, "malformed source artifact ID")
    archive = download(artifact["id"])
    require(len(archive) <= 1024 * 1024, "candidate source artifact exceeds bound")
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        require(zipped.namelist() == [PROOF_FILE], "unexpected candidate source archive contents")
        require(zipped.getinfo(PROOF_FILE).file_size <= MAX_PROOF, "candidate source proof exceeds bound")
        proof = json.loads(zipped.read(PROOF_FILE), object_pairs_hook=unique_object)
    require(
        isinstance(proof, dict)
        and all(
            isinstance(proof.get(key), str) and SHA.fullmatch(proof[key])
            for key in ("source_commit", "head", "base", "tree")
        ),
        "malformed candidate source identities",
    )
    pr = get(f"pulls/{pr_number}")
    head = get(f"commits/{expected_head}")
    source = get(f"commits/{proof['source_commit']}")
    focus = None
    version = release_version("pull_request", REPOSITORY, "", {"pull_request": pr}) if isinstance(pr, dict) else None
    if version and RC_VERSION.fullmatch(version) and run.get("event") in policy.jobs and policy.focused_jobs(run["event"]):
        focus = release_focus(get, proof["base"], expected_head, version, policy)  # validate() binds the base to the PR's
    require(get(f"actions/runs/{run_id}") == run, "candidate run changed during evidence collection")
    return validate(
        {"run": run, "jobs": inventory, "proof": proof, "pr": pr, "source": source, "head": head, "focus": focus},
        expected,
        policy,
    )
