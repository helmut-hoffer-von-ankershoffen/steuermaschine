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

An operator guard authorization (`sm queue add --authorize-guard`) is carried the same way (`guard_candidate`): a row
held only by it, recorded with the digest of the PR's own diff, whose head moved from the authorized head. Every commit
after it must be a clean merge of main (the merge tree is `git merge-tree --write-tree P1 P2`), the PR's own diff (and
so its protected-path diff) byte-identical to the one the operator authorized, and the diff guard must read exactly the
findings authorized. Then the authorization moves to the new head and base (`carried` keeps each move), the row is
queued there, and the carry is written to the audit log. A hand-made merge, a conflict resolved by hand, a commit of
its own or any other change of the protected diff keeps it held: the operator authorizes the new head.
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


def guard_candidate(item: dict[str, Any]) -> bool:
    """ITEM is held only by its operator guard authorization, bound to the PR's own diff, and its head moved."""
    auth = item.get("guard_authorization")
    if not isinstance(auth, dict) or not SHA.fullmatch(str(auth.get("head") or "")) or not auth.get("own_diff"):
        return False
    head = str(auth["head"])
    if item.get("reviewed_head") or item.get("guarded_head") != head or item.get("expected_head") not in (None, "", head):
        return False
    if any(item.get(name) for name in OTHER_BINDINGS if name not in ("guard_authorization", "expected_head")):
        return False
    if hzlib.requires_independent_review(str(item.get("repo") or "")):
        return False  # there only a verdict counts: `sm queue add` refuses the authorization, and so does the carry
    return item.get("status") == "needs work" and str(item.get("detail") or "").startswith(MOVED + head[:8])


def bound_head(item: dict[str, Any]) -> str:
    """The head the row's decision is bound to: its reviewed head, else the head its guard authorization covers."""
    return str(item.get("reviewed_head") or (item.get("guard_authorization") or {}).get("head") or "")


def due(seen: Any, now: float) -> bool:
    """Read the PR now? Not while the last read is younger than READ_SECONDS, not after WATCH_SECONDS, not when closed."""
    if not isinstance(seen, dict):
        return True
    if seen.get("closed") or now - float(seen.get("first") or now) > WATCH_SECONDS:
        return False
    return now - float(seen.get("at") or 0) >= READ_SECONDS


def decide(item: dict[str, Any], info: dict[str, Any], carried: Callable[[str, str, str], str],
           guard: Callable[[], tuple[str | None, str]], clean: str,
           own: Callable[[str, str], str] | None = None) -> tuple[str, str]:
    """('rebind', why) or ('hold', why) for the candidate ITEM and its PR as read (INFO). CARRIED(repo, old, new): why
    the new head does not carry the bound own change ('' when it does); GUARD(): (the findings digest at the new
    head or None when unreadable, the head it was read at); CLEAN: the digest of no findings. OWN(repo, head): the
    own-diff digest at a head, asked for a guard authorization (it must be the one the operator authorized)."""
    reviewed, current = bound_head(item), str(info.get("headRefOid") or "")
    auth = item.get("guard_authorization") if not item.get("reviewed_head") else None
    if info.get("state") != "OPEN" or info.get("isDraft") or info.get("isCrossRepository"):
        return "hold", "the PR is not an open, ready PR of this repository"
    if not SHA.fullmatch(current) or current == reviewed:
        return "hold", "the head did not move"
    if why := carried(item["repo"], reviewed, current):
        return "hold", why
    if isinstance(auth, dict):
        digest = own(item["repo"], current) if own else ""
        if not digest:
            return "hold", f"the own diff at {current[:8]} cannot be read"
        if digest != auth.get("own_diff"):
            return "hold", f"the PR's own (and protected) diff at {current[:8]} is not the one the operator authorized"
    found, at = guard()
    if found is None or at != current:
        return "hold", "the diff guard cannot read the new head"
    expected = str(auth.get("digest") or "") if isinstance(auth, dict) else (str(item.get("guard_digest") or "") or clean)
    if found != expected:
        return "hold", f"the diff guard reads other findings at the new head than when it was {'authorized' if isinstance(auth, dict) else 'queued'}"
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

    guarded = guard_candidate(item)
    verdict, why = decide(item, info, q.own_change_carried, guard, q.findings_digest([]), q.own_diff_digest if guarded else None)
    reviewed = bound_head(item)
    what = "the authorized head" if guarded else "the reviewed head"
    base = q.guard_base(repo, number) if guarded and verdict == "rebind" else ""
    if guarded and verdict == "rebind" and not SHA.fullmatch(base):
        verdict, why = "hold", "the PR's base cannot be read"
    if verdict != "rebind":
        q.update(key, rebind_seen={**record, "why": why, "retry": "cannot" in why})
        q.log(f"{key}: stays bound to {what} {reviewed[:8]} (new head {current[:8]}): {why}")
        return
    if guarded:
        carry(q, item, current, base, why)
        return
    detail = f"re-bound from the reviewed head {reviewed[:8]} to {current[:8]}: {why}"
    q.update(key, status="queued", detail=detail, reviewed_head=current, guarded_head=current, rebind_seen=None,
             rebound={"from": reviewed, "to": current, "why": why})
    text = f"{key}: {detail}"
    q.log(text)
    hzlib.note(f"sm queue: {text}")
    overrides.auto_audit("rebind-reviewed-head", repo=repo, pr=number, old=reviewed, new=current, reason=why)


def carry(q: Any, item: dict[str, Any], current: str, base: str, why: str) -> None:
    """Move ITEM's guard authorization to CURRENT on BASE and queue it there; audit-logged (module doc)."""
    key, repo, number = item["key"], item["repo"], str(item["pr"])
    auth = dict(item["guard_authorization"])
    old = str(auth["head"])
    moves = [*(auth.get("carried") or []), {"from": old, "to": current, "base": base}]
    detail = f"guard authorization carried from {old[:8]} to {current[:8]}: {why}"
    # the audit line first: when it cannot be written the row stays held (rebind.tick logs the failure)
    overrides.auto_audit("carry-guard-authorization", repo=repo, pr=number, old=old, new=current, base=base,
                         own_diff=auth.get("own_diff"), reason=why, authorized=auth.get("reason", ""))
    q.update(key, status="queued", detail=detail, guarded_head=current, expected_head=current, rebind_seen=None,
             guard_authorization={**auth, "head": current, "base": base, "carried": moves})
    text = f"{key}: {detail}"
    q.log(text)
    hzlib.note(f"sm queue: {text}")


def tick(q: Any, now: float) -> None:
    """Every row held only by its moved reviewed head or guard authorization (module doc). One failure never stops the others."""
    for item in q.load()["items"]:
        if not (candidate(item) or guard_candidate(item)):
            continue
        try:
            one(q, item, now)
        except Exception as error:  # noqa: BLE001 - one unreadable PR must not stop the others or the queue
            q.log(f"{item['key']}: re-bind of its moved head failed: {error!r}")
