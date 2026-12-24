"""The net under the bead schema: on every queue tick, `sm work lint --errors --since DATE --fix` on the tracker, and one
recorded ALERT per bead created since DATE that still fails a rule, naming the bead and its fix command.

`sm work add` refuses an incomplete bead and the agent command guard refuses a raw `bd create`; this catches what
still slips through (another tool, the Issues plugin's fallback, a human on a terminal). The mechanical repairs
(`--fix`: label renames, type from kind, status from phase, due labels) are written in the same tick; what remains
needs a person and is alarmed. Cheap: it reads the export of the tracker, and only when that has other content than at
the last lint (without an export: when bd's `.beads/last-touched` changed). The tracker itself is asked only for a bead
that needs a repair, with a short limit; when another program holds it, the alarms are recorded all the same and the
repair waits for the next tick. The alarms are RECORDED (source "beadlint"), so bare `sm` shows them, `sm alarm ack
lint:ID` silences one, and a bead that passes again drops its own.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse, Wait

from ..coord_lib.base import tracker_dir

SOURCE = "beadlint"
KEY = "lint:"  # + the bead's short id
SEEN = "beadlint-seen"  # {"touched": the export's digest or bd's last-touched mark at the last lint, "since": DATE}
REPAIR_SECONDS = 10.0  # for each answer of the tracker while the tick repairs a bead
SINCE = "2026-11-29"  # the day the schema started; beads before it were swept by hand


def touched(settings: Any) -> str | None:
    """bd's last-touched mark (modification time and the id it names), or None when the file cannot be read."""
    path = Path(tracker_dir(settings)) / ".beads" / "last-touched"
    try:
        return f"{path.stat().st_mtime_ns}:{path.read_text().strip()}"
    except OSError:
        return None


def content(s: Any) -> str | None:
    """What tells one state of the beads from another: the export's digest, without an export bd's last-touched mark."""
    found = s.t.export()
    return found.digest if found and found.digest else touched(s.rt.settings)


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
    """Lint and repair the beads created since `since`, record one alarm per bead still failing. Returns None when nothing
    changed since the last run, else {"alarms": [...], "fixed": [...]}, with "waiting": why a repair could not be written."""
    from ..queue_lib import stall
    from ..tasks_lib import fields

    store = rt.providers.store
    s = fields.Schema(rt, by="script", agent="queue", env={}, tty=False)
    s.t.limit, s.t.patience = REPAIR_SECONDS, 0.0  # a sync that runs now is not waited for
    mark = content(s)
    seen = store.load("alarms", SEEN) or {}
    if not force and mark is not None and seen.get("touched") == mark and seen.get("since") == since:
        return None
    waiting = ""
    try:
        report = fields.lint(s, [], [], since=since, fix=True, warnings=False)
    except (Refuse, Wait) as error:  # the tracker is held or refuses: what fails is known all the same
        waiting = error.message
        report = fields.lint(s, [], [], since=since, warnings=False)
        later = {fields.suffix(str(row["id"]), s.t.prefix) for row in s.rows() if fields.repairs(s, row)}
        report.findings = [f for f in report.findings if f.bead not in later]  # nobody is called for what the next tick repairs
    alarms = build(report.findings)
    stall.process(alarms, SOURCE, now, complete=True)
    with store.lock(f"alarms.{SEEN}"):
        store.save("alarms", SEEN, {"touched": None if waiting else content(s), "since": since, "at": now})  # after the repairs: they change it
    return {"alarms": alarms, "fixed": report.fixed, **({"waiting": waiting} if waiting else {})}
