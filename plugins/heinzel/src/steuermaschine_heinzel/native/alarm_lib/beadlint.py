"""The net under the bead schema: on every queue tick, `sm work lint --errors --since DATE --fix` on the tracker, and one
recorded WARN for the beads created since DATE that still fail a rule.

`sm work add` refuses an incomplete bead and the agent command guard refuses a raw `bd create`; this catches what
still slips through (another tool, the Issues plugin's fallback, a human on a terminal). The mechanical repairs
(`--fix`: label renames, type from kind, status from phase, due labels) are written in the same tick; what remains
needs a person and is told, but wakes nobody. Cheap: the tick reads the tracker only when bd's `.beads/last-touched` changed since
the last lint (then one `bd list --all`; a second one only after a repair). The alarm is RECORDED (source
"beadlint"), so bare `sm` shows the line, and it goes when every bead passes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..coord_lib.base import tracker_dir

SOURCE = "beadlint"
KEY = "lint:beads"
NAMED = 5  # this many beads are named in the alarm
SEEN = "beadlint-seen"  # {"touched": the last-touched mark the last lint read, "since": DATE}
SINCE = "2026-11-29"  # the day the schema started; beads before it were swept by hand


def touched(settings: Any) -> str | None:
    """bd's last-touched mark (modification time and the id it names), or None when the file cannot be read."""
    path = Path(tracker_dir(settings)) / ".beads" / "last-touched"
    try:
        return f"{path.stat().st_mtime_ns}:{path.read_text().strip()}"
    except OSError:
        return None


def build(findings: list[Any]) -> list[dict[str, Any]]:
    """One WARN for all failing beads: how many, the first few and the command that lists each with its fix. One line per
    bead buried what does need someone now (110 of 135 alarms, 24 Dec 2026)."""
    from .rules import alarm

    beads = sorted({f.bead for f in findings if f.level == "error"})
    if not beads:
        return []
    named = ", ".join(beads[:NAMED]) + (f" and {len(beads) - NAMED} more" if len(beads) > NAMED else "")
    return [alarm("WARN", KEY, f"{len(beads)} bead{'s' * (len(beads) > 1)} without a field the tracker needs: {named}; sm work lint names each fix")]


def record(rt: Any, now: float, since: str = SINCE, force: bool = False) -> dict[str, Any] | None:
    """Lint and repair the beads created since `since`, record one alarm for those still failing. Returns None when bd
    was not touched since the last run (nothing read), else {"alarms": [...], "fixed": [...]}."""
    from ..queue_lib import stall
    from ..tasks_lib import fields

    store = rt.providers.store
    mark = touched(rt.settings)
    seen = store.load("alarms", SEEN) or {}
    if not force and mark is not None and seen.get("touched") == mark and seen.get("since") == since:
        return None
    s = fields.Schema(rt, by="script", agent="queue", env={}, tty=False)
    report = fields.lint(s, [], [], since=since, fix=True, warnings=False)
    alarms = build(report.findings)
    stall.process(alarms, SOURCE, now, complete=True)
    with store.lock(f"alarms.{SEEN}"):
        store.save("alarms", SEEN, {"touched": touched(rt.settings), "since": since, "at": now})  # after the repairs: they touch bd
    return {"alarms": alarms, "fixed": report.fixed}
