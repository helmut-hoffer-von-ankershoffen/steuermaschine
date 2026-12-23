"""Releases, read-only: status, the candidate run, published surfaces, the pins, the checklist after a release, the
notes audit, asset probes.

The logic is moved code in `release_read_lib/` and, for the pins and the notes audit, in `release_lib/` (see
`port/move.py verify`). This module turns typed options into calls of it, binds its paths to the settings and returns
result models. Nothing here starts an old script, and nothing here reaches a write on GitHub.
"""

from __future__ import annotations

import contextlib
import io
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import typer
from pydantic import Field

from steuermaschine import WAITING
from steuermaschine.engine import Refuse, Wait
from steuermaschine.github import GitHub
from steuermaschine.github.models import is_unknown
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .. import state as statedir  # the plugin's state paths
from .queue_lib import hzlib
from .release_lib import ios
from .release_lib.binding import assets_cache, captured, conf, core_repo, moved, release_dir, required_core_checkout, train_state_dir
from .release_lib.names import translate, translated

if TYPE_CHECKING:
    from .release_lib.exact_queue import Candidate

CANDIDATE_RULE = ("rerun rule: the latest attempt of the one full candidate run counts; rerun failed jobs "
                  "(`gh run rerun RUN --failed`) instead of recutting")
# A final X.Y.Z or a release candidate X.Y.ZrcN. [0-9], not \d: \d matches any Unicode digit; ASCII-only like Core scripts/release_candidate.py
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:rc[1-9][0-9]*)?")  # NOSONAR
REVIEWED_PHASE = "reviewed queue"


def github() -> GitHub:
    rt = runtime()
    return GitHub(rt.providers.commands, repo=core_repo(), clock=rt.providers.clock)


# ----------------------------------------------------------------------------- release status
class CheckCounts(Model):
    ok: int = 0
    fail: int = 0
    run: int = 0
    skip: int = 0


class ReleaseStatus(Model):
    """One screen: the release in flight, its candidate, the freeze, what blocks, what is next."""

    active: bool
    version: str = ""
    pull_request: int | None = None
    phase: str = ""
    age_minutes: int | None = None
    candidate_ci: str = Field("", description="Conclusion or status of the candidate's CI run on the release branch.")
    acceptance: str = ""
    acceptance_attempt: int | None = None
    checks: CheckCounts | None = None
    frozen: bool = Field(False, description="Merges or heavy local commands wait: the queue's merge freeze (as `sm why` reads it) or the run lock's gate hold.")
    freeze_scope: str = Field(default="open", description="The queue's merge freeze, from the same source as `sm why`: open, release, incident or uncertain.")
    blockers: list[str] = []
    next: str = ""
    ios: str = Field("", description="The newest release's TestFlight step: build and group, or NOT-CLEAN with its reason (sm release ios).")
    ci_chain: list[str] = Field([], description="The newest runs of Core's workflow \"Release\": the running one with its open jobs, else the last one.")
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


FREEZE_REASONS = {"release": "release hold: merges wait", "incident": "incident freeze: merges wait", "uncertain": "freeze state unreadable: merges wait"}


def freeze_reason(scope: str, gate_hold: bool) -> str:
    """Why merges or heavy local commands wait now, or an empty string: the queue's freeze first, then the run lock's gate hold."""
    reasons = [FREEZE_REASONS[scope]] if scope in FREEZE_REASONS else []
    return "; ".join([*reasons, *(["gate hold"] if gate_hold else [])])


@native("release status", replaces=("hz-release-status",), help=H(
    "One screen: the CI release chain's run and its open jobs, the local train's release, its PR and candidate CI, the freeze.",
    "Use when a release is running and you need its state in one call.",
    "nothing (read-only).",
    "sm release status", "sm release candidate VERSION"))
def release_status(line: bool = typer.Option(False, "--line", help="One line for a digest; empty when no release is in flight.")) -> ReleaseStatus:
    rt = runtime()
    status = moved("release_read_lib.status")
    train = status.active_train(str(train_state_dir()))
    now = rt.providers.clock.now()
    scope = hzlib.freeze_scope(statedir.root())  # the source `sm why` and the queue read (bead 6s9)
    if not train or train.get("phase") in (None, "idle"):
        summary = status.summarize(train, None, [], [], False, now)
    else:
        gh, repo, branch = github().gh, core_repo(), f"release/v{train['version']}"
        prs, _ = gh.try_json(["pr", "list", "-R", repo, "--head", branch, "--state", "open", "--json", "number,mergeable,statusCheckRollup"])
        pr = None
        if prs:
            pr = {"number": prs[0]["number"], "mergeable": prs[0]["mergeable"], "checks": status.counts(prs[0]["statusCheckRollup"])}
        runs, _ = gh.try_json(["run", "list", "-R", repo, "--branch", branch, "--limit", "12", "--json", "databaseId,name,status,conclusion,attempt"])
        runs = runs or []
        ci = next((r for r in runs if r["name"].split()[:1] == ["CI"]), None)
        jobs: list[str] = []
        if ci and ci.get("conclusion") == "failure":
            done = gh.run(["run", "view", str(ci["databaseId"]), "-R", repo, "--json", "jobs", "--jq", '.jobs[]|select(.conclusion=="failure")|.name'])
            jobs = done.out.splitlines() if not done.rc else []
        lock_dir, prefix = conf().get("lock_directory") or statedir.root(), conf().get("lock_prefix") or "gate"
        summary = status.summarize(train, pr, runs, jobs, freeze_reason(scope, (Path(str(lock_dir)).expanduser() / f"{prefix}.hold").exists()), now)
    if summary.get("active") and not summary.get("pr"):  # past the tag the PR is merged and gone: show the tail stages
        tail = status.read_tail(summary["version"], str(statedir.path("release")))
        if tail is not None:
            summary |= {"tail": status.tail_stages(tail, now)}
    from .release_ci import chain_status

    chain = chain_status(github().gh)
    ios_dir = statedir.dashboard_dir(conf())
    tests = "; ".join(filter(None, [ios.summary(ios.latest_receipt(ios_dir)), ios.superseded_line(ios_dir)]))
    running = any(" in_progress" in text or " queued" in text or " waiting" in text for text in chain[:1])
    if not summary.get("active"):
        fallback = ReleaseStatus(active=running, ci_chain=chain, ios=tests)
        if reviewed := reviewed_resume_status(None, fallback):
            if line:
                details = [text for text in reviewed.lines if text not in chain and text != tests]
                reviewed.lines = ["; ".join(details)]
            return reviewed
        if line:
            return ReleaseStatus(active=running, ci_chain=chain, ios=tests, lines=chain[:1] if running else [])
        return ReleaseStatus(active=running, ci_chain=chain, ios=tests, lines=[status.render(summary), *chain, *filter(None, [tests])])
    text = translate(summary["next"])
    if line and summary.get("tail") is not None:
        lines = [f"RELEASE v{summary['version']} tagged {summary['age_min']}m: tail " + ", ".join(t.split(None, 1)[0] + " " + t.split(None, 1)[1].split(",")[0] for t in summary["tail"]) + f"; {text}"]
    elif line:
        lines = [f"RELEASE v{summary['version']} PR #{summary['pr']} {summary['age_min']}m: CI {summary['ci']}, acceptance {summary['acc']} "
                 f"#{summary['acc_attempt']}, freeze {'on' if summary['frozen'] else 'off'}; {text}"]
    else:
        lines = [*translated(status.render(summary).splitlines()), *filter(None, [tests])]
    train_status = ReleaseStatus(active=True, ios=tests, version=str(summary["version"]), pull_request=summary["pr"], phase=str(summary["phase"] or ""),
                                 age_minutes=summary["age_min"], candidate_ci=str(summary["ci"] or ""), acceptance=str(summary["acc"] or ""),
                                 acceptance_attempt=summary["acc_attempt"], checks=CheckCounts(**summary["checks"]) if summary["checks"] else None,
                                 frozen=bool(summary["frozen"]), freeze_scope=scope, blockers=translated(summary["blockers"]), next=text, ci_chain=chain,
                                 lines=lines if line else [*lines, *chain])
    return reviewed_resume_status(None, train_status, line=line) or train_status


def _reconcile_train(train: ReleaseStatus, line: bool, *, exact: ReleaseStatus | None = None,
                     blockers: list[str]) -> ReleaseStatus:
    inspection = "inspect and reconcile the active train and reviewed release receipt"
    # Keep earlier failures visible without presenting the branch-wide result as exact-head CI.
    prior_failures = [f"train reported: {reason}" for reason in train.blockers]
    if train.checks and train.checks.fail:
        prior_failures.append(f"train reported {train.checks.fail} failed PR checks")
    next_step = inspection
    candidate_ci = "failure" if train.candidate_ci == "failure" else "unknown"
    if exact:
        candidate_ci = exact.candidate_ci
        if not prior_failures or not exact.next.startswith("sm release resume "):
            next_step = exact.next
    pr = f" PR #{train.pull_request}" if train.pull_request is not None else ""
    evidence = [f"RELEASE v{train.version}{pr}", *(exact.lines if exact else [f"candidate CI: {candidate_ci}"]),
                *(f"BLOCKED  {reason}" for reason in [*prior_failures, *blockers]), f"NEXT     {next_step}"]
    return train.model_copy(update={
        "candidate_ci": candidate_ci, "checks": exact.checks if exact else train.checks,
        "blockers": [*prior_failures, *blockers], "next": next_step,
        "lines": ["; ".join(evidence)] if line else [*evidence, *train.ci_chain, *filter(None, [train.ios])],
    })


def reviewed_resume_status(version: str | None, status: ReleaseStatus, *, line: bool = False) -> ReleaseStatus | None:
    """Read the local reviewed route and preserve a known active train."""
    from .release_lib import exact_queue, runner

    try:
        data = runner.state()
    except runner.Stop as error:
        warning = f"local release state unknown: {error}"
        if status.version:
            return _reconcile_train(status, line, blockers=[warning])
        return status.model_copy(update={"lines": [warning, *status.ci_chain, *filter(None, [status.ios])]})
    active_version = data.get("version")
    if data.get("merge_route") != exact_queue.MODE or data.get("finished") or (version is not None and active_version != version):
        return None
    if not isinstance(active_version, str) or not VERSION.fullmatch(active_version):
        if status.version:
            return _reconcile_train(status, line, blockers=["local reviewed release state has no valid version"])
        return status.model_copy(update={"lines": ["local reviewed release state has no valid version", *status.ci_chain]})
    if status.version and status.version != active_version:
        warning = f"local reviewed release v{active_version} conflicts with active train v{status.version}"
        return _reconcile_train(status, line, blockers=[warning])
    version = active_version

    local = ReleaseStatus(active=True, version=version, phase=REVIEWED_PHASE, ci_chain=status.ci_chain, ios=status.ios)
    local.lines = [f"v{version}: local reviewed release queue (sm release resume)"]
    resume = f"sm release resume {version} --snapshot-acceptance --reviewed-queue"
    pinned = False
    try:
        events = runner.hold_events(data)
        if data.get("drop") is not None or data.get("drop_attempt") is not None:
            raise runner.Stop("release drop is recorded; reconcile the drop before resuming")
        if events and events[-1]["action"] in ("pause", "pause-request"):
            local.lines.append(f"release hold: {events[-1]['action']}")
            local.next = resume
        else:
            token = data.get("freeze_token")
            candidate = exact_queue.read_candidate(version, token) if isinstance(token, str) else None
            opened = runner.recorded_release_pr(data)
            pin = (opened, data["release_pr_opened"]["head"]) if opened is not None else None
            if candidate and pin and pin != (candidate.pr, candidate.head):
                raise runner.Stop("the recorded release PR pin and exact candidate disagree")
            pinned = candidate is not None or pin is not None
            local.frozen = runner.owned_hold_exists(version) if token is not None else False
            local.lines.append(f"release-owned hold: {'present' if local.frozen else 'absent'}")
            if not local.frozen:
                local.next = "inspect the release receipt and hold before resuming"
            _reviewed_pr_status(version, local, candidate, pin, resume)
    except (runner.Stop, exact_queue.ExactReleaseError) as error:
        local.blockers.append(str(error))
        local.next = "inspect the local release state before resuming"
    if status.version:
        if local.pull_request is not None and status.pull_request is not None and local.pull_request != status.pull_request:
            warning = f"local reviewed PR #{local.pull_request} conflicts with active train PR #{status.pull_request}"
            return _reconcile_train(status, line, blockers=[warning])
        if pinned and local.frozen and local.pull_request == status.pull_request and local.candidate_ci:
            return _reconcile_train(status, line, exact=local, blockers=local.blockers)
        blockers = local.blockers or ["the reviewed receipt does not establish exact CI for the active train"]
        return _reconcile_train(status, line, blockers=blockers)
    local.lines.extend([*(f"BLOCKED  {reason}" for reason in local.blockers), f"NEXT     {local.next}", *local.ci_chain, *filter(None, [local.ios])])
    return local


def _review_pending(candidate: Candidate) -> str:
    """53h44: "review pending: DIGEST (command)" while the exact candidate has no independent approving verdict; "" once
    it has one. Read-only: the same check the merge applies (`approve_required`), nothing is recorded."""
    from steuermaschine.engine import Refuse

    from .release_lib import exact_queue

    try:
        exact_queue.approve_required(candidate)
    except (Refuse, exact_queue.ExactReleaseError):
        return f"review pending: {candidate.digest} ({candidate.review_command()})"
    return ""


def _reviewed_pr_status(version: str, local: ReleaseStatus, candidate: Candidate | None,
                        pin: tuple[int, str] | None, resume: str) -> None:
    """Read the current release PR and CI, never substituting a run from an older head."""
    from .release_lib import exact_queue, runner

    hub = github()
    branch = f"release/v{version}"
    rows, problem = hub.gh.try_json(["pr", "list", "-R", core_repo(), "--head", branch, "--state", "all",
                                     "--json", "number,state,headRefOid,baseRefName,title,isCrossRepository", "-L", "20"])
    if problem or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise runner.Stop(f"cannot read the release PR{': ' + problem if problem else ''}")
    matches = [row for row in rows if row.get("isCrossRepository") is False
               and row.get("baseRefName") == "main" and row.get("title") == f"chore(release): v{version}"]
    opened = [row for row in matches if row.get("state") == "OPEN"]
    current = opened or [row for row in matches if row.get("state") == "MERGED"]
    if len(current) > 1:
        raise runner.Stop("more than one release PR matches")
    if not current:
        if candidate:
            raise runner.Stop("the recorded exact candidate has no matching open or merged PR")
        if pin:
            raise runner.Stop("the recorded release PR pin has no matching open or merged PR")
        local.next = local.next or f'{resume} --intro "what changed for users"'
        return
    pr = current[0]
    number, head = pr.get("number"), pr.get("headRefOid")
    if type(number) is not int or number <= 0 or not isinstance(head, str) or not exact_queue.SHA.fullmatch(head):
        raise runner.Stop("cannot read the release PR number or exact head")
    if candidate and (candidate.pr, candidate.head) != (number, head):
        raise runner.Stop("the current PR or head differs from the recorded exact candidate")
    if pin and pin != (number, head):
        raise runner.Stop("the current PR or head differs from the recorded release PR pin")
    local.pull_request = number
    local.lines.append(f"PR #{number} {pr['state'].lower()} at {head}")
    if candidate:
        local.lines.append(f"candidate head: {head}")
        if pending := _review_pending(candidate):
            local.lines.append(pending)
    if pr["state"] == "MERGED":
        if not candidate:
            raise runner.Stop("the merged release PR has no exact candidate receipt")
        local.next = resume
        return

    listed = hub.runs(commit=head, branch=branch, limit=30) if not candidate else None
    if listed and is_unknown(listed.state):
        raise runner.Stop(f"candidate CI {listed.state}")
    runs = listed.runs if listed else [hub.run(str(candidate.run))]
    # REST may give the CI run's dynamic name, which includes the tested merge SHA.
    run = next((run for run in sorted(runs, key=lambda row: row.created, reverse=True)
                if run.head == head and run.branch == branch and run.event == "pull_request"
                and re.fullmatch(r"CI(?: [a-f0-9]{40})?", run.workflow)), None)
    if not run:
        local.lines.append("candidate CI: no matching run verified")
        local.next = local.next or f"sm why {number} to inspect candidate CI"
        return
    local.candidate_ci = run.conclusion or run.status
    local.lines.append(f"candidate CI run {run.id} attempt {run.attempt}: {local.candidate_ci}")
    merge = re.fullmatch(r"CI ([a-f0-9]{40})", run.workflow)
    local.lines.append(f"CI checkout (synthetic merge): {merge.group(1) if merge else 'not named by the run'}")
    if run.status == "completed" and run.conclusion != "success":
        jobs = hub.jobs(run.id)
        local.blockers.append(f"candidate CI run {run.id} did not pass (attempt {run.attempt})")
        if jobs.failed or jobs.cancelled:
            local.lines.append("candidate jobs failed or cancelled: " + ", ".join([*jobs.failed, *jobs.cancelled]))
        local.next = f"sm release candidate {run.id} to diagnose the exact run"
    elif run.status == "completed":
        local.next = local.next or resume
    else:
        local.next = local.next or f"sm why {run.id} to check candidate CI"


# ----------------------------------------------------------------------------- release candidate
class CandidateJob(Model):
    name: str
    conclusion: str
    failed_steps: list[str] = []
    url: str = ""
    log_state: str = "ok"
    log_tail: list[str] = []


class ReleaseCandidate(Model):
    """The candidate run of a release: what failed or was cancelled, and whether it counts."""

    run: str
    version: str = ""
    branch: str = ""
    head: str = ""
    status: str
    conclusion: str = ""
    attempt: int = 1
    first_attempt: bool = Field(description="True when the run is on attempt 1: only then can it be the release's candidate proof.")
    counts: bool = Field(description="True only for a completed, successful first attempt.")
    verdict: str
    rule: str = CANDIDATE_RULE
    jobs_state: str = "ok"
    failed: list[CandidateJob] = []
    cancelled: list[CandidateJob] = []
    omitted: list[str] = Field([], description="Failed or cancelled jobs beyond --jobs: named, without a log.")
    url: str = ""

    def render(self) -> list[str]:
        out = [f"candidate run {self.run} {('v' + self.version + ' ') if self.version else ''}attempt {self.attempt}: {self.status} {self.conclusion}".rstrip(),
               f"verdict: {self.verdict}", self.rule]
        if self.jobs_state != "ok":
            out.append(f"jobs: {self.jobs_state}")
        for kind, jobs in (("FAILED", self.failed), ("CANCELLED", self.cancelled)):
            for job in jobs:
                out.append(f"{kind} {job.name}" + (f" (step: {', '.join(job.failed_steps)})" if job.failed_steps else ""))
                out += [f"    {text}" for text in job.log_tail] or ([f"    log: {job.log_state}"] if job.log_state != "ok" else [])
        if self.omitted:
            out.append("not shown: " + ", ".join(self.omitted))
        return out

    @property
    def exit_code(self) -> int:
        return 0 if self.counts else (75 if self.status != "completed" else 1)


@native("release candidate", help=H(
    "The candidate run of a release: failed and cancelled jobs with the end of their logs, and whether it counts.",
    "Use when a release waits on or was refused by its candidate, before any rerun or fix.",
    "nothing (read-only).",
    "sm release candidate 0.9.40", "sm release resume VERSION   (or fix forward; `sm release drop VERSION` for a failed candidate)",
    "TARGET is a version X.Y.Z (the newest CI run on its release branch) or a run ID. Exit 0: green on its first attempt.\n"
    "Exit 1: failed, cancelled, or green only on a rerun. Exit 75: still running."))
def release_candidate(target: str = typer.Argument(..., metavar="VERSION|RUN", help="A version X.Y.Z or a run ID."),
                      lines: int = typer.Option(25, "--lines", min=1, max=400, help="Log lines per job."),
                      jobs: int = typer.Option(6, "--jobs", min=0, max=40, help="Failed or cancelled jobs shown with a log.")) -> ReleaseCandidate:
    hub = github()
    version = target.removeprefix("v") if VERSION.fullmatch(target.removeprefix("v")) else ""
    if version:
        listed = hub.runs(branch=f"release/v{version}", limit=30)
        found = sorted((r for r in listed.runs if r.workflow.split()[:1] == ["CI"]), key=lambda r: r.created)
        if not found:
            why = listed.state if is_unknown(listed.state) else "no CI run on the release branch"
            raise Refuse(f"no candidate run for v{version}: {why}", "sm release status")
        run = found[-1]
    elif target.isdigit():
        run = hub.run(target)
        if is_unknown(run.status):
            raise Refuse(f"run {target}: {run.status}", "sm release status")
    else:
        raise Refuse(f"{target!r} is neither a version X.Y.Z nor a run ID", "sm release candidate --help", code=2)
    listing = hub.jobs(run.id)
    bad = [(j, "failed") for j in listing.jobs if j.name in listing.failed] + [(j, "cancelled") for j in listing.jobs if j.name in listing.cancelled]
    shown: dict[str, list[CandidateJob]] = {"failed": [], "cancelled": []}
    for job, kind in bad[:jobs]:
        tail = hub.log_tail(job.id, lines)
        shown[kind].append(CandidateJob(name=job.name, conclusion=job.conclusion, failed_steps=job.failed_steps, url=job.url, log_state=tail.state, log_tail=tail.lines))
    first = run.attempt == 1
    counts = run.status == "completed" and run.conclusion == "success"
    if run.status != "completed":
        verdict = f"running (attempt {run.attempt})"
    elif counts:
        verdict = f"GREEN on attempt {run.attempt}: it counts"
    else:
        verdict = f"RED ({run.conclusion}): {len(listing.failed)} failed, {len(listing.cancelled)} cancelled; rerun the failed jobs or fix forward"
    return ReleaseCandidate(run=run.id, version=version, branch=run.branch, head=run.head, status=run.status, conclusion=run.conclusion, attempt=run.attempt,
                            first_attempt=first, counts=counts, verdict=verdict, jobs_state=listing.state, failed=shown["failed"], cancelled=shown["cancelled"],
                            omitted=[j.name for j, _ in bad[jobs:]], url=run.url)


class CandidateProof(Model):
    """Authenticated full candidate evidence bound to independently reviewed identities."""
    pr: int
    head: str
    base: str
    tree: str
    run_id: int
    run_attempt: int
    job_count: int

    def render(self) -> list[str]:
        return [f"verified original full candidate run {self.run_id} for PR #{self.pr}",
                f"head {self.head} base {self.base} tree {self.tree}; {self.job_count} jobs"]


@native("release candidate-proof", writes=False, help=H(
    "Verify the original full release candidate against reviewed source identities.",
    "Use before an independently reviewed, head-pinned release merge.",
    "nothing (read-only); creates no receipt or approval.",
    "sm release candidate-proof 123 --head SHA --base SHA --tree SHA",
    "review the evidence and merge only the exact approved head.",
    "Checks the complete original candidate job inventory and source artifact using the same verifier as release merge.\n"
    "All three expected Git identities are required; a moved PR, base or tree refuses."))
def release_candidate_proof(
    pr: int = typer.Argument(..., help="The open release pull request number."),
    head: str = typer.Option(..., "--head", help="The independently reviewed release head."),
    base: str = typer.Option(..., "--base", help="The independently reviewed protected base."),
    tree: str = typer.Option(..., "--tree", help="The independently reviewed release tree."),
) -> CandidateProof:
    from .release_lib import candidate_policy

    if pr <= 0 or any(re.fullmatch(r"[0-9a-f]{40}", value) is None for value in (head, base, tree)):
        raise Refuse("candidate proof requires a positive PR and three exact Git identities")
    try:
        evidence = candidate_policy.verify_pr(pr)
    except Exception as error:  # fail closed; do not turn malformed or unavailable evidence into a pass
        raise Refuse(f"candidate proof refused: {type(error).__name__}: {error}") from error
    if (evidence.get("head"), evidence.get("base"), evidence.get("tree")) != (head, base, tree):
        raise Refuse("candidate evidence differs from the independently reviewed head, base or tree")
    return CandidateProof(pr=pr, head=head, base=base, tree=tree, run_id=evidence["run_id"],
                          run_attempt=evidence["run_attempt"], job_count=evidence["job_count"])


class ProtectedRegistration(CandidateProof):
    digest: str
    scope: str
    paths: list[str]

    def render(self) -> list[str]:
        return [*super().render(), f"Review {', '.join(self.paths)} and record the independent verdict:",
                f"STEUERMASCHINE_AGENT=NAME sm review verdict {self.digest} --head {self.head} --scope {self.scope} --approve --reviewer NAME --model MODEL"]


@native("release prepare-protected", writes=True, help=H(
    "Register the protected source review of a verified full release candidate.",
    "Use when the release PR has original full hosted evidence for the reviewed head, base and tree.",
    "writes a scoped review registration on this machine; a separate independent verdict is required.",
    "sm release prepare-protected 123 --head SHA --base SHA --tree SHA --digest SHA256",
    "the independent reviewer reads the changed protected files and records the scoped verdict shown."))
def prepare_protected(
    pr: int = typer.Argument(..., help="The open release pull request number."),
    head: str = typer.Option(..., "--head", help="The independently reviewed release head."),
    base: str = typer.Option(..., "--base", help="The independently reviewed protected base."),
    tree: str = typer.Option(..., "--tree", help="The independently reviewed release tree."),
    digest: str = typer.Option(..., "--digest", help="The exact protected-source digest the reviewer will examine."),
) -> ProtectedRegistration:
    from steuermaschine import verdicts

    from ..pipelines import full_ci
    from . import protected
    from .queue_lib import main_plan
    from .release_lib import exact_queue

    proof = release_candidate_proof(pr, head, base, tree)
    try:
        version, producers = exact_queue.source_producers(head, base, tree, pr, proof.run_id)
        full_ci.validate_generated_release(str(release_dir()), base, head, version)
        blobs = main_plan.protected_blobs(str(pr), head, base)
    except Exception as error:
        raise Refuse(f"cannot identify protected sources: {error}") from error
    if not blobs or any(blob != "removed" and not re.fullmatch(r"[a-f0-9]{40}", blob) for blob in blobs.values()) or protected.record(blobs)[0] != digest:
        raise Refuse("protected source digest differs or contains unreadable blobs")
    scope = main_plan.release_scope(str(pr), base)
    verdicts.register_scoped_proof(runtime().providers.store, digest, head, scope, proof.model_dump(), producers)
    return ProtectedRegistration(**proof.model_dump(), digest=digest, scope=scope, paths=sorted(blobs))


# ----------------------------------------------------------------------------- release verify
class SurfaceCheck(Model):
    passed: bool
    text: str


class ReleaseVerify(Model):
    """What is live: one PASS or FAIL per published surface, and the Mini when asked."""

    version: str = ""
    checks: list[SurfaceCheck] = []
    mini_live: bool | None = Field(None, description="With --mini: whether the Mini runs an accepted release at or above --minimum.")
    mini_version: str = ""
    mini_reason: str = ""
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return 0 if all(c.passed for c in self.checks) and self.mini_live is not False else 1


SURFACES = ("pypi", "release", "app")


def on_beta(version: str) -> bool:
    """Whether VERSION is a candidate with a plain number on Beta, for sure."""
    from .release_ci import client
    from .release_lib import stage
    from .release_lib.binding import core_repo

    about = stage.about(stage.reader(client(), core_repo()), version) if stage.plain(version) else None
    return about is not None and about.stage == stage.CANDIDATE and bool(about.published_at)


@native("release verify", replaces=("hz-verify",), help=H(
    "Check what is live: the version on PyPI, the core release, the app release, a site page; with --mini the Mini.",
    "Use before saying a version is published or released, and after a release finished.",
    "nothing (read-only); it reads PyPI, GitHub and, with --site, one page.",
    "sm release verify 0.9.40 --homepage heinzel.team --latest", "sm release after VERSION",
    "Prints PASS or FAIL per line; exit 1 on any FAIL. Without --surface the checks are pypi, release (vX.Y.Z in the core\n"
    "repository) and app (app-vX.Y.Z in the plugins repository). A candidate X.Y.Z on Beta is not expected on PyPI: it comes there\n"
    "with its promotion. --mini adds the read-only check of the live service."))
def release_verify(version: str | None = typer.Argument(None, metavar="[VERSION]", help="X.Y.Z; not needed for --site or --mini alone."),
                   surface: list[str] = typer.Option([], "--surface", metavar="pypi|release|app[,...]", help="Check only these surfaces (repeatable)."),
                   package: str = typer.Option("heinzel", "--package", help="The PyPI project."),
                   homepage: str = typer.Option("", "--homepage", metavar="HOST", help="The PyPI project links must mention this host."),
                   latest: bool = typer.Option(False, "--latest", help="The app release must be the latest release of its repository."),
                   site: list[str] = typer.Option([], "--site", metavar="PATH", help="A page that must answer 200 (repeatable)."),
                   contains: list[str] = typer.Option([], "--contains", metavar="TEXT", help="Text every --site page must contain (repeatable)."),
                   base: str = typer.Option("https://heinzel.team", "--base", metavar="URL", help="Base of a relative --site path."),
                   mini: bool = typer.Option(False, "--mini", help="Also prove that the Mini runs an accepted release."),
                   minimum: str = typer.Option("", "--minimum", metavar="X.Y.Z", help="With --mini: the lowest version that satisfies the check.")) -> ReleaseVerify:
    wanted = list(surface) or (list(SURFACES) if version else [])
    if unknown := [s for s in wanted if s not in SURFACES]:
        raise Refuse(f"unknown surface {unknown[0]!r}: one of {', '.join(SURFACES)}", "sm release verify --help", code=2)
    if wanted and not (version and VERSION.fullmatch(version)):
        raise Refuse("a surface check needs a version X.Y.Z", "sm release verify --help", code=2)
    if minimum and not mini:
        raise Refuse("--minimum goes with --mini", "sm release verify --help", code=2)
    if not wanted and not site and not mini:
        raise Refuse("nothing to verify: give a version, --site or --mini", "sm release verify --help", code=2)
    verify = moved("release_read_lib.verify")
    note = ""
    if "pypi" in wanted and not surface and version and on_beta(version):  # only when it is sure: an unread stage expects everything
        wanted.remove("pypi")
        note = f"SKIP pypi {package} {version}: a candidate on Beta comes to PyPI with its promotion"
    calls = []
    for name in wanted:
        if name == "pypi":
            calls.append((verify.pypi, SimpleNamespace(name=package, version=version, homepage=homepage or None)))
        else:
            tag = f"v{version}" if name == "release" else f"app-v{version}"
            calls.append((verify.release, SimpleNamespace(tag=tag, latest=latest and name == "app", repo=None)))
    calls += [(verify.site, SimpleNamespace(path=path, contains=list(contains), base=base)) for path in site]
    lines: list[str] = []
    for call, args in calls:
        lines += captured(lambda call=call, args=args: 0 if call(args) else 1)[1]
    result = ReleaseVerify(version=version or "", checks=[SurfaceCheck(passed=text.startswith("PASS "), text=text[5:]) for text in lines], lines=[*lines, *([note] if note else [])])
    if mini:
        try:
            from .go import world
            from .mini import verify as verify_mini
        except ImportError as exc:
            raise Refuse(f"the Mini check is not part of this build ({exc})", "sm release verify VERSION") from exc
        proof = verify_mini(world(), minimum=minimum or None)
        result.mini_live, result.mini_version, result.mini_reason = bool(proof.live), str(proof.version or ""), str(proof.reason or "")
        result.lines += proof.render()
    return result


# ----------------------------------------------------------------------------- release after
class ReleaseAfter(Model):
    """The checklist after a release was published."""

    version: str
    steps: list[str]
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


@native("release after", replaces=("hz-chores",), help=H(
    "The checklist after a release was published: resume deferred CI, verify the Mini, close beads, tell the owner.",
    "Use after `sm release resume` printed ACCEPTED for the version.",
    "nothing (read-only): it prints the steps, it runs none.",
    "sm release after 0.9.40", "sm release train resume-ci --dry-run"))
def release_after(version: str = typer.Argument(..., metavar="VERSION", help="The published version X.Y.Z or build X.Y.ZrcN.")) -> ReleaseAfter:
    if not VERSION.fullmatch(version):
        raise Refuse(f"{version!r} is not a version X.Y.Z or X.Y.ZrcN", "sm release after --help", code=2)
    chores = moved("release_read_lib.chores")
    code, out, _ = captured(chores.cmd_post, SimpleNamespace(version=version))
    lines = translated(out)
    if code == WAITING:
        raise Wait(lines[0], "facts about this version that can be read and agree", next_cmd=f"sm why {version}")
    if code:
        raise Refuse(lines[0], f"sm why {version}")
    return ReleaseAfter(version=version, steps=[text.strip() for text in lines[1:]], lines=lines)


# ----------------------------------------------------------------------------- release notes-audit
class NotesAudit(Model):
    """Members of combined PRs that the newest changelog section of the release checkout does not name."""

    checkout: str
    base: str
    missing: list[str] = Field(description="PR numbers named by commit bodies since the last tag but absent from the newest changelog section.")
    problem: str = Field("", description="Why the audit could not read the changelog.")

    def render(self) -> list[str]:
        if self.problem:
            return [f"notes audit: {self.problem} in {self.checkout}"]
        if self.missing:
            return ["notes audit: the release notes drop combine members " + ", ".join("#" + n for n in self.missing),
                    "fix the combine PR body lines (Combines #N type: title), then cut again"]
        return [f"notes audit: ok (every combine member since the last tag up to {self.base} is in the newest changelog section)"]

    @property
    def exit_code(self) -> int:
        return 1 if self.missing or self.problem else 0


@native("release notes-audit", help=H(
    "Check that the release notes name every member of a combined PR merged since the last tag.",
    "Use before a release PR is pushed, when the cut stopped on dropped combine members.",
    "nothing (read-only); it reads the release checkout with git.",
    "sm release notes-audit", "sm release resume VERSION"))
def release_notes_audit(base: str = typer.Option("origin/main", "--base", metavar="REF", help="Commits since the last tag up to this ref are audited."),
                        checkout: Path | None = typer.Option(None, "--checkout", metavar="DIR", help="The release checkout; default: the setting release_dir.")) -> NotesAudit:
    work = str(checkout.expanduser() if checkout else release_dir())
    absent = moved("release_lib.notes_audit").audit(work, base)
    problem = absent[0] if absent and not absent[0].isdigit() else ""
    return NotesAudit(checkout=work, base=base, missing=[] if problem else absent, problem=problem)


# ----------------------------------------------------------------------------- release assets
class AssetProbe(Model):
    name: str
    url: str
    ok: bool
    status: str


class ReleaseAssets(Model):
    """A real GET of every external asset that hooks and CI download."""

    results: list[AssetProbe] = []
    stable: bool | None = Field(None, description="With --stable: whether N all-OK rounds in a row were reached.")
    digest: str
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return 0 if all(r.ok for r in self.results) and self.stable is not False else 1


@native("release assets", writes=True, replaces=("hz-assets-health",), help=H(
    "Probe with a real GET every external asset that hooks and CI download; 200 or 206 is OK.",
    "Use before a release is cut and when CI fails on a download.",
    "the probe cache file (setting release_assets_cache); nothing else.",
    "sm release assets", "sm release resume VERSION",
    "The URLs are parsed from the core checkout (setting release_core_checkout), not hardcoded. Exit 1 on any BAD."))
def release_assets(stable: int = typer.Option(0, "--stable", metavar="N", min=0, help="Wait for N all-OK rounds in a row; at most 240 rounds."),
                   interval: int = typer.Option(30, "--interval", metavar="SECONDS", min=1, help="Seconds between rounds with --stable."),
                   digest: bool = typer.Option(False, "--digest", help="Print the cached digest line only; probe nothing.")) -> ReleaseAssets:
    rt = runtime()
    assets, cache = moved("release_read_lib.assets"), str(assets_cache())
    if digest:
        text = translate(assets.digest_line(cache))
        return ReleaseAssets(digest=text, lines=[text])
    items = assets.assets(str(required_core_checkout("release assets")))
    reached = None
    if stable:
        with contextlib.redirect_stderr(io.StringIO()) as progress:
            reached, found = assets.wait_stable(stable, interval, lambda: assets.check(items), sleep=rt.providers.clock.sleep, report=True)
        for text in progress.getvalue().splitlines():
            rt.say(text)
    else:
        found = assets.check(items)
    assets.save(found, cache)
    text = translate(assets.digest_line(cache))
    lines = [f"{'ok ' if ok else 'BAD'} {status!s:<8} {name:<32} {url[:70]}" for name, url, ok, status in found] + [text]
    return ReleaseAssets(results=[AssetProbe(name=name, url=url, ok=bool(ok), status=str(status)) for name, url, ok, status in found],
                         stable=reached, digest=text, lines=lines)


class UnpublishedRecoveryProof(Model):
    version: str
    tag_object: str
    commit: str
    failed_run: int
    attempt: int = 1

    def render(self) -> list[str]:
        return [f"Observed unpublished v{self.version}, tag object {self.tag_object}, commit {self.commit}",
                f"Original release-tag run {self.failed_run} attempt {self.attempt} failed; refresh evidence before recovery."]


@native("release recovery-preflight", writes=False, help=H(
    "Verify the existing annotated tag and failed producer of an unpublished release.",
    "Use when preparing a same-version recovery.", "nothing; this observation grants no write authority.",
    "sm release recovery-preflight VERSION --tag-object SHA --commit SHA --failed-run ID",
    "Recheck on the protected recovery path before changing release state."))
def release_recovery_preflight(
    version: str = typer.Argument(..., metavar="VERSION", help="The unpublished release version, for example 0.9.59."),
    tag_object: str = typer.Option(..., "--tag-object", metavar="SHA", help="The full SHA of the existing annotated tag object."),
    commit: str = typer.Option(..., "--commit", metavar="SHA", help="The full SHA of the tagged release commit."),
    failed_run: int = typer.Option(..., "--failed-run", metavar="ID", help="The release-tag run that failed to publish the tag."),
) -> UnpublishedRecoveryProof:
    from .release_lib import recovery_preflight

    recovery_preflight.verify(version, tag_object, commit, failed_run)
    return UnpublishedRecoveryProof(version=version, tag_object=tag_object, commit=commit, failed_run=failed_run)
