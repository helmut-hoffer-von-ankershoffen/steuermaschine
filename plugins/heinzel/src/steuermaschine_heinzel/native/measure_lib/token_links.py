"""What sm's own records say about issues and pull requests, for `tokens`: which belong together."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .sources import epoch
from .tokens import Links, named

Pull = tuple[str, int]


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _size(labels: Iterable[Any]) -> str:
    return next((str(label).removeprefix("size:") for label in labels if str(label).startswith("size:")), "")


def links(rows: Sequence[Mapping[str, Any]], merged: Sequence[Mapping[str, Any]], state: Path) -> Links:
    """ROWS: every issue of the tracker. MERGED: Core's merged pull requests as GitHub lists them. STATE: sm's state directory."""
    beads: dict[str, dict[str, object]] = {}
    for row in rows:
        beads[str(row.get("id") or "").rsplit("-", 1)[-1]] = {"title": str(row.get("title") or ""), "size": _size(row.get("labels") or []), "status": str(row.get("status") or ""),
                                                              "closed": epoch(row.get("closed_at")) if row.get("status") == "closed" else None}
    pulls: dict[Pull, set[str]] = {}
    for item in (_json(state / "queue.json") or {}).get("items") or []:
        if isinstance(item, dict) and item.get("bead") and str(item.get("pr") or "").isdigit():
            pulls.setdefault((str(item.get("repo") or "").rsplit("/", 1)[-1], int(item["pr"])), set()).add(str(item["bead"]).rsplit("-", 1)[-1])
    for row in merged:
        if ids := named(str(row.get("title") or ""), beads):
            pulls.setdefault(("heinzel", int(row.get("number") or 0)), set()).update(ids)
    for path in (state / "pr-opened").glob("*.json"):
        found = _json(path)
        if not isinstance(found, dict) or not isinstance(found.get("pr"), int):
            continue
        pull, branch = (str(found.get("repo") or "").rsplit("/", 1)[-1], found["pr"]), str(found.get("branch") or "")
        if ids := named(branch.replace("/", " ").replace("-", " "), beads):
            pulls.setdefault(pull, set()).update(ids)
    return Links(beads, {pull: frozenset(ids & set(beads)) for pull, ids in pulls.items() if ids & set(beads)})


def merged_per_day(state: Path) -> dict[str, int | None]:
    """Merged pull requests of all repositories per day, from the last `sm status --activity`."""
    trend = ((_json(state / "status-activity.json") or {}).get("activity") or {}).get("trend") or []
    return {str(row["date"]): int(row["merged"]) for row in trend if isinstance(row, dict) and row.get("date") and isinstance(row.get("merged"), int)}
