"""Stall predicates on the queue tick, and the rationed wake of a headless coordinator (consultation 2026-12-21).

The night of 2026-12-20 sm detected every stall and nothing consumed it: the RC timer logged "would cut" for 17 slots,
`queue-red:*` waited for the owner's morning, and no coordinator was woken. Two predicates close that, computed in the
existing queue tick (no new LaunchAgent), script only:

- `rc-due` (ALERT): the RC timer's row (`rc-timer.json`) says `would-cut` on the same commit for at least RC_DUE_SECONDS
  (two slots), the row is not older than RC_ROW_MAX_AGE (no slots at night), no release step runs, and no RC receipt
  was written since that decision began.
- `coordinator-idle` (ALERT): a stall alarm holds (an unacknowledged ALERT `queue-red:*`, `queue-green:*`,
  `queue-update:*`, `stale-red:*`, `bound-head:*`, `rc-due` or `main-quiet`, refreshed by the tick within
  FRESH_SECONDS) AND the newest top-level coordinator transcript (`*.jsonl` in the setting asks_transcripts_dir) did not
  move for IDLE_SECONDS. It is the only wake trigger: one stall set gives one wake, not one per PR.

Setting `stall_wake`: off | shadow (default) | live. On `coordinator-idle`:
- shadow: the wake it WOULD start, with its reason, goes to the queue log, the day's log and the audit log
  auto-actions.jsonl; it counts against the rationing as a live wake would, so a shadow night gives the real count;
- live: it starts one headless coordinator (`stall_wake_command` + PROMPT and the stall lines, in `stall_wake_dir`).
Rationing, in this order: never while a release step runs (the release lock or an RC drive); never while a woken
coordinator runs (the lock file stall-wake.lock: pid and start; LOCK_MAX_SECONDS at most); never twice for the same
stall set (its digest: an unchanged set after a wake is the owner's, not another wake); at most one wake per
WAKE_GAP_SECONDS; at most NIGHT_WAKES between 23:00 and 07:00 Europe/Berlin.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from ... import state as statedir
from . import edge, overrides

TZ = ZoneInfo("Europe/Berlin")
RC_DUE_SECONDS = 30 * 60
RC_ROW_MAX_AGE = 9 * 3600  # the timer has no slots 23:00-07:00: its last row stands over the night
IDLE_SECONDS = 20 * 60
FRESH_SECONDS = 30 * 60  # an alarm the tick has not raised again for this long is history, not a stall
WAKE_GAP_SECONDS = 60 * 60
NIGHT_WAKES = 4
NIGHT_FROM, NIGHT_TO = 23, 7
LOCK_MAX_SECONDS = 4 * 3600
STALL_PREFIXES = ("queue-red:", "queue-green:", "queue-update:", "stale-red:", "bound-head:")
STALL_KEYS = ("rc-due", "main-quiet")
RC_DUE, IDLE = "rc-due", "coordinator-idle"
STATE, LOCK, LOG = "stall-wake.json", "stall-wake.lock", "stall-wake.log"
PROMPT = ("A stall woke you (the sm queue tick, setting stall_wake). Run `sm` and read TRAP, then `sm alarm list --check`: "
          "work each stall line below by the command it names and `sm alarm ack KEY` each one you handled. "
          "Stop when no stall line is left or a step needs the owner. Stall lines: ")

Mode = Literal["off", "shadow", "live"]


class StallWakeSettings(BaseModel):
    """Settings of the stall wake (mixin of the plugin's table)."""

    stall_wake: Mode = Field("shadow", description="On `coordinator-idle` the queue tick: off; shadow (log the wake it would start, "
                             "start nothing; the default); live (start one rationed headless coordinator).")
    stall_wake_command: list[str] = Field(["claude", "-p"], description="The headless coordinator the live wake starts; the prompt "
                                          "with the stall lines is appended as the last argument.")
    stall_wake_dir: Path | None = Field(None, description="Working directory of the woken coordinator. None: the home directory.")


# ----------------------------------------------------------------------------- the predicates (pure)
def rc_due(row: Any, now: float, drive: str, cut_since: float) -> str:
    """Why an RC is due ('' when not): ROW is rc-timer.json, DRIVE a running release step, CUT_SINCE the newest RC
    receipt's time (0 when none)."""
    if not isinstance(row, dict) or row.get("action") != "would-cut" or drive:
        return ""
    since, written = float(row.get("since") or 0), float(row.get("written") or 0)
    if not since or now - since < RC_DUE_SECONDS or now - written > RC_ROW_MAX_AGE or cut_since >= since:
        return ""
    return (f"the RC timer would cut {row.get('version')} on {str(row.get('sha'))[:8]} for {int((now - since) / 60)} min and "
            "nothing cut it: sm release rc-timer, then sm release rc")


def stall_keys(alarms: dict[str, Any], now: float) -> list[str]:
    """The stall alarms that hold now: unacknowledged ALERTs of the stall keys, raised again within FRESH_SECONDS."""
    found = []
    for key, entry in alarms.items():
        if not (key in STALL_KEYS or key.startswith(STALL_PREFIXES)) or not isinstance(entry, dict):
            continue
        if entry.get("cls") == "ALERT" and not entry.get("acked") and now - float(entry.get("last") or 0) <= FRESH_SECONDS:
            found.append(key)
    return sorted(found)


def newest_transcript(directory: Path | None) -> float | None:
    """The mtime of the newest top-level `*.jsonl` in DIRECTORY; None when unset, missing or empty."""
    if directory is None:
        return None
    try:
        times = [p.stat().st_mtime for p in Path(directory).expanduser().glob("*.jsonl") if p.is_file()]
    except OSError:
        return None
    return max(times) if times else None


def coordinator_idle(keys: list[str], newest: float | None, now: float) -> str:
    """Why the coordinator counts as idle ('' when not): a stall holds and no transcript moved for IDLE_SECONDS. An
    unreadable transcript folder is never idle (no wake on a guess)."""
    if not keys or newest is None or now - newest < IDLE_SECONDS:
        return ""
    shown = ", ".join(keys[:8]) + (f" (+{len(keys) - 8})" if len(keys) > 8 else "")
    return f"no coordinator session moved for {int((now - newest) / 60)} min while {len(keys)} stall(s) hold: {shown}"


def digest(keys: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()[:12]


def night_start(now: float) -> float | None:
    """The start of the night NOW is in (23:00-07:00 Europe/Berlin), or None by day."""
    local = datetime.fromtimestamp(now, TZ)
    if NIGHT_TO <= local.hour < NIGHT_FROM:
        return None
    day = local if local.hour >= NIGHT_FROM else local - timedelta(days=1)
    return day.replace(hour=NIGHT_FROM, minute=0, second=0, microsecond=0).timestamp()


def rationed(state: dict[str, Any], stall_set: str, now: float) -> str:
    """Why no wake now by the rationing ('' when one may start); STATE: stall-wake.json."""
    wakes = [float(w.get("at") or 0) for w in state.get("wakes") or [] if isinstance(w, dict)]
    last = max(wakes, default=0.0)
    if state.get("digest") == stall_set and last:
        return f"the same stall set woke a coordinator at {stamp(last)} already: no second wake for it"
    if last and now - last < WAKE_GAP_SECONDS:
        return f"the last wake was at {stamp(last)} (at most one per {WAKE_GAP_SECONDS // 60} min)"
    start = night_start(now)
    if start is not None and sum(1 for at in wakes if at >= start) >= NIGHT_WAKES:
        return f"{NIGHT_WAKES} wakes this night already (at most {NIGHT_WAKES} between 23:00 and 07:00)"
    return ""


def lock_holder(lock: Any, now: float, alive: Callable[[int], bool]) -> str:
    """Who holds the wake lock ('' when nobody): a woken coordinator whose pid lives, for at most LOCK_MAX_SECONDS."""
    if not isinstance(lock, dict):
        return ""
    pid, at = lock.get("pid"), float(lock.get("at") or 0)
    if type(pid) is not int or pid <= 0 or now - at > LOCK_MAX_SECONDS or not alive(pid):
        return ""
    return f"a woken coordinator runs (pid {pid} since {stamp(at)})"


def decide(mode: str, idle: str, release: str, holder: str, why_not: str) -> tuple[str, str]:
    """(action, reason): off, none (no stall), held (a rule says no), would-wake (shadow) or wake (live)."""
    if mode == "off":
        return "off", "stall_wake is off"
    if not idle:
        return "none", "no coordinator-idle stall"
    for reason in (f"a release step runs: {release}" if release else "", holder, why_not):
        if reason:
            return "held", reason
    return ("wake" if mode == "live" else "would-wake"), idle


def stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, TZ).strftime("%m-%d %H:%M")


# ----------------------------------------------------------------------------- the tick (reads files, writes its own)
def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True) + "\n")
    tmp.replace(path)


def release_running() -> str:
    """A running release step (the release lock, an RC drive), from the RC timer's own read; '' when none."""
    import importlib

    timer = importlib.import_module("steuermaschine_heinzel.native.rc_timer")
    _frozen, drive, _previous = timer.local_state(None)
    return str(drive or "")


def newest_rc_receipt() -> float:
    times = [p.stat().st_mtime for p in statedir.path("release").glob("v*rc*.json") if p.is_file()]
    return max(times, default=0.0)


def spawn(argv: list[str], cwd: str, log: Path) -> int:
    """Start ARGV detached (its own session, output to LOG); its pid. Tests replace this."""
    from steuermaschine import background
    from steuermaschine.config import child_environment

    return background.spawn_detached(argv, child_environment(), cwd, log)


def alive(pid: int) -> bool:
    from steuermaschine import background

    return background.alive(pid)


def mark(key: str, text: str) -> None:
    if text:
        edge.raise_alarm(key, "ALERT", text)
    else:
        edge.clear_alarm(key)


def tick(log: Callable[[str], None], note: Callable[[str], None], now: float) -> tuple[str, str]:
    """One tick: raise or clear `rc-due` and `coordinator-idle`, then the wake by the mode (module doc); the decision."""
    from . import stall

    mode = str(edge.setting("stall_wake") or "shadow")
    release = release_running()
    due = rc_due(read_json(statedir.path("rc-timer.json")), now, release, newest_rc_receipt())
    mark(RC_DUE, due and f"RC DUE: {due}")
    keys = stall_keys(stall.load(), now)
    folder = edge.setting("asks_transcripts_dir")
    idle = coordinator_idle(keys, newest_transcript(Path(str(folder)) if folder else None), now)
    mark(IDLE, idle and f"COORDINATOR IDLE: {idle}; sm alarm list --check")
    path, lock_path = statedir.path(STATE), statedir.path(LOCK)
    state = read_json(path)
    state = state if isinstance(state, dict) else {}
    stall_set = digest(keys)
    action, reason = decide(mode, idle, release, lock_holder(read_json(lock_path), now, alive), rationed(state, stall_set, now) if idle else "")
    line = f"stall wake ({mode}): {action}: {reason}"
    if action in ("would-wake", "wake"):
        wake = {"at": int(now), "digest": stall_set, "mode": mode, "keys": keys}
        if action == "wake":
            argv = [*(edge.setting("stall_wake_command") or ["claude", "-p"]), PROMPT + "; ".join(keys)]
            cwd = str(Path(str(edge.setting("stall_wake_dir") or Path.home())).expanduser())
            try:
                pid = spawn(argv, cwd, statedir.path(LOG))
            except OSError as error:
                log(f"stall wake (live): could not start {argv[0]}: {error!r}")
                return "held", f"the wake could not start: {error!r}"
            write_json(lock_path, {"pid": pid, "at": int(now), "digest": stall_set})
            wake["pid"] = pid
            line = f"stall wake (live): woke a coordinator (pid {pid}): {reason}"
        else:
            line = f"stall wake (shadow): would wake a coordinator: {reason}"
        cutoff = now - 2 * 86400
        state = {"digest": stall_set, "wakes": [*(w for w in state.get("wakes") or [] if float(w.get("at") or 0) >= cutoff), wake]}
        overrides.auto_audit("stall-wake", mode=mode, woke=action == "wake", reason=reason, digest=stall_set, keys=keys)
        note(line)
    if action == "none" and state.get("digest"):
        state = {**state, "digest": ""}  # the stall cleared: the same set coming back later is a new stall
    if state.get("line") != line:
        log(line)
    write_json(path, {**state, "line": line})
    return action, reason
