"""The copies of the repositories on this machine."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .holds import GIT_SECONDS, Clone
from .names import word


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
