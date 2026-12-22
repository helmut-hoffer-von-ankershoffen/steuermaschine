"""Main's tip proved by its release candidate: a release merge whose tree is the tested release head's tree.

The candidate's CI ran every required Linux and macOS job on exactly the tree the release merge put on main, so main's
own runs of that merge repeat it. `evidence` names the candidate run when all of this holds, and raises otherwise:
- TIP is a squash `chore(release): vX (#N)` with one parent, and #N is the merged release PR whose merge commit it is;
- the release head has the same single parent and the same tree (release_lib/signing.tree_mismatch, the signing rule);
- exactly one CI run exists on that head, a completed green pull request run of the release branch
  (signing.candidate_mismatch), and its latest attempt's jobs are the full inventory of Core's policy at that head, macOS jobs included, or the
  focused one with everything that admits it (release_candidate.release_focus: the bump by content, the base's own runs).
Main's own completed failures are the caller's to check first (main_tip): a red run on the tip always wins.
A pass is kept per SHA (commits, trees and a merged PR's head never change), so a tick pays for it once; only the runs on
a focused candidate's base are read again each time, because a daily run there can still end red. Kept too is a refusal
no later read can lift (`Settled`): main's own runs then decide. An unreadable or unfinished fact is read again.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import release_candidate as rc
from .release_candidate import CandidateError, require

SUBJECT = re.compile(rf"chore\(release\): v({rc.VERSION.pattern}) \(#([1-9][0-9]*)\)")


@dataclass(frozen=True)
class Evidence:
    run: int
    head: str
    version: str
    focused: bool
    base: str  # the release's parent: what a focused candidate leaves out ran there

    def line(self) -> str:
        kind = "focused candidate" if self.focused else "candidate"
        base = " and its fully green base" if self.focused else ""
        return f"main green by {kind} run {self.run}{base}, same tree as release head {self.head[:8]} (v{self.version})"


class NotARelease(CandidateError):
    """The tip is no release merge: nothing was expected of a candidate."""


class Settled(CandidateError):
    """A refusal by facts that were read and stay: another tree or parent, a candidate that ended red, too few macOS jobs."""


MACOS_JOBS = frozenset({"macOS tests", "macOS web end-to-end", "macOS supervised and web end-to-end", "macOS apps and CLI end-to-end"})
"""The macOS jobs a full candidate must have passed while Core's policy names none for its base (focused_base["macos"]).
Core dropping or renaming one refuses the evidence; it never makes fewer jobs enough."""


def settle(condition: object, message: str) -> None:
    if not condition:
        raise Settled(message)


_REFUSED: dict[str, str] = {}
_FOUND: dict[str, Evidence] = {}
_PLAIN: set[str] = set()  # tips that are no release merge


def forget() -> None:
    _FOUND.clear()
    _REFUSED.clear()
    _PLAIN.clear()


def release_subject(commit: Any) -> tuple[str, str] | None:
    """(version, PR number) of a release squash by its subject, else None."""
    message = (commit.get("commit") or {}).get("message") if isinstance(commit, dict) else None
    found = SUBJECT.fullmatch(message.split("\n")[0]) if isinstance(message, str) else None
    return (found[1], found[2]) if found else None


def _identity(commit: Any, sha: str) -> tuple[str, str]:
    """(tree, single parent) of the commit read for SHA."""
    require(isinstance(commit, dict) and commit.get("sha") == sha, f"commit {sha[:8]} is unreadable")
    tree = ((commit.get("commit") or {}).get("tree") or {}).get("sha")
    parents = [p.get("sha") for p in commit.get("parents") or []]
    require(rc.valid_sha(tree) and len(parents) == 1 and rc.valid_sha(parents[0]), f"commit {sha[:8]} has no single parent or no tree")
    return str(tree), str(parents[0])


def evidence(tip: str, get: Callable[[str], Any], policy_at: Callable[[str], Any]) -> Evidence:
    """The candidate that proves TIP. GET reads one REST path of Core (None: unreadable), POLICY_AT Core's policy at a commit.

    Raises:
        CandidateError: Any condition of the module doc does not hold or cannot be read (NotARelease: no release merge).
    """
    if tip in _FOUND:
        if _FOUND[tip].focused:  # its base's runs can still turn red: read again, never kept
            _base_still_green(_FOUND[tip].base, get)
        return _FOUND[tip]
    if tip in _REFUSED:
        raise Settled(_REFUSED[tip])
    if tip in _PLAIN:
        raise NotARelease("no release merge")
    try:
        found = _evidence(tip, get, policy_at)
    except NotARelease:
        _PLAIN.add(tip)
        raise
    except Settled as refused:
        _REFUSED[tip] = str(refused)
        raise
    except CandidateError:
        raise
    except Exception as error:
        raise CandidateError(f"candidate evidence unreadable: {error!r}") from error
    _FOUND[tip] = found
    return found


def _base_still_green(base: str, get: Callable[[str], Any]) -> None:
    try:
        rc.base_runs(get, base)
    except Exception as error:
        raise CandidateError(f"its base is not tested by main's own runs: {error}") from error


def _evidence(tip: str, get: Callable[[str], Any], policy_at: Callable[[str], Any]) -> Evidence:
    from ..release_lib import signing  # release_lib imports queue_lib: a module-level import would be a cycle

    merged = get(f"commits/{tip}")
    require(isinstance(merged, dict) and merged.get("sha") == tip, f"commit {tip[:8]} is unreadable")
    if (named := release_subject(merged)) is None:
        raise NotARelease("no release merge")
    version, number = named
    tree, parent = _identity(merged, tip)
    pr = get(f"pulls/{number}")
    require(isinstance(pr, dict) and pr.get("merged") is True and pr.get("merge_commit_sha") == tip, f"#{number} is not the PR main's tip merged")
    require(rc.release_version("pull_request", rc.REPOSITORY, "", {"pull_request": pr}) == version, f"#{number} is not the release PR of v{version}")
    head = str(pr["head"].get("sha") or "")
    require(rc.valid_sha(head), f"the head of #{number} cannot be read")
    head_tree, head_parent = _identity(get(f"commits/{head}"), head)
    why = signing.tree_mismatch((tree, head_tree))
    settle(why is None, str(why))
    settle(head_parent == parent, "the release merge has another parent than the tested head")
    policy = policy_at(head)
    run_id = rc.discover(get, head, policy)
    run = get(f"actions/runs/{run_id}")
    require(isinstance(run, dict) and run.get("status") == "completed", "the candidate run is unreadable or not completed")
    why = signing.candidate_mismatch(run, head, f"v{version}", rc.REPOSITORY)
    settle(why is None, str(why))
    require(run.get("id") == run_id and run.get("event") == "pull_request" and run.get("path") == policy.workflow
            and type(run.get("run_attempt")) is int, "the candidate run is not the release PR's CI run")
    focus = None
    if rc.RC_VERSION.fullmatch(version) and policy.focused_jobs("pull_request"):
        focus = rc.release_focus(get, parent, head, version, policy)
    jobs = rc.job_inventory(get, run_id, run["run_attempt"])
    jobs, focused = rc.check_jobs(jobs, run, head, version, focus, policy)
    passed = {job["name"] for job in jobs if job.get("conclusion") == "success"}
    # a focused set leaves the rest to the base's own Linux and macOS runs, which release_focus read by name
    missing = sorted((policy.test_jobs | policy.focused_base.get("macos", MACOS_JOBS)) - passed)
    settle(focused or not missing, f"the candidate did not run the required Linux and macOS jobs: {', '.join(missing)}")
    return Evidence(run_id, head, version, focused, parent)
