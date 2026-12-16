"""The operator's `main-red` override and its advisor (owner 2026-12-09).

The queue arms a Core PR only while main's latest run is green, except a PR that fixes main. When main is red for a
reason that has nothing to do with a green, authorized PR (a flaky test, a starved runner), that PR waited for hours.
`sm queue add N --expected-head SHA --override main-red --reason R` lets exactly that PR at exactly that head be armed
while main is red. It skips the main-green arming rule only:

- the PR's own required checks and the merge rule (up to date or not diverged, guard authorization) still hold;
- a moved head ends it (the record names the head), and the reason has at least 10 characters (overrides.py);
- it never applies to a release PR, the reviewed release candidate or a PR that changes the publication path, and it
  never touches the release candidate gate or acceptance (they do not read the queue's arming rule);
- a queued PR that fixes main and whose checks are green keeps priority: the override waits for it.

The advisor (`advise`) reads, for one queued PR held only by a red main, whether the override fits: the PR's checks are
green, no failing main job touched the PR's diff, every failing main job is infrastructure, a test with an open flaky
bead, or a test that passed on main's previous green run at a commit the PR includes, and no main fix is ready. It
recommends; the coordinator runs the command it prints. It never arms or merges anything.

A main run on the tip green only on a rerun that does not count (off the merge tier, main_tip.py) is red; its failure is
the failed jobs of its earlier attempts (`main_red_jobs` names them under "attempts", bead vzuep), so the override and its
advice apply to it like any red run. No limit counts how often the same job failed a first attempt: repeated overrides
on the same flake are possible and only the operator's reason, the PR's own checks and the merge rule bound them.

`q` is the queue module (state, log, readers).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import core_facts, hzlib, main_lanes, setup_failure, unacquired

GATE = "main-red"
SHA = re.compile(r"[0-9a-f]{40}")
GREEN = ("SUCCESS", "SKIPPED", "NEUTRAL")
# What a release publishes from: a change here is on the publication path and never takes the override.
PUBLICATION_DIRS = frozenset({".github/workflows", "scripts", "apple/scripts", "desktop/ci"})
PUBLICATION_WORDS = ("release", "publish", "pypi", "sign")
# A runner that went away, or a package mirror that failed: the log of such a job says nothing about the code.
RUNNER_LOST = re.compile(r"runner has received a shutdown signal|lost communication with the server|The runner has been lost|"
                         r"The hosted runner encountered an error", re.IGNORECASE)
MIRROR_HOSTS = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "objects.githubusercontent.com", "/releases/download/")
MIRROR_ERROR = re.compile(r"HTTP(?: Error)? (?:403|429|50[0234])\b|timed out|Connection reset|ECONNRESET|ETIMEDOUT", re.IGNORECASE)
TEST_FILE = re.compile(r"^(tests/[^:\s]+\.py)(?:::|$)")


@dataclass
class Advice:
    fits: bool
    reasons: list[str] = field(default_factory=list)  # why it fits, or the one reason it does not
    command: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def line(self) -> str:
        if self.fits:
            return f"advice: main-red override fits: {'; '.join(self.reasons)}"
        return f"advice: no override: {self.reasons[0] if self.reasons else 'evidence unreadable'}"


def publication_problem(repo: str, number: str) -> str:
    """Why PR NUMBER of REPO may never take the main-red override, or ''. Unreadable refuses (fails closed)."""
    if repo != hzlib.CORE:
        return "main-red holds only Core's PRs: this PR is not held by it"
    info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "headRefName,files", default=None)
    if not isinstance(info, dict) or not isinstance(info.get("files"), list) or not isinstance(info.get("headRefName"), str):
        return "the PR's branch and files cannot be read"
    if info["headRefName"].startswith("release/"):
        return "a release PR never takes it"
    paths = [str(f.get("path")) for f in info["files"] if isinstance(f, dict)]
    if len(paths) >= 100:
        return "the PR changes 100 files or more: its publication paths cannot be proven untouched"
    if on := [p for p in paths if on_publication_path(p)]:
        return f"it changes the publication path ({', '.join(on[:3])})"
    return ""


def on_publication_path(path: str) -> bool:
    if path.startswith("release/"):
        return True
    folder, _, name = path.rpartition("/")
    return folder in PUBLICATION_DIRS and any(word in name.lower() for word in PUBLICATION_WORDS)


def hold(q: Any, item: dict[str, Any]) -> str:
    """The red-main hold of ITEM, which fixes nothing: lifted by its recorded main-red override, unless a main fix is
    ready (it goes first)."""
    if not applies(item):
        return f"main's latest run is not green; only a PR that fixes it is armed{q.pin_text()}"
    fix = ready_main_fix(q, item)
    return f"main's latest run is not green; the main-red override waits for the ready main fix {fix}" if fix else ""


def record_applies(item: dict[str, Any]) -> bool:
    """The recorded main-red override names exactly this PR at exactly its pinned head, with a reason."""
    record = item.get("override")
    if not isinstance(record, dict) or record.get("gate") != GATE:
        return False
    identities = record.get("identities")
    pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
    return (isinstance(identities, dict) and bool(SHA.fullmatch(pinned)) and identities.get("head") == pinned
            and identities.get("repo") == item.get("repo") == hzlib.CORE and str(identities.get("pr")) == str(item.get("pr"))
            and len(str(record.get("reason") or "").strip()) >= 10)


def is_release_candidate(item: dict[str, Any]) -> bool:
    """The reviewed release's exact candidate, or unknown: either way never overridden (fails closed)."""
    from ..release_lib import exact_queue

    try:
        return exact_queue.queue_candidate(item) is not None
    except Exception:  # noqa: BLE001 - an unreadable release state never opens the override
        return True


def applies(item: dict[str, Any]) -> bool:
    return record_applies(item) and not is_release_candidate(item)


def pr_green(item: dict[str, Any], info: dict[str, Any] | None = None) -> bool:
    """Every latest check of ITEM's PR that gates a merge completed green, at its pinned head."""
    view = info if info is not None else hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "state,headRefOid,statusCheckRollup", default=None)
    pinned = item.get("reviewed_head") or item.get("guarded_head")
    if not isinstance(view, dict) or view.get("headRefOid") != pinned:
        return False
    advisory = hzlib.advisory_checks(item["repo"])
    rollup = [c for c in hzlib.latest_checks(view.get("statusCheckRollup") or []) if not hzlib.non_blocking(c.get("name"), advisory)]
    return bool(rollup) and all((c.get("conclusion") or c.get("state") or "").upper() in GREEN
                                and (c.get("status") or "COMPLETED").upper() == "COMPLETED" for c in rollup)


def ready_main_fix(q: Any, item: dict[str, Any]) -> str:
    """The key of another queued Core PR that fixes main and whose checks are green, or ''."""
    from . import auto_arm

    for other in q.load()["items"]:
        if (other.get("status") != "queued" or other.get("key") == item.get("key") or other.get("repo") != hzlib.CORE
                or not auto_arm.fixes_main(q, other)):
            continue
        if pr_green(other):
            return str(other["key"])
    return ""


def main_failure(q: Any) -> dict[str, Any]:
    """{run, sha, jobs: [job dicts of the failed jobs]} of the red main run that holds the queue; {} when unproven."""
    red = q.main_red_jobs()
    if not red or not red.get("jobs"):
        return {}
    # a run green only on a rerun is red by the failures of its earlier attempts: read those attempts' jobs, not the
    # latest (green) one
    wanted = red.get("attempts") or {"": red["jobs"]}
    failed: list[dict[str, Any]] = []
    for attempt, names in wanted.items():
        path = f"attempts/{attempt}/jobs" if attempt else "jobs"
        payload = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{red['run']}/{path}?per_page=100", default=None)
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list):
            return {}
        failed += [j for j in jobs if isinstance(j, dict) and j.get("name") in set(names)]
    extra = {"attempts": red["attempts"]} if red.get("attempts") else {}
    return {"run": red["run"], "sha": red["sha"], "jobs": failed, **extra} if failed else {}


def previous_green(q: Any, run: int) -> str:
    """The head of the newest green main run of RUN's stream (push or macOS lane) older than RUN, or ''."""
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", core_facts.ci_file(), "--branch", "main", "-L", "30",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle", default=None)
    if not isinstance(rows, list) or not all(q.valid_main_run(r) for r in rows):
        return ""
    for stream in main_lanes.split_runs(rows):
        ids = [r["databaseId"] for r in stream]
        if run in ids:
            older = stream[ids.index(run) + 1:]
            return next((r["headSha"] for r in older if r["status"] == "completed" and r["conclusion"] == "success"), "")
    return ""


def infra(job: dict[str, Any]) -> str:
    """Why JOB failed for infrastructure only ('' otherwise): never acquired, cancelled, runner lost, mirror error."""
    if job.get("conclusion") == "cancelled":
        return "cancelled"
    try:
        acquired = not unacquired._not_acquired(job)
    except Exception:  # noqa: BLE001 - unreadable annotations are not evidence of infrastructure
        acquired = True
    if not acquired:
        return "not acquired"
    log = unacquired._log(job)
    if not log or setup_failure.TESTS.search(log):
        return ""
    if RUNNER_LOST.search(log):
        return "runner lost"
    if mirror_error(log) or setup_failure.download(log):
        return "package mirror error"
    return "repeats a failing job" if setup_failure.derived(log) else ""


def mirror_error(log: str) -> bool:
    """One line names a package mirror and a server-side or network error."""
    return any(MIRROR_ERROR.search(line) and any(host in line for host in MIRROR_HOSTS) for line in log.splitlines())


def related_tests(changed: list[str]) -> set[str] | None:
    """The test files Core's own related-tests selection picks for CHANGED, from the configured Core checkout; None
    when no checkout is configured or it cannot be read (the caller then compares file names)."""
    from . import edge

    root = str(edge.setting("select_repo_dir") or edge.setting("core_repo_dir") or "")
    if not root:
        return None
    try:
        from ..affected_lib import select

        return set(select.Repo(Path(root).expanduser()).python_tests_for(changed))
    except Exception:  # noqa: BLE001 - the checkout's own code: any failure means "not available"
        return None


def touches(test: str, changed: list[str], related: set[str] | None) -> bool:
    """Whether the failing TEST (a pytest node id) belongs to the PR's diff: its file is changed, the related-tests
    selection picks it, or (without a selection) it is named after a changed source file."""
    match = TEST_FILE.match(test)
    if not match:
        return True  # a test that names no file cannot be shown apart from the diff (fails closed)
    path = match.group(1)
    if path in changed or (related is not None and path in related):
        return True
    if related is None:
        stem = Path(path).stem.removesuffix("_test").removeprefix("test_")
        return any(Path(c).stem == stem for c in changed if not c.startswith("tests/"))
    return False


def changed_files(item: dict[str, Any]) -> list[str] | None:
    info = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "files", default=None)
    files = info.get("files") if isinstance(info, dict) else None
    if not isinstance(files, list) or len(files) >= 100:
        return None
    return [str(f.get("path")) for f in files if isinstance(f, dict)]


def quote(text: str) -> str:
    return text.replace('"', "'").replace("`", "'").replace("$", "")


def preconditions(q: Any, item: dict[str, Any], pinned: str) -> str:
    """The first reason the override cannot fit ITEM before main's jobs are read, or ''."""
    if item.get("repo") != hzlib.CORE or not SHA.fullmatch(pinned):
        return "not a pinned Core PR"
    if not pr_green(item):
        return f"#{item['pr']}'s own required checks are not all green at {pinned[:8]}"
    if fix := ready_main_fix(q, item):
        return f"the main fix {fix} is queued with green checks and goes first"
    return publication_problem(item["repo"], str(item["pr"]))


@dataclass
class Scope:
    """What one advice compares main's failing jobs against."""

    pr: str
    changed: list[str]
    related: set[str] | None
    green_sha: str
    includes_green: bool
    nodes: dict[str, str] | None = None


def job_verdict(q: Any, job: dict[str, Any], scope: Scope) -> tuple[str, str]:
    """(why the failing JOB is unrelated, '') or ('', why it is not)."""
    name = str(job.get("name"))
    tests = q.failed_tests(job) if job.get("conclusion") != "cancelled" else []
    if hit := [t for t in tests if touches(t, scope.changed, scope.related)]:
        return "", f"main's failing job {name} touched the diff of #{scope.pr} ({hit[0]})"
    if not tests:
        why = infra(job)
        return (why, "") if why else ("", f"main's failing job {name} names no failing test and is not infrastructure")
    scope.nodes = hzlib.flaky_node_ids() if scope.nodes is None else scope.nodes
    beads = [hzlib.flaky_bead(t, scope.nodes) for t in tests]
    if all(beads):
        return f"flaky bead {', '.join(dict.fromkeys(str(b) for b in beads))}", ""
    if scope.includes_green:
        return f"passed on main's previous green run at {scope.green_sha[:8]}, which #{scope.pr} includes", ""
    return "", (f"main's failing job {name} is not infrastructure, has no open flaky bead and passed on no "
                "green main run the PR includes")


def advise(q: Any, item: dict[str, Any]) -> Advice:
    """Whether the main-red override fits ITEM now (module doc); read-only, it never arms or merges."""
    pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
    if why := preconditions(q, item, pinned):
        return Advice(False, [why])
    failure = main_failure(q)
    if not failure:
        return Advice(False, ["main's failing run and jobs cannot be read"])
    changed = changed_files(item)
    if changed is None:
        return Advice(False, [f"the files #{item['pr']} changes cannot be read"])
    green_sha = previous_green(q, failure["run"])
    scope = Scope(str(item["pr"]), changed, related_tests(changed), green_sha,
                  bool(green_sha) and q.compare_status(green_sha, pinned) in ("ahead", "identical"))
    verdicts: dict[str, str] = {}
    for job in failure["jobs"]:
        fits, refusal = job_verdict(q, job, scope)
        if refusal:
            return Advice(False, [refusal])
        verdicts[str(job.get("name"))] = fits
    jobs = ", ".join(f"{name} ({why})" for name, why in verdicts.items())
    selection = "related-tests" if scope.related is not None else "changed files"
    reasons = [f"#{item['pr']}'s checks green at {pinned[:8]}", f"main run {failure['run']} failed only by {jobs}",
               f"no failing test touched the diff ({'related-tests selection' if scope.related is not None else 'changed files'})",
               "no main fix is ready"]
    reason = quote(f"main run {failure['run']} red, unrelated to #{item['pr']}: {jobs}; PR checks green")
    command = f'sm queue add {item["pr"]} --expected-head {pinned} --override {GATE} --reason "{reason}"'
    evidence = {"run": failure["run"], "sha": failure["sha"], "jobs": verdicts, "previous_green": green_sha, "selection": selection}
    return Advice(True, reasons, command, evidence)


def blocked_only_by_main(item: dict[str, Any]) -> bool:
    from . import held_main

    return item.get("status") == "queued" and str(item.get("detail") or "").startswith(held_main.HELD)


def override_line(item: dict[str, Any], record: dict[str, Any]) -> str:
    found = record.get("identities")
    ids: dict[str, Any] = found if isinstance(found, dict) else {}
    main_red = record.get("gate") == GATE
    state = "ended (the head moved)" if main_red and not record_applies(item) else "applies"
    attempts = ids.get("main_attempts")
    rerun = f" (attempt {', '.join(attempts)}; green on the rerun)" if isinstance(attempts, dict) and attempts else ""
    main = f"; main run {ids.get('main_run')}{rerun} failed: {', '.join(ids.get('main_failed_jobs') or []) or '?'}" if main_red else ""
    return (f"item {item['key']}: OVERRIDE {record['gate']} at {str(ids.get('head'))[:8]} since {record.get('at')}, {state}: "
            f"{record.get('reason')}{main}")


def why_lines(q: Any, item: dict[str, Any]) -> list[str]:
    """`sm queue why`: the recorded override of ITEM and, when only a red main holds it, the advice."""
    record = item.get("override")
    lines = [override_line(item, record)] if isinstance(record, dict) and record.get("gate") else []
    if blocked_only_by_main(item) and not record_applies(item):
        advice = advise(q, item)
        lines.append(f"item {item['key']}: {advice.line()}")
        if advice.fits:
            lines.append(f"  run: {advice.command}")
    return lines
