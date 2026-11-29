"""`sm review approve-gate PR --reason R`: approve a routine gate change the way the Gate guard can see it (L8, 0.9.59).

The Gate guard (scripts/gate_guard.py of the plugin repositories) passes a pull request that changes a guarded gate fact
only when the label `gate-change-approved` was added AFTER its run started. A label added before the run is ignored;
the fix is to add it again now and re-run the failed guard job. This command does exactly that: it reads the PR and its
diff, refuses the changes the owner keeps for himself (AGENTS.md, owner rule 11-29: never for paid-review enablement or
security weakening), finds the failed `Gate guard` job of the head, removes a present label, adds it, records the reason
as a PR comment and re-runs that job (GitHub re-runs the jobs that need it, CI OK among them).
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any

import typer

from steuermaschine.engine import Refuse, Wait
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

LABEL = "gate-change-approved"
GUARD = "Gate guard"
REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
JOB_URL = re.compile(r"/actions/runs/(\d+)/job/(\d+)")

# The owner's own approvals (AGENTS.md owner rule 11-29): a change that switches a paid model review on, or one that
# weakens a security check. Paths and changed lines; any match refuses, the owner adds the label himself.
PAID_PATHS = (".github/workflows/*review*",)
PAID_LINES = re.compile(r"CLAUDE_REVIEW|claude-code-action|ANTHROPIC_API_KEY|CLAUDE_CODE_OAUTH_TOKEN|paid[_-]review", re.I)
SECURITY_PATHS = (
    ".github/workflows/codeql*", ".github/workflows/*security*", ".github/workflows/*secure*", ".github/workflows/*secret*", ".github/workflows/*scorecard*",
    ".github/dependabot.yml", ".github/CODEOWNERS", "CODEOWNERS", ".gitleaks.toml", ".gitleaksignore", "SECURITY.md",
    ".pre-commit-config.yaml",
)
SECURITY_REMOVED = re.compile(r"gitleaks|codeql|pip-audit|uv-secure|osv-scanner|dependency-review|secret[- _]?scan|bandit|semgrep|zizmor", re.I)
SECURITY_ADDED = re.compile(r"permissions:\s*write-all|pull_request_target|--disable-?[a-z-]*(?:security|secure)|NOSEC|# nosec", re.I)


class ApproveGate(Model):
    """What `sm review approve-gate` found and did."""

    repo: str
    pr: int
    head: str = ""
    run: int = 0
    job: int = 0
    live: bool = True
    relabelled: bool = False  # the label was present and was removed first
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


def owner_only(files: list[str], diff: str) -> list[str]:
    """Why the owner must approve this change himself: one line per reason, empty for a routine gate change."""
    reasons = [f"{path}: paid review workflow" for path in files if any(fnmatch.fnmatchcase(path, glob) for glob in PAID_PATHS)]
    reasons += [f"{path}: security check" for path in files if any(fnmatch.fnmatchcase(path, glob) for glob in SECURITY_PATHS)]
    path = ""
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            path = raw.rsplit(" b/", 1)[-1]
            continue
        if raw.startswith(("+++", "---")) or raw[:1] not in ("+", "-"):
            continue
        sign, text = raw[0], raw[1:]
        if sign == "+" and PAID_LINES.search(text):
            reasons.append(f"{path}: enables a paid review ({text.strip()[:60]})")
        elif sign == "-" and SECURITY_REMOVED.search(text):
            reasons.append(f"{path}: removes a security check ({text.strip()[:60]})")
        elif sign == "+" and SECURITY_ADDED.search(text):
            reasons.append(f"{path}: weakens security ({text.strip()[:60]})")
    return list(dict.fromkeys(reasons))


def guard_job(gh: Gh, head: str) -> tuple[int, int, str]:
    """(run id, job id, conclusion) of the newest Gate guard check run of `head`.

    Raises:
        Refuse: No guard ran on the head, or its run cannot be named.
        Wait: The guard is still running.
    """
    data, why = gh.api(f"commits/{head}/check-runs", {"check_name": GUARD, "filter": "latest"})
    if why:
        raise Refuse(f"cannot read the checks of {head[:12]}: {why}", "sm why PR")
    runs = [run for run in (data or {}).get("check_runs", []) if run.get("name") == GUARD]
    if not runs:
        raise Refuse(f"no {GUARD} check ran on {head[:12]}: nothing to approve", "sm why PR")
    run = max(runs, key=lambda row: str(row.get("started_at") or ""))
    if run.get("status") != "completed":
        raise Wait(f"the {GUARD} job of {head[:12]} is still running", "the same command again when it finished")
    found = JOB_URL.search(str(run.get("details_url") or ""))
    if not found:
        raise Refuse(f"the {GUARD} check of {head[:12]} names no Actions job", "sm why PR")
    return int(found.group(1)), int(found.group(2)), str(run.get("conclusion") or "")


def approve_gate(gh: Gh, repo: str, pr: int, reason: str, dry_run: bool = False) -> ApproveGate:
    """Refuse an owner-only change, then label after the guard's run started and re-run the failed guard job."""
    result = ApproveGate(repo=repo, pr=pr, live=not dry_run)
    view, why = gh.try_json(["pr", "view", str(pr), "-R", repo, "--json", "state,headRefOid,labels,files"])
    if why or not isinstance(view, dict):
        raise Refuse(f"cannot read PR #{pr} of {repo}: {why or 'no answer'}", "sm why PR")
    if view.get("state") != "OPEN":
        raise Refuse(f"PR #{pr} of {repo} is {str(view.get('state')).lower()}, not open", "sm why PR")
    head = str(view.get("headRefOid") or "")
    files = [str(row.get("path")) for row in view.get("files") or []]
    diff = gh.run(["pr", "diff", str(pr), "-R", repo])
    if diff.rc or not diff.out.strip():
        raise Refuse(f"cannot read the diff of PR #{pr}: {gh.why(diff) if diff.rc else 'empty'}; the owner approves it himself", "sm why PR")
    reasons = owner_only(files, diff.out)
    if reasons:
        raise Refuse(f"PR #{pr} is the owner's own gate approval (paid review or security): " + "; ".join(reasons[:5]),
                     f"ask the owner to add {LABEL} to PR #{pr} himself")
    run, job, conclusion = guard_job(gh, head)
    if conclusion != "failure":
        raise Refuse(f"the {GUARD} job of {head[:12]} concluded {conclusion or 'nothing'}, not failure: nothing to re-run", "sm why PR")
    present = any(row.get("name") == LABEL for row in view.get("labels") or [])
    result.head, result.run, result.job, result.relabelled = head, run, job, present
    steps = ([f"remove {LABEL}"] if present else []) + [f"add {LABEL}", "comment the reason", f"re-run {GUARD} job {job} of run {run}"]
    if dry_run:
        result.lines = [f"DRY RUN PR #{pr} {head[:12]}: would " + ", ".join(steps) + "; nothing changed"]
        return result
    if present:
        _, why = gh.api(f"issues/{pr}/labels/{LABEL}", method="DELETE")
        if why:
            raise Refuse(f"could not remove {LABEL} from PR #{pr}: {why}; nothing else changed", "the same command again")
    _, why = gh.api(f"issues/{pr}/labels", method="POST", fields={"labels[]": LABEL})
    if why:
        raise Refuse(f"could not add {LABEL} to PR #{pr}: {why}" + (" (it was removed: add it again)" if present else ""), "the same command again")
    _, why = gh.api(f"issues/{pr}/comments", method="POST", fields={"body": f"Gate change approved ({LABEL}) at {head}: {reason}"})
    noted = "" if not why else f"; the reason comment failed: {why}"
    _, why = gh.api(f"actions/jobs/{job}/rerun", method="POST")
    if why:
        raise Refuse(f"{LABEL} is on PR #{pr}, but the re-run of {GUARD} job {job} failed: {why}{noted}", "the same command again")
    result.lines = [f"APPROVED PR #{pr} {head[:12]}: " + ", ".join(steps[:-1]) + f"; re-run {GUARD} job {job} of run {run}{noted}",
                    f"NEXT sm why {pr}"]
    return result


@native("review approve-gate", writes=True, help=H(
    "Approve a routine gate change so the Gate guard sees it: add gate-change-approved now and re-run the failed guard job.",
    "Use when the Gate guard of a reviewed, CI-green routine gate PR failed (also when the label was added before its run).",
    "on GitHub: removes a present gate-change-approved label, adds it, comments the reason on the PR and re-runs the failed "
    "Gate guard job of the head (and the jobs that need it); --dry-run changes nothing.",
    "sm review approve-gate 144 --repo OWNER/heinzel-plugins --reason \"routine action bump, reviewed\"",
    "sm why PR, once the re-run guard finished",
    "Refuses, changing nothing, when the PR is not open, its diff cannot be read, it switches a paid model review on or\n"
    "weakens a security check (owner rule: the owner adds the label himself), no Gate guard ran on the head, or it did not\n"
    "fail. Exit 75 while the guard still runs."))
def review_approve_gate(pr: int = typer.Argument(..., metavar="PR", help="The pull request number."),
                        repo: str = typer.Option("", "--repo", metavar="OWNER/NAME", help="The repository (default: the setting `repo`)."),
                        reason: str = typer.Option(..., "--reason", metavar="TEXT", help="Why the gate change is routine (recorded on the PR)."),
                        dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change, change nothing.")) -> ApproveGate:
    rt = runtime()
    repo = repo or str(rt.settings.get("repo") or "")
    if not REPOSITORY.fullmatch(repo):
        raise Refuse(f"--repo {repo!r} is not OWNER/NAME (and the setting `repo` is empty)", "sm review approve-gate --help", code=2)
    if not reason.strip():
        raise Refuse("--reason must say why the gate change is routine", "sm review approve-gate --help", code=2)
    providers: Any = rt.providers
    return approve_gate(Gh(providers.commands, repo=repo, clock=providers.clock), repo, pr, reason.strip(), dry_run)

