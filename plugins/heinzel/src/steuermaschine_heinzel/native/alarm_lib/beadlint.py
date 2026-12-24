"""The net under the bead schema: on every queue tick, `sm work lint --errors --since DATE --fix` on the tracker, and one
recorded WARN for the beads created since DATE that still fail a rule.

`sm work add` refuses an incomplete bead and the agent command guard refuses a raw `bd create`; this catches what
still slips through (another tool, the Issues plugin's fallback, a human on a terminal). The mechanical repairs
(`--fix`: label renames, type from kind, status from phase, due labels) are written in the same tick; what remains
needs a person and is told, but wakes nobody. Cheap: it reads the export of the tracker, and only when that has other
content than at the last lint (without an export: when bd's `.beads/last-touched` changed). The tracker itself is asked
only for a bead that needs a repair, with a short limit; when another program holds it, the alarm is recorded all the same
and the repair waits for the next tick. The alarm is RECORDED (source "beadlint"), so bare `sm` shows the line, and it goes
when every bead passes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse, Wait

from ..coord_lib.base import tracker_dir

SOURCE = "beadlint"
KEY = "lint"  # and the rule: lint:unclear
NAMED = 3  # this many beads are named in an alarm, the oldest ones
WHAT = {"unclear": "an idea nobody clarified for 7 days"}  # a rule whose name does not say what is wrong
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


def build(findings: list[Any], created: dict[str, str]) -> list[dict[str, Any]]:
    """One WARN per kind of finding: how many beads, the oldest three and the command that lists each with its fix. One line per
    bead buried what does need someone now (110 of 135 alarms, 24 Dec 2026)."""
    from .rules import alarm

    kinds: dict[str, set[str]] = {}
    for f in findings:
        if f.level == "error":
            kinds.setdefault(f.rule, set()).add(f.bead)
    out = []
    for rule, beads in sorted(kinds.items()):
        oldest = sorted(beads, key=lambda bead: (created.get(bead, ""), bead))[:NAMED]
        named = ", ".join(oldest) + (f" and {len(beads) - NAMED} more" if len(beads) > NAMED else "")
        what = WHAT.get(rule, f"the rule {rule} fails")
        out.append(alarm("WARN", f"{KEY}:{rule}", f"{len(beads)} bead{'s' * (len(beads) > 1)}: {what}: {named}; sm work lint --rule {rule} names each fix"))
    return out


def record(rt: Any, now: float, since: str = SINCE, force: bool = False) -> dict[str, Any] | None:
    """Lint and repair the beads created since `since`, record one alarm for those still failing. Returns None when nothing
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
    alarms = build(report.findings, report.created)
    stall.process(alarms, SOURCE, now, complete=True)
    with store.lock(f"alarms.{SEEN}"):
        store.save("alarms", SEEN, {"touched": None if waiting else content(s), "since": since, "at": now})  # after the repairs: they change it
    return {"alarms": alarms, "fixed": report.fixed, **({"waiting": waiting} if waiting else {})}
