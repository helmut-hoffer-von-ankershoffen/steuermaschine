"""What the queue entry of a PR keeps when the PR is queued again.

`sm queue add` writes a new entry over the old one, so a command that named one mark dropped the others: with
`--authorize-guard` the repair of a red main became an ordinary PR, which that red main then held, and `--fixes-main`
dropped the operator's authorization. Now a mark the command does not name stays at the same head: the repair of main,
the guard authorization (while the diff guard reads the same findings), an override, `--after` and the bead.

A new head is another change. The authorization and the override were given for the old one and end with it; the PR stays
the repair only while a red main is recorded. What was dropped is said, with the command that gives it again. An
independent review and the main-failure lanes are not kept: they are given again with their review. `sm queue drop` ends all.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .auto_arm import LANES, authorize_command


def authorization(before: dict[str, Any], head: str, digest: str) -> dict[str, Any]:
    """The operator's guard authorization in the entry BEFORE, if it was given for HEAD and the findings of DIGEST ('' when
    the diff cannot be read: then it does not count), else {}."""
    auth = before.get("guard_authorization") or {}
    return auth if head and digest and (auth.get("head"), auth.get("digest")) == (head, digest) else {}


def keep(item: dict[str, Any], before: dict[str, Any], red: Callable[[], bool]) -> tuple[list[str], list[str]]:
    """Give ITEM, the new entry, what BEFORE has and the command did not name: (what was kept, a line for each mark that was not)."""
    kept: list[str] = []
    lost: list[str] = []
    head = item["guarded_head"]
    same = before.get("guarded_head") == head
    if before.get("fixes_main") and not item.get("fixes_main") and not any(item.get(field) for field, _, _ in LANES):
        if same or red():
            item["fixes_main"] = True
            kept.append("--fixes-main")
        else:
            lost.append("no longer queued as the repair of main: its head is new and no red main is recorded")
    if (auth := before.get("guard_authorization")) and not item.get("guard_authorization"):
        if authorization(before, head, item.get("guard_digest") or ""):
            item.update(guard_authorization=auth, expected_head=head)
            kept.append("--authorize-guard")
        else:
            why = "the diff guard reads other findings now" if auth.get("head") == head else f"it was given for {str(auth.get('head'))[:12]}, not for {head[:12]}"
            lost.append(f"the guard authorization is dropped, {why}; read the diff, then: {authorize_command(item)}")
    if (override := before.get("override")) and not item.get("override"):
        if same:
            item.update(override=override, expected_head=head)
            kept.append(f"--override {override.get('gate')}")
        else:
            lost.append(f"the override of {override.get('gate')} is dropped: it was given for another head")
    if same and before.get("after") and not item.get("after"):
        item["after"] = before["after"]
        kept.append(f"--after {', '.join(before['after'])}")
    if same and before.get("bead") and not item.get("bead"):
        item["bead"] = before["bead"]
        kept.append(f"--bead {before['bead']}")
    return kept, lost
