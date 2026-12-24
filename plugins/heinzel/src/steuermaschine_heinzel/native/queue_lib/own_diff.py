"""The digest of a PR's own change, read from Git itself (bead u4fit): what an operator guard authorization is bound to.

`git diff --no-renames --full-index --binary MERGE_BASE HEAD` (the merge base of HEAD and main's tip), with no user or
system configuration, normalized only where a clean merge of main moves bytes that are not the PR's change:
- a hunk header's line numbers (`@@ -10,3 +10,4 @@ ...` becomes `@@`): main added lines above the PR's lines;
- an `index OLD..NEW MODE` line keeps only its MODE: main changed the same file elsewhere (its blobs differ).
Everything else stays: the file names, every mode line (`old mode`, `new mode`, `new file mode`, `deleted file mode`),
each added, removed and context line, and a binary file's full patch. So a chmod, a rename (a deletion and an addition
here), a binary change, a new commit or a conflict resolution that changes the PR's lines changes the digest; a merge of
main that only touches other files, or other lines of the PR's files, keeps it. '' when it cannot be read (fail closed).

Authorization (`sm queue add --authorize-guard`) and carry (`sm pr update`) both call `digest(repo, head)`: the same
clone (Core: the setting core_repo_dir; any other repository: a bare repository that lives only for this read), the same
fetch of the exact commits, the same command.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

from . import hzlib, wire

SHA = re.compile(r"[0-9a-f]{40}")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@.*$")
INDEX = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+((?: [0-7]{6})?)$")
DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative", "--no-renames", "--full-index", "--binary",
        "--ignore-submodules=none", "--unified=3", "--src-prefix=a/", "--dst-prefix=b/")


def normalized(patch: str) -> str:
    """PATCH with the hunk headers' line numbers and the index lines' blob names dropped (module doc)."""
    out = []
    for line in patch.split("\n"):
        if HUNK.match(line):
            line = "@@"
        elif found := INDEX.match(line):
            line = "index" + found.group(1)
        out.append(line)
    return "\n".join(out)


def environment(**extra: str) -> dict[str, str]:
    """The environment that reads Git objects with no user or system configuration (EXTRA: more of it)."""
    from .diff_guard import object_environment

    return {**object_environment(), **extra}


def command(clone: Path, *args: str) -> list[str]:
    """The Git command ARGS on CLONE, as it must run to read the same everywhere."""
    return ["git", "--no-optional-locks", "--no-replace-objects", "--no-lazy-fetch", "-c", "core.quotePath=false",
            "-c", "core.attributesFile=/dev/null", "-c", "diff.noprefix=false", "-C", str(clone), *args]


def _git_in(clone: Path, **extra: str) -> Callable[..., str | None]:
    """A Git runner on CLONE with no user or system configuration (EXTRA: more environment): stdout, or None on failure."""
    env = environment(**extra)

    def git(*args: str) -> str | None:
        done = wire.run(command(clone, *args), capture_output=True, text=True, encoding="utf-8", errors="surrogateescape", timeout=120, env=env, check=False)
        return done.stdout if done.returncode == 0 else None

    return git


def own_patch(clone: Path, main: str, head: str) -> str:
    """HEAD's own change against its one merge base with MAIN, both commits present in CLONE ('' when not)."""
    git = _git_in(clone)
    if not (SHA.fullmatch(main or "") and SHA.fullmatch(head or "")):
        return ""
    for sha in (main, head):
        if git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}") != f"{sha}\n":
            return ""
    bases = (git("merge-base", "--all", main, head) or "").split()
    if len(bases) != 1 or not SHA.fullmatch(bases[0]):
        return ""  # no merge base, or a criss-cross: no one own change to read
    patch = git(*DIFF, bases[0], head, "--")
    return patch if patch and patch.startswith("diff --git ") else ""


def digest_in(clone: Path, main: str, head: str) -> str:
    """The digest of HEAD's own change against its merge base with MAIN, both commits present in CLONE ('' when not)."""
    patch = own_patch(clone, main, head)
    return hashlib.sha256(normalized(patch).encode("utf-8", "surrogateescape")).hexdigest() if patch else ""


def beyond_main(clone: Path, main: str, old: str, new: str) -> str:
    """Why NEW may hold more than OLD and MAIN ('' when it does not), all commits present in CLONE: NEW descends from OLD, and
    every commit after OLD is a two-parent merge whose other parent is on MAIN and whose tree is the mechanical merge of
    its parents (a merge of main and nothing else, `hand_made`). What cannot be read may hold more."""
    git = _git_in(clone)
    if not all(SHA.fullmatch(sha or "") for sha in (main, old, new)):
        return "a commit name cannot be read"
    for sha in (main, old, new):
        if git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}") != f"{sha}\n":
            return f"the commit {sha[:8]} cannot be read"
    if git("merge-base", "--is-ancestor", old, new) is None:
        return f"{new[:8]} does not descend from {old[:8]}"
    rows = [line.split() for line in (git("rev-list", "--first-parent", "--parents", f"{old}..{new}") or "").splitlines() if line.strip()]
    if not rows:
        return f"no commit after {old[:8]} can be read"
    for row in rows:
        if len(row) != 3:
            return f"{row[0][:8]} after {old[:8]} is a commit of its own, not a merge of main"
        if git("merge-base", "--is-ancestor", row[2], main) is None:
            return f"{row[0][:8]} merges {row[2][:8]}, which is not on main"
        if why := hand_made(clone, row):
            return why
    return ""


def carried_in(clone: Path, main: str, old: str, new: str) -> str:
    """Why NEW does not carry OLD's own change ('' when it does), all commits present in CLONE: nothing but main came after OLD
    (`beyond_main`), and the byte-exact digest of the own change (`digest_in`; whitespace counts) is the same at both heads. The
    re-bind of a reviewed head (`rebind.py`) asks this."""
    if why := beyond_main(clone, main, old, new):
        return why
    before, after = digest_in(clone, main, old), digest_in(clone, main, new)
    if not before or not after:
        return f"the own change of {old[:8]} or {new[:8]} cannot be read"
    if before != after:
        return f"the PR's own change differs: digest {before[:12]} at {old[:8]}, {after[:12]} at {new[:8]}"
    return ""


def hand_made(clone: Path, row: list[str]) -> str:
    """Why the merge commit ROW (commit, parent 1, parent 2) is not the mechanical merge of its parents ('' when it
    is): its tree must be exactly what `git merge-tree --write-tree` makes of them, without a conflict. The digest
    drops where a hunk sits; a hand-made merge could move the PR's line to another place with the same context
    (review of 7daaefea, B2). merge-tree writes objects: into a scratch object directory, the clone as alternate."""
    git = _git_in(clone)
    objects = (git("rev-parse", "--path-format=absolute", "--git-path", "objects") or "").strip()
    tree = (git("rev-parse", "--verify", "--quiet", f"{row[0]}^{{tree}}") or "").strip()
    if not objects or not SHA.fullmatch(tree):
        return f"the tree of {row[0][:8]} cannot be read"
    with tempfile.TemporaryDirectory(prefix="sm-merge-tree-") as scratch:
        made = _git_in(clone, GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)(
            "merge-tree", "--write-tree", "--no-messages", row[1], row[2])
    lines = (made or "").split()
    if not lines:
        return f"{row[0][:8]} is not a clean merge of {row[1][:8]} and {row[2][:8]} (a conflict, resolved by hand)"
    if lines[0] != tree:
        return f"{row[0][:8]} is a hand-made merge: its tree is not the merge of {row[1][:8]} and {row[2][:8]}"
    return ""


def main_tip(repo: str) -> str:
    ref = hzlib.ghj("api", f"repos/{repo}/git/ref/heads/main", default=None)
    sha = str(((ref or {}).get("object") or {}).get("sha") or "") if isinstance(ref, dict) else ""
    return sha if SHA.fullmatch(sha) else ""


def with_clone[T](repo: str, shas: list[str], read: Callable[[Path, str], T], failed: T) -> T:
    """READ(clone, main) in REPO's clone after one fetch of main's tip and SHAS (module doc: the same clone for every
    caller); FAILED when anything cannot be read."""
    from .diff_guard import fetch_commits, object_environment

    main = main_tip(repo)
    if not (main and shas and all(SHA.fullmatch(sha or "") for sha in shas)):
        return failed
    if repo == hzlib.CORE:
        clone = wire.setting("core_repo_dir")
        if not clone:
            return failed
        path = Path(str(clone)).expanduser()
        fetch_commits(path, [main, *shas])
        return read(path, main)
    with tempfile.TemporaryDirectory(prefix="sm-own-diff-") as scratch:
        for args in (("init", "--quiet", "--bare", "--template=", scratch),
                     ("-C", scratch, "remote", "add", "origin", f"https://github.com/{repo}.git")):
            if wire.run(["git", *args], capture_output=True, text=True, timeout=30, env=object_environment(), check=False).returncode:
                return failed
        fetch_commits(Path(scratch), [main, *shas])
        return read(Path(scratch), main)


def digest(repo: str, head: str) -> str:
    """The digest of HEAD's own change in REPO (module doc); '' when anything cannot be read."""
    return with_clone(repo, [head], lambda clone, main: digest_in(clone, main, head), "")


def carried(repo: str, old: str, new: str) -> str:
    """Why NEW does not carry OLD's own change in REPO (`carried_in`); '' when it does."""
    return with_clone(repo, [old, new], lambda clone, main: carried_in(clone, main, old, new), "the commits cannot be read")
