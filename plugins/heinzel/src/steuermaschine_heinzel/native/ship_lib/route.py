"""`sm ship WORKTREE --plan`: the route of one head, printed and checked before any step. Reads only.

The same readers as the steps themselves (`prepare`, `early`, the protected-path rule of `head admit`), so the plan and
the run agree. A route that cannot be taken is refused here, before a check, a push or a queue entry.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from steuermaschine import verdicts
from steuermaschine.engine import Refuse

from ...pipelines.head_admit import protected_changes, repository_review_required
from .. import suite
from ..queue_lib import direct, hzlib
from . import early, prepare, repos

TRACKING = f"{hzlib.OWNER}/heinzel-management"


def refuse_dirty(commands: Any, worktree: str) -> None:
    """The PR step refuses a dirty tree: say it before the check, not after it."""
    rc, out = prepare.git(commands, worktree, "status", "--porcelain")
    if rc == 0 and out:
        raise Refuse(f"sm ship stopped before any check; nothing was pushed: uncommitted changes ({len(out.splitlines())} paths; untracked "
                     "files count), commit or remove them", f"git -C {worktree} status", code=2)


def behind_main(commands: Any, worktree: str) -> bool:
    """Whether main must be merged in first; refuses when that merge conflicts (read by merge-tree, nothing written)."""
    if prepare.git(commands, worktree, "merge-base", "--is-ancestor", "origin/main", "HEAD")[0] != 1:
        return False
    rc, out = prepare.git(commands, worktree, "merge-tree", "--write-tree", "--name-only", "--no-messages", "HEAD", "origin/main")
    if rc == 1:
        names = ", ".join(out.splitlines()[1:7]) or "unknown"
        raise Refuse(f"sm ship stopped before any check: merging origin/main conflicts in: {names}; resolve it by hand",
                     f"git -C {worktree} merge origin/main", code=2)
    return True


def release_step(repo: str) -> str:
    low = repo.lower()
    if low == hzlib.CORE.lower():
        return "the merge releases nothing: sm release drive X.Y.Z, its own step"
    if low == hzlib.SM.lower():
        return "automatic: green main CI after the merge releases sm (release.yml)"
    if low.endswith("-plugins"):
        return "automatic for a plugin whose version the merge raises (main CI, then its release)"
    if low == TRACKING.lower():
        return "none: the merged records are in use"
    return "none by sm"


def merge_step(repo: str, no_queue: bool, hold: bool = False) -> str:
    if hold:
        return f"--hold: the PR stays open until {direct.release_command(repo, 'N')}"
    if no_queue:
        return "--no-queue: stops at the open PR, nothing is queued"
    if not repos.queued(repo):
        return "no queue entry: the PR merges when its required checks are green"
    if repo.lower() == hzlib.CORE.lower():
        return "merge queue: armed one Core PR at a time on green checks with main an ancestor of the head; squash"
    return "merge queue: merges on green checks; squash"


def plan(rt: Any, worktree: str, given: dict[str, str], *, configured: str, no_queue: bool = False, authorized: bool = False, hold: bool = False) -> list[str]:
    """The lines of the route of WORKTREE's head; Refuse when the route cannot be taken. Writes nothing but what a
    fetch writes."""
    commands = rt.providers.commands
    refuse_dirty(commands, worktree)
    found = prepare.prepare(commands, worktree, given, configured=configured, live=False)
    if not found.repo:
        raise Refuse(f"cannot read the origin of {worktree}: no route without a repository", f"git -C {worktree} remote -v", code=2)
    rc, head = prepare.git(commands, worktree, "rev-parse", "HEAD")
    if rc or not head:
        raise Refuse(f"cannot read the head of {worktree}", f"git -C {worktree} log -1", code=2)
    if prepare.git(commands, worktree, "rev-list", "--count", "origin/main..HEAD") == (0, "0"):
        raise Refuse(f"the head {head[:8]} has no commit over origin/main: nothing to ship", f"git -C {worktree} log -3", code=2)
    behind = behind_main(commands, worktree)
    if problems := early.meta_problems(rt, worktree):
        raise Refuse("\n".join(["sm ship stopped before any check; nothing was pushed:", *(f"  {n}. {p}" for n, p in enumerate(problems, 1))]),
                     f"sm ship {worktree} --plan", code=2)
    findings = [] if given.get("reviewed") else early.guard_findings(rt, worktree)
    core = found.repo.lower() == hzlib.CORE.lower()

    protected = "none: no blocking review of paths for this repository"
    if core:
        ctx: Any = SimpleNamespace(providers=rt.providers, settings=rt.settings,
                                   subject=SimpleNamespace(key=head, facts={"worktree": worktree}))
        changed = protected_changes(ctx)
        if changed and repository_review_required(ctx):
            protected = f"STOP for a second agent's verdict on: {', '.join(changed[:6])}"
        elif changed:
            protected = (f"changes {', '.join(changed[:6])}: the merge needs an operator authorization"
                         + (" (given)" if authorized else " (--authorize-guard REASON)"))
        else:
            protected = "no protected path changed"
    receipt, _why = verdicts.check_receipt(rt.providers.store, head)
    check = (f"already green for {head[:8]}" if receipt is not None and not behind else "sm check: the focused checks of what the head changes") if core \
        else "the repository's own push checks (sm head pr)"
    evidence = suite.receipt(rt.providers.store, rt.providers.commands, Path(worktree), [str(word) for word in suite.setting(rt, "suite_command")]) if core and not behind else None
    full = ("; then the full suite: " + (suite.of_receipt(Path(worktree), evidence).line() if evidence else "it runs unless only documents, web or plugin files changed")) if core else ""
    guard = "FLAG: queued only with --set reviewed=\"review: FILE\" or --authorize-guard REASON" if findings else \
        ("passed by the given review" if given.get("reviewed") else "no finding")
    return [f"PLAN     {found.repo} {found.branch} at {head[:8]}: bead={found.inputs.get('bead', 'none')}, title={found.inputs.get('title', '')!r}",
            f"1 main       {'behind: origin/main is merged in first (no conflict)' if behind else 'contains origin/main'}",
            f"2 check      {check}{full}",
            f"3 protected  {protected}",
            f"4 push, PR   one push of the head, the PR, the diff guard: {guard}",
            f"5 merge      {merge_step(found.repo, no_queue, hold)}",
            f"6 release    {release_step(found.repo)}",
            *findings]
