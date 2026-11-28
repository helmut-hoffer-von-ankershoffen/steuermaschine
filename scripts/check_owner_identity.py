#!/usr/bin/env python3
"""Refuse a commit whose author or committer is not the owner's identity (owner rule: every commit is the owner's).

    check_owner_identity.py               the author and committer git will record for the next commit (pre-commit)
    check_owner_identity.py --pre-push    the pushed commits that are on no remote yet (pre-push)
    check_owner_identity.py --range A..B  the commits of a range

Fix a refusal with `git config user.name` and `git config user.email` in this repository (the values are printed),
and `git commit --amend --reset-author` or `git rebase --exec` for commits already made. Never bypass the hook.

The only identity the repository names is the owner's GitHub noreply address (owner decision af52): a public repository
accepts no other. A further identity is allowed only in a private repository and only from the private local file
~/.config/heinzel-dev/commit-identities (never committed), one line per repository:

    OWNER/NAME  Name <email>

A repository counts as private only when that file lists its origin; steuermaschine itself, a repository without an
origin, and an unreadable file mean the owner's noreply identity only (fail closed).
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

OWNER = "helmut-hoffer-von-ankershoffen <1826050+helmut-hoffer-von-ankershoffen@users.noreply.github.com>"
PRIVATE_FILE = Path(".config") / "heinzel-dev" / "commit-identities"  # under $HOME: private, never in a repository
ALWAYS_PUBLIC = frozenset({"helmut-hoffer-von-ankershoffen/steuermaschine"})  # a line for these is ignored
SLUG = re.compile(r"(?:github\.com[:/])([^/\s]+/[^/\s]+?)(?:\.git)?/?$")
USAGE = 2
PUSH_FIELDS = 4
GIT = shutil.which("git") or "git"


def git(*args: str) -> str:
    """The output of one git command; raises CalledProcessError when git refuses."""
    return subprocess.run([GIT, *args], check=True, capture_output=True, text=True).stdout.strip()


def ident(line: str) -> str:
    """`Name <email> 1700000000 +0100` -> `Name <email>`."""
    return line.rsplit(">", 1)[0] + ">" if ">" in line else line


def origin_slug() -> str:
    """OWNER/NAME of the origin remote on GitHub, lower case; empty without one."""
    try:
        url = git("remote", "get-url", "origin")
    except subprocess.CalledProcessError:
        return ""
    found = SLUG.search(url.strip())
    return found.group(1).lower() if found else ""


def allowed(slug: str, home: str | None = None) -> set[str]:
    """The owner's noreply identity, plus the private file's identities for this repository when it lists it as private."""
    base = {OWNER}
    if not slug or slug in ALWAYS_PUBLIC:
        return base
    try:
        text = (Path(home or os.environ.get("HOME") or Path.home()) / PRIVATE_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return base
    for line in text.splitlines():
        repo, _, who = line.strip().partition(" ")
        if repo and not repo.startswith("#") and repo.lower() == slug and re.fullmatch(r"[^<>]+ <[^<>\s]+@[^<>\s]+>", who.strip()):
            base.add(who.strip())
    return base


def problems_of(pairs: list[tuple[str, str, str]], ok: set[str] | None = None) -> list[str]:
    """One line for every (where, role, identity) triple that is not an allowed identity (default: the owner's only)."""
    ok = ok or {OWNER}
    return [f"{where}: the {role} is {who or 'unset'}, not the owner" for where, role, who in pairs if who not in ok]


def next_commit() -> list[tuple[str, str, str]]:
    """The author and committer git will record for the next commit."""
    roles = ("author", "committer")
    return [("the next commit", role, ident(git("var", f"GIT_{role.upper()}_IDENT"))) for role in roles]


def commits(rev_range: str) -> list[tuple[str, str, str]]:
    """The author and committer of every commit of the range."""
    out = git("log", "--format=%h%x09%an <%ae>%x09%cn <%ce>", *rev_range.split())
    pairs = []
    for line in filter(None, out.splitlines()):
        sha, author, committer = line.split("\t")
        pairs += [(f"commit {sha}", "author", author), (f"commit {sha}", "committer", committer)]
    return pairs


def pushed_tips(stdin_text: str) -> list[str]:
    """The commits a push brings, from the hook's stdin: `<local ref> <local sha> <remote ref> <remote sha>` per line.

    A deletion brings none. Without stdin (prek does not forward it): the runner's PRE_COMMIT_TO_REF, else HEAD.
    """
    tips = []
    for line in stdin_text.splitlines():
        fields = line.split()
        if len(fields) >= PUSH_FIELDS and set(fields[1]) != {"0"}:
            tips.append(fields[1])
    if tips or stdin_text.strip():
        return tips
    return [os.environ.get("PRE_COMMIT_TO_REF") or "HEAD"]


def unpublished(tips: list[str]) -> list[tuple[str, str, str]]:
    """The identities of every commit reachable from the tips that no remote-tracking ref has yet.

    A commit GitHub made (`gh pr update-branch`: committer GitHub) is already on the remote, so it is never read.
    """
    pairs: list[tuple[str, str, str]] = []
    for tip in tips:
        pairs += commits(f"{tip} --not --remotes")
    return pairs


def main(argv: list[str]) -> int:
    """Check what the arguments select; 0 when every identity is the owner's."""
    try:
        if argv[:1] == ["--range"] and len(argv) == USAGE:
            found = problems_of(commits(argv[1]), allowed(origin_slug()))
        elif argv == ["--pre-push"]:
            found = problems_of(unpublished(pushed_tips("" if sys.stdin.isatty() else sys.stdin.read())), allowed(origin_slug()))
        elif not argv:
            found = problems_of(next_commit(), allowed(origin_slug()))
        else:
            print(__doc__, file=sys.stderr)
            return USAGE
    except subprocess.CalledProcessError as err:
        print(f"owner identity check could not read git: {err.stderr.strip() or err}", file=sys.stderr)
        return 1
    for line in found:
        print(line, file=sys.stderr)
    if found:
        name, _, email = OWNER.partition(" <")
        print(f"Every commit is the owner's. Here: git config user.name {name}", file=sys.stderr)
        print(f"and git config user.email {email.rstrip('>')}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
