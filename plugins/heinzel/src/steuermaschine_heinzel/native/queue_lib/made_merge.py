"""The merge of a commit into a branch, worked out here and written through GitHub's REST calls.

GitHub's own calls for it can't be used. REST `merges` and update-branch take no author address and show the account's own.
GraphQL `mergeBranch` takes one, and refuses a noreply address ("Unverified email address") although it writes that very
address when none is named. A commit made with `git/commits` has the author it is given. So git merges here
(`merge-tree`: nothing is checked out), and GitHub gets the files that neither side has, the tree, the commit and at
last the branch, which only moves forward. The tree GitHub makes must be the one git made.
"""

from __future__ import annotations

import base64
import json
import re
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import hzlib, own_diff, wire

Gh = Callable[..., tuple[int, str]]
SHA = own_diff.SHA
NOTHING_NEW = "the branch has all of that already"
CONFLICT = "merge conflict"  # the queue looks for these words: such a pull request goes on alone
ENTRY = re.compile(rb":[0-7]{6} ([0-7]{6}) [0-9a-f]{40} ([0-9a-f]{40}) [A-Z]\d*")
GONE = "000000"
FILES = 20
"""So many files that both sides changed are sent one by one; more are a merge to look at."""


@dataclass(frozen=True)
class Plan:
    """What GitHub needs for the merge, or why there is none."""

    problem: str = ""
    onto: str = ""
    """The tree of the branch, which `entries` change."""
    tree: str = ""
    entries: list[dict[str, str | None]] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    """The files that neither side has, by their name in git."""


UNREAD = Plan("the commits cannot be read")


def _git(clone: Path, *args: str, **extra: str) -> tuple[int, bytes]:
    """One read of CLONE, as bytes, with no user or system configuration (EXTRA: more environment)."""
    done = wire.run(own_diff.command(clone, *args), capture_output=True, timeout=120, env=own_diff.environment(**extra), check=False)
    return done.returncode, done.stdout


def _changed(listing: bytes) -> Iterator[tuple[str, str, bytes]]:
    """(mode, name in git, path) of each entry of a raw `diff-tree -z`.

    Raises:
        ValueError: If the listing is not one.
    """
    parts = listing.split(b"\0")[:-1]
    for row, path in zip(parts[::2], parts[1::2], strict=True):
        if not (found := ENTRY.fullmatch(row)):
            raise ValueError(row)
        yield found[1].decode(), found[2].decode(), path


def worked_out(clone: Path, tip: str, other: str) -> Plan:
    """The merge of the commit OTHER into the commit TIP, both present in CLONE. Nothing is left behind there."""
    if any(_git(clone, "cat-file", "-e", f"{sha}^{{commit}}")[0] for sha in (tip, other)):
        return UNREAD
    if _git(clone, "merge-base", "--is-ancestor", other, tip)[0] == 0:
        return Plan(NOTHING_NEW)
    code, objects = _git(clone, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    if code:
        return UNREAD
    with tempfile.TemporaryDirectory(prefix="sm-made-merge-") as scratch:
        at = {"GIT_OBJECT_DIRECTORY": scratch, "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects.decode().strip()}
        code, out = _git(clone, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", tip, other, **at)
        tree, *paths = out.decode("utf-8", "backslashreplace").rstrip("\0").split("\0")
        if code == 1 and SHA.fullmatch(tree):
            return Plan(f"{CONFLICT} in {', '.join(paths[:3])}")
        if code or not SHA.fullmatch(tree):
            return Plan("git cannot merge them")
        known: set[str] = set()
        for side in (tip, other):
            code, out = _git(clone, "ls-tree", "-r", "-z", "--object-only", side)
            if code:
                return UNREAD
            known |= set(out.decode().split("\0"))
        code, listing = _git(clone, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", f"{tip}^{{tree}}", tree, **at)
        onto_code, onto = _git(clone, "rev-parse", f"{tip}^{{tree}}")
        if code or onto_code:
            return UNREAD
        entries: list[dict[str, str | None]] = []
        files: dict[str, bytes] = {}
        try:
            for mode, sha, path in _changed(listing):
                kind = "commit" if mode == "160000" else "blob"
                entries.append({"path": path.decode(), "mode": "100644" if mode == GONE else mode, "type": kind,
                                "sha": None if mode == GONE else sha})
                if mode != GONE and kind == "blob" and sha not in known and sha not in files:
                    code, files[sha] = _git(clone, "cat-file", "blob", sha, **at)
                    if code:
                        return UNREAD
        except ValueError:  # also a path that is no UTF-8, which the REST call cannot name
            return Plan("the changed files cannot be named to GitHub")
    if len(files) > FILES:
        return Plan(f"both sides changed {len(files)} files; merge them by hand: sm pr update")
    return Plan("", onto.decode().strip(), tree, entries, files)


def _post(gh: Gh, route: str, body: dict[str, object]) -> tuple[int, str, str]:
    """(exit code, output, the name in git of what GitHub made of BODY)."""
    with tempfile.TemporaryDirectory(prefix="sm-made-merge-") as scratch:
        sent = Path(scratch) / "body.json"
        sent.write_text(json.dumps(body))
        code, out = gh("api", "-X", "POST", route, "--input", str(sent))
    try:
        made = json.loads(out)["sha"] if code == 0 else ""
    except (ValueError, KeyError, TypeError):
        made = ""
    return code, out, made if isinstance(made, str) else ""


def _tip(gh: Gh, repo: str, branch: str) -> str:
    code, out = gh("api", f"repos/{repo}/git/ref/heads/{branch}", "--jq", ".object.sha")
    return out.strip() if code == 0 and SHA.fullmatch(out.strip()) else ""


def merge(gh: Gh, repo: str, base: str, head: str, message: str, email: str) -> tuple[int, str, str]:
    """Merge HEAD (a branch or a commit) into the branch BASE of REPO, by EMAIL: (exit code, output or why not, the merge
    commit or ""). `NOTHING_NEW` with exit code 0 when BASE has all of HEAD."""
    tip = _tip(gh, repo, base)
    other = head if SHA.fullmatch(head) else _tip(gh, repo, head)
    if not tip or not other:
        return 1, f"the commit of {head if tip else base} cannot be read; nothing was merged", ""
    plan = own_diff.with_clone(repo, [tip, other], lambda clone, _main: worked_out(clone, tip, other), UNREAD)
    if plan.problem:
        return int(plan.problem != NOTHING_NEW), plan.problem, ""
    for sha, content in plan.files.items():
        code, out, made = _post(gh, f"repos/{repo}/git/blobs", {"content": base64.b64encode(content).decode(), "encoding": "base64"})
        if made != sha:
            return code or 1, out if code else "GitHub made another file of it; nothing was merged", ""
    code, out, made = _post(gh, f"repos/{repo}/git/trees", {"base_tree": plan.onto, "tree": plan.entries})
    if made != plan.tree:
        return code or 1, out if code else "GitHub's merge is not git's; nothing was merged", ""
    code, out = gh("api", "-X", "POST", f"repos/{repo}/git/commits", "-f", f"message={message}", "-f", f"tree={plan.tree}",
                   "-f", f"parents[]={tip}", "-f", f"parents[]={other}",
                   "-f", f"author[name]={hzlib.OWNER}", "-f", f"author[email]={email}", "--jq", ".sha")
    commit = out.strip()
    if code or not SHA.fullmatch(commit):
        return code or 1, out if code else "GitHub names no commit; nothing was merged", ""
    code, out = gh("api", "-X", "PATCH", f"repos/{repo}/git/refs/heads/{base}", "-f", f"sha={commit}", "-F", "force=false")
    return code, out, "" if code else commit
