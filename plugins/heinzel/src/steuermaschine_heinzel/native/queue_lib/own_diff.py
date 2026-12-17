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
from pathlib import Path

from . import edge, hzlib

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


def digest_in(clone: Path, main: str, head: str) -> str:
    """The digest of HEAD's own change against its merge base with MAIN, both commits present in CLONE ('' when not)."""
    from .diff_guard import object_environment

    env = object_environment()

    def git(*args: str) -> str | None:
        argv = ["git", "--no-optional-locks", "--no-replace-objects", "--no-lazy-fetch", "-c", "core.quotePath=false",
                "-c", "core.attributesFile=/dev/null", "-c", "diff.noprefix=false", "-C", str(clone), *args]
        done = edge.run(argv, capture_output=True, text=True, encoding="utf-8", errors="surrogateescape", timeout=120, env=env, check=False)
        return done.stdout if done.returncode == 0 else None

    if not (SHA.fullmatch(main or "") and SHA.fullmatch(head or "")):
        return ""
    for sha in (main, head):
        if git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}") != f"{sha}\n":
            return ""
    bases = (git("merge-base", "--all", main, head) or "").split()
    if len(bases) != 1 or not SHA.fullmatch(bases[0]):
        return ""  # no merge base, or a criss-cross: no one own change to read
    patch = git(*DIFF, bases[0], head, "--")
    if not patch or not patch.startswith("diff --git "):
        return ""
    return hashlib.sha256(normalized(patch).encode("utf-8", "surrogateescape")).hexdigest()


def main_tip(repo: str) -> str:
    ref = hzlib.ghj("api", f"repos/{repo}/git/ref/heads/main", default=None)
    sha = str(((ref or {}).get("object") or {}).get("sha") or "") if isinstance(ref, dict) else ""
    return sha if SHA.fullmatch(sha) else ""


def digest(repo: str, head: str) -> str:
    """The digest of HEAD's own change in REPO (module doc); '' when anything cannot be read."""
    from .diff_guard import fetch_commits, object_environment

    main = main_tip(repo)
    if not (main and SHA.fullmatch(head or "")):
        return ""
    if repo == hzlib.CORE:
        clone = edge.setting("core_repo_dir")
        if not clone:
            return ""
        path = Path(str(clone)).expanduser()
        fetch_commits(path, [main, head])
        return digest_in(path, main, head)
    with tempfile.TemporaryDirectory(prefix="sm-own-diff-") as scratch:
        for args in (("init", "--quiet", "--bare", "--template=", scratch),
                     ("-C", scratch, "remote", "add", "origin", f"https://github.com/{repo}.git")):
            if edge.run(["git", *args], capture_output=True, text=True, timeout=30, env=object_environment(), check=False).returncode:
                return ""
        fetch_commits(Path(scratch), [main, head])
        return digest_in(Path(scratch), main, head)
