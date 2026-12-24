"""What the queue entry of a PR keeps when the PR is queued again.

`sm queue add` writes a new entry over the old one, so a command that named one mark dropped the others: with
`--authorize-guard` the repair of a red main became an ordinary PR, which that red main then held, and `--fixes-main`
dropped the operator's authorization. Now a mark the command does not name stays at the same head: the repair of main,
the guard authorization (while the diff guard reads the same findings), `--after`, the bead, and an override while the PR is
still queued (one of a red main only while the same run makes main red).

A new head is another change. The authorization and the override were given for the old one and end with it; the PR stays
the repair only while main is red by the very run the mark was given for (`fixes_run`): it may merge on that red main, and
nobody said that it repairs another failure. An automatic revert keeps its mark only together with its source run
(`revert_run`), which `revert_recovery` watches: at its own head, and without a decision of a person beside it.

`sm pr update` makes a new head that adds nothing but main, also without a person, when the queue starts it. That is the
same change of the PR, so the marks go over as they stand, each with the run it was given for: nothing is given again. A
merge that somebody resolved or changed by hand is a new head like any other, and the line of a mark that ends says so.

An independent review and the main-failure lanes are not kept: they are given again with their review. Everything that is
dropped is said, with the command that gives it again. `sm queue drop` ends all.
"""

from __future__ import annotations

import time
from typing import Any

from . import main_red
from .auto_arm import LANES, authorize_command, queue_command
from .rebind import MOVED

DECISIONS = ("guard_authorization", "override", "after", "reviewed_head", "expected_head")
"""What takes an automatic revert out of sm's own hands (`revert_recovery`)."""


def authorization(before: dict[str, Any], head: str, digest: str) -> dict[str, Any]:
    """The operator's guard authorization in the entry BEFORE, if it was given for HEAD and the findings of DIGEST ('' when
    the diff cannot be read: then it does not count), else {}."""
    auth = before.get("guard_authorization") or {}
    return auth if head and digest and (auth.get("head"), auth.get("digest")) == (head, digest) else {}


def lane(item: dict[str, Any]) -> str:
    """The flag of ITEM's main-failure lane, or ''."""
    return next((flag for field, flag, _ in LANES if item.get(field)), "--fix-forward" if item.get("fix_forward") else "")


def repair_ends(item: dict[str, Any], before: dict[str, Any], red: str, same: bool) -> str:
    """Why ITEM is not the repair of main any more, which BEFORE was; '' when it still is. RED: the run that makes main red
    now. SAME: both are the same change of the PR."""
    if other := lane(item):
        return f"it is queued with {other} now"
    if "revert_run" in before:
        if not same:
            return "it was an automatic revert at another head"
        return "an automatic revert with a decision of a person is a PR like any other" if any(item.get(f) or before.get(f) for f in DECISIONS) else ""
    if same:
        return ""
    if not red:
        return "its head is new and no red main is recorded"
    given = before.get("fixes_run")
    return "" if given == red else f"its head is new, and the mark was given for {given or 'no recorded run'}, but main is red by {red}"


def override_ends(before: dict[str, Any], red: str, same: bool, updated: bool) -> str:
    """Why the operator's override in BEFORE does not go over to its new entry; '' when it does. UPDATED: sm merged main into
    the PR, and the loop may have seen the new head before the entry did."""
    if not same:
        return "it was given for another head"
    if before.get("status") != "queued" and not (updated and str(before.get("detail") or "").startswith(MOVED)):
        return "the PR had left the queue"
    run = (before["override"].get("identities") or {}).get("main_run")
    if before["override"].get("gate") == main_red.GATE and f"run {run}" != red:
        return f"it was given for run {run}, and main is red by {red or 'no recorded run'}"
    return ""


def carried(override: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    """The operator's OVERRIDE at the head NEW, which adds only main to OLD: his reason and the red run he saw, not today's."""
    return {**override, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "given_at": override.get("given_at") or override.get("at"),
            "identities": {**(override.get("identities") or {}), "head": new}, "carried_from": old}


def override_command(item: dict[str, Any], gate: str, red: str) -> str:
    """What gives ITEM its override of GATE again, for the end of a line; '' for a review or a lane, which take none, and for a
    red main (RED: its run) that is red no more."""
    if item.get("reviewed_head") or lane(item) or (gate == main_red.GATE and not red):
        return ""
    return f'; to give it again: {queue_command(item)} --expected-head {item["guarded_head"]} --override {gate} --reason "REASON"'


def keep(item: dict[str, Any], before: dict[str, Any], red: str, updated_from: str = "", by_hand: str = "") -> tuple[list[str], list[str]]:
    """Give ITEM, the new entry, what BEFORE has and the command did not name: (what was kept, a line for each mark that was not).
    RED is the run that makes main red now, or ''. UPDATED_FROM is the head that `sm pr update` merged main into, if it did.
    BY_HAND says why its merge may hold more than main: it moves nothing, it is only said where a mark ends."""
    kept: list[str] = []
    lost: list[str] = []
    head = item["guarded_head"]
    updated = bool(updated_from) and before.get("guarded_head") == updated_from != head
    same = updated or before.get("guarded_head") == head
    made = f" ({by_hand})" if by_hand and not same else ""
    if item.get("fixes_main"):
        item["fixes_run"] = red
    elif before.get("fixes_main"):
        if why := repair_ends(item, before, red, same):
            lost.append(f"no longer queued as the repair of main: {why}{made}; if it is the repair: {queue_command({'key': item['key'], 'fixes_main': True})}")
        else:
            item.update(fixes_main=True, **{field: before[field] for field in ("fixes_run", "revert_run") if field in before})
            kept.append("--fixes-main")
    if before.get("reviewed_head") and (not item.get("reviewed_head") or (lane(before) and lane(before) != lane(item))):
        what = f"{lane(before)} with its review" if lane(before) else "the independent review"
        again = queue_command({"key": item["key"], "fixes_main": item.get("fixes_main") and not lane(before), "reviewed_head": head,
                               **{field: before.get(field) for field, _, _ in LANES}})
        if before.get("fix_forward"):
            again = f'{queue_command({"key": item["key"]})} --fix-forward --for "JOB=BEAD" --reviewed "REVIEW"'
        lost.append(f"{what} at {before['reviewed_head'][:12]} is not kept; to give it again: {again}")
    if (auth := before.get("guard_authorization")) and not item.get("guard_authorization"):
        if authorization(before, head, item.get("guard_digest") or ""):
            item.update(guard_authorization=auth, expected_head=head)
            kept.append("--authorize-guard")
        else:
            why = "the diff guard reads other findings now" if auth.get("head") == head else f"it was given for {str(auth.get('head'))[:12]}, not for {head[:12]}"
            lost.append(f"the guard authorization is dropped, {why}; read the diff, then: {authorize_command(item)}")
    if before.get("override") and not item.get("override"):
        gate = before["override"].get("gate")
        if why := override_ends(before, red, same, updated):
            lost.append(f"the override of {gate} is dropped: {why}{made}{override_command(item, str(gate), red)}")
        else:
            item.update(override=carried(before["override"], updated_from, head) if updated else before["override"], expected_head=head)
            kept.append(f"--override {gate}")
    if same:
        if before.get("after") and not item.get("after"):
            item["after"] = before["after"]
            kept.append(f"--after {', '.join(before['after'])}")
        if before.get("bead") and not item.get("bead"):
            item["bead"] = before["bead"]
            kept.append(f"--bead {before['bead']}")
    return kept, lost
