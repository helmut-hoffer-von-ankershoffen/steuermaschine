"""What would stop a ship at its push or queue step, read from the local commits BEFORE the first check.

Two stops used to show only after the whole check: a commit subject the CI meta preflight refuses (the push step), and
a diff guard FLAG (the queue step). Both are local reads. This only reports: the push and queue steps keep their own
checks (they fail closed), and nothing here authorizes or waives a finding.
"""

from __future__ import annotations

from typing import Any

from steuermaschine.engine import Refuse

from ..queue_lib import diff_guard
from . import deps

SHOWN = 6


def meta_problems(rt: Any, worktree: str) -> list[str]:
    """The CI meta preflight of the local commits (subjects, branch name, confidential terms). A check that cannot be
    made here is one line of output: the push step makes it again and pushes nothing without it."""
    branch = rt.providers.commands.run(["git", "-C", worktree, "rev-parse", "--abbrev-ref", "HEAD"], timeout=30)
    if branch.rc:
        return []
    try:
        return deps.commit_meta(worktree, ref=str(branch.out).strip())[0]
    except Exception as error:  # noqa: BLE001 - early information only; see above
        rt.say(f"META     not checked yet ({type(error).__name__}); the push step checks again")
        return []


def guard_findings(rt: Any, worktree: str) -> list[str]:
    """The diff guard's FLAG lines for what this branch changes over origin/main; [] when clean or not readable here."""
    done = rt.providers.commands.run(["git", "-C", worktree, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--find-renames",
                                      "origin/main...HEAD"], timeout=120)
    if done.rc or not str(done.out).strip():
        return []
    deps.configure()
    try:
        found = diff_guard.scan(str(done.out))
    except Exception as error:  # noqa: BLE001 - the guard of the open PR decides; this only warns early
        rt.say(f"GUARD    not read before the push ({type(error).__name__}); the guard of the PR decides")
        return []
    if not found:
        return []
    more = [f"GUARD      +{len(found) - SHOWN} more"] if len(found) > SHOWN else []
    return [f"GUARD    the diff guard will FLAG this head ({len(found)} finding(s), read before the push):",
            *(f"GUARD      {path}:{line}  {rule}  {text}" for path, line, rule, text in found[:SHOWN]), *more,
            "GUARD    the PR will not merge on green alone: an independent review (--set reviewed=\"review: FILE\") or an operator's "
            "`sm queue add PR --expected-head SHA --authorize-guard \"REASON\"`; ship never authorizes"]


def report(rt: Any, worktree: str, *, meta: bool, reviewed: bool) -> None:
    """Say the guard's findings now; refuse, naming them too, when the commits cannot be pushed as they are."""
    flagged = [] if reviewed else guard_findings(rt, worktree)
    problems = meta_problems(rt, worktree) if meta else []
    if problems:
        text = "\n".join(["sm ship stopped before any check; nothing was pushed:", *(f"  {n}. {p}" for n, p in enumerate(problems, 1)), *flagged])
        raise Refuse(text, f"sm ship {worktree}", code=2)
    for line in flagged:
        rt.say(line)
