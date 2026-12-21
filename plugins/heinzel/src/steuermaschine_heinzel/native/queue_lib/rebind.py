"""A reviewed head carried to a new head that only merged main and keeps the reviewed own change (the #1421 case).

An independent review binds a queue row to its reviewed head. When the PR's branch gets a merge of main (by hand, by
`sm pr update`, by a repository's update workflow), the head moves: the arm takes the row out ("head moved ... ship it
again") and nothing re-queues it. #1421 sat like that over night although its new head was a main merge with the same
own change as the reviewed one; the coordinator re-queued it by hand at 09:55.

Now the tick re-binds such a row itself when ALL hold:
- the row is held only by its review: it has a reviewed head and no other head-bound decision (a main-failure lane,
  fix-forward, an operator override or guard authorization, an expected head; those keep their own rules), and the
  arm took it out with "head moved from <reviewed head>" (a queued row is left to the arm, which reads the PR anyway);
- the PR is open, not a draft, not from a fork, and its head differs from the reviewed one;
- every commit after the reviewed head is a merge of main, and the byte-exact digest of the PR's own change
  (merge-base with main ... head, `own_diff.carried`) is the same at both heads: whitespace counts (a re-indent after
  the review changes Python and YAML; the review of e65c45e2 rejected `git patch-id`, which strips whitespace);
- the diff guard reads at the new head exactly the findings recorded when it was queued (their digest; none when none
  was recorded).
Then the row is queued at the new head (reviewed and guarded head), with one line in the queue log, the day's log and
the audit log auto-actions.jsonl; `rebound` keeps the reviewed head. Any other case stays held as before.
GitHub cost: a held row's PR is read at most once per READ_SECONDS and only for WATCH_SECONDS after its head moved, never
again once it is closed; the Git and guard reads run once per new head.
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
READ_SECONDS = 15 * 60
WATCH_SECONDS = 24 * 3600


def candidate(item: dict[str, Any]) -> bool:
    """ITEM is held only by its reviewed head, which moved: the arm took it out for that."""
    reviewed = str(item.get("reviewed_head") or "")
    if not SHA.fullmatch(reviewed) or any(item.get(name) for name in OTHER_BINDINGS):
        return False
    return item.get("status") == "needs work" and str(item.get("detail") or "").startswith(MOVED + reviewed[:8])


def due(seen: Any, now: float) -> bool:
    """Read the PR now? Not while the last read is younger than READ_SECONDS, not after WATCH_SECONDS, not when closed."""
    if not isinstance(seen, dict):
        return True
    if seen.get("closed") or now - float(seen.get("first") or now) > WATCH_SECONDS:
        return False
    return now - float(seen.get("at") or 0) >= READ_SECONDS


def decide(item: dict[str, Any], info: dict[str, Any], carried: Callable[[str, str, str], str],
           guard: Callable[[], tuple[str | None, str]], clean: str) -> tuple[str, str]:
    """('rebind', why) or ('hold', why) for the candidate ITEM and its PR as read (INFO). CARRIED(repo, old, new): why
    the new head does not carry the reviewed own change ('' when it does); GUARD(): (the findings digest at the new
    head or None when unreadable, the head it was read at); CLEAN: the digest of no findings."""
    reviewed, current = str(item["reviewed_head"]), str(info.get("headRefOid") or "")
    if info.get("state") != "OPEN" or info.get("isDraft") or info.get("isCrossRepository"):
        return "hold", "the PR is not an open, ready PR of this repository"
    if not SHA.fullmatch(current) or current == reviewed:
        return "hold", "the head did not move"
    if why := carried(item["repo"], reviewed, current):
        return "hold", why
    found, at = guard()
    if found is None or at != current:
        return "hold", "the diff guard cannot read the new head"
    if found != (str(item.get("guard_digest") or "") or clean):
        return "hold", "the diff guard reads other findings at the new head than when it was queued"
    return "rebind", f"only main merged in after {reviewed[:8]}, the own change byte-identical at {current[:8]}, diff guard unchanged"


def one(q: Any, item: dict[str, Any], now: float) -> None:
    key, repo, number = item["key"], item["repo"], str(item["pr"])
    seen = item.get("rebind_seen")
    if not due(seen, now):
        return
    info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "state,isDraft,isCrossRepository,headRefOid", default=None)
    if not isinstance(info, dict) or not info.get("state"):
        return
    current = str(info.get("headRefOid") or "")
    first = float(seen.get("first") or now) if isinstance(seen, dict) else now
    record = {"at": int(now), "first": int(first), "head": current, "closed": info.get("state") != "OPEN"}
    if isinstance(seen, dict) and seen.get("head") == current and not seen.get("retry"):
        q.update(key, rebind_seen={**record, "why": seen.get("why", "")})
        return  # this head was judged already

    def guard() -> tuple[str | None, str]:
        found, _ = q.guard_findings(repo, number)
        return (None if found is None else q.findings_digest(found)), q.pr_head(repo, number)

    verdict, why = decide(item, info, q.own_change_carried, guard, q.findings_digest([]))
    reviewed = str(item["reviewed_head"])
    if verdict != "rebind":
        q.update(key, rebind_seen={**record, "why": why, "retry": "cannot" in why})
        q.log(f"{key}: stays bound to the reviewed head {reviewed[:8]} (new head {current[:8]}): {why}")
        return
    detail = f"re-bound from the reviewed head {reviewed[:8]} to {current[:8]}: {why}"
    q.update(key, status="queued", detail=detail, reviewed_head=current, guarded_head=current, rebind_seen=None,
             rebound={"from": reviewed, "to": current, "why": why})
    text = f"{key}: {detail}"
    q.log(text)
    hzlib.note(f"sm queue: {text}")
    overrides.auto_audit("rebind-reviewed-head", repo=repo, pr=number, old=reviewed, new=current, reason=why)


def tick(q: Any, now: float) -> None:
    """Every row held only by its moved reviewed head (module doc). One failure never stops the others."""
    for item in q.load()["items"]:
        if not candidate(item):
            continue
        try:
            one(q, item, now)
        except Exception as error:  # noqa: BLE001 - one unreadable PR must not stop the others or the queue
            q.log(f"{item['key']}: reviewed-head re-bind failed: {error!r}")
