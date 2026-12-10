"""Merge only the checked recovery PR while its original unpublished tag still exists."""
from __future__ import annotations

import re
from typing import Any

import typer

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native

from . import queue_hold
from .queue_lib import hzlib
from .release_lib import binding, candidate_policy, recovery_preflight, rejection, runner


class RecoveryMerge(Model):
    version: str
    pr: int
    head: str
    base: str
    tree: str
    candidate_run: int
    merged: bool = False
    waiver: dict[str, Any] | None = None

    def render(self) -> list[str]:
        status = "Merged" if self.merged else "Verified for protected merge"
        lines = [f"{status}: v{self.version} PR #{self.pr}, head {self.head}, candidate run {self.candidate_run}"]
        if self.waiver:
            lines.append(f"owner waiver: {', '.join(self.waiver['job'])} = KNOWN({self.waiver['bead']}), attempt 2 green")
        return lines


def verify(candidate: RecoveryMerge, tag_object: str, commit: str, failed_run: int, waiver: dict[str, Any] | None = None) -> bool:
    if (min(candidate.pr, candidate.candidate_run) < 1 or candidate.candidate_run == failed_run
            or any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (candidate.head, candidate.base, candidate.tree))):
        raise Refuse("expected exact recovery PR, head, base, tree and distinct positive candidate run")
    recovery_preflight.verify(candidate.version, tag_object, commit, failed_run)
    if waiver is not None:  # the waiver's KNOWN check reads the flaky beads in the records checkout
        from .queue_lib import edge
        edge.configure(binding.conf().get("queue_records_dir"))
    repo = f"repos/{hzlib.CORE}"
    branch = f"release/v{candidate.version}"
    try:
        if runner.pending_waiver(candidate.version):
            raise Refuse("recovery merge takes its owner waiver only as explicit options, never from a pending file")
        opened = hzlib.ghj("api", f"{repo}/pulls?state=open&head={hzlib.CORE.split('/')[0]}:{branch}&per_page=2", default=None)
        if not isinstance(opened, list) or len(opened) != 1 or opened[0]["number"] != candidate.pr:
            raise Refuse("the canonical recovery branch must have exactly the named open PR")
        pr = rejection.api(f"{repo}/pulls/{candidate.pr}")
        if (pr["state"], pr["draft"], pr["title"], pr["head"]["repo"]["full_name"], pr["head"]["ref"], pr["head"]["sha"],
                pr["base"]["repo"]["full_name"], pr["base"]["ref"], pr["base"]["sha"], pr["auto_merge"]) != (
                "open", False, f"chore(release): v{candidate.version}", hzlib.CORE, branch, candidate.head, hzlib.CORE, "main", candidate.base, None):
            raise Refuse("recovery PR identity, readiness, or auto-merge state differs")
        proof = candidate_policy.verify_pr(candidate.pr, waiver) if waiver else candidate_policy.verify_pr(candidate.pr)
        if (proof["event"], proof["run_id"], proof["run_attempt"], proof["head"], proof["base"], proof["tree"]) != (
                "pull_request", candidate.candidate_run, 1, candidate.head, candidate.base, candidate.tree):
            raise Refuse("original recovery candidate proof differs from the requested source or run")
        recorded = proof.get("owner_waiver")
        if waiver is None and recorded is not None:
            raise Refuse("an owner waiver was not requested for this recovery candidate")
        if waiver is not None and (not isinstance(recorded, dict) or recorded.get("run_id") != candidate.candidate_run
                                   or recorded.get("bead") != waiver["bead"] or recorded.get("job") != waiver["job"]):
            raise Refuse("the recorded owner waiver differs from the requested jobs, bead or run")
        candidate.waiver = recorded
        source = rejection.api(f"{repo}/commits/{candidate.head}")
        if source["sha"] != candidate.head or source["commit"]["tree"]["sha"] != candidate.tree or [p["sha"] for p in source["parents"]] != [candidate.base]:
            raise Refuse("recovery commit must be the exact tree with a sole protected-base parent")
        variable = rejection.api(f"{repo}/actions/variables/HEINZEL_MAC_CANDIDATE_RUN")
        if (variable["name"], variable["value"]) != ("HEINZEL_MAC_CANDIDATE_RUN", str(candidate.candidate_run)):
            raise Refuse("configured signing candidate run differs from the recovery run")
        main = rejection.api(f"{repo}/branches/main")
        if main["protected"] is not True or main["name"] != "main" or main["commit"]["sha"] != candidate.base:
            raise Refuse("protected main differs from the requested recovery base")
    except (KeyError, TypeError, ValueError, rejection.InvalidRejection) as exc:
        raise Refuse(f"recovery evidence unavailable: {exc}") from exc
    hold = queue_hold.current()
    reason = f"Core {candidate.version} unpublished-tag recovery: hold exact candidate base {candidate.base}"
    if not hold or hold.reason != reason or hold.excepted:
        raise Refuse("the exact exclusive recovery queue hold is required")
    return True


@native("release recovery-merge", writes=True, help=H(
    "Verify an exact same-version recovery candidate of an unpublished Core tag; --apply merges its PR.",
    "Use after the recovery candidate succeeded (or its owner-waived failed jobs passed on attempt 2) and the signing run was configured.",
    "Default reads only. --apply requests one protected squash merge; leaves tags and release receipts intact.",
    "sm release recovery-merge VERSION --tag-object SHA --commit SHA --failed-run N --pr N --head SHA --base SHA --tree SHA --candidate-run N",
    "Read the protected merge and original tag before any separate retag action."))
def recovery_merge(version: str = typer.Argument(..., metavar="VERSION", help="The unpublished release version, for example 0.9.59."),
                   tag_object: str = typer.Option(..., "--tag-object", metavar="SHA", help="The full SHA of the existing annotated tag object."),
                   commit: str = typer.Option(..., "--commit", metavar="SHA", help="The full SHA of the tagged release commit."),
                   failed_run: int = typer.Option(..., "--failed-run", metavar="ID", help="The release-tag run that failed to publish the tag."),
                   pr: int = typer.Option(..., "--pr", metavar="N", help="The open recovery PR."),
                   head: str = typer.Option(..., "--head", metavar="SHA", help="The full SHA of the recovery PR head."),
                   base: str = typer.Option(..., "--base", metavar="SHA", help="The full SHA of the protected main the PR is based on."),
                   tree: str = typer.Option(..., "--tree", metavar="SHA", help="The full tree SHA the merge must produce."),
                   candidate_run: int = typer.Option(..., "--candidate-run", metavar="N", help="The successful candidate run of the recovery head."),
                   apply: bool = typer.Option(False, "--apply", help="Request the one protected squash merge (default: verify only)."),
                   waive_job: list[str] = typer.Option([], "--waive-job", help="An attempt-1 failed job the owner waived; repeat for each."),
                   waiver_bead: str = typer.Option("", "--waiver-bead", help="The flaky bead every waived failure is KNOWN to."),
                   owner_quote: str = typer.Option("", "--owner-quote", help="The owner's own words that authorize the waiver (--waive-job).")) -> RecoveryMerge:
    candidate = RecoveryMerge(version=version, pr=pr, head=head, base=base, tree=tree, candidate_run=candidate_run)
    waive_job = list(waive_job) if isinstance(waive_job, (list, tuple)) else []
    waiver_bead = waiver_bead if isinstance(waiver_bead, str) else ""
    owner_quote = owner_quote if isinstance(owner_quote, str) else ""
    waiver = None
    if waive_job or waiver_bead or owner_quote:
        if not (waive_job and waiver_bead and owner_quote.strip()):
            raise Refuse("an owner waiver needs every --waive-job, --waiver-bead and --owner-quote")
        waiver = {"job": list(waive_job), "bead": waiver_bead, "owner_quote": owner_quote}

    def guard() -> bool:
        return verify(candidate, tag_object, commit, failed_run, waiver)

    guard()
    if apply:
        merge_train = binding.moved("queue_lib.merge_train")

        merged, detail = merge_train.train(hzlib.CORE, str(pr), queue_core=True, expected_head=head, pre_merge_guard=guard, immediate_merge=True, immutable_recovery=True)
        if not merged:
            raise Refuse(f"recovery PR did not receive a confirmed merge: {detail}")
        candidate.merged = True
    return candidate
