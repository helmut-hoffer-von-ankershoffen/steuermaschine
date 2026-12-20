"""Recorded assignment and PR clocks. Never infer either event from a later edit."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from steuermaschine.hashing import canonical_sha256
from steuermaschine.models import Model

from ..queue_lib import hzlib
from . import schema

LIMIT = 100
RECEIPT = "worktree_assigned"
_KEY = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[a-z0-9]{3,8}(?:\.[a-z0-9]{1,6})*")


class Assignment(Model):
    """Most recent observed assignment for a bead, even after its worktree has been retired."""

    bead: str
    created_at: str
    assigned_at: str
    branch_key: str = ""


def branch_key(repo: str, branch: object) -> str:
    """Compare exact branch names in a public repo without exporting the names or any local paths."""
    if repo.lower() not in {hzlib.CORE, hzlib.PLUGINS, hzlib.SM} or not isinstance(branch, str) or branch in ("", "HEAD", "main"):
        return ""
    return canonical_sha256(json.dumps([repo.lower(), branch]))


def stamp(value: object) -> str:
    """Return a UTC clock with the precision of the tracker and GitHub, or an empty field."""
    if not isinstance(value, str):
        return ""
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        pass
    return ""


def record(meta: dict[str, str], worktree: str, now: float, key: str = "") -> dict[str, str]:
    """Extra metadata for the same bd update that assigns the worktree.

    An idempotent retry may bind a previously unnamed branch. Never back-date an old assignment from
    the first occasion we happened to see it. A branch switch in an existing checkout is ambiguous.
    """
    if not worktree:
        return {}
    if worktree != meta.get("worktree"):
        at = datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        return {RECEIPT: at + ("|" + key if key else "")}
    at, _, bound = meta.get(RECEIPT, "").partition("|")
    if not key or not stamp(at) or key == bound or bound == "-":
        return {}
    return {RECEIPT: at + "|" + ("-" if bound else key)}


def recent(rows: list[dict[str, Any]], prefix: str, now: float) -> list[Assignment]:
    """Only dated assignments from this tracker. Closed and shipped rows carry no live path."""
    found = []
    end = datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    for row in rows:
        raw = schema.metadata(row).get(RECEIPT)
        if not raw:
            continue
        at, _, key = raw.partition("|")
        created, assigned = stamp(row.get("created_at")), stamp(at)
        full = str(row.get("id") or "")
        bead = full.removeprefix(prefix)
        if not full.startswith(prefix) or not _ID.fullmatch(bead) or not (created and created <= assigned <= end):
            continue
        found.append(Assignment(bead=bead, created_at=created, assigned_at=assigned, branch_key=key if _KEY.fullmatch(key) else ""))
    return sorted(found, key=lambda a: (a.assigned_at, a.bead), reverse=True)[:LIMIT]
