"""Which pull requests `sm head pr` opened or adopted on this machine: the ownership record focused admission accepts
for an existing PR (`sm head prepare --pr N`) when the PR has no entry in the hold file.

One small JSON file per PR under `pr-opened/` in the plugin's state directory, written after `sm head pr` read the
PR back as this repository's, on the branch, at the pushed head, into main. Holds stay where they were: an entry in
the hold file still decides first, and a held PR is refused whatever this record says.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from steuermaschine.hashing import canonical_sha256
from steuermaschine.protocols import Store

from .. import state as statedir

FOLDER = "pr-opened"
PENDING = "heinzel.pr-readback-pending"
IDENTITY_FIELDS = "number,state,headRefName,headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner"


def pending_key(repo: str, branch: str, head: str) -> str:
    return canonical_sha256(json.dumps([repo.lower(), branch, head]))


def pending_pr(store: Store, repo: str, branch: str, head: str) -> dict[str, Any]:
    """The pinned PR operation. An intent alone is never admission evidence."""
    return store.load(PENDING, pending_key(repo, branch, head)) or {}


def save_pending(store: Store, repo: str, branch: str, head: str, data: dict[str, Any] | None = None) -> None:
    key = pending_key(repo, branch, head)
    if data is None:
        store.delete(PENDING, key)
    else:
        store.save(PENDING, key, data)


def identity_problems(view: dict[str, Any], repo: str, number: int, branch: str) -> list[str]:
    owner, repository = view.get("headRepositoryOwner"), view.get("headRepository")
    slug = f"{owner.get('login', '')}/{repository.get('name', '')}" if isinstance(owner, dict) and isinstance(repository, dict) else ""
    return [what for what, bad in (("a different PR", type(view.get("number")) is not int or view.get("number") != number),
                                  ("not open", str(view.get("state", "")).upper() != "OPEN"),
                                  ("from another repository (a fork)", view.get("isCrossRepository") is not False or slug.lower() != repo.lower()),
                                  (f"not on the branch {branch}", view.get("headRefName") != branch),
                                  ("not into main", view.get("baseRefName") != "main")) if bad]


def record_path(repo: str, pr: int, root: Path | None = None) -> Path:
    """The record's file; `root`: a state directory other than the plugin's (the admission runtime's)."""
    base = statedir.path(FOLDER) if root is None else root / FOLDER
    return base / f"{re.sub(r'[^a-z0-9._-]+', '--', repo.lower())}-{int(pr)}.json"


def record(repo: str, pr: int, branch: str, head: str, how: str) -> Path:
    """Note that `sm head pr` opened (`created`) or adopted (`adopted`) PR `pr` of `repo` for `branch` at `head`."""
    path = record_path(repo, pr)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"repo": repo, "pr": int(pr), "branch": branch, "head": head, "how": how}, sort_keys=True) + "\n")
    tmp.replace(path)
    return path


