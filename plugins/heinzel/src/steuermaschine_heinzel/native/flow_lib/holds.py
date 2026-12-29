"""What a version holds and what came to main, read from the copies of the repositories on this machine: git only, no
fetch and no GitHub. A version whose tag is not here yet is simply not known.

A release candidate holds what came to main since the version before it. A plugin's release holds the changes of the
plugin's own folder. A combined pull request stands for its members, which its title names."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NUL = "\x00"
NUMBER = re.compile(r"\(#(\d+)\)$")
RELEASE = re.compile(r"^chore\(release\)")
COMBINED = re.compile(r"\bcombine of \d+ queued changes?\b(.*)$", re.IGNORECASE)
MEMBER = re.compile(r"Combines #(\d+) (.+)")
PLAIN = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?$")
PLUGIN = re.compile(r"^(?P<name>[a-z0-9-]+)/v(?P<version>\d+(?:\.\d+)+\w*)$")
GIT_SECONDS = 20.0  # for one answer of git
SHIPPED = ("plugins", ":(exclude,glob)plugins/*/tests/**")  # what a plugin's release can hold: its folder, but not the tests of it
MOST = 400  # commits of one version: more than that is a mistake in the numbers, not a release


class OutOfTime(Exception):
    """This look has used its time, or something else is waiting: the next one goes on."""


@dataclass(frozen=True)
class Commit:
    sha: str
    at: float
    title: str
    pr: int | None
    members: tuple[int, ...] = ()


@dataclass(frozen=True)
class Tag:
    name: str
    sha: str
    at: float

    @property
    def version(self) -> str:
        return self.name.rpartition("/")[2].removeprefix("v")

    @property
    def plugin(self) -> str:
        found = PLUGIN.match(self.name)
        return found["name"] if found else ""

    @property
    def order(self) -> tuple[int, int, int, int] | None:
        """0.9.99rc53 before 0.9.99; None for a tag that is no version of the repository itself."""
        found = PLAIN.match(self.name)
        return (int(found[1]), int(found[2]), int(found[3]), int(found[4]) if found[4] else 10**6) if found else None


def commit(sha: str, at: str, subject: str) -> Commit:
    """A commit of main; the subject ends with the number of its pull request."""
    number = NUMBER.search(subject.strip())
    title = NUMBER.sub("", subject.strip()).strip()
    named = COMBINED.search(title)
    return Commit(sha, float(at), title, int(number[1]) if number else None, tuple(int(n) for n in re.findall(r"#(\d+)", named[1])) if named else ())


def members(text: str) -> dict[str, str]:
    """{number: title} from the lines "Combines #N title"; a title goes on until the next member or an empty line."""
    titles: dict[str, str] = {}
    number = ""
    for line in text.splitlines():
        if (found := MEMBER.match(line)) is not None:
            number = found[1]
            titles[number] = found[2]
        elif number and line.strip():
            titles[number] += f" {line}"
        else:
            number = ""
    return {number: " ".join(title.split()) for number, title in titles.items()}


def origin_slug(config: str) -> str:
    """OWNER/NAME of the remote "origin" in the text of a git config file; "" when it is no repository of GitHub."""
    inside = False
    for line in config.splitlines():
        name, _, value = line.strip().partition("=")
        if name.startswith("["):
            inside = name == '[remote "origin"]'
        elif inside and name.strip() == "url":
            slug = value.strip().partition("github.com")[2].strip(":/").removesuffix(".git").lower()
            return slug if slug.count("/") == 1 else ""
    return ""


class Clone:
    """One repository on this machine. LEFT says how many seconds its looks may still take."""

    def __init__(self, commands: Any, path: Path, main: str = "origin/main", left: Callable[[], float] = lambda: GIT_SECONDS) -> None:
        self.commands, self.path, self.main, self.left = commands, path, main, left
        self._tags: list[Tag] | None = None

    def git(self, *args: str) -> str | None:
        """What git answers, None when it cannot. Raises OutOfTime when no time is left."""
        if (left := self.left()) <= 0:
            raise OutOfTime
        done = self.commands.run(["git", "-C", str(self.path), *args], timeout=min(GIT_SECONDS, left))
        if done.rc != 0 and self.left() <= 0:  # cut off: that is no answer
            raise OutOfTime
        return str(done.out) if done.rc == 0 else None

    def slug(self) -> str:
        """OWNER/NAME of origin, lower case, read from the copy's config file; "" for a folder that is no copy of a GitHub repository."""
        for config in (self.path / ".git" / "config", self.path / "config"):
            try:
                return origin_slug(config.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
        return ""

    def tags(self) -> list[Tag]:
        """Asked once for a look."""
        if self._tags is None:
            self._tags = self._read_tags()
        return self._tags

    def _read_tags(self) -> list[Tag]:
        out = self.git("for-each-ref", "--format=%(refname:strip=2)%00%(objectname)%00%(*objectname)%00%(creatordate:unix)", "refs/tags") or ""
        rows = [line.split(NUL) for line in out.split("\n")]
        return [Tag(row[0], row[2] or row[1], float(row[3])) for row in rows if len(row) == 4 and row[3].isdigit()]

    def base(self, sha: str) -> str:
        """The commit of main a version is made of: its release commit may stand on a branch of its own. A fetch can bring a tag
        before it brings main here: then changes stand between the newest commit of main known here and the tag, and the tag
        itself is the answer. Without this, a version made in that minute was noted for good as holding nothing."""
        found = (self.git("merge-base", sha, self.main) or "").strip()
        if found in ("", sha) or found != (self.git("rev-parse", self.main) or "").strip():
            return found
        return sha if any(c.pr is not None and not RELEASE.match(c.title) for c in self.log(f"{found}..{sha}") or []) else found

    def log(self, *args: str) -> list[Commit] | None:
        out = self.git("log", "--first-parent", "--format=%H%x00%ct%x00%s", *args)
        if out is None:
            return None
        return [commit(*row) for line in out.split("\n") if len(row := line.split(NUL)) == 3]

    def merged(self, since: float, *paths: str) -> list[Commit]:
        """What came to main since SINCE, newest first; with PATHS (pathspecs of git) only what changed something there."""
        return self.log(f"--since=@{int(since)}", self.main, *(["--", *paths] if paths else [])) or []

    def titles(self, combined: Commit) -> dict[str, str]:
        """{number: title} of the members of a COMBINED pull request, from the text of its commit."""
        text = (self.git("log", "-1", "--format=%b", combined.sha) or "") if combined.members else ""
        return members(text)

    def held(self, tag: Tag, before: Tag | None) -> list[Commit] | None:
        """What TAG has that BEFORE had not; None when git cannot say."""
        if before is None or not (new := self.base(tag.sha)) or not (old := self.base(before.sha)):
            return None
        path = ["--", f"plugins/{tag.plugin}"] if tag.plugin else []
        found = self.log(f"{old}..{new}", *path)
        return None if found is None or len(found) > MOST else [c for c in found if not RELEASE.match(c.title)]


def before(tag: Tag, tags: list[Tag], final: bool = False) -> Tag | None:
    """The version before TAG: of the same plugin the one tagged before it, else the next lower number (FINAL: no candidate)."""
    if tag.plugin:
        return max((t for t in tags if t.plugin == tag.plugin and t.at < tag.at), key=lambda t: t.at, default=None)
    if (own := tag.order) is None:
        return None
    lower = [(order, t) for t in tags if (order := t.order) is not None and order < own and not (final and "rc" in t.version)]
    return max(lower, key=lambda pair: pair[0], default=(None, None))[1]


def numbers(commits: list[Commit]) -> list[int]:
    """The pull requests in COMMITS, a combined one with its members."""
    return list(dict.fromkeys(n for c in commits for n in (*((c.pr,) if c.pr else ()), *c.members)))
