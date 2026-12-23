"""The ALERT `queue-standstill`: queued Core PRs wait, and nothing that runs will change why.

A queue that waits for a run is normal. A queue held by main's state (`auto_arm.main_hold`) or by a merge freeze while no run of
Core's CI workflow on main and no run of a release/* branch is unfinished (Docs, Scorecard or the release tail on main change
nothing here) waits for a person, and says so after WAIT_SECONDS. On 2026-12-22 it only said so in
its log, for an hour and a half (bead 6pbmb). `queue-green:KEY` is about one PR with green checks; this is about all of them.

`q` is the queue module (state, log, readers). The time is kept in the queue state, so a restart does not begin again.
"""

from __future__ import annotations

from typing import Any

from . import core_facts, hzlib

STATE = KEY = "queue-standstill"
WAIT_SECONDS = 15 * 60
FREEZE = "merge freeze: auto-merge off until it lifts"  # auto_arm.HELD
HOLDS = ("not armed: main's latest run is not green", "not armed: main CI evidence is unknown", "not armed: main is red", FREEZE)
ARMED = "auto-merge armed"


def held(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The queued Core PRs that main or a freeze holds; none when GitHub may merge another one."""
    queued = [item for item in items if item.get("status") == "queued" and item.get("repo") == hzlib.CORE]
    if any(item.get("detail") == ARMED for item in queued):
        return []
    return [item for item in queued if str(item.get("detail") or "").startswith(HOLDS)]


def running() -> bool | None:
    """Whether a run of the CI workflow on main, or any run of a release/* branch, is unfinished; None when that cannot be read."""
    for words, counts in ((["--workflow", core_facts.ci_file(), "--branch", "main", "-L", "10"], lambda branch: branch == "main"),
                          (["-L", "60"], lambda branch: branch.startswith("release/"))):
        rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, *words, "--json", "headBranch,status", default=None)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return None
        if any(row.get("status") != "completed" and counts(str(row.get("headBranch"))) for row in rows):
            return True
    return False


def tick(q: Any, now: float) -> None:
    waiting = held(q.load()["items"])
    before = q.load().get(STATE) or {}
    going = running() if waiting else False
    if going is None:
        return  # unread: neither begun nor over
    if not waiting or going:
        if before:
            q.wire.clear_alarm(KEY)
            q.update(**{STATE: {}})
        return
    since = float(before.get("since") or now)
    if not before:
        q.update(**{STATE: {"since": int(now)}})
    if now - since <= WAIT_SECONDS:
        return
    reason = str(waiting[0]["detail"])
    names = ", ".join(f"#{item['pr']}" for item in waiting[:5]) + (f" and {len(waiting) - 5} more" if len(waiting) > 5 else "")
    q.wire.raise_alarm(KEY, "ALERT", f"nothing merges into Core for {int((now - since) / 60)} min, and no running job will change it: {reason.removeprefix('not armed: ')}; "
                                     f"waiting: {names}; look: {'sm queue why' if reason.startswith(FREEZE) else 'sm why main'}")
