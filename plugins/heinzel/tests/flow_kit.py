"""A made-up day for the tests of `sm flow`: issues, a queue and the lines of the record. Nobody's real work."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steuermaschine_heinzel.native.flow_lib import record

NOW = 1_800_000_000.0  # 2027-01-15 08:00 UTC
CORE = "helmut-hoffer-von-ankershoffen/heinzel"
MIN, HOUR = 60.0, 3600.0


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(hours: float) -> float:
    return NOW - hours * HOUR


def issue(bead: str, title: str, asked: float, kind: str = "bug", **more: Any) -> dict[str, Any]:
    meta = {"by": "claude", "via": "work", **more.pop("metadata", {})}
    return {"id": f"heinzel-management-{bead}", "title": title, "status": "open", "priority": 2, "issue_type": kind, "labels": ["core"], "created_at": iso(ago(asked)),
            "metadata": meta, **more}


ISSUES = [
    issue("aaa11", "The clock stands still after sleep", 30, status="closed", closed_at=iso(ago(1)), started_at=iso(ago(20)), metadata={"via": "owner"}),
    issue("bbb22", "A quiet hour for all notices", 9, "feature", status="in_progress", started_at=iso(ago(8)), priority=1),
    issue("ccc33", "The footer covers the last line", 50, status="in_progress", started_at=iso(ago(40))),
    issue("ddd44", "Search forgets the last word", 5, metadata={"by": "human"}),
    issue("eee55", "Two notices for one meeting", 6, status="closed", closed_at=iso(ago(2))),  # closed without a pull request
    issue("fff66", "Read a page aloud", 90, "feature", status="deferred"),
]


def line(step: str, hours: float, **fields: Any) -> dict[str, Any]:
    if step in ("accepted", "rejected"):
        fields.setdefault("verdict", True)
    return record.line_of(step, ago(hours), fields)


def core(pr: int, step: str, hours: float, **fields: Any) -> dict[str, Any]:
    return line(step, hours, repo="core", pr=pr, **fields)


LINES = [
    line("agent", 200, agent="old", folder="/work/old", branch="fix/old"),
    # aaa11: asked, built, checked twice, merged, in rc1 (rejected) and rc2 (accepted)
    core(11, "review", 18, bead="aaa11", branch="fix/clock", title="fix: a clock that goes on"),
    core(11, "checks", 17.9), core(11, "queue", 17), core(11, "checks", 16.5), core(11, "queue", 16), core(11, "main", 15.9, sha="a1" * 20),
    core(11, "main", 15.95, sha="a1" * 20, title="fix: a clock that goes on"),
    line("cut", 15, repo="core", version="1.0.0rc1", sha="c1" * 20, tagged=ago(14.9), holds=[11]),
    line("published", 14.7, repo="core", version="1.0.0rc1"), line("rejected", 14, repo="core", version="1.0.0rc1"),
    core(12, "review", 13.9, branch="feat/map", title="feat(web): a map that opens in front"), core(12, "checks", 13.8), core(12, "queue", 13), core(12, "main", 12.8, sha="a2" * 20),
    line("cut", 12.9, repo="core", version="1.0.0rc2", sha="c2" * 20, tagged=ago(12.7), holds=[12]),  # asked for before its last merge
    line("published", 12.4, repo="core", version="1.0.0rc2"), line("accepted", 12, repo="core", version="1.0.0rc2"),
    # bbb22 is in the queue and waits for main; 14 is combined into 15; 16 ended; 17 is on main
    line("building", 8, bead="bbb22", folder="/work/quiet", branch="feat/quiet"),
    core(13, "review", 4, bead="bbb22", branch="feat/quiet", title="feat: quiet hour"), core(13, "checks", 3.9), core(13, "queue", 3),
    core(14, "review", 7, branch="fix/pane", title="fix: a pane that closes"), core(15, "main", 6, sha="a3" * 20, title="fix: combine of 1 queued changes: #14", members=[14]),
    core(16, "review", 5, branch="fix/gone", title="fix: not needed any more"), core(16, "closed", 4.5),
    line("agent", 6.5, agent="b1", folder="/work/tidy", branch="chore/tidy"), core(17, "checks", 6, branch="chore/tidy", title="chore: one place for icons"), core(17, "main", 5.5),
    line("cut", 0.2, repo="core", version="1.0.0rc3", sha="c3" * 20, tagged=ago(0.1), holds=[14, 15]),
    # a tool of its own with releases, and one without
    line("review", 11, repo="sm", pr=5, title="docs: how it works"), line("main", 10, repo="sm", pr=5, sha="b1" * 20), line("promoted", 9.5, repo="sm", version="0.9.1", holds=[5]),
    line("main", 10, repo="acme", pr=2, sha="b2" * 20, title="feat: a door"),
]

QUEUE = [
    {"key": "13", "repo": CORE, "pr": "13", "status": "queued", "added": ago(3.9), "green_waiting_since": ago(3), "bead": "heinzel-management-bbb22",
     "detail": "not armed: main's latest run is not green; only a PR that fixes it is armed [pinned failure]"},
    {"key": "18", "repo": CORE, "pr": "18", "status": "queued", "added": ago(0.1), "detail": "not armed: checks not settled"},
]
MACHINES = {"at": NOW - 60, "hosts": [{"name": "one", "label": "one-pro", "availability": "busy", "places": 2, "why": ""}, {"name": "two", "label": "two", "availability": "offline", "places": 0,
                                                                                                                      "why": "asleep"}],
            "jobs": [{"job": "macOS tests", "repo": "core", "pr": 18, "branch": "fix/late", "host": "one-pro", "runner": "r-1", "started": iso(ago(0.05))}]}
TIMER = {"action": "skipped", "reason": "main is red: run 123456789 at abcdef12 failure", "written": NOW - 30, "busy": False}
TRIES = [{"day": "2027-01-15", "runs": 4, "green": 3}, {"day": "2027-01-14", "runs": 6, "green": 3}, {"day": "2027-01-12", "runs": 10, "green": 9}]


def fill(state: Path, tracker: Path, *, identify: bool = False) -> None:
    """Write the day as the files `sm flow` reads."""
    record.append(sorted(
        [{**row, "pr_repository": CORE} if identify and row.get("pr") and row.get("repo") == "core" else row for row in LINES],
        key=lambda row: row["at"],
    ))
    record.keep(state / "flow" / "machines.json", MACHINES)
    for agent, hours, folder, branch in (("b1", 0.01, "/work/quiet", "feat/quiet"), ("b2", 0.5, "/work/other", "fix/other")):
        record.keep(state / "flow" / "agents" / f"{agent}.json", {"id": agent, "session": "made-up", "agent": agent, "role": "", "folder": folder, "branch": branch,
                                                                  "since": ago(2), "seen": ago(hours)})
    (state / "queue.json").write_text(json.dumps({"items": QUEUE}))
    (state / "rc-timer.json").write_text(json.dumps(TIMER))
    (state / "status-metrics.json").write_text(json.dumps({"metrics": {"first_try": TRIES}}))
    (state / "tracker.json").write_text(json.dumps({"format": 1, "taken_at": iso(NOW - 60), "tracker": str(tracker), "digest": "", "beads": ISSUES}))
