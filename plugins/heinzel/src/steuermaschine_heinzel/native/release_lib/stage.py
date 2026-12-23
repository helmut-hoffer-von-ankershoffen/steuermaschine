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
from datetime import datetime
from typing import Any

from steuermaschine.github import Gh
from steuermaschine.models import Model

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


class Unread(Unclear):
    """The facts cannot be read: GitHub does not answer. Asked again later, they may be clear."""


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
            raise Unread(f"{path} cannot be read ({why})")
        return None if why else data
    return read


def off_stable(commands: Any, core_dir: str, repo: str, env: dict[str, str] | None = None) -> frozenset[str]:
    """The tags X.Y.Z of the local Core clone CORE_DIR that are no release (yet): cut off main, and not public without the
    pre-release flag. A tag alone cannot say it, for a promoted candidate stays off main. GitHub is asked only when there
    is such a tag; without its answer none of them counts as a release."""
    done = commands.run(["git", "-C", core_dir, "tag", "--no-merged", "refs/remotes/origin/main", "--list", "v*"], env=env, timeout=60)
    cut_off = {tag for tag in done.out.split() if plain(tag)} if done.rc == 0 else set()
    if not cut_off:
        return frozenset()
    gh = Gh(commands, repo, timeout=30)
    rows, _ = gh.try_json(["release", "list", "-R", repo, "-L", "200", "--json", "tagName,isPrerelease,isDraft"])
    flags = {str(r.get("tagName")): r.get("isPrerelease") is False and r.get("isDraft") is False for r in rows if isinstance(r, dict)} if isinstance(rows, list) else {}
    for tag in cut_off - set(flags) if flags else ():  # older than the newest 200, or tagged and never published
        row, _ = gh.try_json(["api", f"repos/{repo}/releases/tags/{tag}"])
        flags[tag] = isinstance(row, dict) and row.get("prerelease") is False and row.get("draft") is False
    return frozenset(tag for tag in cut_off if not flags.get(tag))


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
        raise Unread(f"the commit of {tag} cannot be read")
    return sha


def origin(read: Read, tag: str) -> str:
    """Where TAG was cut: MAIN, BRANCH (the head of release/TAG) or ELSEWHERE; "" when there is no such tag."""
    sha = commit_of(read, tag)
    if not sha:
        return ""
    tip = str(((read("git/ref/heads/main") or {}).get("object") or {}).get("sha") or "")
    status = (read(f"compare/{sha}...{tip}") or {}).get("status") if SHA.fullmatch(tip) else None
    if status is None:
        raise Unread(f"whether main contains {tag} cannot be read")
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
        raise Unread(f"the GitHub release of {tag} cannot be read")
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


class About(Model):
    """What a plain number is now, for `sm why X.Y.Z`."""

    version: str
    stage: str = ""  # build | candidate | release | unknown; "" when nothing is tagged or published under the number
    published_at: str = ""  # a candidate: on Beta since
    promoted_at: str = ""  # a candidate that became the release
    held: bool = False  # cut from main and still a pre-release: the older path, before its acceptance
    why: str = ""  # why the stage is unknown

    def line(self, now: float) -> str:
        """One sentence; "" when nothing exists under this number."""
        since, until = _epoch(self.published_at), _epoch(self.promoted_at)
        if self.stage == "unknown":
            text = f"stage unknown: {self.why}"
        elif self.stage == CANDIDATE:
            text = ("release candidate, tagged but not public yet" if since is None else
                    f"release candidate, on Beta since {_utc(self.published_at)} ({(now - since) / 3600:.1f} h); promoted, the same files are the release")
        elif self.stage == RELEASE and until is not None:
            text = f"release since {_utc(self.promoted_at)}" + (f", promoted unchanged after {(until - since) / 3600:.1f} h on Beta" if since is not None else ", promoted from Beta")
        elif self.stage == RELEASE:
            text = "release cut from main" + (", held until its acceptance" if self.held else f", public since {_utc(self.published_at)}" if since is not None else ", not public yet")
        else:
            return ""
        return f"v{self.version}: {text}"


def about(read: Read, version: str) -> About:
    """`exact` in the words of `sm why`; facts that cannot be read are said, never guessed."""
    version, kept = version.removeprefix("v"), {}

    def once(path: str) -> Any:
        if path not in kept:
            kept[path] = read(path)
        return kept[path]

    try:
        found = exact(once, version)
        release = once(f"releases/tags/v{version}") if found else None
    except (Unclear, RuntimeError) as error:
        return About(version=version, stage="unknown", why=str(error))
    if not isinstance(release, dict) or release.get("draft") is not False:
        return About(version=version, stage=found)
    promoted = promoted_at(release.get("assets") or []) if found == RELEASE else ""
    return About(version=version, stage=found, published_at=str(release.get("published_at") or ""), promoted_at=promoted, held=found == RELEASE and release.get("prerelease") is True)


def _epoch(text: str) -> float | None:
    try:
        return datetime.fromisoformat(text).timestamp() if text else None
    except ValueError:
        return None


def _utc(text: str) -> str:
    return f"{text[:16].replace('T', ' ')} UTC"
