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
  started again at that head; the row stays queued and ALERT `queue-update:KEY` names the refusal and the
  command to run by hand;
- an update that a promote or a fetch without an answer kept from beginning can start again, under the same rules and start cap;
- at most MAX_STARTS per PR in STARTS_WINDOW, then the same ALERT. A step of the queue takes about 25 minutes since PRs take in
  main right after a merge, so a PR that is passed twice needs its third update within the hour: no fault of anybody.
A row whose operator decision is bound to its head (an independent review, a main-failure lane, an operator override, or
a guard authorization recorded without its own-diff digest), a draft or a fork is kept queued and never updated by the
queue: its detail names the command. An operator guard authorization is bound to the PR's own change (bead u4fit): the
queue updates such a row like any other, and `sm pr update` carries the authorization to the merge only when the PR's
own diff (against the merge base with main, read by Git: `own_diff`) and the diff guard's findings are unchanged;
otherwise, and for an authorization without that digest, it is dropped and the row stays at the old head until the
operator authorizes the new one.
Nothing here merges or arms anything.

The other lanes (sm, plugins and every non-Core repository, bead 767ww): a queued PR whose checks are green and that
GitHub reports BEHIND main sat "not armed: checks not settled" for hours (sm #216, #218, #219, 2026-12-16/17) until
`sm pr update N --repo sm` ran by hand. `keep_lane` starts that same command (with --expected-head, so it requeues the
new head with the flags), rationed differently from Core's single slot:
- never on a red PR (the caller reaches it only with every gating check green; `keep_lane` checks again);
- one update per PR per tip of that repository's main (an unreadable tip waits);
- at most LANE_SLOTS updates in flight (LANES_KEY) across the lanes: one counts until its new head's checks are green,
  its row left the queue, or UPDATE_SECONDS passed;
- an update that ended without queuing a new head takes the row out: needs work, naming the conflict (fail closed). One that
  did not begin (as above) starts again, at most MAX_STARTS times in STARTS_WINDOW.
The same bound rows as above are never updated; the detail says so and names the command.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from steuermaschine.fetching import NOT_ANSWERED

DIVERGED = re.compile(r" is (diverged|behind) against main ")
KEY = "branch_update"  # the state key of the one update in flight
BEHIND = "behind"  # queue_daemon.assess: another repository's PR, every gating check green, only behind main
LANES_KEY = "branch_update_lanes"  # the lanes' updates in flight: {row key: record}
LANE_SLOTS = 2
NOTHING_TO_DO = "nothing to do"  # `sm pr update` found main already merged: no failure, no new head
HISTORY = "branch_update_history"  # per row key: {"starts": [epoch...], "failed": head, "why": log line}
UPDATE_SECONDS = 90 * 60  # the update's push (up to 60 min under the run lock) and the start of its CI
MAX_STARTS, STARTS_WINDOW = 4, 60 * 60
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
    found = next((name for name in LANES if item.get(name) and not (name == "guard_authorization" and carried(item))), "")
    return f"its {found.replace('_', ' ')} is bound to the head {str(item.get('reviewed_head') or item.get('guarded_head'))[:8]}" if found else ""


def carried(item: dict[str, Any]) -> bool:
    """ITEM's operator guard authorization is bound to the PR's own change (its own-diff digest), not to its head: the
    queue's update (a clean merge of main) may carry it, and `sm pr update` keeps it only while that digest is unchanged.
    An authorization recorded without the digest (older rows, an unreadable diff) stays bound to its head."""
    auth = item.get("guard_authorization")
    return isinstance(auth, dict) and bool(auth.get("own_diff"))


def word(repo: str) -> str:
    """The short word `sm pr update --repo` takes for REPO ('' for Core)."""
    from . import hzlib

    if str(repo or hzlib.CORE).lower() == hzlib.CORE.lower():
        return ""
    return next((w for w, r in hzlib.queue_repos().items() if w and w != "core" and r.lower() == repo.lower()), repo)


def command(item: dict[str, Any]) -> str:
    found = word(str(item.get("repo") or ""))
    return f"sm pr update {item['pr']}" + (f" --repo {found}" if found else "")


# Only this pre-admission refusal proves that Git never started. A hook or a refused push is terminal.
PROMOTE_WAIT = re.compile(r"a promote \(pid [0-9]+\) is switching the live sm: `sm (?:gate run|pr update)` writes and waits until it is done")
# And only this one proves that GitHub never answered the fetch before the merge (`pr_update.fetch`).
FETCH_WAIT = re.compile(rf"cannot fetch origin\S*: {NOT_ANSWERED}, .*; nothing was merged or pushed")


def not_begun(why: str) -> bool:
    """WHY, an update's refusal, proves that nothing was merged or pushed and that the PR is not the reason: it may start again."""
    return bool(PROMOTE_WAIT.fullmatch(why) or FETCH_WAIT.fullmatch(why))


def log_offset(path: str) -> int | None:
    try:
        return Path(path).stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def refusal(path: object, offset: int = 0) -> str:
    """The refusal in this attempt's log (the next line is its hint), else its final status."""
    try:
        with Path(str(path)).open("rb") as stream:
            stream.seek(offset)
            lines = [line.decode(errors="replace").strip() for line in stream if line.strip()]
    except OSError:
        return "its log cannot be read"
    found = [line.removeprefix("sm: ") for line in lines if line.startswith("sm: ")]
    return (found[-1] if found else lines[-1] if lines else "no output")[:2000]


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
        q.wire.raise_alarm(f"queue-update:{record['key']}", "ALERT",
                           f"the queue's `sm pr update {record.get('pr')}` (pid {record.get('pid')}) still runs after "
                           f"{UPDATE_SECONDS // 60} min; no other update starts; log: {record.get('log')}")
        return record
    if row is None or row.get("status") != "queued" or late:
        q.update(**{KEY: {}})
        return {}
    pinned = row.get("reviewed_head") or row.get("guarded_head")
    if not alive(record.get("pid")) and pinned == record.get("from"):
        # Only the current attempt can prove the switch refused it before the push.
        offset = record.get("log_offset")
        why = refusal(record.get("log"), offset or 0)
        if offset is not None and not_begun(why):
            q.log(f"{record['key']}: the update did not begin ({why}); the next eligible tick may start it again")
            q.update(**{KEY: {}})
            return {}
        history = dict(data.get(HISTORY) or {})
        history[record["key"]] = {**(history.get(record["key"]) or {}), "failed": pinned, "why": why, "log": record.get("log")}
        q.update(**{KEY: {}, HISTORY: history})
        q.log(f"{record['key']}: the queue's `{command(row)}` ended without queuing a new head: {why}")
        return {}
    return record


def updating(q: Any, item: dict[str, Any], now: float | None = None) -> bool:
    """ITEM's own update is in flight: its head moves on purpose, and its new head is queued by that update."""
    now = time.time() if now is None else now
    return bool(current(q, now).get("key") == item["key"] or item["key"] in lanes(q, now))


def settle(q: Any, item: dict[str, Any]) -> None:
    """ITEM's checks are green at its new head: its update no longer counts as in flight."""
    data = q.load()
    record = data.get(KEY) or {}
    pinned = item.get("reviewed_head") or item.get("guarded_head")
    if (isinstance(record, dict) and record.get("key") == item["key"] and not alive(record.get("pid"))
            and pinned != record.get("from")):
        q.update(**{KEY: {}})
    flying = data.get(LANES_KEY) if isinstance(data.get(LANES_KEY), dict) else {}
    mine = flying.get(item["key"])
    if isinstance(mine, dict) and not alive(mine.get("pid")) and pinned != mine.get("from"):
        q.update(**{LANES_KEY: {k: v for k, v in flying.items() if k != item["key"]}})


def log_of(q: Any, item: dict[str, Any]) -> str:
    """The log of ITEM's update in flight, '' when none runs."""
    data = q.load()
    record = data.get(KEY) or {}
    if isinstance(record, dict) and record.get("key") == item["key"]:
        return str(record.get("log") or "")
    mine = (data.get(LANES_KEY) or {}).get(item["key"]) if isinstance(data.get(LANES_KEY), dict) else None
    return str(mine.get("log") or "") if isinstance(mine, dict) else ""


def lanes(q: Any, now: float) -> dict[str, dict[str, Any]]:
    """The lanes' updates in flight, by row key. An ended one is settled here: its row left the queue or UPDATE_SECONDS
    passed (dropped); it ended without queuing a new head (the row goes to needs work, naming why: fail closed); main was
    already merged (dropped, the row stays queued)."""
    data = q.load()
    records = data.get(LANES_KEY) if isinstance(data.get(LANES_KEY), dict) else {}
    if not records:
        return {}
    rows = {i["key"]: i for i in data["items"]}
    history = dict(data.get(HISTORY) or {})
    kept: dict[str, dict[str, Any]] = {}
    for key, record in records.items():
        row = rows.get(key)
        if not isinstance(record, dict):
            continue
        late = now - float(record.get("at") or 0) > UPDATE_SECONDS
        if late and alive(record.get("pid")):
            q.wire.raise_alarm(f"queue-update:{key}", "ALERT",
                               f"the queue's `{record.get('command')}` (pid {record.get('pid')}) still runs after "
                               f"{UPDATE_SECONDS // 60} min; its slot stays taken; log: {record.get('log')}")
            kept[key] = record
            continue
        if row is None or row.get("status") != "queued" or late:
            continue
        pinned = row.get("reviewed_head") or row.get("guarded_head")
        if not alive(record.get("pid")) and pinned == record.get("from"):
            why = refusal(record.get("log"), record.get("log_offset") or 0)
            starts = [t for t in (history.get(key) or {}).get("starts") or [] if now - float(t) < STARTS_WINDOW]
            if not_begun(why) and len(starts) < MAX_STARTS:
                q.log(f"{key}: the update did not begin ({why}); the next tick may start it again")
                history[key] = {"starts": starts}  # without the tip: it may start again at the same one
                q.update(**{HISTORY: history})
                continue
            if NOTHING_TO_DO in why:
                q.log(f"{key}: the queue's `{command(row)}` found main already merged; it stays queued")
                continue
            q.stuck_or_merged(row, "needs work", f"behind main; the queue's update of {str(pinned)[:8]} failed: {why}; "
                                                 f"resolve it by hand: {command(row)}, then queue it again")
            continue
        kept[key] = record
    if kept != records:
        q.update(**{LANES_KEY: kept})
    return kept


def main_tip_of(repo: str) -> str:
    """The commit REPO's main points at, '' when it cannot be read."""
    from . import hzlib

    ref = hzlib.ghj("api", f"repos/{repo}/git/ref/heads/main", default=None)
    sha = str(((ref or {}).get("object") or {}).get("sha") or "") if isinstance(ref, dict) else ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else ""


def keep_lane(q: Any, item: dict[str, Any], info: dict[str, Any], *, green: bool, now: float | None = None) -> str:
    """ITEM (not Core) is BEHIND main: keep it queued and start its update when the lane rules allow it (module doc);
    the detail it now has. GREEN: every gating check of its head passed."""
    from ... import state as statedir
    from ..release_lib import wire as release_wire

    now = time.time() if now is None else now
    key = item["key"]
    pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
    flying = lanes(q, now)
    row = next((i for i in q.load()["items"] if i["key"] == key), None)
    if row is None or row.get("status") != "queued":  # its update failed just now: needs work says why
        return str((row or {}).get("detail") or "")
    past = (q.load().get(HISTORY) or {}).get(key) or {}
    by_hand = command(item)
    tip = ""
    if why := bound(item, info):
        detail = f"not armed: behind main and {why}: the queue does not update it; update it by hand ({by_hand}), review and queue it again"
    elif key in flying:
        detail = f"not armed: behind main; the queue's update runs (log: {flying[key].get('log')}); it queues the new head again"
    elif not green:
        detail = "not armed: behind main and its checks are not green: the queue never updates a red PR"
    elif not (tip := main_tip_of(item["repo"])):
        detail = f"not armed: behind main; main's tip cannot be read, the queue updates it once it can ({by_hand} by hand)"
    elif past.get("tip") == tip:
        detail = (f"not armed: behind main; the queue updated it once at main {tip[:8]} already and does again only when "
                  f"main moves: {by_hand} by hand")
    elif len(flying) >= LANE_SLOTS:
        detail = f"not armed: behind main; the queue updates it once one of {LANE_SLOTS} updates in flight ends ({', '.join(sorted(flying))})"
    else:
        log = str(statedir.root() / f"branch-update-{re.sub(r'[^A-Za-z0-9_.-]+', '-', key)}.log")
        offset = log_offset(log)
        argv = [*release_wire.sm(), "pr", "update", str(item["pr"]), *(["--repo", word(item["repo"])] if word(item["repo"]) else []),
                "--expected-head", pinned]
        try:
            pid = spawn(argv, log)
        except OSError as error:
            detail = f"not armed: behind main; the update could not start ({error}): {by_hand}"
        else:
            history = dict(q.load().get(HISTORY) or {})
            starts = [t for t in past.get("starts") or [] if now - float(t) < STARTS_WINDOW]
            history[key] = {"starts": [*starts, int(now)], "tip": tip}
            record = {"pr": str(item["pr"]), "pid": pid, "at": int(now), "from": pinned, "log_offset": offset, "log": log, "tip": tip, "command": by_hand}
            q.update(**{LANES_KEY: {**flying, key: record}, HISTORY: history})
            q.log(f"{key}: behind main {tip[:8]} with green checks; started `{by_hand}` (pid {pid})")
            q.wire.clear_alarm(f"queue-update:{key}")
            detail = f"not armed: behind main; the queue's update runs (log: {log}); it queues the new head again"
    if item.get("detail") != detail:
        q.update(key, detail=detail)
        item["detail"] = detail
    return detail


def spawn(argv: list[str], log: str) -> int:
    """Start ARGV detached (its own session, output to LOG); its pid. Tests replace this."""
    from steuermaschine import background
    from steuermaschine.config import child_environment

    return background.spawn_detached(argv, child_environment(), "", Path(log))


def keep(q: Any, item: dict[str, Any], reason: str, *, info: dict[str, Any] | None = None,
         may_start: Callable[[], str] = lambda: "", now: float | None = None) -> str:
    """ITEM diverged from main: keep it queued and start its update when the rules above allow it; the detail it now has.
    MAY_START: '' when main's tip and the armed PRs allow an update now, else why not (read only when it matters)."""
    from ... import state as statedir
    from ..release_lib import wire as release_wire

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
        q.wire.raise_alarm(alarm, "ALERT", f"queued PR {key}: {detail.removeprefix('not armed: ')} (log: {past.get('log')})")
    elif len(starts) >= MAX_STARTS:
        detail = (f"not armed: diverged from main again; the queue updated it {len(starts)} times in {STARTS_WINDOW // 60} min "
                  f"and stops: {command(item)} by hand when main is quiet")
        q.wire.raise_alarm(alarm, "ALERT", f"queued PR {key}: {detail.removeprefix('not armed: ')}")
    elif waits := may_start():
        detail = f"not armed: diverged from main; the queue updates it once {waits}"
    else:
        log = str(statedir.root() / f"branch-update-{key}.log")
        offset = log_offset(log)
        try:
            pid = spawn([*release_wire.sm(), "pr", "update", str(item["pr"]), "--expected-head", pinned], log)
        except OSError as error:
            detail = f"not armed: diverged from main; the update could not start ({error}): {command(item)}"
        else:
            history = dict(q.load().get(HISTORY) or {})
            history[key] = {"starts": [*starts, int(now)]}
            q.update(**{KEY: {"key": key, "pr": str(item["pr"]), "pid": pid, "at": int(now), "from": pinned, "log_offset": offset, "log": log}, HISTORY: history})
            q.log(f"{key}: {reason.removeprefix('merge rule: ')}; started `{command(item)}` (pid {pid})")
            q.wire.clear_alarm(alarm)
            detail = f"not armed: diverged from main; the queue's update runs (log: {log}); it queues the new head again"
    if item.get("detail") != detail:
        q.update(key, detail=detail)
        item["detail"] = detail
    return detail
