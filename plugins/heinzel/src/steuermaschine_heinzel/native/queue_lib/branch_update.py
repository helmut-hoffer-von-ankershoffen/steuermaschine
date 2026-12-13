"""A queued Core PR that diverged from main is updated by the queue and stays queued (owner 2026-12-13, bead ilql7).

Before, the merge rule's "diverged against main" took the PR out of the queue (needs work): #1231, #1234 and #1235 fell
out, the last one the fix of a red main, and nobody re-queued them for an hour. Now the tick keeps the row queued with
its flags, and starts `sm pr update N` (a merge of origin/main in a local worktree, pushed through the hooks; it queues
the new head again with --fixes-main, --bead, --after and an --override kept, `pr_update.requeue`).

At most one such update is in flight (it starts a CI run): the next waits until the updated PR's checks settled, the
row left the queue, or UPDATE_SECONDS passed. An independent review or a main-failure lane is bound to its head, so
such a row is kept queued but not updated: its detail names the command. Nothing here merges or arms anything.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any

DIVERGED = re.compile(r" is (diverged|behind) against main ")
KEY = "branch_update"  # the state key of the one update in flight
UPDATE_SECONDS = 90 * 60  # the update's push (up to 60 min under the run lock) and the start of its CI
LANES = ("reviewed_head", "diagnostics_main", "safety_fix_main", "mitigation_main", "reviewed_progress_main", "fix_forward")


def diverged(reason: str) -> bool:
    """The merge rule's refusal says the pinned head is not ahead of main: an update of the branch fixes it."""
    return bool(DIVERGED.search(reason or ""))


def bound(item: dict[str, Any]) -> str:
    """Why the queue cannot carry ITEM to an updated head itself ('' when it can): a review or lane bound to the head."""
    found = next((name for name in LANES if item.get(name)), "")
    return f"its {found.replace('_', ' ')} is bound to the head {str(item.get('reviewed_head') or item.get('guarded_head'))[:8]}" if found else ""


def command(item: dict[str, Any]) -> str:
    return f"sm pr update {item['pr']}"


def alive(pid: object) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def current(q: Any, now: float) -> dict[str, Any]:
    """The update in flight, or {} (none, or it ended: its row left the queue, or UPDATE_SECONDS passed)."""
    data = q.load()
    record = data.get(KEY) or {}
    if not isinstance(record, dict) or not record.get("key"):
        return {}
    row = next((i for i in data["items"] if i["key"] == record["key"]), None)
    if row is None or row.get("status") != "queued" or now - float(record.get("at") or 0) > UPDATE_SECONDS:
        q.update(**{KEY: {}})
        return {}
    pinned = row.get("reviewed_head") or row.get("guarded_head")
    if not alive(record.get("pid")) and pinned == record.get("from"):
        # the update ended and the row was not queued at a new head: nothing of it runs; the next tick reads the row again
        q.update(**{KEY: {}})
        q.log(f"{record['key']}: the queue's `{command(row)}` ended without queuing a new head; see {record.get('log')}")
        return {}
    return record


def updating(q: Any, item: dict[str, Any], now: float | None = None) -> bool:
    """ITEM's own update is in flight: its head moves on purpose, and its new head is queued by that update."""
    return bool(current(q, time.time() if now is None else now).get("key") == item["key"])


def settle(q: Any, item: dict[str, Any]) -> None:
    """ITEM's checks settled at its (new) head: its update no longer counts as in flight."""
    record = q.load().get(KEY) or {}
    if isinstance(record, dict) and record.get("key") == item["key"] and not alive(record.get("pid")):
        q.update(**{KEY: {}})


def spawn(argv: list[str], log: str) -> int:
    """Start ARGV detached (its own session, output to LOG); its pid. Tests replace this."""
    from steuermaschine.config import child_environment

    with open(log, "ab") as out:  # the child keeps its own copy of the descriptor
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True, env=child_environment()).pid


def keep(q: Any, item: dict[str, Any], reason: str, now: float | None = None) -> str:
    """ITEM diverged from main: keep it queued, start its update when none is in flight; the detail it now has."""
    from ... import state as statedir
    from ..release_lib import edge as release_edge

    now = time.time() if now is None else now
    pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
    why = bound(item)
    if why:
        detail = f"not armed: diverged from main and {why}: review the updated head, then queue it again ({command(item)} updates it)"
    elif (running := current(q, now)) and running.get("key") != item["key"]:
        detail = f"not armed: diverged from main; waits for the update of #{running['key']} (one at a time): {command(item)}"
    elif running:
        detail = f"not armed: diverged from main; the queue's `{command(item)}` runs (it queues the new head again)"
    else:
        log = str(statedir.root() / f"branch-update-{item['key']}.log")
        try:
            pid = spawn([*release_edge.sm(), "pr", "update", str(item["pr"])], log)
        except OSError as error:
            detail = f"not armed: diverged from main; the update could not start ({error}): {command(item)}"
        else:
            q.update(**{KEY: {"key": item["key"], "pr": str(item["pr"]), "pid": pid, "at": int(now), "from": pinned, "log": log}})
            q.log(f"{item['key']}: {reason.removeprefix('merge rule: ')}; started `{command(item)}` (pid {pid})")
            detail = f"not armed: diverged from main; the queue's `{command(item)}` runs (it queues the new head again)"
    if item.get("detail") != detail:
        q.update(item["key"], detail=detail)
        item["detail"] = detail
    return detail
