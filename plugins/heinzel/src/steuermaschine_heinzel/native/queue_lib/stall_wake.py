"""Stall predicates on the queue tick, and the rationed wake of a headless coordinator (consultation 2026-12-21).

The night of 2026-12-20 sm detected every stall and nothing consumed it: the RC timer logged "would cut" for 17 slots,
`queue-red:*` waited for the owner's morning, and no coordinator was woken. Two predicates close that, computed in the
existing queue tick (no new LaunchAgent), script only, from files (no GitHub call):

- `rc-due`: the RC timer's row (`rc-timer.json`) says its rules would cut (`due_since`: main has user-facing commits
  since the newest tag and nothing holds the cut; older rows: `would-cut` on the same commit) for at least
  RC_DUE_SECONDS (two slots), the row is not older than the closed hours of rc_timer_hours and one hour, no release step runs
  (`release_running`, nor the timer's own drive) and no RC receipt was written since that decision began. With
  rc_timer = live it is an ALERT in every stall_wake mode, off included (RCA 2026-12-21: "RC due for 30 min").
- `coordinator-idle`: a stall alarm holds (an unacknowledged ALERT `queue-red:*`, `queue-green:*`, `queue-update:*`,
  `stale-red:*`, `bound-head:*` or `main-quiet`, raised again by the tick within FRESH_SECONDS; `rc-due` only with the
  setting stall_wake_rc_due, an owner decision: a woken agent would cut RCs unattended) AND the newest top-level
  coordinator transcript (`*.jsonl` in the setting asks_transcripts_dir) did not move for IDLE_SECONDS. It is the only
  wake trigger: one stall set gives one wake, not one per PR.

Setting `stall_wake`: off | shadow (default) | live.
- off: nothing is raised, nothing is woken.
- shadow: both predicates are WARN (listed, never pushed to the owner); the wake it WOULD start, with its reason, goes to
  the queue log, the day's log and the audit log auto-actions.jsonl. It counts against the rationing as a live wake
  would, so a shadow night gives the real count (and a switch to live right after a shadow wake waits for the next set).
- live: `rc-due` is an ALERT; `coordinator-idle` stays WARN (it wakes an agent, not the owner). It starts one headless
  coordinator: `claude -p PROMPT` on the model stall_wake_model, permission mode dontAsk with only the tools of
  stall_wake_tools (commands of sm and reads; git, gh, uv, python and shells denied) and no other built-in tool in the
  session at all (--tools: no Agent, Skill, Workflow, Cron, push or remote trigger), the project's settings only (not the
  user's allow rules; held while a project settings file sets a sandbox, hooks or allow rules), no MCP servers, in stall_wake_dir (required), with a minimal environment, killed (its process
  group) after stall_wake_minutes. The owner is pushed only when the wake did not help: ALERT `stall-wake-failed`
  after FAILED_WAKES failed wakes of one stall set (exit not 0, killed, or not started), ALERT `stall-unresolved` when
  the same stall set still holds UNRESOLVED_SECONDS after a wake that ended well.
Rationing, in this order: never while a release step runs (the release lock, a running or unconfirmed RC dispatch, an
unfinished RC receipt); never while a woken coordinator runs (stall-wake.lock: pid and start); never twice for the same
stall set (its digest, forgotten only when no stall holds; a failed wake frees it); at most one wake per
WAKE_GAP_SECONDS; at most NIGHT_WAKES between 23:00 and 07:00 and DAY_WAKES between 07:00 and 23:00 Europe/Berlin.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from ... import state as statedir
from . import overrides, wire

TZ = ZoneInfo("Europe/Berlin")
RC_DUE_SECONDS = 30 * 60
IDLE_SECONDS = 20 * 60
FRESH_SECONDS = 30 * 60  # an alarm the tick has not raised again for this long is history, not a stall
WAKE_GAP_SECONDS = 60 * 60
NIGHT_WAKES, DAY_WAKES = 4, 8
NIGHT_FROM, NIGHT_TO = 23, 7
FAILED_WAKES = 2
UNRESOLVED_SECONDS = 2 * 3600
STALL_PREFIXES = ("queue-red:", "queue-green:", "queue-update:", "stale-red:", "bound-head:", "main-cut-off:")
STALL_KEYS = ("main-quiet", "queue-standstill", "main-sonar")
RC_DUE, IDLE, FAILED, UNRESOLVED = "rc-due", "coordinator-idle", "stall-wake-failed", "stall-unresolved"
STATE, LOCK, LOG, EXIT = "stall-wake.json", "stall-wake.lock", "stall-wake.log", "stall-wake.exit"
DENIED = ("Bash(git:*)", "Bash(gh:*)", "Bash(uv:*)", "Bash(uvx:*)", "Bash(pip:*)", "Bash(python:*)", "Bash(python3:*)",
          "Bash(sh:*)", "Bash(bash:*)", "Bash(zsh:*)", "Bash(env:*)", "Bash(xargs:*)", "Write", "Edit", "NotebookEdit",
          "WebFetch", "WebSearch")  # never allowed to a woken coordinator, whatever a setting or settings file says
ENVIRONMENT = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
PROMPT = ("A stall woke you (the sm queue tick, setting stall_wake). Read research/HANDOVER.md and follow the coordinator "
          "skill. Run `sm` and read TRAP, then `sm alarm list --check`: work each stall line below by the command it names "
          "and `sm alarm ack KEY` each one you handled. Stop when no stall line is left or a step needs the owner. "
          "Stall lines: ")

Mode = Literal["off", "shadow", "live"]


class StallWakeSettings(BaseModel):
    """Settings of the stall wake (mixin of the plugin's table)."""

    stall_wake: Mode = Field("shadow", description="The stall predicates rc-due and coordinator-idle on the queue tick: off (nothing "
                             "raised); shadow (WARN, and log the wake it would start; the default); live (start one rationed headless "
                             "coordinator; rc-due is then an ALERT).")
    stall_wake_command: str = Field("claude", description="The program of the live wake: run as PROGRAM -p PROMPT --model ... "
                                    "--permission-mode dontAsk --strict-mcp-config --setting-sources project --tools NAMES --disallowedTools DENIED --allowedTools TOOLS.")
    stall_wake_model: str = Field("sonnet", description="The model of the woken coordinator (--model).")
    stall_wake_tools: list[str] = Field(["Bash(sm:*)", "Read", "Grep", "Glob"],
                                        description="The only tools the woken coordinator may use (--allowedTools, permission mode dontAsk): "
                                        "commands of sm and reads. DENIED always wins: no git, gh, uv, python or shell.")
    stall_wake_dir: Path | None = Field(None, description="Working directory of the woken coordinator (where its instructions load). "
                                        "Required for live: unset, the wake is held; also while a .claude/settings.json there or above it "
                                        "sets a sandbox, a hook, permissions beyond deny and ask or another key that may widen stall_wake_tools.")
    stall_wake_minutes: int = Field(90, ge=5, le=480, description="Hard limit of one wake: its process group is stopped after it.")
    stall_wake_rc_due: bool = Field(False, description="rc-due counts as a stall for the wake (a woken agent would cut a release "
                                    "candidate unattended: the owner's decision, bead zpp4m).")


# ----------------------------------------------------------------------------- the predicates (pure)
def row_max_age(hours: str, written: float, now: float) -> float:
    """The timer's own rule (`rc_timer.row_max_age`): its last row stands over the hours without slots."""
    import importlib

    return float(importlib.import_module("steuermaschine_heinzel.native.rc_timer").row_max_age(hours, written, now))


def rc_due(row: Any, now: float, release: str, cut_since: float, hours: str = "0-24") -> str:
    """Why an RC is due ('' when not): ROW is rc-timer.json, RELEASE a running release step, CUT_SINCE the newest RC
    receipt's time (0 when none), HOURS the setting rc_timer_hours. A row with `due_since`
    (since when the timer's rules would cut, also when live mode could not start the drive) decides by it; an older row
    by `would-cut` and `since`."""
    if not isinstance(row, dict) or release:
        return ""
    if "due_since" in row:
        since = float(row.get("due_since") or 0)
    elif row.get("action") == "would-cut":
        since = float(row.get("since") or 0)
    else:
        return ""
    written = float(row.get("written") or 0)
    if not since or now - since < RC_DUE_SECONDS or now - written > row_max_age(hours, written, now) or cut_since >= since:
        return ""
    return (f"the build timer would cut {row.get('version')} on {str(row.get('sha'))[:8]} for {int((now - since) / 60)} min and "
            "nothing cut it: sm release rc-timer, then sm release build")


def stall_keys(alarms: dict[str, Any], now: float, rc: bool = False) -> list[str]:
    """The stall alarms that hold now: unacknowledged ALERTs of the stall keys (`rc-due` too when RC, at any level as
    the mode sets it), raised again within FRESH_SECONDS."""
    found = []
    for key, entry in alarms.items():
        if not isinstance(entry, dict) or now - float(entry.get("last") or 0) > FRESH_SECONDS or entry.get("acked"):
            continue
        if (rc and key == RC_DUE) or ((key in STALL_KEYS or key.startswith(STALL_PREFIXES)) and entry.get("cls") == "ALERT"):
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


def window_start(now: float) -> tuple[float, int]:
    """The start of the night or day window NOW is in (23:00-07:00, 07:00-23:00 Europe/Berlin) and its wake cap."""
    local = datetime.fromtimestamp(now, TZ)
    if NIGHT_TO <= local.hour < NIGHT_FROM:
        return local.replace(hour=NIGHT_TO, minute=0, second=0, microsecond=0).timestamp(), DAY_WAKES
    day = local if local.hour >= NIGHT_FROM else local - timedelta(days=1)
    return day.replace(hour=NIGHT_FROM, minute=0, second=0, microsecond=0).timestamp(), NIGHT_WAKES


def rationed(state: dict[str, Any], stall_set: str, now: float) -> str:
    """Why no wake now by the rationing ('' when one may start); STATE: stall-wake.json."""
    wakes = [float(w.get("at") or 0) for w in state.get("wakes") or [] if isinstance(w, dict)]
    last = max(wakes, default=0.0)
    if state.get("digest") == stall_set and last:
        return f"the same stall set woke a coordinator at {stamp(last)} already: no second wake for it"
    if int((state.get("failures") or {}).get(stall_set) or 0) >= FAILED_WAKES:
        return f"{FAILED_WAKES} wakes for this stall set failed: the owner's (ALERT {FAILED})"
    if last and now - last < WAKE_GAP_SECONDS:
        return f"the last wake was at {stamp(last)} (at most one per {WAKE_GAP_SECONDS // 60} min)"
    start, cap = window_start(now)
    if sum(1 for at in wakes if at >= start) >= cap:
        name = "night (23:00-07:00)" if cap == NIGHT_WAKES else "day (07:00-23:00)"
        return f"{cap} wakes this {name} already (at most {cap})"
    return ""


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


def command(program: str, model: str, tools: list[str], keys: list[str], minutes: int, exit_file: Path) -> list[str]:
    """The argv of one live wake: the fixed prompt and the stall keys (no outside text), wrapped so that its exit code
    lands in EXIT_FILE. Only the project's settings load (its hooks; not the user's allow rules), DENIED is denied
    always, TOOLS are the only ones allowed and their built-in tools the only ones that exist in the session. The
    prompt comes right after -p: the tool lists take the rest."""
    allowed = [t for t in tools if t not in DENIED]
    names = ",".join(dict.fromkeys(t.partition("(")[0].strip() for t in allowed))
    agent = [program, "-p", PROMPT + "; ".join(keys) + f". You have {minutes} min.", "--model", model,
             "--permission-mode", "dontAsk", "--strict-mcp-config", "--setting-sources", "project",
             "--tools", names, "--disallowedTools", ",".join(DENIED), "--allowedTools", ",".join(allowed)]
    return ["/bin/sh", "-c", '"$@"; echo $? > "$0"', str(exit_file), *agent]


HARMLESS = ("$schema", "attribution", "includeCoAuthoredBy")  # project settings that cannot widen what the wake may run


def widened(folder: Path) -> str:
    """Why the project settings the wake would load in FOLDER may widen its tools ('' when they cannot). Accepted in the
    .claude/settings.json of FOLDER and of the folders above it (up to the home directory, whose file is the user's unless
    FOLDER is the home directory): the HARMLESS keys and `permissions` with deny and ask rules only. Everything else holds
    the wake: `sandbox` lets every Bash command through, a hook may answer `allow`, and a key unknown here may do either.
    An unreadable file holds it too."""
    home = Path.home().resolve()
    for place in (folder, *folder.parents):
        if place == home and place != folder:
            break
        path = place / ".claude" / "settings.json"
        try:
            data = json.loads(path.read_text())
            extra = sorted(name for name, value in data.items() if name not in (*HARMLESS, "permissions") and value not in ({}, [], None))
            extra += sorted(f"permissions.{name}" for name, value in (data.get("permissions") or {}).items()
                            if name not in ("deny", "ask") and value not in ({}, [], None))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, AttributeError):
            return f"{path} is unreadable: its settings could widen the woken coordinator's tools"
        if extra:
            return f"{path} sets {', '.join(extra)}, which can widen the woken coordinator's tools: remove them or set another stall_wake_dir"
    return ""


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


def release_store() -> Any:
    """The store the release writes its RC dispatch to (the running command's); None outside one."""
    from steuermaschine.native import runtime

    try:
        return runtime().providers.store
    except RuntimeError:
        return None


def release_running() -> str:
    """A release step in flight ('' when none): the release lock, a running or unconfirmed RC dispatch, a running RC
    drive, or an RC receipt that is not finished (the RC timer's own read, `rc_timer.local_state`)."""
    import importlib

    timer = importlib.import_module("steuermaschine_heinzel.native.rc_timer")
    store = release_store()
    _frozen, drive, previous = timer.local_state(store)
    if not drive and wire.setting("rc_path") == "branch":
        drive = timer.cutting(store)
    if drive:
        return str(drive)
    if "unfinished" in str(previous or ""):
        return str(previous)
    return "" if store is not None else "the release store cannot be read (fails closed)"


def timer_drive(now: float) -> str:
    """The RC timer's own drive, while it runs ('' when none): a live timer that started its cut is driving."""
    import importlib

    return str(importlib.import_module("steuermaschine_heinzel.native.rc_timer").drive_running(now))


def newest_rc_receipt() -> float:
    times = [p.stat().st_mtime for p in statedir.path("release").glob("v*rc*.json") if p.is_file()]
    return max(times, default=0.0)


def environment() -> dict[str, str]:
    """The woken coordinator's environment: only what a signed-in CLI needs (no SM_*, HZ_*, tokens of the daemon)."""
    from steuermaschine.config import child_environment

    return {key: value for key, value in child_environment().items() if key in ENVIRONMENT}


def spawn(argv: list[str], cwd: str, log: Path) -> int:
    """Start ARGV detached (its own session, output to LOG); its pid. Tests replace this."""
    from steuermaschine import background

    return background.spawn_detached(argv, environment(), cwd, log)


def alive(pid: int) -> bool:
    from steuermaschine import background

    return background.alive(pid)


def stop(pid: int, sig: int) -> None:
    """Signal the woken coordinator's whole process group (it was started in a session of its own). Tests replace this."""
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


def mark(key: str, level: str, text: str) -> None:
    if text:
        wire.raise_alarm(key, level, text)
    else:
        wire.clear_alarm(key)


def settle(state: dict[str, Any], now: float, limit: float, log: Callable[[str], None]) -> str:
    """The end of a live wake: '' when none runs (its outcome recorded in STATE), else who holds the lock. The exit
    file is read first (a written one means the wake ended, whatever its pid now is). A wake past LIMIT is stopped
    (SIGTERM, then SIGKILL on the next ticks) and counts as failed; the lock stays until its process is gone. One that
    ended without exit 0 counts as failed for its stall set and frees that set."""
    lock_path, exit_path = statedir.path(LOCK), statedir.path(EXIT)
    lock = read_json(lock_path)
    if not isinstance(lock, dict):
        return ""
    pid, at, stall_set = lock.get("pid"), float(lock.get("at") or 0), str(lock.get("digest") or "")
    code = exit_path.read_text().strip() if exit_path.exists() else ""
    stopped = bool(lock.get("stopped"))
    if not code and type(pid) is int and pid > 0 and alive(pid):
        if stopped:
            stop(pid, signal.SIGKILL)
            return f"a stopped coordinator (pid {pid}) has not ended yet"
        if now - at <= limit:
            return f"a woken coordinator runs (pid {pid} since {stamp(at)})"
        stop(pid, signal.SIGTERM)
        outcome = f"stopped after {int((now - at) / 60)} min"
        fail(state, stall_set, outcome)
        write_json(lock_path, {**lock, "stopped": int(now)})
        log(f"stall wake (live): the coordinator of {stamp(at)} (pid {pid}) failed: {outcome}")
        overrides.auto_audit("stall-wake-end", pid=pid, digest=stall_set, outcome=outcome)
        return f"a stopped coordinator (pid {pid}) has not ended yet"
    lock_path.unlink(missing_ok=True)
    exit_path.unlink(missing_ok=True)
    if stopped:
        return ""  # its failure was counted when it was stopped
    outcome = "" if code == "0" else f"exit {code or 'unknown'}"
    if outcome:
        fail(state, stall_set, outcome)
    else:
        state["ok"] = {**(state.get("ok") or {}), stall_set: int(now)}
    log(f"stall wake (live): the coordinator of {stamp(at)} (pid {pid}) " + (f"failed: {outcome}" if outcome else "ended with exit 0"))
    overrides.auto_audit("stall-wake-end", pid=pid, digest=stall_set, outcome=outcome or "exit 0")
    return ""


def fail(state: dict[str, Any], stall_set: str, outcome: str) -> None:
    failures = dict(state.get("failures") or {})
    failures[stall_set] = int(failures.get(stall_set) or 0) + 1
    state["failures"] = failures
    state["last_failure"] = outcome
    if state.get("digest") == stall_set:
        state["digest"] = ""  # a failed wake did not handle the set: it may be woken again, rationed


def owner_alarms(state: dict[str, Any], keys: list[str], stall_set: str, now: float) -> None:
    """Live only: tell the owner when the wakes did not help (module doc); keyed by the set, not by transcripts."""
    failed = int((state.get("failures") or {}).get(stall_set) or 0) >= FAILED_WAKES and bool(keys)
    mark(FAILED, "ALERT", "" if not failed else f"STALL WAKE FAILED: {FAILED_WAKES} wakes of a coordinator for {', '.join(keys[:8])} failed "
         f"({state.get('last_failure')}); see stall-wake.log; sm alarm list --check")
    ended = int((state.get("ok") or {}).get(stall_set) or 0)
    stuck = bool(keys) and state.get("digest") == stall_set and bool(ended) and now - ended >= UNRESOLVED_SECONDS
    mark(UNRESOLVED, "ALERT", "" if not stuck else f"STALL UNRESOLVED: a woken coordinator ended at {stamp(ended)} and "
         f"{', '.join(keys[:8])} still hold; sm alarm list --check")


def timer_due(now: float, release: str) -> str:
    """`rc_due` on the timer's row, its drive, the newest RC receipt and the setting rc_timer_hours."""
    return rc_due(read_json(statedir.path("rc-timer.json")), now, release or timer_drive(now), newest_rc_receipt(),
                  str(wire.setting("rc_timer_hours") or "0-24"))


def tick(log: Callable[[str], None], note: Callable[[str], None], now: float) -> tuple[str, str]:
    """One tick: the predicates, then the wake by the mode (module doc); the decision."""
    from . import stall

    mode = str(wire.setting("stall_wake") or "shadow")
    path = statedir.path(STATE)
    state = read_json(path)
    state = state if isinstance(state, dict) else {}
    if mode == "off":
        for key in (IDLE, FAILED, UNRESOLVED):
            wire.clear_alarm(key)
        timer_live = wire.setting("rc_timer") == "live"
        due = timer_due(now, release_running()) if timer_live else ""
        mark(RC_DUE, "ALERT", due and f"BUILD DUE: {due}")  # a live timer's stall pages the owner whatever the wake does
        action, reason = decide(mode, "", "", "", "")
        line = f"stall wake (off): {reason}"
    else:
        action, reason, line = evaluate(mode, state, stall.load, log, note, now)
    if state.get("line") != line:
        log(line)
    write_json(path, {**state, "line": line})
    return action, reason


def evaluate(mode: str, state: dict[str, Any], alarms: Callable[[], dict[str, Any]], log: Callable[[str], None],
             note: Callable[[str], None], now: float) -> tuple[str, str, str]:
    live = mode == "live"
    release = release_running()
    due = timer_due(now, release)
    mark(RC_DUE, "ALERT" if live or wire.setting("rc_timer") == "live" else "WARN", due and f"BUILD DUE: {due}")
    keys = stall_keys(alarms(), now, rc=bool(wire.setting("stall_wake_rc_due")))
    folder = wire.setting("asks_transcripts_dir")
    idle = coordinator_idle(keys, newest_transcript(Path(str(folder)) if folder else None), now)
    mark(IDLE, "WARN", idle and f"COORDINATOR IDLE: {idle}; sm alarm list --check")
    stall_set = digest(keys)
    if not keys:  # no stall holds: the same set coming back later is a new stall, with no failures behind it
        state.update(digest="", failures={}, ok={})
    minutes = int(wire.setting("stall_wake_minutes") or 90)
    holder = settle(state, now, minutes * 60, log) if live else ""
    folder_set = wire.setting("stall_wake_dir")
    if live and not holder and not folder_set:
        holder = "stall_wake_dir is not set (the woken coordinator's working directory)"
    if live and not holder:
        holder = widened(Path(str(folder_set)).expanduser().resolve())
    action, reason = decide(mode, idle, release, holder, rationed(state, stall_set, now) if idle else "")
    line = f"stall wake ({mode}): {action}: {reason}"
    if action in ("would-wake", "wake"):
        wake: dict[str, Any] = {"at": int(now), "digest": stall_set, "mode": mode, "keys": keys}
        if action == "wake":
            argv = command(str(wire.setting("stall_wake_command") or "claude"), str(wire.setting("stall_wake_model") or "sonnet"),
                           list(wire.setting("stall_wake_tools") or StallWakeSettings.model_fields["stall_wake_tools"].default),
                           keys, minutes, statedir.path(EXIT))
            statedir.path(EXIT).unlink(missing_ok=True)
            try:
                pid = spawn(argv, str(Path(str(folder_set)).expanduser()), statedir.path(LOG))
            except OSError as error:
                fail(state, stall_set, f"not started: {error!r}")
                pid = 0
                line = f"stall wake (live): the coordinator could not start: {error!r}"
            else:
                write_json(statedir.path(LOCK), {"pid": pid, "at": int(now), "digest": stall_set})
                wake["pid"] = pid
                line = f"stall wake (live): woke a coordinator (pid {pid}): {reason}"
        else:
            pid = 0
            line = f"stall wake (shadow): would wake a coordinator: {reason}"
        cutoff = now - 2 * 86400
        state["wakes"] = [*(w for w in state.get("wakes") or [] if float(w.get("at") or 0) >= cutoff), wake]
        if mode == "shadow" or pid:
            state["digest"] = stall_set
        overrides.auto_audit("stall-wake", mode=mode, woke=bool(pid), reason=reason, digest=stall_set, keys=keys)
        note(line)
    if live:
        owner_alarms(state, keys, stall_set, now)
    return action, reason, line
