"""What may happen while main's tip waits for nothing but its Mac lane (decision of 23 December 2026).

After every merge the queue stood still until the lane of the new tip had ended, and only then did the next PR take in main
and run its own CI: over nine merges the lane ended 31 minutes after the merge below, the next PR's CI began 12 minutes
later and ran 22, and a whole step took 82 (medians). Two things no longer wait:

A. The update. The next PR takes in main's tip at once, and a batch forms on it, unless a run of the tip has already failed
   or a failure of main is recorded: `early`. At most EARLY_UPDATES of them per tip, so a tip that turns red wastes no more.
B. The merge. A PR is armed beside the lane when all of this is read (`problem`), else it waits as before:
   1. main's own push run on the tip is green: it ran the whole Linux side. (A PR's run on the same tree is no such proof, it
      ran the tests its change can affect.)
   2. the tip has one Mac lane, on its first attempt, queued or running, and no older than LANE_SECONDS. One that waits
      behind another open lane of main, as behind that of a documents-only commit, would be cancelled by the next merge.
   3. the commit below the tip is fully proven, its lane too. So a merge leaves two commits without a finished lane, never
      three: GitHub keeps one running lane and one waiting, and a third merge would cancel the one a release needs on its
      base. And a lane that ends red names one commit.
   4. the PR contains the tip, its aggregate check is green, and so is every Mac job that ran for it.
   5. no failure of main is recorded, and no freeze or incident holds the queue (`auto_arm.hold_reason`, asked before).
   A PR that changes the workflows, the release path or what selects and judges the jobs waits for a fully proven tip
   (protected.MACHINERY: whole folders). `conftest.py`, `pyproject.toml` and the tests go beside the lane: the PR's own run
   had them already, and what they change in dependencies stands in `uv.lock`, which waits.

`main_tip` still calls such a tip unproven, and everything else goes by that: the candidate, the promotion, the final, the
build timer and the auto-revert ask of main what they asked before.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from .. import protected
from . import core_facts, hzlib, main_lanes, main_plan, main_red, main_tip

LANE_SECONDS = 60 * 60
EARLY_UPDATES = 2
EARLY = "early_updates"  # state: {"tip": main's tip, "keys": the rows that took it in before it was proven}
SWITCH = "queue_beside_lane"  # setting
GREEN_CHECK = ("SUCCESS", "SKIPPED", "NEUTRAL")
SAID: set[tuple[str, str]] = set()  # (row, tip) the log already names
FILES: dict[tuple[str, str, str], str] = {}  # (PR, head, tip) -> why its files keep it from merging beside a lane


def on() -> bool:
    from . import wire

    return wire.setting(SWITCH) is not False


def _tip(q: Any) -> tuple[Any, Any, str]:
    """(the verdict on main's tip, what it was read from, why neither can be used)."""
    if not on():
        return None, None, f"the setting {SWITCH} is off"
    if not main_tip.LAST or not main_tip.READ or main_tip.READ[-1].tip != main_tip.LAST[-1].tip:
        return None, None, "main's tip cannot be read"
    data = q.load()
    if data.get("main_failure") or data.get("red_batch"):
        return None, None, "a failure of main is recorded"
    verdict, reading = main_tip.LAST[-1], main_tip.READ[-1]
    if verdict.state not in (main_tip.GREEN, main_tip.NONE):
        return None, None, f"main's tip is {verdict.state}"
    failed = next((r for r in reading.at_tip if r.get("status") == "completed" and r.get("conclusion") != "success"), None)
    if failed is not None:
        return None, None, f"run {failed.get('databaseId')} on main's tip ended {failed.get('conclusion')}"
    return verdict, reading, ""


def early(q: Any, item: dict[str, Any] | None = None) -> str:
    """A: why ITEM's branch update (None: a batch) may not start on main's unproven tip now, '' when it may."""
    verdict, reading, why = _tip(q)
    if why or verdict.state == main_tip.GREEN:
        return why
    if not reading.at_tip:
        return "no CI run of it is there yet"
    row = q.load().get(EARLY) or {}
    taken = row.get("keys") or [] if isinstance(row, dict) and row.get("tip") == reading.tip else []
    if len(taken) >= EARLY_UPDATES and (item is None or item["key"] not in taken):
        return f"{EARLY_UPDATES} have taken it in already"
    return ""


def note(q: Any, key: str) -> None:
    """KEY takes in main's tip now; it counts while the tip is not proven."""
    if not main_tip.LAST or main_tip.LAST[-1].state == main_tip.GREEN:
        return
    tip, row = main_tip.LAST[-1].tip, q.load().get(EARLY) or {}
    taken = row.get("keys") or [] if row.get("tip") == tip else []
    if key not in taken:
        q.update(**{EARLY: {"tip": tip, "keys": [*taken, key]}})


def lane_only(q: Any, now: float) -> tuple[dict[str, Any], str]:
    """(the Mac lane of main's tip, why the tip waits for more than that lane): B 1, 2, 3 and the record of 5."""
    verdict, reading, why = _tip(q)
    if why:
        return {}, why
    if verdict.state != main_tip.NONE or not verdict.linux:
        return {}, "main's own push run on its tip has not proven the Linux side"
    lanes = [r for r in reading.at_tip if main_lanes.is_macos_lane(r)]
    if len(lanes) != 1:
        return {}, f"main's tip has {len(lanes) or 'no'} Mac lane{'s' if lanes else ''}"
    lane = lanes[0]
    if lane.get("status") == "completed" or lane.get("attempt") != 1:
        return {}, f"the Mac lane {lane.get('databaseId')} has ended or runs again"
    others = [r.get("databaseId") for r in reading.open_lanes if r.get("databaseId") != lane.get("databaseId")]
    if others or lane.get("status") == "pending":  # which word GitHub has for a lane behind another one does not matter then
        return {}, f"the Mac lane {lane.get('databaseId')} waits behind another one{f' ({others[0]})' if others else ''}, and a merge would replace it"
    age = _age(lane.get("createdAt"), now)
    if age is None or age > LANE_SECONDS:
        return {}, f"the Mac lane {lane.get('databaseId')} is {'of unknown age' if age is None else f'{age / 60:.0f} min old'}"
    below = reading.below(reading.tip)
    proof = reading.judge(below) if below else None
    if proof is None or proof.state != main_tip.GREEN:
        return {}, f"the commit below main's tip, {below[:8] or 'unreadable'}, is not fully proven either"
    return lane, ""


def _age(created: Any, now: float) -> float | None:
    try:
        begun = datetime.fromisoformat(str(created))
    except ValueError:
        return None
    seconds = now - begun.timestamp() if begun.tzinfo else -1.0
    return seconds if seconds > -300 else None  # five minutes of clock difference


def files_problem(pr: str, head: str, tip: str) -> str:
    """Why the files of PR keep it from merging beside a lane; read once per head and tip.

    Raises:
        ValueError: They cannot be read.
    """
    key = (pr, head, tip)
    if key not in FILES:
        changed, inputs = main_plan.read_changes(pr, head, tip)
        found = sorted({*protected.machinery(list(changed), inputs), *(name for name in changed if main_red.on_publication_path(name))})
        if len(FILES) > 200:
            FILES.clear()
        FILES[key] = f"it changes {found[0]}{f' and {len(found) - 1} more' if len(found) > 1 else ''}, which decides what CI or a release does" if found else ""
    return FILES[key]


def checks_problem(info: dict[str, Any], aggregate: str) -> str:
    """B 4: why the checks of the PR do not carry it, '' when the aggregate is green and so is every Mac job that ran."""
    rows = hzlib.latest_checks(info.get("statusCheckRollup") or [])
    results = {str(c.get("name") or c.get("context") or ""): str(c.get("conclusion") or c.get("state") or "") for c in rows}
    if not aggregate or results.get(aggregate) != "SUCCESS":
        return "its own CI is not green"
    bad = sorted(name for name, result in results.items() if main_lanes.is_macos_cell(name) and result not in GREEN_CHECK)
    return f"its Mac job {bad[0]} is not green" if bad else ""


def problem(q: Any, item: dict[str, Any], info: dict[str, Any] | None = None, now: float | None = None) -> str:
    """B: why ITEM may not merge while main's Mac lane is still open, '' when it may. Anything unreadable is a reason."""
    try:
        lane, why = lane_only(q, time.time() if now is None else now)
        if why:
            return why
        tip, head, pr = main_tip.LAST[-1].tip, str(item.get("reviewed_head") or item.get("guarded_head") or ""), str(item["pr"])
        if info is None:
            info = hzlib.ghj("pr", "view", pr, "-R", hzlib.CORE, "--json", "headRefOid,statusCheckRollup", default=None)
        if not isinstance(info, dict) or not head or info.get("headRefOid") != head:
            return "its head cannot be read"
        if why := checks_problem(info, core_facts.aggregate()):
            return why
        gap = hzlib.ghj("api", f"repos/{hzlib.CORE}/compare/{tip}...{head}", default=None)
        if not isinstance(gap, dict) or gap.get("status") not in ("ahead", "identical"):
            return "it does not contain main's tip"
        if why := files_problem(pr, head, tip):
            return why
    except Exception as error:  # noqa: BLE001 - what cannot be read waits, as before
        return f"unreadable: {error}"
    if (item["key"], tip) not in SAID:
        SAID.add((item["key"], tip))
        q.log(f"{item['key']}: may merge beside main's Mac lane {lane['databaseId']} on {tip[:8]}; the commit below is fully proven")
    return ""
