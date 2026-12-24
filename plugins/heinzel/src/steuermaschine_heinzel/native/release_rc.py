"""`sm release build [COMMIT]`: request one release candidate (RC) of Core on its PR-tested base.

It prints the plan (commit, next RC version, the base rule, what an RC publishes) and Core's readiness, read only:
Core's cut job on main and the owner's settings. While anything there is missing it dispatches nothing and exits 75
(NOT-READY), naming the Core pull request or the owner setting that is missing. When all is in place it dispatches
Core's cut workflow on main, records the request time, where the G1 clock of the RC view starts, and starts
`sm release rc-follow`, which approves the signing and starts TestFlight. It never sets a
variable, a secret, a ruleset or an environment.

Review unit: this file and `release_lib/rc.py`.
"""

from __future__ import annotations

from datetime import UTC, datetime

import typer

from steuermaschine import WAITING
from steuermaschine.engine import Refuse
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.native import native, runtime
from steuermaschine.protocols import Busy

from . import rc_follow
from .release_ci import client
from .release_lib import rc
from .release_lib.binding import core_repo


def dispatch(gh: Gh, repo: str, args: list[str], plan: rc.RcPlan, at: float, tags: list[str]) -> None:
    """Persist intent before the one non-idempotent call. Never repeat an uncertain dispatch."""
    store = runtime().providers.store
    check = f"gh run list -R {repo} --workflow {rc.CUT_WORKFLOW} --event workflow_dispatch"
    stamp = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    request = {"at": stamp, "commit": plan.commit, "version": plan.version, "state": rc.CUTTING}
    try:
        with store.lock(rc.REQUEST_KIND):
            before = store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)
            kept = list((before or {}).get("requests") or [])
            pending = (before or {}).get("pending")
            if pending:
                if f"v{pending['version']}" not in tags:
                    raise Refuse(f"previous build dispatch at {pending['at']} is unconfirmed; inspect it before retrying", check)
                kept.insert(0, pending)  # its tag appeared since the interrupted dispatch
            store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, {"pending": request, "requests": kept})
            done = gh.run(args, retry=False)
            if done.rc:
                if done.rc == 127 or any(f"(HTTP {code})" in done.err for code in (400, 401, 403, 404, 422)):
                    if before is None:
                        store.delete(rc.REQUEST_KIND, rc.REQUEST_KEY)
                    else:
                        store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, before)
                raise Refuse(f"dispatching {rc.CUT_WORKFLOW} failed: {gh.why(done)}", check, code=1)
            plan.dispatched = True
            try:
                store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, {"requests": [request, *kept][: rc.REQUESTS_KEPT]})
            except OSError:
                plan.lines.append(f"Dispatch succeeded but its receipt remains pending. Do not retry. Check with {check}.")
    except Busy as error:
        raise Refuse("another build dispatch is in progress", check) from error
    except OSError as error:
        raise Refuse("cannot save the build request, check its state before retrying", check) from error


@native("release build", writes=True, help=H(
    "Request one build of Core on its PR-tested base: the plan, Core's readiness, then the dispatch.",
    "Use when a merged change should reach the hosts on the Dev channel, PyPI and TestFlight as a build now (G1: request to published <= 30 min).",
    "only when Core's cut job and the owner's settings are in place: dispatches Core's cut workflow on main and records the "
    "request time in the state store; its follower approves the verified signing and starts TestFlight. Otherwise nothing (GitHub reads only); it never changes a setting.",
    "sm release build", "sm status --metrics (the build view: stages and G1); sm why X.Y.ZrcN",
    "COMMIT: a commit on main (default: main's head); Core's cut job takes the newest tested base at or before it.\n"
    "The version is X.Y.ZrcN: X.Y.Z the next stable, N from the tags; or the next plain X.Y.Z when Core's variable\n"
    "RELEASE_CHANNELS names beta, whose files a promotion later makes the release. READINESS lists, read only, Core's cut job on main\n"
    "and each owner setting (the deploy key secret, the release/v*rc* and v* rulesets, the Mac signing environment's tag rule,\n"
    "the channel variable); no iOS setting: the controller's follower uploads its iOS app. `MISSING` names the Core pull request or the owner setting, `UNKNOWN` one that cannot be read.\n"
    "Exit 75 NOT-READY: something is missing or unreadable (fail closed), nothing was dispatched; 0: dispatched (or --dry-run with everything ready); 2: COMMIT is not on main."))
def release_rc(commit: str = typer.Argument("", metavar="[COMMIT]", help="A commit on Core's main; default: main's head."),
               dry_run: bool = typer.Option(False, "--dry-run", help="Print the plan and the readiness; dispatch nothing.")) -> rc.RcPlan:
    requested = runtime().providers.clock.now()
    gh, repo = client(), core_repo()
    sha, on_main, why = rc.resolve(gh, repo, commit or "main")
    if not sha:
        raise Refuse(f"cannot read the commit {commit or 'main'} of {repo}: {why}", "sm release build", code=2 if commit else 1)
    if not on_main:
        raise Refuse(f"{sha[:12]} is not on main{f' ({why})' if why else ''}: a build is cut from a merged commit only", "sm release build", code=2)
    found, why = rc.tags(gh, repo)
    checks, workflow = rc.readiness(gh, repo)
    plain, unread = rc.plain_numbers(gh, repo)
    version, no_number = rc.next_version(gh, repo, found, plain) if not why else ("", "")
    plan = rc.RcPlan(commit=sha, requested=commit, on_main=True, version=version, checks=checks, plain=plain)
    if plain:
        plan.publishes = [p for p in plan.publishes if not p.startswith("PyPI")]  # only a release goes there: with its promotion
    if why:
        plan.lines.append(f"UNKNOWN  the tags could not be read ({why}); Core's cut job numbers the build itself")
    why = why or no_number or unread
    if rc.blocking(checks):  # missing or unreadable: fail closed
        plan.exit = WAITING
        plan.lines.append(f"NOT-READY: {rc.summary(checks)}; nothing dispatched")
        return plan
    if no_number:
        plan.exit = WAITING
        plan.lines.append(f"NOT-READY: {no_number}; nothing dispatched")
        return plan
    plan.ready = True
    if dry_run:
        plan.lines.append("READY: --dry-run, nothing dispatched")
        return plan
    args = ["workflow", "run", rc.CUT_WORKFLOW, "-R", repo, "--ref", "main"]
    if commit:
        if not rc.takes_commit(workflow):
            raise Refuse(f"Core's {rc.CUT_WORKFLOW} takes no input `commit`; it cuts from main's newest tested base", "sm release build", code=2)
        args += ["-f", f"commit={sha}"]
    if not plan.version:  # a request is followed by its version
        raise Refuse(f"the next number is not known ({why}); nothing dispatched", "sm release build", code=WAITING)
    if cutting := [r for r in rc.open_requests(runtime().providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)) if r["state"] == rc.CUTTING]:
        raise Refuse(f"the cut of {cutting[0]['version']} requested at {cutting[0]['at']} has no tag yet; the next one starts when it is tagged or failed",
                     "sm release rc-follow", code=WAITING)
    dispatch(gh, repo, args, plan, requested, found)
    plan.run_url = f"https://github.com/{repo}/actions/workflows/{rc.CUT_WORKFLOW}"
    try:
        rc_follow.start()
        plan.lines.append(f"followed to its publication by `sm release rc-follow` (log {rc_follow.LOG})")
    except OSError as error:  # the cut runs; the queue tick starts the follower again
        plan.lines.append(f"the follower did not start ({error}); the queue tick starts it, or: sm release rc-follow")
    plan.lines.append(f"DISPATCHED {rc.CUT_WORKFLOW} on main ({plan.run_url}); watch the stages: sm status --metrics")
    return plan
