"""Everything `sm ship` needs, found BEFORE the first check: no round trip after a green check.

The old route asked for the bead and the title only after `sm check` had run, refused a branch that was behind main
only after the check too, and did not know the public repository at all. Each of those cost the builder a whole check
and a second `sm ship`. This module runs first and does three things:

  merge     a branch behind origin/main gets `origin/main` merged in by sm itself, with a conventional subject
            (`chore: merge origin/main`); a conflict is aborted, named, and ends the run before anything is checked.
            `sm check` measures from the merge-base, which is then the tip of main: only what the branch itself
            changes is checked again, never what the merge brought in
  derive    the repository from the origin remote (any of the four, `repos.known_repo`); the bead from `--set`, then a
            `Bead:` (or `Closes:`/`Refs:`) trailer of a commit of the branch, then a bead id in the branch name, else
            the plain `none`; the title from `--set`, else the subject of the newest commit of the branch that is a
            conventional subject of at most 72 characters
  refuse    what cannot be derived (no title, an origin that is none of the four, a work branch that is main, a
            dirty tree, a conflict) is listed in ONE refusal, each with the exact `--set` or command that fixes it

A command that fails (a scripted machine) leaves its part out and never refuses by itself: the steps after this one check the
same things and say so. But when GitHub does not answer the fetch of main, the run ends here (exit 75), and so it does when a
lock file in the clone stops every fetch: the checks would take minutes on an old main, and the push would then find out.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from steuermaschine import fetching
from steuermaschine.engine import Refuse, Wait

from ... import dropped_release
from ... import state as statedir
from ..queue_lib import hzlib
from . import repos

TITLE_MAX = 72
CONVENTIONAL = re.compile(r"(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([^)\s]+\))?!?: \S.*")
TRAILER = re.compile(r"^(?:bead|closes|refs)\s*:\s*([A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*)\s*$", re.IGNORECASE | re.MULTILINE)
BRANCH_BEAD = re.compile(r"(?:^|[/_-])(?:bead|bd)[-_/]([a-z0-9]{3,})|(heinzel-management-[a-z0-9]{3,})", re.IGNORECASE)
MERGE_SUBJECT = "chore: merge origin/main"
NOT_WORK = ("main", "master", "HEAD", "")
PROTECTED_BRANCHES = ("release/", "bump/")
RECORD = "\x1e"
FIELD = "\x1f"


@dataclass
class Plan:
    """What the preparation found: the repository, the inputs it derived (name -> value, with where each came from)."""

    repo: str = ""
    branch: str = ""
    merged: bool = False
    inputs: dict[str, str] = field(default_factory=dict)
    derived: list[str] = field(default_factory=list)


def git(commands: Any, worktree: str, *args: str, timeout: float = 120) -> tuple[int, str]:
    done = commands.run(["git", "-C", worktree, *args], timeout=timeout)
    return int(done.rc), str(done.out).strip()


def merge_main(commands: Any, worktree: str, branch: str = "", live: bool = True) -> tuple[bool, str]:
    """(merged, problem): bring origin/main into a branch that is behind it. Only a definite answer acts; a clean tree is needed.
    A release/* or bump/* branch is never merged (its head must stay on the candidate base): behind means refused. Without
    `live` nothing is written: a dry run only says that it would merge."""
    fetched = fetching.fetch(["git", "-C", worktree, "fetch", "--quiet", "origin", "main"], run=commands.run)
    if fetched.lost:
        raise Wait(f"cannot fetch origin/main: {fetched.lost}; nothing was checked or pushed. Run the same command again later", "GitHub")
    if fetched.rc:
        return False, fetched.locked  # any other no: the push step fetches again and says so
    if git(commands, worktree, "merge-base", "--is-ancestor", "origin/main", "HEAD")[0] != 1:
        return False, ""  # contained already (0), or not answerable
    if branch.startswith(PROTECTED_BRANCHES):
        return False, (f"the branch {branch} is behind origin/main, and sm never merges main into a {branch.split('/')[0]}/* branch (its head must stay on "
                       "the candidate base): rebuild the branch from the current main by the release tool")
    if not live:
        return False, ""
    rc, dirty = git(commands, worktree, "status", "--porcelain")
    if rc == 0 and dirty:
        return False, f"the branch is behind origin/main and the tree has uncommitted changes ({len(dirty.splitlines())} paths): commit or remove them, sm merges main itself"
    rc, out = git(commands, worktree, "merge", "--no-edit", "-m", MERGE_SUBJECT, "origin/main")
    if rc == 0:
        return True, ""
    _, conflicted = git(commands, worktree, "diff", "--name-only", "--diff-filter=U")
    git(commands, worktree, "merge", "--abort")
    names = ", ".join(conflicted.splitlines()[:6]) or (out.splitlines()[-1][:120] if out else "unknown")
    return False, f"merging origin/main conflicts in: {names}; resolve it by hand (git merge origin/main, fix, commit) and run sm ship again. The merge was aborted, the tree is as it was"


def commits(commands: Any, worktree: str) -> list[tuple[str, str]]:
    """(subject, body) of the commits of the branch over origin/main, newest first, without merges; [] when unreadable."""
    rc, out = git(commands, worktree, "log", "--no-merges", f"--format=%s{FIELD}%b{RECORD}", "origin/main..HEAD")
    if rc:
        return []
    rows = [row.strip("\n") for row in out.split(RECORD) if row.strip()]
    return [(subject.strip(), body) for row in rows for subject, _, body in [row.partition(FIELD)]]


def bead_of(rows: list[tuple[str, str]], branch: str) -> tuple[str, str]:
    """(bead, where it came from) from a trailer of the branch's commits, then the branch name; ("", "") when there is none."""
    for _subject, body in rows:
        if (found := TRAILER.search(body)) and not found.group(1).isdigit():
            return found.group(1), "a trailer of the commits"
    if found := BRANCH_BEAD.search(branch):
        return next(g for g in found.groups() if g), "the branch name"
    return "", ""


def open_pr(commands: Any, worktree: str, branch: str) -> tuple[int, str]:
    """(number, title) of the one open pull request of BRANCH in the worktree's repository; (0, "") when there is none
    or it cannot be read (the PR step reads it again and decides)."""
    if not branch or branch in NOT_WORK:
        return 0, ""
    done = commands.run(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number,title", "-L", "2"], cwd=worktree, timeout=30)
    try:
        rows = json.loads(str(done.out)) if int(done.rc) == 0 else []
    except ValueError:
        return 0, ""
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or type(rows[0].get("number")) is not int:
        return 0, ""
    return rows[0]["number"], str(rows[0].get("title") or "")


def title_of(rows: list[tuple[str, str]]) -> str:
    return next((subject for subject, _ in rows if CONVENTIONAL.fullmatch(subject) and len(subject) <= TITLE_MAX), "")


def prepare(commands: Any, worktree: str, given: dict[str, str], *, known: dict[str, str] | None = None, configured: str = "", live: bool = True) -> Plan:
    """Merge main when behind, derive repository, bead and title; refuse once, at the start, for what is missing.
    `given`: the inputs of this call (--set); `known`: the ones an earlier run of this head remembers
    `configured`: the repository of the setting `repo`, also one of ours; `live`: without it main is never merged (a dry run writes nothing)."""
    known = known or {}
    plan, problems = Plan(), []
    rc, url = git(commands, worktree, "remote", "get-url", "origin")
    if rc == 0 and url:
        plan.repo = repos.known_repo(url) or (configured if configured and repos.slug_of(url).lower() == configured.lower() else "")
        if not plan.repo:
            problems.append(f"the origin of this worktree ({url.rsplit('/', 1)[-1].removesuffix('.git')}) is none of the repositories sm ships "
                            f"({', '.join(sorted({*repos.shippable(), *([configured] if configured else [])}))}); run it in a worktree of one of them")
    if plan.repo.lower() == hzlib.CORE.lower() and (retired := dropped_release.dropped_heads(statedir.root())):
        rc, head = git(commands, worktree, "rev-parse", "HEAD")
        if rc == 0 and head in retired:
            raise Refuse(retired[head].reason(), "sm queue list")
    rc, branch = git(commands, worktree, "rev-parse", "--abbrev-ref", "HEAD")
    plan.branch = branch if rc == 0 else ""
    if rc == 0 and branch in NOT_WORK:
        problems.append(f"the branch is '{branch}', not a work branch: git switch -c TYPE/NAME, commit there, and run sm ship again")
    merged, why = merge_main(commands, worktree, plan.branch, live)
    plan.merged = merged
    if merged:
        plan.derived.append("merged origin/main into the branch (it was behind)")
    if why:
        problems.append(why)
    rows = commits(commands, worktree)
    for name in ("bead", "title"):
        value = given.get(name) or known.get(name) or ""
        if value:
            plan.inputs[name] = value
    if "bead" not in plan.inputs:
        bead, where = bead_of(rows, plan.branch)
        plan.inputs["bead"] = bead or "none"
        plan.derived.append(f"bead={bead} (from {where})" if bead else "bead=none (no Bead: trailer, no bead id in the branch name; --set bead=ID names one)")
    # An open PR of the branch keeps its title (the PR step never edits it): a new head's newest subject is not its title.
    number, kept = open_pr(commands, worktree, plan.branch) if "title" not in given or not given["title"] else (0, "")
    if kept:
        plan.inputs["title"] = kept
        plan.derived.append(f"title={kept!r} (PR #{number} is open and keeps its title; change it with gh pr edit {number} --title ...)")
    if "title" not in plan.inputs and rows:
        if title := title_of(rows):
            plan.inputs["title"] = title
            plan.derived.append(f"title={title!r} (the newest conventional commit subject)")
        else:
            problems.append("no title: no commit of the branch has a conventional subject of at most 72 characters; "
                            f"sm ship {worktree} --set title=\"type(scope): subject\"")
    if (title := plan.inputs.get("title", "")) and len(title) > TITLE_MAX:
        problems.append(f"the title is {len(title)} characters, the limit is {TITLE_MAX}: sm ship {worktree} --set title=\"type(scope): shorter subject\"")
    if problems:
        text = "sm ship stopped before any check; nothing was pushed:\n" + "\n".join(f"  {n}. {p}" for n, p in enumerate(problems, 1))
        raise Refuse(text, f"sm ship {worktree}", code=2)
    return plan
