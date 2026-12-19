"""`sm release rc [COMMIT]`: request one release candidate (RC) of Core on its PR-tested base.

It prints the plan (commit, next RC version, the base rule, what an RC publishes) and Core's readiness, read only:
Core's cut job on main and the owner's settings. While anything there is missing it dispatches nothing and exits 75
(NOT-READY), naming the Core pull request or the owner setting that is missing. When all is in place it dispatches
Core's cut workflow on main and records the request time, where the G1 clock of the RC view starts. It never sets a
variable, a secret, a ruleset or an environment.

Review unit: this file and `release_lib/rc.py`.
"""

from __future__ import annotations

from datetime import UTC, datetime

import typer

from steuermaschine import WAITING
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.native import native, runtime

from .release_ci import client
from .release_lib import rc
from .release_lib.binding import core_repo


def record_request(commit: str, at: float, version: str) -> None:
    store = runtime().providers.store
    kept = list((store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}).get("requests") or [])
    stamp = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, {"requests": [{"at": stamp, "commit": commit, "version": version}, *kept][: rc.REQUESTS_KEPT]})


@native("release rc", writes=True, help=H(
    "Request one release candidate (RC) of Core on its PR-tested base: the plan, Core's readiness, then the dispatch.",
    "Use when a merged change should reach the edge Macs, PyPI and TestFlight as an RC now (G1: request to published <= 30 min).",
    "only when Core's cut job and the owner's settings are in place: dispatches Core's cut workflow on main and records the "
    "request time in the state store. Otherwise nothing (GitHub reads only); it never changes a setting.",
    "sm release rc", "sm status --metrics (the RC view: stages and G1); sm why X.Y.ZrcN",
    "COMMIT: a commit on main (default: main's head); Core's cut job takes the newest tested base at or before it.\n"
    "The version is X.Y.ZrcN: X.Y.Z the next stable, N from the tags. READINESS lists, read only, Core's cut job on main\n"
    "and each owner setting (the deploy key secret, the release/* and v* rulesets, the Mac signing environment's tag rule,\n"
    "the channel variable); no iOS setting: the driver's follower uploads the candidate's iOS build. `MISSING` names the Core pull request or the owner setting, `UNKNOWN` one that cannot be read.\n"
    "Exit 75 NOT-READY: something is missing or unreadable (fail closed), nothing was dispatched; 0: dispatched (or --dry-run with everything ready); 2: COMMIT is not on main."))
def release_rc(commit: str = typer.Argument("", metavar="[COMMIT]", help="A commit on Core's main; default: main's head."),
               dry_run: bool = typer.Option(False, "--dry-run", help="Print the plan and the readiness; dispatch nothing.")) -> rc.RcPlan:
    requested = runtime().providers.clock.now()
    gh, repo = client(), core_repo()
    sha, on_main, why = rc.resolve(gh, repo, commit or "main")
    if not sha:
        raise Refuse(f"cannot read the commit {commit or 'main'} of {repo}: {why}", "sm release rc", code=2 if commit else 1)
    if not on_main:
        raise Refuse(f"{sha[:12]} is not on main{f' ({why})' if why else ''}: an RC is cut from a merged commit only", "sm release rc", code=2)
    found, why = rc.tags(gh, repo)
    checks, workflow = rc.readiness(gh, repo)
    plan = rc.RcPlan(commit=sha, requested=commit, on_main=True, version=rc.next_rc(found) if not why else "", checks=checks)
    if why:
        plan.lines.append(f"UNKNOWN  the tags could not be read ({why}); Core's cut job numbers the RC itself")
    if rc.blocking(checks):  # missing or unreadable: fail closed
        plan.exit = WAITING
        plan.lines.append(f"NOT-READY: {rc.summary(checks)}; nothing dispatched")
        return plan
    plan.ready = True
    if dry_run:
        plan.lines.append("READY: --dry-run, nothing dispatched")
        return plan
    args = ["workflow", "run", rc.CUT_WORKFLOW, "-R", repo, "--ref", "main"]
    if commit:
        if not rc.takes_commit(workflow):
            raise Refuse(f"Core's {rc.CUT_WORKFLOW} takes no input `commit`; it cuts from main's newest tested base", "sm release rc", code=2)
        args += ["-f", f"commit={sha}"]
    done = gh.run(args)
    if done.rc:
        raise Refuse(f"dispatching {rc.CUT_WORKFLOW} failed: {gh.why(done)}", "sm release rc", code=1)
    record_request(sha, requested, plan.version)
    plan.dispatched = True
    plan.run_url = f"https://github.com/{repo}/actions/workflows/{rc.CUT_WORKFLOW}"
    plan.lines.append(f"DISPATCHED {rc.CUT_WORKFLOW} on main ({plan.run_url}); watch the stages: sm status --metrics")
    return plan
