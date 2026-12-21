"""A reviewed head carried to a new head whose own change is the reviewed one (the #1421 case, 2026-12-20).

An independent review binds a queue row to its reviewed head. When the PR's branch gets a merge of main (by hand, by
`sm pr update`, by a repository's update workflow), the head moves: the arm takes the row out ("head moved ... ship it
again") and nothing re-queues it. #1421 sat like that over night although its new head was a main merge with the same
patch-id as the reviewed one; the coordinator re-queued it by hand at 09:55.

Now the tick re-binds such a row itself, once per new head, when ALL hold:
- the row is held only by its review: it has a reviewed head and no other head-bound decision (a main-failure lane,
  fix-forward, an operator override or guard authorization; those keep their own rules);
- it is queued, or the arm took it out with "head moved from <reviewed head>";
- the PR is open, not a draft, not from a fork, and its head differs from the reviewed one;
- `git patch-id --stable` of the PR's own change (merge-base with main ... head) is the same at both heads;
- the diff guard reads at the new head exactly the findings recorded when it was queued (their digest; none when none
  was recorded).
Then the row is queued at the new head (reviewed and guarded head), with one line in the queue log, the day's log and
the audit log auto-actions.jsonl. Any other case stays held as before; the new head is remembered so its patch-ids are
read once. Nothing here arms or merges: the arm judges the re-bound row by every rule as any other.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from . import hzlib, overrides

SHA = re.compile(r"[0-9a-f]{40}")
MOVED = "head moved from "  # auto_arm's detail when the head moved under a pinned row
OTHER_BINDINGS = ("diagnostics_main", "safety_fix_main", "mitigation_main", "reviewed_progress_main", "fix_forward", "override",
                  "guard_authorization", "expected_head")


def candidate(item: dict[str, Any]) -> bool:
    """ITEM is held only by its reviewed head: queued, or taken out because that head moved."""
    reviewed = str(item.get("reviewed_head") or "")
    if not SHA.fullmatch(reviewed) or any(item.get(name) for name in OTHER_BINDINGS):
        return False
    if item.get("status") == "queued":
        return True
    return item.get("status") == "needs work" and str(item.get("detail") or "").startswith(MOVED + reviewed[:8])


def decide(item: dict[str, Any], info: dict[str, Any], ids: Callable[[str, list[str]], list[str]],
           guard: Callable[[], tuple[str | None, str]], clean: str) -> tuple[str, str]:
    """('rebind', why) or ('hold', why) for the candidate ITEM and its PR as read (INFO). IDS(repo, heads): the
    patch-ids; GUARD(): (the findings digest at the new head or None when unreadable, the head it was read at);
    CLEAN: the digest of no findings (a row queued without a recorded digest re-binds only to a clean guard)."""
    reviewed, current = str(item["reviewed_head"]), str(info.get("headRefOid") or "")
    if info.get("state") != "OPEN" or info.get("isDraft") or info.get("isCrossRepository"):
        return "hold", "the PR is not an open, ready PR of this repository"
    if not SHA.fullmatch(current) or current == reviewed:
        return "hold", "the head did not move"
    old, new = ids(item["repo"], [reviewed, current])
    if not old or not new:
        return "hold", f"the patch-id of {reviewed[:8]} or {current[:8]} cannot be read"
    if old != new:
        return "hold", f"the PR's own change differs: patch-id {old[:12]} at {reviewed[:8]}, {new[:12]} at {current[:8]}"
    found, at = guard()
    if found is None or at != current:
        return "hold", "the diff guard cannot read the new head"
    recorded = str(item.get("guard_digest") or "")
    if found != (recorded or clean):
        return "hold", "the diff guard reads other findings at the new head than when it was queued"
    return "rebind", f"same patch-id {new[:12]} at {reviewed[:8]} and {current[:8]}, diff guard unchanged"


def one(q: Any, item: dict[str, Any]) -> None:
    key, repo, number = item["key"], item["repo"], str(item["pr"])
    info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "state,isDraft,isCrossRepository,headRefOid", default=None)
    if not isinstance(info, dict) or not info.get("state"):
        return
    current = str(info.get("headRefOid") or "")
    if current == item["reviewed_head"] or item.get("rebind_checked") == current:
        return

    def guard() -> tuple[str | None, str]:
        found, _ = q.guard_findings(repo, number)
        return (None if found is None else q.findings_digest(found)), q.pr_head(repo, number)

    verdict, why = decide(item, info, q.patch_ids, guard, q.findings_digest([]))
    reviewed = str(item["reviewed_head"])
    if verdict != "rebind":
        q.update(key, rebind_checked=current)
        q.log(f"{key}: stays bound to the reviewed head {reviewed[:8]} (new head {current[:8]}): {why}")
        return
    detail = f"re-bound from the reviewed head {reviewed[:8]} to {current[:8]}: {why}"
    q.update(key, status="queued", detail=detail, reviewed_head=current, guarded_head=current, rebind_checked=None,
             rebound={"from": reviewed, "to": current, "why": why})
    text = f"{key}: {detail}"
    q.log(text)
    hzlib.note(f"sm queue: {text}")
    overrides.auto_audit("rebind-reviewed-head", repo=repo, pr=number, old=reviewed, new=current, reason=why)


def tick(q: Any) -> None:
    """Every row held only by its reviewed head (module doc), before the arm reads it. One failure never stops the others."""
    for item in q.load()["items"]:
        if not candidate(item):
            continue
        try:
            one(q, item)
        except Exception as error:  # noqa: BLE001 - one unreadable PR must not stop the others or the queue
            q.log(f"{item['key']}: reviewed-head re-bind failed: {error!r}")
