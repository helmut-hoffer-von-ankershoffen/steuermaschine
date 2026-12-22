"""What main gained since a PR's merge base, when that is release bumps alone.

A PR's checks ran on a merge with its base. When main moved only by rc bumps since, the tree a squash produces differs
from the tested one in version strings and the changelog alone, so the checks still count (main_plan.gap). Judged by the
classifier that admits a focused release candidate (release_candidate: release_files_only and bump_only): every commit
between the merge base and main is a `chore(release): vXrcN (#N)` with one parent that modifies the release files, version
and lock among them, by the version bump alone. A final (it moves copier.yml), a CHANGELOG-only recut and anything
unreadable are no bump. Verdicts are kept per commit and per range; an unreadable one is read again.

`parent_of` asks the same of one commit: main_tip takes the macOS side of a bump whose lane ran no suite from its parent.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from ..release_admit_lib.release_scope import SCOPE as RELEASE_FILES
from . import release_candidate as rc
from .candidate_main import release_subject
from .release_candidate import CandidateError, require

CLASSIFIED = frozenset({*rc.BUMP_LINES, rc.ACCEPTANCE, "CHANGELOG.md"})
"""The files bump_only has a rule for: the scope while Core's policy names none; a policy's focused_scope narrows it."""
_CHAINS: dict[tuple[str, str], tuple[tuple[str, str, str], ...]] = {}  # (base, main) -> (parent, sha, version) oldest first
_OTHER: dict[tuple[str, str], str] = {}  # (base, main) -> why main gained something else: definite, never an unreadable read
_PARENTS: dict[tuple[str, frozenset[str]], str] = {}  # (a proven pure bump, scope) -> its one parent
_VERDICTS: dict[tuple[str, frozenset[str]], str] = {}  # (commit, scope) -> '' for a pure bump, else why not


def forget() -> None:
    _CHAINS.clear()
    _OTHER.clear()
    _PARENTS.clear()
    _VERDICTS.clear()


def _chain(get: Callable[[str], Any], base: str, main: str, count: object) -> tuple[tuple[str, str, str], ...]:
    """The COUNT commits from BASE to MAIN when each is an rc release squash by its subject, in one unbroken line."""
    if (base, main) in _CHAINS:
        return _CHAINS[base, main]
    if (base, main) in _OTHER:
        raise CandidateError(_OTHER[base, main])
    data = get(f"compare/{base}...{main}")
    require(isinstance(data, dict) and data.get("status") == "ahead" and data.get("behind_by") == 0, "what main gained is unreadable")
    commits = data.get("commits")
    require(isinstance(commits, list) and commits and type(count) is int and len(commits) == count == data.get("ahead_by"),
            "the commits main gained are incomplete")
    found, parent = [], base
    for commit in commits:
        sha, parents = commit.get("sha"), [p.get("sha") for p in commit.get("parents") or []]
        require(rc.valid_sha(sha) and parents == [parent], "main's new commits are not one line from the merge base")
        named = release_subject(commit)
        if named is None or not rc.RC_VERSION.fullmatch(named[0]):
            _OTHER[base, main] = f"main gained {sha[:8]}, which is no rc release bump"
            raise CandidateError(_OTHER[base, main])
        found.append((parent, sha, named[0]))
        parent = sha
    require(parent == main, "main's new commits do not end at its tip")
    _CHAINS[base, main] = tuple(found)
    return _CHAINS[base, main]


def _verdict(get: Callable[[str], Any], parent: str, sha: str, version: str, scope: frozenset[str]) -> str:
    """'' when the commit SHA on PARENT is the pure bump to VERSION, else why not."""
    if (sha, scope) in _VERDICTS:
        return _VERDICTS[sha, scope]
    files = rc.release_diff(get, parent, sha)
    if files is None:
        return "its diff is unreadable"
    why = rc.release_content(get, parent, sha, version, files, scope) or ""
    if not why.startswith(rc.CONTENT_UNREADABLE):
        _VERDICTS[sha, scope] = why
    return why


def _scope(policy: Any) -> frozenset[str]:
    require(policy is not None, "Core's release policy is unreadable")
    return CLASSIFIED & policy.focused_scope if policy.focused_scope else CLASSIFIED


def parent_of(get: Callable[[str], Any], sha: str, policy: Any) -> str:
    """The one parent of SHA when SHA is a pure rc bump on it.

    Raises:
        CandidateError: SHA is anything else, or it cannot be read.
    """
    scope = _scope(policy)
    if (sha, scope) in _PARENTS:
        return _PARENTS[sha, scope]
    commit = get(f"commits/{sha}")
    require(isinstance(commit, dict) and commit.get("sha") == sha, f"commit {sha[:8]} is unreadable")
    named, parents = release_subject(commit), [p.get("sha") for p in commit.get("parents") or []]
    require(named is not None and rc.RC_VERSION.fullmatch(named[0]), f"{sha[:8]} is no rc release bump")
    require(len(parents) == 1 and rc.valid_sha(parents[0]), f"{sha[:8]} has not exactly one parent")
    why = _verdict(get, parents[0], sha, named[0], scope)  # type: ignore[index]
    require(not why, f"{sha[:8]} is no pure bump: {why}")
    _PARENTS[sha, scope] = parents[0]
    return str(parents[0])


def gained(get: Callable[[str], Any], compare: dict[str, Any], main: str, policy: Any) -> tuple[str, tuple[str, ...]]:
    """(evidence, the commits a PR's base may name) when main gained only bumps since COMPARE's merge base (main...head).

    Raises:
        CandidateError: Main gained anything else, or it cannot be read.
    """
    require(compare.get("status") == "diverged", f"GitHub calls the head {compare.get('status') or 'unreadable'}, not diverged")
    base = (compare.get("merge_base_commit") or {}).get("sha")
    require(rc.valid_sha(base) and rc.valid_sha(main), "the merge base is unreadable")
    scope = _scope(policy)
    chain = _chain(get, str(base), main, compare.get("behind_by"))
    for parent, sha, version in chain:
        if why := _verdict(get, parent, sha, version, scope):
            raise CandidateError(f"main gained {sha[:8]} (v{version}), no pure bump: {why}")
    shown = ", ".join(f"{version} ({sha[:8]})" for _parent, sha, version in chain)
    return f"main gained only the bump to {shown}", (str(base), *(sha for _p, sha, _v in chain))


def touched(changed: Iterable[str]) -> list[str]:
    """The release files (sm's whole release scope, copier.yml too) among a PR's changed paths, rename sources included."""
    return sorted(set(changed) & RELEASE_FILES)
