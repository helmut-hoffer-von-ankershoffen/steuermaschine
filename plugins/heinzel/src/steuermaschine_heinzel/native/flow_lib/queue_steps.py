"""The merge queue's part of the flow record: an entry that came in, turned green or red again, or merged."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import names, record
from .catch_up import station_of


def moved(before: Mapping[str, Any] | None, after: Mapping[str, Any]) -> bool:
    """Note where the entry AFTER stands, when BEFORE stood elsewhere or had another head: a repair push begins its checks anew,
    after the review `sm ship` noted. True when a line was written."""
    station, since = station_of(dict(after))
    same = before is not None and station_of(dict(before))[0] == station and before.get("guarded_head") == after.get("guarded_head")
    if same or not str(after.get("pr") or "").isdigit():
        return False
    return record.write(station, since, repo=names.word(str(after.get("repo") or "")), pr=int(after["pr"]), bead=after.get("bead"),
                        sha=after.get("merge_sha") if station == "main" else after.get("guarded_head"))
