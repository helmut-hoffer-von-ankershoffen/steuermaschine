"""`sm ship WORKTREE`: the one verb that takes a head from its worktree to a merged PR, as a driver over `sm head admit`.

It adds no step of its own: it hands the head to the `head admit` pipeline (local check, push, PR, queue) and, after the
queue step, can wait for the PR to merge. The queue arms GitHub auto-merge and GitHub merges it on green; a PR the
diff guard flags waits for its review.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import typer

from steuermaschine import config
from steuermaschine.engine import Engine, Options, Refuse, Report, Wait
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import live_changed, native, runtime, switch_pending, writers_paused

from ..pipelines.common import run
from ..pipelines.head_admit import identify, pipeline, protected_changes, repository_review_required
from . import lock
from .release_lib.binding import core_repo
from .ship_lib import early, pr, prepare, route

POLL_SECONDS = 60  # between two reads of the PR and the queue while waiting for the merge


class ShipResult(Model):
    """What `sm ship` did: the run's phase and next command, the inputs it derived, and how the wait ended."""

    worktree: str
    status: str = ""
    phase: str = ""
    next: str = ""
    waiting_on: str = ""
    trap: str = ""
    derived: list[str] = []
    pr: int | None = None
    merged: bool = False
    exit: int = 0
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "head"


def _given(store: Any, pl: Any, key: str, set_: list[str] | None) -> dict[str, Any]:
    """The inputs that stay as they are: the ones remembered by an earlier run of this head, then the ones of --set."""
    names = pl.inputs
    kept: dict[str, Any] = dict((store.load(f"runs.{pl.id}", key) or {}).get("inputs") or {})
    for pair in set_ or []:
        name, eq, value = pair.partition("=")
        if not eq or name not in names:
            raise Refuse(f"--set {pair}: expected NAME=VALUE with NAME one of: {', '.join(names)}", code=2)
        kept[name] = value
    return kept


def engine() -> Engine:
    rt = runtime()
    return Engine(rt.project.name, rt.providers, rt.settings, rt.project.lanes, out=rt.say)


def _repo() -> str:
    repo = str(runtime().settings.get("repo") or "")
    if "/" not in repo:
        raise Refuse("no repository: set repo (OWNER/NAME)", "sm self config", code=2)
    return repo


def outcome(number: int) -> tuple[str, str]:
    """(merged | closed | queued | dropped | needs work, detail) for one PR: GitHub first, then the queue. Read-only."""
    rt = runtime()
    data, _why = Gh(rt.providers.commands, repo=_repo()).try_json(["pr", "view", str(number), "-R", _repo(), "--json", "state"])
    state = str((data or {}).get("state") or "").upper() if isinstance(data, dict) else ""
    if state == "MERGED":
        return "merged", ""
    if state == "CLOSED":
        return "closed", "the PR was closed without a merge"
    entry = next((e for e in run("queue list", active=False).entries if str(e.pr) == str(number)), None)
    if entry is None:
        if not state:  # GitHub could not be read: the missing entry proves nothing
            return "unknown", "GitHub could not be read and the PR has no queue entry"
        return "dropped", "the PR is not in the queue any more"
    if entry.status == "merged":
        return "merged", ""
    if entry.status == "needs work":
        return "needs work", entry.detail or "the queue marked it needs work"
    return "queued", entry.detail


def wait_for_merge(number: int, minutes: int) -> None:
    """Poll until the PR merged (return), closed or was dropped (Refuse), or the ceiling passed (Wait, exit 75)."""
    clock = runtime().providers.clock
    ceiling = clock.now() + minutes * 60
    while True:
        state, detail = outcome(number)
        if state == "merged":
            return
        if state not in ("queued", "unknown"):
            raise Refuse(f"PR #{number} will not merge: {state}" + (f" ({detail})" if detail else ""), f"sm why {number}")
        if (pid := switch_pending(runtime().providers.commands, clock.now())) is not None:
            raise Wait(f"a promote (pid {pid}) is switching the live sm: the wait ends here; run the same command again", "the promote")
        if clock.now() + POLL_SECONDS > ceiling:
            raise Wait(f"PR #{number} is {state}, not merged after {minutes} minutes" + (f" ({detail})" if state == "unknown" else ""), "the merge queue")
        with writers_paused():
            clock.sleep(POLL_SECONDS)
        if live_changed():
            raise Wait("another sm is live now: the wait ends here; run the same command again", "the new version")


def _pr(store: Any, pl: Any, key: str) -> int | None:
    value = ((store.load(f"runs.{pl.id}", key) or {}).get("data") or {}).get("pr")
    return int(str(value)) if str(value or "").isdigit() else None


def queued_row(number: int, head: str) -> dict[str, Any]:
    """The queue's own entry of Core's PR NUMBER at HEAD, or {}."""
    from .queue import _load, _queue

    items: list[dict[str, Any]] = _load(_queue())["items"]
    return next((i for i in items if i.get("key") == str(number) and i.get("guarded_head") == head), {})


def guard_note(rt: Any, subject: Any, number: int | None, authorized: bool = False, fixes_main: bool = False) -> list[str]:
    """What the merge rule will still ask for when the head of PR NUMBER changes protected paths; [] when nothing or
    when the operator authorized this head. It only says so, with the whole command: the authorization is the operator's decision."""
    if number is None or authorized:
        return []
    from .queue_lib import auto_arm

    ctx: Any = SimpleNamespace(providers=rt.providers, settings=rt.settings, subject=subject)
    try:
        row = queued_row(number, subject.key)
        if (row.get("guard_authorization") or {}).get("head") == subject.key:
            return []
        changed = protected_changes(ctx)
        if not changed or repository_review_required(ctx):
            return []  # nothing protected, or the pipeline's own review stop holds it
    except Refuse as exc:
        return [f"GUARD    not checked whether PR #{number} changes protected paths: {exc.message}"]
    repair = fixes_main or bool(row.get("fixes_main"))
    return [f"GUARD    PR #{number} changes protected paths ({', '.join(changed[:6])}): CI green is not enough, the merge needs a guard "
            "authorization (an operator decision; again after main moves). Read the diff of these paths, then:",
            f"         {auto_arm.authorize_command({**row, 'pr': number, 'guarded_head': subject.key, 'fixes_main': repair})}",
            f'         (or sm ship WORKTREE --live{" --fixes-main" if repair else ""} --authorize-guard "REASON" for a head not pushed yet)']


def _summary(worktree: str, report: Report, derived: list[str], pr: int | None, merged: bool) -> ShipResult:
    lines = [*report.lines(), *([f"DERIVED  {', '.join(derived)}"] if derived else []), *([f"MERGED   PR #{pr}"] if merged else [])]
    return ShipResult(worktree=worktree, status=report.status, phase=report.phase, next=report.next, waiting_on=report.waiting_on, trap=report.trap,
                      derived=derived, pr=pr, merged=merged, exit=report.exit_code, lines=lines)


def queue_pr(number: str, live: bool, reason: str | None) -> ShipResult:
    """`sm ship PR`: guard the diff and queue one open PR (the old `sm head ship PR`)."""
    from . import ship as head

    if not live:
        raise Refuse(f"queueing PR #{number} writes the merge queue: add --live", f"sm ship {number} --live", code=2)
    done = head.head_ship(pr=number, reason=reason or None, reviewed_head=None, fix_forward=False, fix_for=[], reviewed=None, dry_run=False)
    return ShipResult(worktree=number, status=done.verdict, phase=f"PR #{number}: {done.verdict}", pr=int(number), exit=done.exit_code,
                      next=f"sm why {number}", lines=[*done.lines, *done.errors])


def show_plan(rt: Any, worktree: str, given: dict[str, str], no_queue: bool, authorized: bool, hold: bool = False) -> ShipResult:
    """`sm ship WORKTREE --plan`: the checked route and no step."""
    if other_repo(rt, worktree) is None:
        store, pl = rt.providers.store, pipeline()
        _given(store, pl, "", [f"{name}={value}" for name, value in given.items()])  # the names the pipeline takes
        given = {**_given(store, pl, identify(rt.providers, rt.settings, worktree).key, None), **given}
    lines = route.plan(rt, worktree, given, configured=core_repo(), no_queue=no_queue, authorized=authorized, hold=hold)
    again = f"sm ship {worktree} --live" + (" --no-queue" if no_queue else "") + (" --hold" if hold else "")
    return ShipResult(worktree=worktree, status="plan", phase="route checked, nothing run", next=again, lines=[*lines, f"NEXT     {again}"],
                      trap="", waiting_on="", derived=[], pr=None)


def mark_bead(rt: Any, bead: str, worktree: str, live: bool, plan: prepare.Plan | None = None) -> list[str]:
    """Name WORKTREE on the shipped bead (metadata `worktree`, docs/bead-schema.md 2.4): with --live and a bead only.
    Never stops a ship: a tracker that cannot be read or written is one line of the output."""
    if not live or not bead or bead == "none":
        return []
    from .tasks_lib import fields, handoffs

    try:
        key = handoffs.branch_key(plan.repo, plan.branch) if plan else ""
        s = fields.Schema(rt)
        with s.t.writing():
            return [f"BEAD     {fields.mark_worktree(s, bead, worktree, key)}"]
    except (Refuse, Wait) as exc:
        return [f"BEAD     worktree not recorded on {bead}: {exc}"]


def other_repo(rt: Any, worktree: str) -> str | None:
    """The `owner/name` of the worktree's origin when it is not the core repository, else None (also when unreadable)."""

    found = rt.providers.commands.run(["git", "-C", worktree, "remote", "get-url", "origin"], timeout=30)
    url = str(found.out).strip() if found.rc == 0 else ""
    name = re.sub(r"\.git$", "", re.sub(r"^.*github\.com[:/]", "", url))
    return name if name and "/" in name and name.lower() != core_repo().lower() else None


def open_elsewhere(rt: Any, worktree: str, repo: str, live: bool, given: dict[str, str], no_queue: bool = False,
                   authorize: str | None = None, hold: bool = False) -> ShipResult:
    """Another repository: the old `sm head pr` (checks, one push, the PR, the queue entry)."""
    from pathlib import Path

    from . import gallery_sync
    from . import ship as head

    plugins, where = gallery_sync.is_plugins(repo), Path(worktree).expanduser().resolve()
    gallery = gallery_sync.fold(rt, where) if plugins else []  # what sm check regenerated, committed before main is merged in
    plan = prepare.prepare(rt.providers.commands, worktree, given, configured=core_repo(), live=live)  # merges main when behind, derives bead and title, refuses once, before anything else
    title, bead = plan.inputs.get("title", ""), plan.inputs.get("bead", "none")
    if not title:
        raise Refuse("no title: the commit subjects of the branch could not be read", f"sm ship {worktree} --set title=\"type(scope): title\"", code=2)
    early.report(rt, worktree, meta=False, reviewed=bool(given.get("reviewed")))  # head pr checks the commits itself, before its push
    gallery += mark_bead(rt, bead, worktree, live, plan)
    if plugins:
        gallery += gallery_sync.into_head(rt, where)  # a fresh gallery in the shipped commit, or a refusal naming the command
    done = head.head_pr(bead=bead, title=title, body_file=Path(given["body"]) if given.get("body") else None,
                        reason=given.get("reviewed") or None, worktree=Path(worktree), live=live, no_queue=no_queue, authorize_guard=authorize, hold=hold)
    number = next((int(m.group(1)) for line in done.lines if (m := re.search(r"PR #(\d+)", line))), None)
    return ShipResult(worktree=worktree, status=done.verdict, phase=f"{repo}: {done.verdict}", pr=number, exit=done.exit_code,
                      next=f"sm why {number}" if number else f"sm ship {worktree} --live", derived=plan.derived,
                      lines=[*gallery, *done.lines, *done.errors, *([f"DERIVED  {', '.join(plan.derived)}"] if plan.derived else [])])


def red_main(rt: Any) -> tuple[bool, str]:
    """(whether a repair of main may go first, why). What the queue recorded counts before GitHub is asked: main's failure, or red
    ratings of Sonar. Then the newest push run and the newest Mac lane that ended. No answer is no refusal: a repair must not hang on that."""
    from .queue import _queue  # the queue module bound to the configured records and state, as `sm queue` builds it
    from .queue_lib import core_facts, sonar_main
    from .rc_timer import ended, judge_main, main_runs

    queue = _queue()
    pinned = queue.load().get("main_failure") or {}
    if pinned.get("databaseId"):
        return True, f"main is red: run {pinned['databaseId']} at {str(pinned.get('headSha'))[:8]} failed"
    if ratings := sonar_main.red(queue):
        return True, f"main is red: {ratings}"
    policy = core_facts.safe()
    rows, why = main_runs(Gh(rt.providers.commands, repo=core_repo(), timeout=20.0, clock=rt.providers.clock), core_repo(), policy.workflow_file) if policy else (
        [], "Core's release policy cannot be read")
    if not rows:
        return True, f"GitHub does not say whether main is red ({why}); going on as if it were"
    if red := judge_main(rows, None)[0]:
        return True, f"main is red: {red}"
    going = [f"run {r['databaseId']} at {str(r.get('headSha'))[:8]}" for r in rows if r.get("status") != "completed"]
    return False, ("main is not red: no failure is recorded, and " + ("the newest push run and the newest Mac lane that ended were green" if ended(rows) else
                   "none of its newest runs has ended with a result") + (f"; still going: {', '.join(going[:3])}" if going else ""))


@contextlib.contextmanager
def goes_first(rt: Any, worktree: str) -> Iterator[None]:
    """The repair of main in WORKTREE goes first on this machine while the block runs (steuermaschine.runlock, `hold_others`)."""
    with lock.lock_of().hold_others(Path(worktree)) as other:
        rt.say(f"sm ship: the repair in {Path(other).name} goes first already; this one waits like the others" if other else
               "sm ship: this repair goes first: no other gate, check or suite starts on this machine until it is pushed; what runs already goes on")
        yield


@native("ship", writes=True, help=H(
    "Take one change from its worktree to a merged PR: check, push, open the PR, arm auto-merge (via the merge queue); optionally wait.",
    "Use when a change is committed in its own worktree and should go out; type it again after every stop.",
    "state on this machine; with --live also one push, the PR and one queue entry. Waiting only reads.",
    "sm ship ~/Code/heinzel-fix --live --wait 45 --set bead=abc --set title=\"fix(web): short title\"",
    "the NEXT line it prints (a review stop names the digest and the brief); exit 75: the same command again",
    "WORKTREE of the core repository: the core pipeline below. A worktree of another repository (its origin decides, for\n"
    "example the plugins repository): checks, one push, the PR and the queue entry, with the title from --set title or the last\n"
    "commit subject and the bead from --set bead. A PR number instead of a worktree: queue that open PR (with --live; a\n"
    "flagged PR needs --set reviewed=\"review: FILE\").\n"
    "Before the first check, in one pass: the repository is read from the origin (core, plugins, acme, sf, the public steuermaschine,\n"
    "heinzel-management); a branch behind origin/main gets main merged in by sm (subject \"chore: merge origin/main\"; a conflict is\n"
    "aborted and named); the bead comes from --set bead, a `Bead:` trailer of a commit, or a bead id in the branch name, else `none`;\n"
    "the title from --set title or the newest conventional commit subject. What cannot be found is ONE refusal naming the exact\n"
    "--set, before any check. With --live a bead in building or review gets the metadata worktree (<host>:<path>) of WORKTREE.\n"
    "DERIVED in the output says what was found. A plugins worktree first gets every stale screenshot\n"
    "gallery regenerated (deterministic capture, no agent) and the regenerated files into the head commit (amended while unpushed,\n"
    "else one docs(screenshots) commit); a gallery that cannot be regenerated refuses, naming the exact command.\n"
    "The queue loop arms GitHub auto-merge (squash, pinned to the guarded head; off during a Core release freeze) only when the merge queue's checks, the\n"
    "merge rule (main an ancestor of a Core change, the protected-path verdict) and the red-main hold pass, one Core PR at a time; a red main is reverted.\n"
    "steuermaschine and heinzel-management have no queue entry: their PR merges when its required checks are green.\n"
    "No packet, no plan slot: Core's CI runs the full matrix on every PR. One blocking stop is kept: a head that changes .github/, the\n"
    "release, publish, PyPI or acceptance scripts, quarantine.toml, the coverage config or a conftest.py stops with the digest of exactly\n"
    "those paths; a different agent records `sm review verdict DIGEST --approve`, then run this again with --approved DIGEST.\n"
    "The diff guard stays too: a flagged PR is queued only with --set reviewed=\"review: FILE\" or the operator's\n"
    "--authorize-guard REASON, which the queue step receives with the pushed head (as `sm queue add [REPO] N --expected-head SHA\n"
    "--authorize-guard REASON`); it also covers a Core change that changes protected paths. It does not waive CI. Only with a\n"
    "WORKTREE: an open PR's operator authorization is `sm queue add [REPO] N --expected-head SHA --authorize-guard \"REASON\"`.\n"
    "--plan: print the route of this head (main, check, protected paths, push and PR, merge tier, release) and check it, then stop:\n"
    "no step runs and nothing is written but a fetch. A route that cannot be taken (dirty tree, main as branch, a merge conflict,\n"
    "no title, a commit the push step refuses) is refused.\n"
    "--no-queue: everything up to the open PR (check, push, PR, diff guard), then stop before the queue with exit 0: the PR is\n"
    "open and not queued. The same command without --no-queue queues it. Not with a PR number or --wait.\n"
    "--hold, for a repository without a merge queue (steuermaschine): opens the PR with the label sm-hold, and neither the queue loop nor\n"
    "`sm queue auto` merges it until `sm queue add sm N --expected-head SHA` releases exactly that head (a new push is held again).\n"
    "The hold is written before the push. A merge by hand on GitHub is not stopped. Use it while a review is open.\n"
    "Also before the first check: the commits are read as the push step will read them (a subject over the limit refuses here), and\n"
    "what the diff guard will flag is named (GUARD lines; authorized only by --authorize-guard).\n"
    "A Core change that changes protected paths ends with a GUARD line naming the paths and the authorization command.\n"
    "A check step the run lock refuses as a repeat of a failure on the same tree: when only the machine's load failed a test,\n"
    "`sm check WORKTREE --rerun-flaky REASON` runs it once more and writes the receipt; then this command again.\n"
    "The full unit and integration suite is the pull request's own CI run. Core's CI narrows a small change to the tests it can\n"
    "affect (its scripts/ci_focus.py says so); then, and for a tree whose suite was red here, the suite runs here before the push,\n"
    "once per git tree, only when no release step runs or waits on this host. --suite local runs it here by choice. --suite ci\n"
    "with --suite-reason REASON leaves it to CI also for a narrowed change: recorded, counted, and the push hook runs in full.\n"
    "--fixes-main, for the change that makes a red main green (refused while main is not red): while this command checks and pushes, no other gate, check or suite\n"
    "starts on this machine (at most 30 minutes; what runs already goes on, and so do commands of a few seconds), and the PR is\n"
    "queued with --fixes-main. The hold ends with the command, before --wait.\n"
    "--wait MINUTES, after the queue step: exit 0 when the PR merged, exit 1 with the reason when it was closed or the queue dropped it,\n"
    "exit 75 when the ceiling is reached (run it again to keep waiting)."))
def ship(worktree: str = typer.Argument(..., metavar="WORKTREE", help="The clean worktree of the head, on its own work branch; or an open PR number."),
         live: bool = typer.Option(False, "--live", help="Also run the steps that write outside this machine (push and PR, queue)."),
         approved: str = typer.Option("", "--approved", metavar="SHA256", help="The digest a different agent approved at the protected-path stop."),
         author: str = typer.Option("", "--as", metavar="NAME", help="Who drives this run; the reviewer must be someone else."),
         set_: list[str] | None = typer.Option(None, "--set", metavar="NAME=VALUE", help="An input of `head admit` (remembered)."),
         wait: int | None = typer.Option(None, "--wait", min=1, metavar="MINUTES", help="After the queue step, wait up to MINUTES for the PR to merge."),
         no_queue: bool = typer.Option(False, "--no-queue", help="Open the PR (check, push, PR, diff guard) and stop before the merge queue."),
         hold: bool = typer.Option(False, "--hold", help="A repository without a merge queue: open the PR and hold it until `sm queue add sm N --expected-head SHA`."),
         authorize_guard: str | None = typer.Option(None, "--authorize-guard", metavar="REASON",
                                                    help="The operator's guard authorization: the queue step gets it with the pushed head; never waives CI."),
         suite: str = typer.Option("", "--suite", metavar="local|ci", help="`local`: run the full suite here before the push; `ci`: leave it to CI whatever CI runs, needs --suite-reason."),
         suite_reason: str = typer.Option("", "--suite-reason", metavar="REASON", help="With --suite ci: why; recorded for the commit and counted in `sm status --metrics`."),
         fixes_main: bool = typer.Option(False, "--fixes-main", help="The change that makes a red main green: it goes first on this machine and in the queue."),
         plan_only: bool = typer.Option(False, "--plan", help="Print the checked route of this head and run no step.")) -> ShipResult:
    rt = runtime()
    given = {pair.partition("=")[0]: pair.partition("=")[2] for pair in set_ or []}
    if no_queue and (worktree.isdigit() or wait is not None or "no_queue" in given):
        raise Refuse("--no-queue opens a PR from a worktree: not with a PR number, --wait or --set no_queue", f"sm ship {worktree} --live --no-queue", code=2)
    suite, suite_reason = (value.strip() if isinstance(value, str) else "" for value in (suite, suite_reason))  # a direct call leaves them unset
    if suite == "local" and not suite_reason and not worktree.isdigit() and not {"suite_ci", "suite_local"} & set(given):
        pass
    elif suite not in ("", "ci") or bool(suite) != bool(suite_reason) or (suite and (len(suite_reason) < 8 or worktree.isdigit() or {"suite_ci", "suite_local"} & set(given))):
        raise Refuse("--suite takes `local` (run the full suite here) or `ci` with --suite-reason REASON (8 characters or more), and a WORKTREE",
                     f'sm ship {worktree} --live --suite ci --suite-reason "REASON"', code=2)
    hold = hold is True  # a direct call leaves the option unset
    if hold and (worktree.isdigit() or wait is not None or no_queue or other_repo(rt, worktree) is None):
        raise Refuse("--hold opens a PR from a worktree of a repository without a merge queue: not with a PR number, --wait, --no-queue or "
                     "a Core worktree (there --no-queue opens the PR and queues nothing)", f"sm ship {worktree} --live --no-queue", code=2)
    if hold and (why := pr.unholdable(str(other_repo(rt, worktree)))):
        raise Refuse(why, f"sm ship {worktree} --live --no-queue", code=2)
    authorize = authorize_guard.strip() if isinstance(authorize_guard, str) else None  # a direct call leaves the option unset
    if authorize is not None and (not authorize or worktree.isdigit() or no_queue or given.get("reviewed") or "authorize_guard" in given):
        fix = (f'sm queue add {worktree} --expected-head SHA --authorize-guard "REASON"   (another repository: sm queue add REPO {worktree} ...)'
               if worktree.isdigit() else f'sm ship {worktree} --live --authorize-guard "REASON"')
        raise Refuse("--authorize-guard needs a written reason and a worktree whose head this command pushes; not with a PR number, --no-queue, "
                     "--set reviewed or --set authorize_guard (an open PR: sm queue add [REPO] N --expected-head SHA --authorize-guard \"REASON\")",
                     fix, code=2)
    fixes_main = fixes_main is True  # a direct call leaves the option unset
    if fixes_main and (worktree.isdigit() or plan_only is True or other_repo(rt, worktree) is not None):
        raise Refuse("--fixes-main ships the repair of Core's main from its worktree: not with a PR number (sm queue add N --fixes-main), --plan or "
                     "another repository", f"sm ship {worktree} --live", code=2)
    if fixes_main:
        red, why = red_main(rt)
        if not red:
            raise Refuse(f"--fixes-main holds every other check of this machine back and lets the PR go before others: {why}", f"sm ship {worktree} --live")
        rt.say(f"sm ship: {why}")
    if plan_only is True:  # a direct call leaves the option unset
        if live or wait is not None or worktree.isdigit():
            raise Refuse("--plan reads one worktree and runs no step: not with --live, --wait or a PR number", "sm ship WORKTREE --plan", code=2)
        return show_plan(rt, worktree, given, no_queue, bool(authorize), hold)
    if worktree.isdigit():
        return queue_pr(worktree, live, given.get("reviewed"))
    if (origin := other_repo(rt, worktree)) is not None:
        return open_elsewhere(rt, worktree, origin, live, given, no_queue, authorize, hold)
    pl = pipeline()
    _given(rt.providers.store, pl, "", set_)  # refuses a --set of a name the pipeline does not take, before anything is touched
    plan = prepare.prepare(rt.providers.commands, worktree, given, configured=core_repo(), live=live)  # main merged when behind; repository, bead, title found; ONE refusal, before the check
    subject = identify(rt.providers, rt.settings, worktree)  # after the merge: the head of this run
    store = rt.providers.store
    kept = _given(store, pl, subject.key, set_)
    inputs = {**plan.inputs, **kept, "no_queue": "yes" if no_queue else "",  # --set wins, then what this head remembers, then what was derived
              "suite_ci": suite_reason, "suite_local": "yes" if suite == "local" else "", "authorize_guard": authorize or "",
              "fixes_main": "yes" if fixes_main else ""}  # --no-queue, --suite and --authorize-guard hold for this run only
    early.report(rt, worktree, meta=True, reviewed=bool(inputs.get("reviewed")))  # before the check: what the push or queue step would stop on
    for line in mark_bead(rt, str(inputs.get("bead", "none")), worktree, live, plan):
        rt.say(line)
    with goes_first(rt, worktree) if fixes_main else contextlib.nullcontext():
        report = engine().advance(pl, worktree, Options(live=live, approved=approved, author=author or config.environment().steuermaschine_agent or "coordinator", inputs=inputs))
    number = _pr(store, pl, subject.key)
    if no_queue and report.status == "refused" and not report.exit_code and number is not None:  # the planned stop before the queue
        result = _summary(worktree, report, plan.derived, number, False)
        return result.model_copy(update={"status": "open", "phase": f"PR #{number} is open and not queued (--no-queue)", "next": f"sm ship {worktree} --live",
                                         "lines": [*result.lines, *guard_note(rt, subject, number, fixes_main=fixes_main)]})
    guard = guard_note(rt, subject, number, bool(authorize), fixes_main) if report.status == "finished" and not report.exit_code else []
    if wait is None or report.status != "finished" or report.exit_code:
        result = _summary(worktree, report, plan.derived, number, False)
        return result.model_copy(update={"lines": [*result.lines, *guard]})
    if number is None:
        raise Refuse("the run finished but no PR is recorded for this head: nothing to wait for", "sm queue list")
    for line in [*report.lines(), *guard]:  # said before the wait: it will not end well without the authorization
        rt.say(line)
    wait_for_merge(number, wait)
    return _summary(worktree, report, plan.derived, number, True)
