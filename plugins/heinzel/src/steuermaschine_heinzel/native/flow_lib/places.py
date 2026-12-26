"""The copies of the repositories on this machine."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .holds import GIT_SECONDS, Clone
from .names import word
from .seen import TRUNKS

REFLOG = 400  # so many of the last lines of a worktree are looked at


def core_dir(settings: Any) -> Path | None:
    found = settings.get("queue_core_repo") or settings.get("core_repo_dir")
    return Path(str(found)).expanduser() if found else None


def common(folder: Path) -> Path | None:
    """The repository a worktree belongs to, from its `.git` file; None when FOLDER is none."""
    git = folder / ".git"
    try:
        if git.is_dir():
            return folder
        own = Path(git.read_text(encoding="utf-8").partition("gitdir:")[2].strip())
    except OSError:
        return None
    if own.parent.name != "worktrees":
        return None
    return own.parents[2] if own.parents[1].name == ".git" else own.parents[1]


def clones(commands: Any, settings: Any, folders: list[str], left: Callable[[], float] = lambda: GIT_SECONDS) -> dict[str, Clone]:
    """The copy of each repository on this machine: the core's from the settings, the others found through the folders agents
    worked in and through those beside the core's. What a folder is a copy of, its origin says."""
    core = core_dir(settings)
    beside = sorted(path.parent for path in core.parent.glob("*/.git")) if core is not None else []
    paths = [core, *(common(Path(folder)) for folder in folders), *(common(folder) for folder in beside)]
    found: dict[str, Clone] = {}
    for path in dict.fromkeys(p for p in paths if p is not None and p.is_dir()):
        clone = Clone(commands, path, left=left)
        name = word(slug) if (slug := clone.slug()) else ""
        if name and name not in found:
            found[name] = clone
    return found


def subject(folder: Path, branch: str) -> str:
    """What a worktree does, in the words of its newest commit on BRANCH of the kind the branch is named for (`fix/...`: fix), else
    of one that adds or mends something, else of its newest one; "" before the first. Read from its reflog, so without git."""
    git = folder / ".git"
    try:
        if git.is_file():
            git = folder / git.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
        rows = (git / "logs" / "HEAD").read_text(encoding="utf-8", errors="replace").splitlines()[-REFLOG:]
    except OSError:
        return ""
    found: dict[str, str] = {}
    kind, on = branch.partition("/")[0], branch
    for row in reversed(rows):
        what, _, said = row.partition("\t")[2].partition(": ")
        if what == "checkout":  # going back in time: before it, the worktree was on the other one
            on = said.removeprefix("moving from ").rpartition(" to ")[0]
        elif on == branch and what in ("commit", "commit (initial)", "commit (amend)"):
            if said.startswith(kind):
                return said
            found.setdefault("good" if said.startswith(("feat", "fix")) else "any", said)
    return found.get("good") or found.get("any") or ""


def work(row: dict[str, Any]) -> dict[str, Any]:
    """An agent with the repository of its folder and what is done there, when it is on a branch."""
    folder, branch = Path(str(row.get("folder") or "")), str(row.get("branch") or "")
    if branch in TRUNKS or not folder.is_absolute():
        return row
    clone = common(folder)
    return {**row, "repo": word(slug) if clone is not None and (slug := Clone(None, clone).slug()) else "", "subject": subject(folder, branch)}
