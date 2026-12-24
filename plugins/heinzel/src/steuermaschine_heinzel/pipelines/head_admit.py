"""`sm head admit WORKTREE`: one head from a clean worktree to a queued PR, as one resumable engine pipeline.

    check -> suite -> protected review (STOP, only for protected paths) -> pr* -> queue*

Core's CI runs the full matrix on every PR, so nothing is admitted first: no packet, no plan slot. One blocking STOP
is kept: a head that changes `.github/`, the release, publish, PyPI or acceptance scripts, `quarantine.toml`, the
coverage config or a `conftest.py` stops until a different agent approves the digest of exactly those paths
(`sm review verdict`). The diff guard of `head pr` stays too (a flagged PR is queued only with --set reviewed=...).
Every other head is queued and merges when CI and Sonar are green on its exact head.

The suite step leaves the full unit and integration suite to the pull request's CI when that runs everything; for a change
that Core's CI narrows to the tests it can affect, for a tree whose suite was red here, and with `sm ship --suite local` it
runs here before the push (`sm check --suite`). A change of documents, web or plugin files alone needs none.

Each step runs the existing native command (`check`, `head pr`, `queue add`) through its review gate; nothing here
reimplements one. The state is kept per head (the exact SHA); a new head is a new run that supersedes the old one.
(* writes outside this machine: only with --live.)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from steuermaschine import USAGE, verdicts
from steuermaschine.engine import Ctx, Pipeline, Refuse, ReviewStop, Step, Subject, Wait, identify_head, need_check
from steuermaschine.fetching import NOT_ANSWERED
from steuermaschine.github import Gh
from steuermaschine.native import live_changed, switch_later, unit

from .. import dropped_release
from .. import state as statedir
from ..native import pr_owned, protected
from ..native import suite as suite_evidence
from ..native.queue_lib import hzlib
from .common import need, ok, run

VERB = "admit"
BINDS = ("head",)
INPUTS = {
    "bead": "the bead this head closes (for the PR)",
    "title": "the PR title, at most 72 characters",
    "body_file": "a file with the PR body (default: `Bead BEAD.`)",
    "reviewed": "the written reason of an independent review, when the diff guard flagged the PR",
    "no_queue": "non-empty: open the PR and stop before the queue (`sm ship --no-queue`); empty again queues it",
    "suite_ci": "the reason to leave the full suite to the pull request's CI (`sm ship --suite ci --suite-reason`), for this run only",
    "suite_local": "non-empty: run the full suite here before the push, for this run only (`sm ship --suite local`)",
    "fixes_main": "non-empty: this head makes a red main green, and is queued so (`sm ship --fixes-main`), for this run only",
    "authorize_guard": "the operator's reason for `sm queue add --authorize-guard`, pinned to the pushed head (`sm ship --authorize-guard`)",
}
TRAPS = {
    "check": "Fix ALL findings in ONE commit: every correction is a new head and a new run of CI.",
    "suite": "A test that fails here fails on CI too: fix it in the same commit; never push around a red suite.",
    "protected review": "The reviewer reads the changed protected paths themselves, not the author's summary; any new commit changes the digest.",
    "pr": "One push, the checked commit, under the run lock: never push the head by hand while this run is open.",
    "queue": "A green PR unmerged after 15 minutes is an incident, not a wait: sm queue why PR.",
}


def anchor() -> None:
    """Anchor of the review unit of `sm head admit`: this module and every first-party file it imports."""


def identify(providers: Any, settings: dict[str, Any], worktree: str) -> Subject:
    subject = identify_head(providers, settings, worktree)
    if retired := dropped_release.dropped_heads(statedir.root()).get(subject.key):
        raise Refuse(retired.reason(), "sm queue list")
    subject.fingerprint = {"head": subject.key}
    return subject


# ----------------------------------------------------------------------------- local check
def check_probe(ctx: Ctx) -> str | None:
    receipt, _why = verdicts.check_receipt(ctx.providers.store, ctx.subject.key)
    note = "; ".join(filter(None, (verdicts.deferred_note(receipt), verdicts.taken_over_note(receipt))))
    if receipt is None:
        return None
    return f"`sm check` is green for {ctx.subject.key[:12]}" + (f"; {note}" if note else "")


def not_ready(lines: list[str]) -> str:
    """The refusal of a failed `sm check`, in full: the first line names the checks that failed (it becomes the phase),
    the lines below are every failure with its fix, as the check printed them. The passed checks are left out; nothing
    is cut (a cut text hid the one finding behind the passes, and the check had to run again to read it)."""
    shown = [line.rstrip() for line in lines if line.strip()]
    names = [line.strip().removeprefix("[FAIL] ").split(":")[0] for line in shown if line.strip().startswith("[FAIL]")]
    verdict = next((i for i, line in enumerate(shown) if line.startswith("NOT READY")), None)
    detail = shown[verdict + 1:] if verdict is not None and shown[verdict + 1:] else [line for line in shown if "[PASS]" not in line]
    return "\n".join([f"NOT READY: {', '.join(names) or 'the check'} failed", *detail])


def check(ctx: Ctx) -> str:
    wt = ctx.subject.facts["worktree"]
    with switch_later():  # a new version would have to adopt the receipt, and this command would end without its push
        report = run("check", worktree=Path(wt), extended=True)  # nobody waits at the keyboard for the 90 s answer; it only ran everything twice
    if getattr(report, "exit_code", 0):
        why = not_ready(report.render())
        load = f'   (only the machine\'s load failed it: sm check {wt} --rerun-flaky "REASON", then this command again)' if "--rerun-flaky" in why else ""
        raise Refuse(why, f"fix all of it in one commit, then: sm head admit {wt}{load}")
    if live_changed():  # as after the suite: the other steps belong to the version that is live now
        raise Wait("another sm is live since the check started; the receipt is kept, so it does not run again", "the new version; run the same command again")
    later = getattr(report, "ci_must_run", None)
    return f"READY at {ctx.subject.key[:12]}" + (f"; deferred to CI: {', '.join(later)}" if later else "")


# ----------------------------------------------------------------------------- the full local suite
def suite_probe(ctx: Ctx) -> str | None:
    wt = Path(ctx.subject.facts["worktree"])
    found = suite_evidence.receipt(ctx.providers.store, ctx.providers.commands, wt, [str(word) for word in suite_evidence.setting(ctx, "suite_command")])
    return suite_evidence.of_receipt(wt, found, ctx.subject.key).line() if found else None


def suite(ctx: Ctx) -> str:
    if reason := str(ctx.inputs.get("suite_ci") or ""):
        return suite_evidence.leave_to_ci(ctx, Path(ctx.subject.facts["worktree"]), reason)
    if not ctx.inputs.get("suite_local") and not suite_evidence.failed_here(ctx, Path(ctx.subject.facts["worktree"])):
        full, why = suite_evidence.full_ci_run(ctx, Path(ctx.subject.facts["worktree"]))
        if full:
            return f"the pull request's own full CI run is the proof ({why})"
        ctx.say(f"the full suite runs here before the push: {why}")
    line = str(ok("check", worktree=Path(ctx.subject.facts["worktree"]), suite_=True).render()[0])
    if live_changed():  # the lock was free while the tests ran: the other steps belong to the version that is live now
        raise Wait(f"another sm is live since the tests started ({line}); the receipt is kept, so they do not run again", "the new version; run the same command again")
    return line


# ----------------------------------------------------------------------------- the blocking review of protected paths
def _text_at(ctx: Ctx, wt: str, rev: str, path: str) -> str | None:
    done = ctx.providers.commands.run(["git", "-C", wt, "show", f"{rev}:{path}"], timeout=120)
    return str(done.out) if done.rc == 0 else None


def protected_changes(ctx: Ctx) -> list[str]:
    """The paths this head changes against main that need a blocking review. A diff that cannot be read refuses (fail closed)."""
    wt = ctx.subject.facts["worktree"]
    # Match the hosted inventory, which includes the removed source of each rename.
    done = ctx.providers.commands.run(["git", "-C", wt, "diff", "--no-renames", "--name-only", "-z", "origin/main...HEAD"], timeout=120)
    if done.rc != 0:
        raise Refuse(f"cannot read the changed paths of {wt} against origin/main: {(done.err or done.out).strip()[:200]}", f"git -C {wt} fetch origin main")
    names = [n for n in str(done.out).split("\0") if n]
    try:
        found = protected.matches(names, protected.execution_inputs(_text_at(ctx, wt, "origin/main", "scripts/focused_plan.py")))
    except ValueError as exc:
        raise Refuse(str(exc), f"git -C {wt} fetch origin main") from None
    if "pyproject.toml" in names:
        base = ctx.providers.commands.run(["git", "-C", wt, "merge-base", "origin/main", "HEAD"], timeout=120)
        if base.rc != 0 or protected.pyproject_weakens(_text_at(ctx, wt, str(base.out).strip(), "pyproject.toml"), _text_at(ctx, wt, "HEAD", "pyproject.toml")):
            found.add("pyproject.toml")
    return sorted(found)


def protected_blobs(ctx: Ctx, paths: list[str]) -> dict[str, str]:
    """Each protected path with the id of its content at HEAD (`removed` when HEAD deletes it)."""
    wt = ctx.subject.facts["worktree"]
    out = {}
    for path in paths:
        done = ctx.providers.commands.run(["git", "-C", wt, "rev-parse", f"HEAD:{path}"], timeout=120)
        out[path] = str(done.out).strip() if done.rc == 0 and str(done.out).strip() else "removed"
    return out


def repository_review_required(ctx: Ctx) -> bool:
    repo = _repo(ctx)
    if hzlib.requires_independent_review(repo):
        return True
    remote = ctx.providers.commands.run(["git", "-C", ctx.subject.facts["worktree"], "remote", "get-url", "origin"], timeout=20)
    origins = {f"https://github.com/{repo}", f"git@github.com:{repo}", f"ssh://git@github.com/{repo}"}
    return bool(remote.rc) or remote.out.strip().removesuffix("/").removesuffix(".git").lower() not in {url.lower() for url in origins}


def protected_review(ctx: Ctx) -> tuple[str, str, str]:
    changed = protected_changes(ctx)
    if not changed or not repository_review_required(ctx):
        return "", "", ""  # nothing protected: no stop
    head, wt = ctx.subject.key, ctx.subject.facts["worktree"]
    digest, record = protected.record(protected_blobs(ctx, changed))
    command = f"sm check {wt}"
    need_check(ctx.providers.store, digest, head, command)
    path = statedir.path(f"ship/protected/{head[:12]}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record)
    brief = (f"Review the protected paths changed by {ctx.subject.label} at {head[:12]}: {', '.join(changed)}.\n"
             f"Read the diff of exactly these paths (git -C {wt} diff origin/main...HEAD -- PATH). Approve the digest {digest[:12]}... only if they weaken no "
             "gate, test, threshold or publish step. The digest is sha256 of the record: each protected file with the id of its content at this head; "
             "your verdict counts for exactly this head (--head): a new head needs a new verdict.")
    return digest, brief, str(path)


def _repo(ctx: Ctx) -> str:
    repo = str(ctx.settings.get("repo") or "")
    if "/" not in repo:
        raise Refuse("no repository: set repo (OWNER/NAME); a run or commit is never looked up in the current directory's repository",
                     "sm self config", code=USAGE)
    return repo


def _gh(ctx: Ctx) -> Gh:
    return Gh(ctx.providers.commands, repo=_repo(ctx))


# ----------------------------------------------------------------------------- PR and queue
def current_pr_matches(ctx: Ctx, number: int) -> bool:
    repo, branch = _repo(ctx), ctx.subject.facts["branch"]
    view, why = _gh(ctx).try_json(["pr", "view", str(number), "-R", repo, "--json", pr_owned.IDENTITY_FIELDS], timeout=15, retry=False)
    return (not why and isinstance(view, dict) and view.get("headRefOid") == ctx.subject.key
            and not pr_owned.identity_problems(view, repo, number, branch))


def pr_probe(ctx: Ctx) -> str | None:
    evidence = pr_owned.pending_pr(ctx.providers.store, _repo(ctx), ctx.subject.facts["branch"], ctx.subject.key)
    number, guard = evidence.get("number"), evidence.get("guard")
    if type(number) is not int or number <= 0 or guard not in ("done", "needs_review") or not current_pr_matches(ctx, number):
        return None
    ctx.data.update(pr=number, guard=guard)
    return f"PR #{number} is open at this head and its guard ran"


def pr(ctx: Ctx) -> str:
    bead = need(ctx, "bead", "the bead this head closes")
    title = need(ctx, "title", "the PR title")
    body = ctx.inputs.get("body_file")
    done = run("head pr", bead=bead, title=title, body_file=Path(str(body)).expanduser() if body else None, reason=ctx.inputs.get("reviewed") or None,
               worktree=Path(ctx.subject.facts["worktree"]), live=True, no_queue=bool(ctx.inputs.get("no_queue")),
               authorize_guard=None if ctx.inputs.get("reviewed") else ctx.inputs.get("authorize_guard") or None)
    if done.verdict not in ("done", "needs_review"):
        if done.exit_code == 75:
            from steuermaschine.engine import Wait

            text = "; ".join(done.errors + done.lines)[:500]
            pending = pr_owned.pending_pr(ctx.providers.store, _repo(ctx), ctx.subject.facts["branch"], ctx.subject.key)
            waiting_on = ("GitHub" if NOT_ANSWERED in text else "the push lock or GitHub PR head readback" if pending
                          else "the push check (main CI or the run lock)")
            raise Wait(f"sm head pr: {text}", waiting_on)
        text = "; ".join(done.errors + done.lines)[:2000]  # the errors come first: a failed push names its hook and tests there
        raise Refuse(f"sm head pr refused: {text}")
    if not done.lines or not done.lines[-1].isdigit():
        raise Refuse("sm head pr did not report the confirmed PR number")
    ctx.data.update(guard=done.verdict, pr=int(done.lines[-1]))
    if ctx.inputs.get("no_queue"):
        return f"PR #{ctx.data['pr']} open, not queued" + ("" if done.verdict == "done" else "; the diff guard flagged it")
    return f"PR #{ctx.data['pr']} open" + (" and queued" if done.verdict == "done" else "; the diff guard flagged it")


def _marked(entry: Any, ctx: Ctx) -> bool:
    """The queued ENTRY has what this run was told to give it; else it is queued once more (what it has already stays)."""
    authorize = ctx.inputs.get("authorize_guard") and not ctx.inputs.get("reviewed")
    return (entry.fixes_main or not ctx.inputs.get("fixes_main")) and (entry.authorized_head == ctx.subject.key or not authorize)


def queue_probe(ctx: Ctx) -> str | None:
    number = ctx.data.get("pr")
    guard = ctx.data.get("guard")
    if not number or guard not in ("done", "needs_review") or not current_pr_matches(ctx, number):
        return None
    listed = run("queue list", active=True)
    repo, head = _repo(ctx).lower(), ctx.subject.key
    hit = next((entry for entry in listed.entries if (entry.repo.lower() == repo and str(entry.pr) == str(number)
                and entry.status in ("queued", "merging") and entry.guarded_head == head
                and (entry.reviewed_head == head if guard == "needs_review" else entry.reviewed_head in ("", head))
                and (entry.status == "merging" or _marked(entry, ctx)))), None)
    return f"PR #{number} is in the queue ({hit.status})" if hit else None


def queue(ctx: Ctx) -> str:
    number = ctx.data.get("pr")
    if not number:
        raise Refuse("no PR is known for this head: the pr step did not record one", f"sm head admit {ctx.subject.facts['worktree']}")
    if ctx.inputs.get("no_queue"):  # not a refusal of the head: the run stops here on purpose, exit 0
        raise Refuse(f"PR #{number} is open and not queued (--no-queue)", f"sm ship {ctx.subject.facts['worktree']} --live", code=0)
    if ctx.data.get("guard") not in ("done", "needs_review") or not current_pr_matches(ctx, number):
        raise Refuse(f"PR #{number} is missing exact identity or diff guard evidence for this head", f"sm head admit {ctx.subject.facts['worktree']}")
    reviewed = ctx.inputs.get("reviewed")
    expected_pin = not reviewed and not repository_review_required(ctx)
    authorize = None if reviewed else ctx.inputs.get("authorize_guard") or None
    expected_pin = expected_pin or authorize is not None
    repair = bool(ctx.inputs.get("fixes_main"))
    if ctx.data.get("guard") == "needs_review" and not reviewed and not expected_pin:
        raise Refuse(f"the diff guard flagged PR #{number}: an independent review first, then --set reviewed=\"review: FILE\"", f"sm head guard {number}")
    ok("queue add", pr=[str(number)], bead=ctx.inputs.get("bead") or None, reviewed=reviewed or None, reviewed_head=ctx.subject.key if reviewed else None,
       **({"expected_head": ctx.subject.key} if expected_pin and (authorize or not repair) else {}),  # the queue takes a repair without this pin, as `sm pr update` does
       **({"authorize_guard": authorize} if authorize else {}), **({"fixes_main": True} if repair else {}))
    return f"PR #{number} queued at {ctx.subject.key[:12]}"


def pipeline() -> Pipeline:
    steps = [
        Step("check", check, probe=check_probe, binds=BINDS, trap=TRAPS["check"], changes="the check receipt of this head on this machine (sm check)"),
        Step("suite", suite, probe=suite_probe, binds=BINDS, trap=TRAPS["suite"], changes="the suite receipt of this tree on this machine (sm check --suite)"),
        ReviewStop("protected review", protected_review, trap=TRAPS["protected review"], head=lambda ctx: ctx.subject.key),
        Step("pr", pr, probe=pr_probe, external=True, trap=TRAPS["pr"], changes="one push of the checked commit, the PR, the guard (sm head pr --live)",
             plan=lambda ctx: f"sm head pr {ctx.inputs.get('bead', 'BEAD')} TITLE --worktree {ctx.subject.facts['worktree']} --live"),
        Step("queue", queue, probe=queue_probe, external=True, trap=TRAPS["queue"], changes="one entry in the merge queue (sm queue add)",
             plan=lambda ctx: f"sm queue add {ctx.data.get('pr', 'PR')}"),
    ]
    return Pipeline("head", VERB, "Ship one head: local check, full suite, push, PR and queue (CI merges on green); resumable.",
                    steps, identify, inputs=INPUTS, when="Use when a head is committed in its own worktree and should ship.", example_arg="~/Code/heinzel-fix",
                    unit=unit("head admit", anchor))
