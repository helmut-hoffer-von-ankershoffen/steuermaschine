"""One combined STALE alarm for open pull requests older than STALE_HOURS whose head has no green CI, across the
repositories of `sm status --prs` (setting `status_pr_repos`), so triage is a line in bare `sm`, not a manual sweep.

It is RECORDED (`queue_lib.stall.process`, source "stale"), because bare `sm` shows only recorded alarms and `sm alarm ack`
accepts only recorded keys. One alarm, never one per pull request: it names each of them. The ack (`sm alarm ack
prs:stale`) stores its time; a pull request that turned stale after it drops the ack, so the alarm holds again.
A repository that cannot be read leaves the recorded alarm as it is (nothing is known, nothing is cleared).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..status_lib import prtable
from .rules import alarm, stamp

KEY = "prs:stale"
STALE_HOURS = 48


def stale_since(row: prtable.PrRow) -> float | None:
    """When the pull request turned stale (created + STALE_HOURS); None when its creation time is unreadable."""
    created = stamp(row.created) if row.created else None
    return created + STALE_HOURS * 3600 if created is not None else None


def stale(rows: list[prtable.PrRow], now: float) -> list[prtable.PrRow]:
    """The open pull requests older than STALE_HOURS whose head has no green CI (failed, running or no checks). Drafts
    are not ready by intent and are left out; bot pull requests count (the owner wants no PR left open)."""
    return [r for r in rows if r.state != "DRAFT" and r.ci != "ok" and (since := stale_since(r)) is not None and since <= now]


def build(rows: list[prtable.PrRow]) -> dict[str, Any] | None:
    if not rows:
        return None
    named = ", ".join(f"{r.repo}#{r.number} ({r.ci}, {r.age})" for r in rows)
    return alarm("ALERT", KEY, f"STALE {len(rows)} open PRs older than {STALE_HOURS}h without green CI: {named}; sm status --prs")


def record(gh: Any, store: Any, owner: str, repos: list[str], now: float) -> dict[str, Any] | None:
    """Read the open pull requests and record the one alarm (cleared when none is stale). Returns the alarm, or None.
    Raises RuntimeError when a repository cannot be read: the recorded alarm then stays as it is."""
    from ..queue_lib import stall

    rows: list[prtable.PrRow] = []
    for repo in repos:
        listed, why = prtable.fetch(gh, owner, repo, datetime.fromtimestamp(now).astimezone())
        if why:
            raise RuntimeError(why)
        rows += listed
    found = stale(rows, now)
    acked_at = (store.load("alarms", "acks") or {}).get(KEY)
    if isinstance(acked_at, int | float) and any((stale_since(r) or 0) > acked_at for r in found):
        with store.lock("alarms.acks"):  # a pull request turned stale after the ack: the alarm holds again
            data = store.load("alarms", "acks") or {}
            data.pop(KEY, None)
            store.save("alarms", "acks", data)
    alarm_ = build(found)
    stall.process([alarm_] if alarm_ else [], "stale", now, complete=True)
    return alarm_
