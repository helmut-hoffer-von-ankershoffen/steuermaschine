"""Close individually verified beads in one tracker sync, with a read-only preview by default."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from steuermaschine import USAGE
from steuermaschine.engine import Refuse
from steuermaschine.models import Model

from .beads import Tracker


class Decision(Model):
    bead: str
    title: str
    evidence: str
    action: str


class Batch(Model):
    rows: list[Decision]

    def render(self) -> list[str]:
        return [f"{row.action} {row.bead}  {row.title}  {row.evidence}" for row in self.rows]


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate key")
    return values


def manifest(tracker: Tracker, path: Path) -> dict[str, str]:
    """Resolve short and full names before checking uniqueness. No implicit selection by query."""
    how = "sm work done-batch --help"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    except (OSError, ValueError, RecursionError):
        raise Refuse("cannot read the evidence file as JSON with unique keys", how, code=USAGE) from None
    if not isinstance(entries, list) or not entries:
        raise Refuse("expected a nonempty JSON list of bead and evidence pairs", how, code=USAGE)
    result: dict[str, str] = {}
    for number, item in enumerate(entries, start=1):
        if not isinstance(item, dict) or set(item) != {"bead", "evidence"} or not isinstance(item["bead"], str):
            raise Refuse(f"row {number} needs exactly bead and evidence", how, code=USAGE)
        full = tracker.bid(item["bead"])
        if full in result:
            raise Refuse(f"duplicate bead at row {number}", how, code=USAGE)
        evidence = item["evidence"]
        if not isinstance(evidence, str) or not evidence.strip() or "\0" in evidence:
            raise Refuse(f"give the evidence for row {number}", how, code=USAGE)
        result[full] = evidence.strip()
    return result


def finish(tracker: Tracker, path: Path, *, apply: bool) -> Batch:
    """Preflight the whole list before writing. Retrying never changes a prior closure reason."""
    rows: list[Decision] = []
    records: dict[str, dict[str, Any]] = {}
    for bead, evidence in manifest(tracker, path).items():
        record = tracker.exact_record(bead) if apply else tracker.known(bead)
        status = record.get("status")
        if status == "closed" and record.get("close_reason") == evidence:
            action = "would clean" if tracker.placement_cleanup(record) else "already closed"
        elif status in ("open", "in_progress"):
            action = "would close"
        else:
            raise Refuse(f"{bead} is not open or has a different closure reason. Nothing changed.", f"sm work show {bead}")
        records[bead] = record
        rows.append(Decision(bead=bead, title=str(record.get("title", "")), evidence=evidence, action=action))
    if apply:
        completed: list[str] = []
        for row in rows:
            if row.action == "already closed":
                continue
            try:
                record = tracker.exact_record(row.bead)
                if record != records[row.bead]:
                    raise Refuse(f"{row.bead} changed after the batch check", f"sm work show {row.bead}")
                if row.action == "would close":
                    tracker.close(row.bead, row.evidence)
                    completed.append(row.bead)
                    row.action = "closed"
                else:
                    row.action = "cleaned"
                if cleanup := tracker.placement_cleanup(record):
                    tracker.run("bd", "update", row.bead, *cleanup)
            except Refuse as exc:
                done = ", ".join(completed) or "none"
                raise Refuse(f"Closed in this run: {done}. Stopped at {row.bead}. {exc.message}", f"sm work show {row.bead}", code=exc.code) from exc
    return Batch(rows=rows)
