"""The net under the bead schema: on every queue tick, `sm work lint --errors --since DATE --fix` on the tracker, and one
recorded ALERT per bead created since DATE that still fails a rule, naming the bead and its fix command.

`sm work add` refuses an incomplete bead and the agent command guard refuses a raw `bd create`; this catches what
still slips through (another tool, the Issues plugin's fallback, a human on a terminal). The mechanical repairs
(`--fix`: label renames, type from kind, status from phase, due labels) are written in the same tick; what remains
needs a person and is alarmed. Cheap: the tick reads the tracker only when bd's `.beads/last-touched` changed since
the last lint (then one `bd list --all`; a second one only after a repair). The alarms are RECORDED (source
"beadlint"), so bare `sm` shows them, `sm alarm ack lint:ID` silences one, and a bead that passes again drops its own.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..coord_lib.base import tracker_dir

SOURCE = "beadlint"
KEY = "lint:"  # + the bead's short id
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
    """One ALERT per failing bead: its rules, the first message and the first fix command."""
    from .rules import alarm

    per: dict[str, list[Any]] = {}
    for f in findings:
        if f.level == "error":
            per.setdefault(f.bead, []).append(f)
    out = []
    for bead, found in sorted(per.items()):
        rules = ", ".join(sorted({f.rule for f in found}))
        fix = next((f.fix for f in found if f.fix), f"sm work lint {bead}")
        out.append(alarm("ALERT", KEY + bead, f"bead {bead} fails the bead schema ({rules}): {found[0].message}; fix: {fix}  (all: sm work lint {bead})"))
    return out


def record(rt: Any, now: float, since: str = SINCE, force: bool = False) -> dict[str, Any] | None:
    """Lint and repair the beads created since `since`, record one alarm per bead still failing. Returns None when bd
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
