"""`sm pr update N`: bring a pull request's branch up to date with main the way a builder does, never GitHub's way.

GitHub's update-branch writes a merge commit with its own subject; that subject tripped the private-term deny-list on
sm #109 and #110 (0.9.59), and both PRs had to be rebuilt. This command merges origin/main into the PR's branch in a
local worktree with the subject `chore: merge origin/main` (the commit hooks run), and pushes it under the run lock
through the push hooks: never a force, never a rebase, never --no-verify. The agent guard refuses
`gh pr update-branch` and `gh api .../update-branch` and names this command.

The worktree: --worktree PATH, else the one worktree of the repository's main clone (setting brief_clones under
brief_code_dir) that has the PR's branch checked out, else a new worktree `<clone>-update-N` beside the clone.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import typer

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime
from steuermaschine.protocols import Result

from .queue_lib import hzlib

SUBJECT = "chore: merge origin/main"
SHA = re.compile(r"[0-9a-f]{40}")


class PrUpdated(Model):
    """What `sm pr update` did to one pull request's branch."""

    repo: str
    number: int
    branch: str = ""
    worktree: str = ""
    before: str = ""
    after: str = ""
    merged: bool = False  # a merge commit was made
    pushed: bool = False
    note: str = ""

    def render(self) -> list[str]:
        head = f"{self.repo}#{self.number} {self.branch} in {self.worktree}"
        if not self.merged:
            return [f"{head}: {self.note or 'already contains origin/main; nothing to do'}"]
        return [f"{head}: merged origin/main as {self.after[:8]} ({SUBJECT}) on {self.before[:8]}" + (f" ({self.note})" if self.pushed and self.note else ""),
                f"pushed {self.after[:8]} to origin/{self.branch}" if self.pushed else (self.note or "not pushed")]


def resolve_repo(repo: str | None) -> tuple[str, str]:
    """(OWNER/NAME, short word of brief_clones) of --repo: a short word (core, plugins, sm, ...) or OWNER/NAME; default Core."""
    text = (repo or "").strip()
    if not text or text.lower() == "core":
        return hzlib.CORE, "core"
    if "/" not in text:
        full = hzlib.queue_repos().get(text.lower())
        if not full:
            raise Refuse(f"unknown repository {text!r}", "sm pr update --help   (core, plugins, acme, sf, sm or OWNER/NAME)", code=2)
        text = full
    word = next((w for w, r in hzlib.queue_repos().items() if w and r.lower() == text.lower()), "")
    return text, "core" if text.lower() == hzlib.CORE.lower() else word


def main_clone(rt: Any, word: str) -> Path:
    """The main clone of the repository with the short word WORD (setting brief_clones under brief_code_dir)."""
    from .briefs_lib.builder import BriefSettings, get
    from .coord_lib.base import optional_path, tracker_dir

    settings = rt.settings.of("heinzel") if hasattr(rt.settings, "of") else rt.settings  # the plugin's table
    clones: dict[str, str] = dict(get(settings, "brief_clones"))
    known = hzlib.queue_repos()
    full = known.get(word, "")
    word = next((w for w in clones if w == word or (full and known.get(w, "").lower() == full.lower())), word)  # `sm` or `steuermaschine`
    if word not in clones:
        raise Refuse(f"no main clone of {word or 'this repository'} is configured", "sm self config   (setting brief_clones), or pass --worktree PATH", code=2)
    code = optional_path(settings, "brief_code_dir", BriefSettings) or tracker_dir(settings).parent
    return Path(code) / clones[word]


def find_worktree(rt: Any, clone: Path, branch: str, number: int) -> Path:
    """The worktree of CLONE with BRANCH checked out; one is added beside the clone when there is none."""
    run = rt.providers.commands.run
    listed = run(["git", "-C", str(clone), "worktree", "list", "--porcelain"], timeout=30)
    if listed.rc:
        raise Refuse(f"cannot list the worktrees of {clone}: {(listed.err or listed.out).strip()[:200]}", "pass --worktree PATH", code=1)
    path = ""
    for line in listed.out.splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and path:
            return Path(path)
    target = clone.parent / f"{clone.name}-update-{number}"
    fetched = run(["git", "-C", str(clone), "fetch", "--quiet", "origin", branch], timeout=300)
    if fetched.rc:
        raise Refuse(f"cannot fetch origin/{branch}: {(fetched.err or fetched.out).strip()[:200]}", "pass --worktree PATH", code=1)
    has_local = not run(["git", "-C", str(clone), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], timeout=30).rc
    argv = ["worktree", "add", str(target), branch] if has_local else ["worktree", "add", "-b", branch, str(target), f"origin/{branch}"]
    added = run(["git", "-C", str(clone), *argv], timeout=300)
    if added.rc:
        raise Refuse(f"cannot add a worktree for {branch}: {(added.err or added.out).strip()[:200]}", "pass --worktree PATH", code=1)
    return target


def update(rt: Any, repo: str, word: str, number: int, worktree: str | None, push: bool) -> PrUpdated:
    run = rt.providers.commands.run
    info = hzlib.ghj("pr", "view", str(number), "-R", repo, "--json", "state,headRefName,headRefOid,isCrossRepository", default=None)
    if not isinstance(info, dict) or not info.get("state"):
        raise Refuse(f"cannot read {repo}#{number}", "sm why " + str(number), code=1)
    if info["state"] != "OPEN":
        raise Refuse(f"{repo}#{number} is {str(info['state']).lower()}: nothing to update", "sm why " + str(number), code=1)
    if info.get("isCrossRepository"):
        raise Refuse(f"{repo}#{number} comes from a fork: its branch is not ours to push", "sm why " + str(number), code=1)
    branch, head = str(info.get("headRefName") or ""), str(info.get("headRefOid") or "")
    if not branch or not SHA.fullmatch(head):
        raise Refuse(f"{repo}#{number}: its branch or head cannot be read", "sm why " + str(number), code=1)
    where = Path(worktree).expanduser() if worktree else find_worktree(rt, main_clone(rt, word), branch, number)
    out = PrUpdated(repo=repo, number=number, branch=branch, worktree=str(where), before=head)

    def git(*args: str, timeout: float = 120) -> Any:
        return run(["git", "-C", str(where), *args], timeout=timeout)

    def need(done: Any, what: str) -> str:
        if done.rc:
            raise Refuse(f"{what}: {(done.err or done.out).strip()[:300]}", f"git -C {where} status", code=1)
        return str(done.out).strip()

    on = need(git("rev-parse", "--abbrev-ref", "HEAD"), f"{where} is not a git worktree")
    if on != branch:
        raise Refuse(f"{where} has {on} checked out, not the PR's branch {branch}", "pass the PR's worktree with --worktree PATH", code=2)
    if need(git("status", "--porcelain"), "git status failed"):
        raise Refuse(f"{where} has uncommitted changes; commit them on {branch} first", f"git -C {where} status", code=1)
    need(git("fetch", "--quiet", "origin", "main", branch, timeout=300), "cannot fetch origin")
    local = need(git("rev-parse", "HEAD"), "cannot read the local head")
    resumed = False
    if local != head:
        if not git("merge-base", "--is-ancestor", local, head).rc:
            need(git("merge", "--ff-only", "--quiet", head), f"cannot fast-forward to the PR head {head[:8]}")
        elif own_merges(git, head, local):
            resumed = True  # an earlier run merged and was stopped before or during the push: nothing is merged twice
        else:
            raise Refuse(f"the local {branch} ({local[:8]}) has commits the PR head {head[:8]} does not; push or drop them first",
                         f"git -C {where} log {head[:8]}..HEAD", code=1)
    current = not git("merge-base", "--is-ancestor", "origin/main", "HEAD").rc
    if current and not resumed:
        out.after, out.note = head, "already contains origin/main; nothing to do"
        return out
    merged = Result(0, "", "") if current else git("merge", "--no-ff", "-m", SUBJECT, "origin/main", timeout=300)
    if merged.rc:
        conflicts = git("diff", "--name-only", "--diff-filter=U").out.split()
        git("merge", "--abort")
        listed = ", ".join(conflicts[:8]) + (f" and {len(conflicts) - 8} more" if len(conflicts) > 8 else "")
        raise Refuse((f"origin/main does not merge cleanly into {branch}: conflicts in {listed}" if conflicts else
                      f"the merge of origin/main into {branch} failed (a hook refused it?): {(merged.err or merged.out).strip()[:300]}")
                     + "; nothing was pushed and the worktree is back at the PR head",
                     f"resolve it in {where}: git merge origin/main, commit as `{SUBJECT}`, then git push", code=1)
    out.merged, out.after = True, need(git("rev-parse", "HEAD"), "cannot read the merge commit")
    if resumed:
        out.note = "resumed: the merge commit of an interrupted run"
    if not push:
        out.note = f"not pushed (--no-push); push it with: git -C {where} push origin HEAD:refs/heads/{branch}"
        return out
    from .ship_lib import deps

    pushed = run([*deps.gate(), "git", "-C", str(where), "push", "origin", f"HEAD:refs/heads/{branch}"], timeout=3600)
    if pushed.rc:
        raise Refuse(f"the push of {out.after[:8]} to origin/{branch} was refused or timed out: {(pushed.err or pushed.out).strip()[-300:]}; "
                     "the merge commit stays in the worktree",
                     f"fix the cause, then run sm pr update {number} again: it pushes this merge commit and merges nothing twice", code=1)
    out.pushed = True
    return out


def own_merges(git: Any, head: str, local: str) -> bool:
    """LOCAL is the PR head plus nothing but merges of origin/main this command made (subject SUBJECT, the second parent on
    origin/main): what an interrupted run leaves behind. A commit of any other kind is never pushed from here."""
    listed = git("log", "--first-parent", "--format=%P%x09%s", f"{head}..{local}")
    rows = [line.split("\t", 1) for line in str(listed.out).splitlines() if line.strip()]
    if listed.rc or not rows or git("merge-base", "--is-ancestor", head, local).rc:
        return False
    for parents, subject in ([*row, ""][:2] for row in rows):
        other = parents.split()
        if len(other) != 2 or subject != SUBJECT or git("merge-base", "--is-ancestor", other[1], "origin/main").rc:
            return False
    own = git("rev-list", "--count", f"{head}..{local}", "^origin/main")  # every commit beyond the head that main does not have
    return not own.rc and str(own.out).strip() == str(len(rows))


@native("pr update", writes=True, help=H(
    "Merge origin/main into a pull request's branch in a local worktree and push it: never GitHub's update-branch.",
    "Use when a PR is behind main (BEHIND), or a check needs main's newest commits; instead of `gh pr update-branch`.",
    "one merge commit `chore: merge origin/main` on the PR's branch (commit hooks run), pushed under the run lock through the "
    "push hooks; with --no-push only the local commit. A new worktree beside the main clone when none has the branch.",
    "sm pr update 109 --repo sm", "sm queue add (the head moved: queue the new head), or sm why 109",
    "--repo: a short word (core, plugins, acme, sf, sm) or OWNER/NAME; default Core. Never forces, rebases or skips a hook;\n"
    "a conflict aborts the merge and names the files. A PR already containing origin/main is left alone. Stopped after\n"
    "the merge and before the push (a timeout under load)? Run it again: it pushes the merge commit it finds."))
def pr_update(number: int = typer.Argument(..., metavar="N", min=1, help="The pull request number."),
              repo: str | None = typer.Option(None, "--repo", metavar="REPO", help="The repository: core, plugins, acme, sf, sm or OWNER/NAME (default: Core)."),
              worktree: str | None = typer.Option(None, "--worktree", metavar="PATH", help="The worktree with the PR's branch checked out; default: found or added beside the main clone."),
              no_push: bool = typer.Option(False, "--no-push", help="Only make the local merge commit; push it yourself.")) -> PrUpdated:
    full, word = resolve_repo(repo)
    return update(runtime(), full, word, number, worktree, not no_push)
