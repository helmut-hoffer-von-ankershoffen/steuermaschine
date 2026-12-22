"""The one answer to "build, candidate or release?" for a Core version, as Core's scripts/release_stage.py gives it.

With `beta` in RELEASE_CHANNELS a candidate carries a plain number X.Y.Z, and the very same files become the release. So
the number says nothing about the stage:

    X.Y.Z.devN                                                  build
    X.Y.ZrcN                                                    candidate, for good
    X.Y.Z whose tag is on main                                  release (held until its acceptance, the older path)
    X.Y.Z whose tag is the head of release/vX.Y.Z, not public
        or public as a pre-release                              candidate
    the same, public without that flag and with promotion.json  release

`listed` judges a row of the release list by its flag: enough to count and to show. `exact` also reads where the tag was
cut: everything that decides or writes asks it. Facts that cannot be read or contradict each other raise `Unclear`; a
stage is never guessed. Reads only.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

BUILD, CANDIDATE, RELEASE = "build", "candidate", "release"
MAIN, BRANCH, ELSEWHERE = "main", "branch", "elsewhere"
RECORD = "promotion.json"
"""What Core's promote.yml puts on a candidate it makes Stable."""
PLAIN = re.compile(r"v?((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))")
CANDIDATE_NUMBER = re.compile(PLAIN.pattern + r"rc[1-9][0-9]*")
BUILD_NUMBER = re.compile(PLAIN.pattern + r"\.dev[1-9][0-9]*")
SHA = re.compile(r"[0-9a-f]{40}")
Read = Callable[[str], Any]
"""One REST path of the Core repository; None when there is no such thing. Raises Unclear when it cannot be read."""


class Unclear(Exception):
    """The stage cannot be said: the facts cannot be read, or they contradict each other."""


def plain(version: str) -> bool:
    return PLAIN.fullmatch(version) is not None


def listed(tag: str, prerelease: Any) -> str:
    """The stage of a published release by its tag and its flag; "" when TAG is no version tag."""
    if BUILD_NUMBER.fullmatch(tag):
        return BUILD
    if CANDIDATE_NUMBER.fullmatch(tag):
        return CANDIDATE
    return "" if not plain(tag) else CANDIDATE if prerelease is True else RELEASE


def promoted_at(assets: Iterable[Any]) -> str:
    """When a candidate became the release: the time of its promotion record; "" for one that never was a candidate."""
    return next((str(a.get("created_at") or "") for a in assets if isinstance(a, dict) and a.get("name") == RECORD), "")


def reader(gh: Any, repo: str) -> Read:
    """`Read` over the GitHub client GH."""
    def read(path: str) -> Any:
        data, why = gh.try_json(["api", f"repos/{repo}/{path}"])
        if why and not ("404" in why or "Not Found" in why):
            raise Unclear(f"{path} cannot be read ({why})")
        return None if why else data
    return read


def commit_of(read: Read, tag: str) -> str:
    """The commit of the exact ref refs/tags/TAG; "" when there is no such tag. (`commits/TAG` would also answer with a branch
    of that name, and anyone who may push can make one.)"""
    ref = read(f"git/ref/tags/{tag}")
    if not isinstance(ref, dict) or ref.get("ref") != f"refs/tags/{tag}":
        return ""
    named = ref.get("object") or {}
    if named.get("type") == "tag":  # an annotated tag: the commit is behind the tag object
        named = (read(f"git/tags/{named.get('sha')}") or {}).get("object") or {}
    sha = str(named.get("sha") or "")
    if named.get("type") != "commit" or not SHA.fullmatch(sha):
        raise Unclear(f"the commit of {tag} cannot be read")
    return sha


def origin(read: Read, tag: str) -> str:
    """Where TAG was cut: MAIN, BRANCH (the head of release/TAG) or ELSEWHERE; "" when there is no such tag."""
    sha = commit_of(read, tag)
    if not sha:
        return ""
    tip = str(((read("git/ref/heads/main") or {}).get("object") or {}).get("sha") or "")
    status = (read(f"compare/{sha}...{tip}") or {}).get("status") if SHA.fullmatch(tip) else None
    if status is None:
        raise Unclear(f"whether main contains {tag} cannot be read")
    if status in ("ahead", "identical"):
        return MAIN
    branch = read(f"git/ref/heads/release/{tag}") or {}
    same = branch.get("ref") == f"refs/heads/release/{tag}" and (branch.get("object") or {}).get("sha") == sha
    return BRANCH if same else ELSEWHERE


def exact(read: Read, version: str) -> str:
    """The stage of VERSION (with or without `v`); "" when neither its tag nor its release exists yet.

    Raises:
        Unclear: It is no version, or the facts cannot be read or contradict each other.
    """
    tag = f"v{version.removeprefix('v')}"
    if BUILD_NUMBER.fullmatch(tag):
        return BUILD
    if not (plain(tag) or CANDIDATE_NUMBER.fullmatch(tag)):
        raise Unclear(f"{version} is no version")
    release = read(f"releases/tags/{tag}")
    public = isinstance(release, dict) and release.get("draft") is False
    flag = release.get("prerelease") if public else None
    if public and type(flag) is not bool:
        raise Unclear(f"the GitHub release of {tag} cannot be read")
    if not plain(tag):
        if flag is False:
            raise Unclear(f"{tag} is a release candidate published without the pre-release flag")
        return CANDIDATE
    where = origin(read, tag)
    if where == MAIN:
        return RELEASE
    if where == BRANCH:
        if flag is False and not promoted_at(release.get("assets") or []):
            raise Unclear(f"{tag} lost its pre-release flag without a promotion ({RECORD} is missing)")
        return RELEASE if flag is False else CANDIDATE
    if not where and not public:
        return ""
    raise Unclear(f"{tag} is neither on main nor the head of release/{tag}")
