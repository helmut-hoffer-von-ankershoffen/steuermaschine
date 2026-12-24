"""ci merge-gate, why main: the read side of main's merge gate and of main's CI evidence. Read-only.

Both read through the merge queue's moved modules (queue_lib, frozen: imported, never edited): the audit of
queue_lib/merge_gate.py (never its flip or harden: those change a ruleset), and the queue's own verdict on main
(valid_main_run, superseded_by_pending, attempt_jobs, main_state of queue_lib/queue_daemon.py, loaded the way
`sm queue` loads it). The one function moved here is the note list of the main evidence (ci_evidence_lib/main_evidence.py).
"""

from __future__ import annotations

import re
from typing import Any

from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .. import state as statedir
from . import queue as queue_commands
from .ci_evidence_lib import main_evidence
from .flakes_lib import ledger
from .queue_lib import core_facts, main_lanes


class GateRepo(Model):
    repo: str
    line: str  # the audit line as the gate prints it
    marks: list[str] = []  # NOT A | RED | BYPASS | NO RULESET: what to act on


class CiMergeGate(Model):
    """Per repository: Sonar's gate and ratings, the coverage badge, which of merge-gate and coverage-floor main requires."""

    repos: list[GateRepo]
    read_only: bool = True

    def render(self) -> list[str]:
        return [r.line for r in self.repos]


def gate_rows(lines: list[str]) -> list[GateRepo]:
    rows = []
    for line in lines:
        repo, _, _ = line.partition(":")
        marks = [m.strip() for m in line.rpartition("<<<")[2].split(",")] if "<<<" in line else []
        rows.append(GateRepo(repo=repo.strip(), line=line, marks=[m for m in marks if m and m != "OWNER DECISION"]))
    return rows


@native("ci merge-gate", writes=False, replaces=("hz-merge-gate",), help=H(
    "Which checks main requires per repository, and whether Sonar and the coverage badge would let them pass.",
    "Use when a PR will not merge for a missing or failing merge-gate or coverage-floor check, and for the hourly view.",
    "nothing (read-only: Sonar and badge GETs, GitHub ruleset reads; adding a required check is not part of this command).",
    "sm ci merge-gate",
    "the repository marked `<<< NOT A` or `<<< RED`: its Sonar issues or coverage, through a PR.",
    "One line per repository: Sonar gate and ratings, coverage badge, `required:` (checks main requires now), `not yet:`\n"
    "(checks that pass but are not required). `<<< NOT A`, `RED`, `BYPASS` or `NO RULESET` is what to act on."))
def ci_merge_gate() -> CiMergeGate:
    from .queue_lib import merge_gate

    return CiMergeGate(repos=gate_rows(merge_gate.status_lines()))


class MainRun(Model):
    head: str  # the commit, 8 characters
    run: int | None
    status: str
    conclusion: str
    created: str
    title: str
    failing: list[str] = []  # failing jobs of a red run

    def line(self) -> str:
        return (f"{self.head} run {self.run} {self.status}/{self.conclusion or None} {self.created} {self.title[:50]}"
                + (f"  FAILED: {', '.join(self.failing)}" if self.failing else ""))


class CiMain(Model):
    """Main's CI evidence the way the merge queue judges it."""

    runs: list[MainRun]  # the newest run per commit, newest first
    notes: list[str]  # what makes main unknown, or what is ignored and why
    queue_state: str  # green | red | unknown: the merge queue's verdict on main
    not_judged: str = ""  # why a "red" is no failure: nothing has judged main's newest commit yet, and the queue holds as for red
    queue_would_record: dict[str, Any] = {}  # what the queue's tick would pin from this evidence (this command writes nothing)
    flaky: list[ledger.FlakyTest] = []  # the most frequent flaky tests of the full local suite, 14 days
    next: str = ""  # the way out when main is unknown only because jobs of its push run were cancelled
    read_only: bool = True

    def render(self) -> list[str]:
        out = [r.line() for r in self.runs] + [f"  note: {n}" for n in self.notes] + [f"merge queue main_state: {self.not_judged or self.queue_state}"]
        out += [f"  flaky here: {test.line()}" for test in self.flaky]
        if self.next:
            out.append(f"NEXT: {self.next}")
        if self.queue_would_record:
            out.append(f"  (the next queue tick records {', '.join(sorted(self.queue_would_record))}; this command did not)")
        return out


def main_evidence_of(module: Any) -> CiMain:
    """Read main's runs and the queue's verdict through a fresh copy of the queue module; its state writes are caught."""
    hzlib = module.hzlib
    caught: dict[str, Any] = {}
    module.update = lambda **fields: caught.update(fields)  # main_state pins evidence as a side effect; a read must not
    raw = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", core_facts.ci_file(), "--branch", "main", "-L", "10",
                    "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,createdAt")
    runs = hzlib.resolve_main_runs(raw)
    rows, seen = [], set()
    for r in runs or []:
        if r.get("headSha") in seen:
            continue
        seen.add(r.get("headSha"))
        failing = []
        if r.get("conclusion") in ("failure", "timed_out") and type(r.get("databaseId")) is int:
            jobs = module.attempt_jobs(r["databaseId"], r.get("attempt") or 1) or []
            failing = [j["name"] for j in jobs if j.get("conclusion") in ("failure", "timed_out")]
        rows.append(MainRun(head=str(r.get("headSha"))[:8], run=r.get("databaseId") if type(r.get("databaseId")) is int else None,
                            status=str(r.get("status")), conclusion=str(r.get("conclusion") or ""), created=str(r.get("createdAt", "")),
                            title=str(r.get("displayTitle") or ""), failing=failing))
    notes = main_evidence.explain(runs, module)
    history: list[str] = []
    asked = module.history_state

    def history_state() -> str:
        history[:] = [str(asked())]
        return history[0]

    module.history_state = history_state
    state = module.main_state()
    return CiMain(runs=rows, notes=notes, queue_state=state, not_judged=not_judged(state, history, module), queue_would_record=_plain(caught),
                  next=rerun_next(runs, notes, state, module))


def not_judged(state: str, history: list[str], module: Any) -> str:
    """What a person reads when the queue says "red" although nothing failed: no run has judged main's newest commit yet, and
    the history below it is green. '' when main is red for a failure, or not red. The queue's own verdict stays as strict."""
    main_tip = module.main_tip
    if state != "red" or history != ["green"] or not main_tip.unproven():
        return ""
    tip = main_tip.LAST[-1]
    if not tip.pending:
        return f"not judged, the queue holds as for red: {tip.reason}"
    what = "macOS run" if main_lanes.is_macos_lane(tip.pending) else "run"
    linux = "Linux is green, " if tip.linux else ""
    return f"not judged yet, {linux}the {what} {tip.pending['databaseId']} is still going; until then the queue holds as for red"


def rerun_next(runs: Any, notes: list[str], state: str, module: Any) -> str:
    """`gh run rerun RUN --failed` when main is unknown only because its newest run was cancelled and none of its jobs
    failed (21 Dec 2026: run 50840431767 left main unknown for 2.5 h); '' otherwise."""
    if state != "unknown":
        return ""
    for note in notes:
        found = re.match(r"run (\d+): cancelled with no newer green or pending run -> UNKNOWN$", note)
        row = next((r for r in runs or [] if str(r.get("databaseId")) == found.group(1)), None) if found else None
        if row is None:
            continue
        jobs = module.attempt_jobs(row["databaseId"], row.get("attempt") or 1)
        if jobs is not None and not any(j.get("conclusion") in ("failure", "timed_out") for j in jobs):
            return f"gh run rerun {row['databaseId']} --failed -R {module.hzlib.CORE}"
    return ""


def _plain(value: dict[str, Any]) -> dict[str, Any]:
    import json

    return dict(json.loads(json.dumps(value, default=str)))


def ci_main() -> CiMain:
    """`sm why main`: one line per commit, its run and failing jobs, then what makes main unknown and the merge queue's verdict."""
    found = main_evidence_of(queue_commands._queue())
    now = runtime().providers.clock.now()
    return found.model_copy(update={"flaky": ledger.top(statedir.path(ledger.FILE), now)})
