"""Approve the one macOS signing deployment of the release being driven (owner decision 3 December 2026).

The owner's authorization covers exactly this: the Release tag run of the protected-main release merge, whose tag and
run head are that merge, whose tree is the tested release PR head, and whose release candidate passed. Anything else
stays waiting for a person, with the reason said once. The GitHub environment and its protection are not touched.

A candidate cut on its release branch waits in the Publish run of its own tag instead: `approve_candidate` approves that
run when every condition of `rc_branch.mismatch` holds.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

ENVIRONMENT = "macos-developer-id"
CHECK_AGAIN = 300.0
WORKFLOW = ".github/workflows/release-tag.yml"


def tree_mismatch(trees: tuple[str, str]) -> str | None:
    """Why the release merge (first tree) is not the content tested at the release head (second); None when it is."""
    return None if trees[0] and trees[0] == trees[1] else "the release merge has another tree than the tested head"


def candidate_mismatch(candidate: dict[str, Any] | None, head: str, tag: str, repo: str) -> str | None:
    """Why this CI run is not the passed release candidate of the tested HEAD; None when it is."""
    if not candidate or candidate.get("head_sha") != head or candidate.get("head_branch") != f"release/{tag}" \
            or candidate.get("status") != "completed" or candidate.get("conclusion") != "success" \
            or (candidate.get("head_repository") or {}).get("full_name") != repo:
        return "the build of the tested head has not passed"
    return None


def mismatch(tag: str, run: dict[str, Any], pending: list[dict[str, Any]], pr: dict[str, Any], tagged: str,
             trees: tuple[str, str], candidate: dict[str, Any] | None, repo: str) -> str | None:
    """Why this waiting run is outside the authorization; None when every condition holds."""
    merge = (pr.get("mergeCommit") or {}).get("oid") or ""
    head = pr.get("headRefOid") or ""
    if pr.get("state") != "MERGED" or pr.get("baseRefName") != "main" or pr.get("headRefName") != f"release/{tag}":
        return "the release PR is not merged into main"
    if not merge or not (merge == tagged == run.get("head_sha")):
        return "the tag, the release merge and the run head differ"
    if run.get("path") != WORKFLOW or run.get("head_branch") != "main" or (run.get("head_repository") or {}).get("full_name") != repo:
        return "the waiting run is not the Release tag run of main"
    if why := tree_mismatch(trees) or candidate_mismatch(candidate, head, tag, repo):
        return why
    if [(p.get("environment") or {}).get("name") for p in pending] != [ENVIRONMENT]:
        return "other environments than the signing one are waiting"
    if not pending[0].get("current_user_can_approve"):
        return "this account may not approve the signing environment"
    return None


def approve(repo: str, run: dict[str, Any], pending: list[dict[str, Any]], comment: str, gh: Callable[..., tuple[int, str]],
            say: Callable[[str], None]) -> bool:
    """The one write: approve the signing environment of RUN, which the caller found inside the authorization. Whether GitHub took it."""
    code, out = gh("api", "-X", "POST", f"repos/{repo}/actions/runs/{run['id']}/pending_deployments",
                   "-F", f"environment_ids[]={pending[0]['environment']['id']}", "-f", "state=approved", "-f", f"comment={comment}")
    say(f"ok   signing approved for run {run['id']} ({comment})" if code == 0
        else f"signing run {run['id']}: approval was refused: {out.strip()[:160]}")
    return code == 0


def approve_candidate(tag: str, repo: str, gh: Callable[..., tuple[int, str]], ghj: Callable[..., Any], say: Callable[[str], None],
                      told: dict[str, float], commands: Any, core: Path | None, now: float, alarm: Callable[[str], None] = lambda why: None) -> bool:
    """Approve the waiting signing of the candidate cut on `release/TAG` when `rc_branch.mismatch` finds nothing. TOLD: when
    each refused run and reason was found; a refusal is said once, and the run is checked again after CHECK_AGAIN seconds
    (the check reads GitHub and starts main's scripts). ALARM hears every refusal but one that only waits (`NotYet`).
    Whether GitHub took an approval."""
    from . import rc_branch

    def get(path: str) -> Any:
        return ghj("api", f"repos/{repo}/{path}", default=None)

    sent = False
    waiting = get("actions/runs?status=waiting&event=push&per_page=20")
    for run in (waiting or {}).get("workflow_runs", []) if isinstance(waiting, dict) else []:
        if run.get("path") != rc_branch.PUBLISH or run.get("head_branch") != tag:
            continue
        if now < max((at for key, at in told.items() if key.startswith(f"{run.get('id')}:")), default=0.0) + CHECK_AGAIN:
            continue
        pending = get(f"actions/runs/{run.get('id')}/pending_deployments")
        if not isinstance(pending, list) or not pending:
            continue
        if why := rc_branch.mismatch(tag, run, pending, repo, ENVIRONMENT, get, commands, core, say):
            key = f"{run.get('id')}:{why}"
            if key not in told:
                say(f"signing run {run.get('id')} waits for a person: {why}")
            told[key] = now if not isinstance(why, rc_branch.NotYet) else 0.0
            if not isinstance(why, rc_branch.NotYet):
                alarm(str(why))
            continue
        sent = approve(repo, run, pending, f"{tag}: main's release source rule and base rule accept {str(run['head_sha'])[:9]}; Core's cut run made the tag", gh, say)
    return sent


def approve_waiting(tag: str, repo: str, gh: Callable[..., tuple[int, str]], ghj: Callable[..., Any],
                    say: Callable[[str], None], told: set[str], ci_file: Callable[[], str]) -> None:
    """Approve the release's waiting signing run when it matches; never raises and never stops the wait."""
    waiting = ghj("api", f"repos/{repo}/actions/runs?status=waiting&per_page=20", default=None)
    for run in (waiting or {}).get("workflow_runs", []) if isinstance(waiting, dict) else []:
        if run.get("path") != WORKFLOW:
            continue
        number = run.get("id")
        pending = ghj("api", f"repos/{repo}/actions/runs/{number}/pending_deployments", default=None)
        if not isinstance(pending, list) or not pending:
            continue
        found = ghj("pr", "list", "-R", repo, "--head", f"release/{tag}", "--state", "merged", "--json",
                    "state,baseRefName,headRefName,headRefOid,mergeCommit,isCrossRepository", default=[]) or []
        tagged = gh("api", f"repos/{repo}/commits/{tag}", "--jq", ".sha")
        ours = [p for p in found if not p.get("isCrossRepository")]
        # A replaced tag (sm release resume --replace-tag) leaves two merged release PRs: the one the tag is on counts.
        pr: dict[str, Any] = next((p for p in ours if tagged[0] == 0 and (p.get("mergeCommit") or {}).get("oid") == tagged[1].strip()),
                                  ours[0] if ours else {})
        merge, head = (pr.get("mergeCommit") or {}).get("oid") or "", pr.get("headRefOid") or ""
        answers = [gh("api", f"repos/{repo}/git/commits/{sha}", "--jq", ".tree.sha") for sha in (merge, head)]
        merged_tree, head_tree = (out.strip() if code == 0 else "" for code, out in answers)
        listed = ghj("api", f"repos/{repo}/actions/workflows/{ci_file()}/runs?head_sha={head}&event=pull_request",
                     default=None) if head else None
        candidates = listed.get("workflow_runs", []) if isinstance(listed, dict) else []
        candidate = max(candidates, key=lambda r: r.get("run_number", 0), default=None)
        why = mismatch(tag, run, pending, pr, tagged[1].strip() if tagged[0] == 0 else "", (merged_tree, head_tree),
                       candidate, repo)
        if why or not candidate:
            if f"{number}:{why}" not in told:
                told.add(f"{number}:{why}")
                say(f"signing run {number} waits for a person: {why}")
            continue
        comment = f"{tag}: release merge {merge[:9]} has the tree of tested head {head[:9]}; candidate {candidate['id']} passed"
        approve(repo, run, pending, comment, gh, say)
