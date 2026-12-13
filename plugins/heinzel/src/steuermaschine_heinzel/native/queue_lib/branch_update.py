"""A queued Core PR that diverged from main is updated by the queue and stays queued (owner 2026-12-13, bead ilql7).

Before, the merge rule's "diverged against main" took the PR out of the queue (needs work): #1231, #1234 and #1235 fell
out, the last one the fix of a red main, and nobody re-queued them for an hour. Now the tick keeps the row queued with
its flags, and starts `sm pr update N` (a merge of origin/main in a local worktree, pushed through the hooks; it queues
the new head again with --fixes-main, --bead and --after kept, `pr_update.requeue`).

Every update is a CI-bearing push, so it is rationed:
- one queue-started update in flight at a time: the next waits until the updated PR's checks are green, its row left the
  queue, or UPDATE_SECONDS passed;
- only when main's tip is proven green (or the PR fixes main) and no other Core PR is armed: an update before an armed
  PR merges would be stale at once;
- one attempt per PR per head: an update that ended without queuing a new head (a conflict, a refused push) is never
  started again at that head; the row stays queued and ALERT `queue-update:KEY` names the log's last line and the
  command to run by hand;
- at most MAX_STARTS per PR in STARTS_WINDOW, then the same ALERT.
A row whose operator decision is bound to its head (an independent review, a main-failure lane, an operator override or
guard authorization), a draft or a fork is kept queued and never updated by the queue: its detail names the command.
Nothing here merges or arms anything.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from typing import Any

DIVERGED = re.compile(r" is (diverged|behind) against main ")
KEY = "branch_update"  # the state key of the one update in flight
HISTORY = "branch_update_history"  # per row key: {"starts": [epoch...], "failed": head, "why": log line}
UPDATE_SECONDS = 90 * 60  # the update's push (up to 60 min under the run lock) and the start of its CI
MAX_STARTS, STARTS_WINDOW = 2, 60 * 60
LANES = ("reviewed_head", "diagnostics_main", "safety_fix_main", "mitigation_main", "reviewed_progress_main", "fix_forward",
         "override", "guard_authorization")


def diverged(reason: str) -> bool:
    """The merge rule's refusal says the pinned head is not ahead of main: an update of the branch fixes it."""
    return bool(DIVERGED.search(reason or ""))


def bound(item: dict[str, Any], info: dict[str, Any] | None = None) -> str:
    """Why the queue cannot carry ITEM to an updated head itself ('' when it can): a review, lane or operator decision
    bound to the head, or a draft or a fork (INFO: the PR as read)."""
    if (info or {}).get("isCrossRepository"):
        return "it comes from a fork"
    if (info or {}).get("isDraft"):
        return "it is a draft"
    found = next((name for name in LANES if item.get(name)), "")
    return f"its {found.replace('_', ' ')} is bound to the head {str(item.get('reviewed_head') or item.get('guarded_head'))[:8]}" if found else ""


def last_line(path: object) -> str:
    from pathlib import Path

    try:
        lines = [line.strip() for line in Path(str(path)).read_text(errors="replace").splitlines() if line.strip()]
    except OSError:
        return "its log cannot be read"
    return (lines[-1] if lines else "no output")[:200]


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
    late = now - float(record.get("at") or 0) > UPDATE_SECONDS
    if late and alive(record.get("pid")):  # still running (the push waits for the run lock): never a second one beside it
        q.edge.raise_alarm(f"queue-update:{record['key']}", "ALERT",
                           f"the queue's `sm pr update {record.get('pr')}` (pid {record.get('pid')}) still runs after "
                           f"{UPDATE_SECONDS // 60} min; no other update starts; log: {record.get('log')}")
        return record
    if row is None or row.get("status") != "queued" or late:
        q.update(**{KEY: {}})
        return {}
    pinned = row.get("reviewed_head") or row.get("guarded_head")
    if not alive(record.get("pid")) and pinned == record.get("from"):
        # the update ended and the row was not queued at a new head: never again at this head (an ALERT says why)
        why = last_line(record.get("log"))
        history = dict(data.get(HISTORY) or {})
        history[record["key"]] = {**(history.get(record["key"]) or {}), "failed": pinned, "why": why, "log": record.get("log")}
        q.update(**{KEY: {}, HISTORY: history})
        q.log(f"{record['key']}: the queue's `{command(row)}` ended without queuing a new head: {why}")
        return {}
    return record


def updating(q: Any, item: dict[str, Any], now: float | None = None) -> bool:
    """ITEM's own update is in flight: its head moves on purpose, and its new head is queued by that update."""
    return bool(current(q, time.time() if now is None else now).get("key") == item["key"])


def settle(q: Any, item: dict[str, Any]) -> None:
    """ITEM's checks are green at its new head: its update no longer counts as in flight."""
    record = q.load().get(KEY) or {}
    pinned = item.get("reviewed_head") or item.get("guarded_head")
    if (isinstance(record, dict) and record.get("key") == item["key"] and not alive(record.get("pid"))
            and pinned != record.get("from")):
        q.update(**{KEY: {}})


def log_of(q: Any, item: dict[str, Any]) -> str:
    """The log of ITEM's update in flight, '' when none runs."""
    record = q.load().get(KEY) or {}
    return str(record.get("log") or "") if isinstance(record, dict) and record.get("key") == item["key"] else ""


def spawn(argv: list[str], log: str) -> int:
    """Start ARGV detached (its own session, output to LOG); its pid. Tests replace this."""
    from steuermaschine.config import child_environment

    with open(log, "ab") as out:  # the child keeps its own copy of the descriptor
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True, env=child_environment()).pid


def keep(q: Any, item: dict[str, Any], reason: str, *, info: dict[str, Any] | None = None,
         may_start: Callable[[], str] = lambda: "", now: float | None = None) -> str:
    """ITEM diverged from main: keep it queued and start its update when the rules above allow it; the detail it now has.
    MAY_START: '' when main's tip and the armed PRs allow an update now, else why not (read only when it matters)."""
    from ... import state as statedir
    from ..release_lib import edge as release_edge

    now = time.time() if now is None else now
    key = item["key"]
    pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
    alarm = f"queue-update:{key}"
    running = current(q, now)
    past = (q.load().get(HISTORY) or {}).get(key) or {}
    starts = [t for t in past.get("starts") or [] if now - float(t) < STARTS_WINDOW]
    if why := bound(item, info):
        detail = f"not armed: diverged from main and {why}: the queue does not update it; update it by hand ({command(item)}), review and queue it again"
    elif running and running.get("key") != key:
        detail = f"not armed: diverged from main; waits for the queue's update of #{running['key']} (one at a time)"
    elif running:
        detail = f"not armed: diverged from main; the queue's update runs (log: {running.get('log')}); it queues the new head again"
    elif past.get("failed") == pinned:
        detail = f"not armed: diverged from main; the queue's update of {pinned[:8]} failed: {past.get('why')}; resolve it by hand: {command(item)}"
        q.edge.raise_alarm(alarm, "ALERT", f"queued PR {key}: {detail.removeprefix('not armed: ')} (log: {past.get('log')})")
    elif len(starts) >= MAX_STARTS:
        detail = (f"not armed: diverged from main again; the queue updated it {len(starts)} times in {STARTS_WINDOW // 60} min "
                  f"and stops: {command(item)} by hand when main is quiet")
        q.edge.raise_alarm(alarm, "ALERT", f"queued PR {key}: {detail.removeprefix('not armed: ')}")
    elif waits := may_start():
        detail = f"not armed: diverged from main; the queue updates it once {waits}"
    else:
        log = str(statedir.root() / f"branch-update-{key}.log")
        try:
            pid = spawn([*release_edge.sm(), "pr", "update", str(item["pr"]), "--expected-head", pinned], log)
        except OSError as error:
            detail = f"not armed: diverged from main; the update could not start ({error}): {command(item)}"
        else:
            history = dict(q.load().get(HISTORY) or {})
            history[key] = {"starts": [*starts, int(now)]}
            q.update(**{KEY: {"key": key, "pr": str(item["pr"]), "pid": pid, "at": int(now), "from": pinned, "log": log}, HISTORY: history})
            q.log(f"{key}: {reason.removeprefix('merge rule: ')}; started `{command(item)}` (pid {pid})")
            q.edge.clear_alarm(alarm)
            detail = f"not armed: diverged from main; the queue's update runs (log: {log}); it queues the new head again"
    if item.get("detail") != detail:
        q.update(key, detail=detail)
        item["detail"] = detail
    return detail
