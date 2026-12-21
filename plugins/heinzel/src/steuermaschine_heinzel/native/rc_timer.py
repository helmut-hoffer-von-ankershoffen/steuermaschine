"""The RC timer: every 15 minutes in working hours it decides whether to cut a Core release candidate; in shadow mode
it only says so (owner decision 2026-12-20, bead zpp4m), in live mode it starts the cut (owner decision 2026-12-21).

`sm release rc-timer` evaluates one slot now (read-only). The queue supervisor tick calls `slot()` once per 15-minute
slot between 07:00 and 23:00 Europe/Berlin: it logs "would cut X.Y.ZrcN on <sha>: <reason>" or "skipped: <reason>" to the
queue log, writes the machine-readable row `rc-timer.json` in the state directory and, when the decision changed, one
`sm note` line. No new LaunchAgent: the tick is the scheduler (owner rule 12-12).

Setting `rc_timer`: "off" | "shadow" (default) | "live". "live" decides by the same rules as shadow; when they say
"would cut", the tick starts exactly one detached `sm release drive X.Y.ZrcN --intro TEXT` (the coordinator's path; the
intro drafted from the releasable commit subjects since the last tag by the release train's rule). The lock
`rc-timer-drive.lock` (pid, version, start; created atomically) keeps a second drive from starting while one runs; every
tick settles it: the exit code lands in `rc-timer-drive.exit`, output in `rc-timer-drive.log`. A drive that cannot start
or ends without exit 0 raises the ALERT `rc-timer-drive-failed`; one that ends with exit 0 clears it. Start and end go
to the queue log, the state row, the day's log and the audit log auto-actions.jsonl. Finals are never cut here and
`release_train_auto_cut` is never read.

Review unit: this file.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .. import state as statedir
from .release_lib import rc

TZ = ZoneInfo("Europe/Berlin")
SLOT_SECONDS = 15 * 60
OPEN_HOUR, CLOSE_HOUR = 7, 23  # slots from 07:00 up to and including 22:45
MAX_LOAD = 25.0
RUNS = 40  # main's newest CI runs read for the green commit
USER_FACING = re.compile(r"^(feat|fix|perf)(\([^)]*\))?!?:")
STATE_FILE = "rc-timer.json"
DRIVE_LOCK, DRIVE_EXIT, DRIVE_LOG = "rc-timer-drive.lock", "rc-timer-drive.exit", "rc-timer-drive.log"
FAILED_ALARM = "rc-timer-drive-failed"
STARTING_SECONDS = 300  # a lock without a pid this young is a drive being started


class RcTimerSettings(BaseModel):
    """Settings of the RC timer (mixin of the plugin's table)."""

    rc_timer: Literal["off", "shadow", "live"] = Field("shadow", description="The RC timer on the queue tick: off, shadow (log what it would cut, "
                                                       "cut nothing; the default) or live (start one detached `sm release drive` of the next RC when it would cut).")


class Facts(Model):
    """Everything one decision reads; gathered once, so the decision itself is a pure function."""

    load: float = 0.0
    frozen: str = ""  # who holds a merge freeze or a release in flight; "" when none
    drive: str = ""  # a release command or tail is running now, or an RC dispatch is unconfirmed
    previous: str = ""  # the previous RC failed or stopped and nothing resolved it
    red: str = ""  # why main is red; "" when it is not
    sha: str = ""  # the newest main commit that is green including the macOS lane
    no_green: str = ""  # why there is none
    tags: list[str] = []
    subjects: list[str] = []  # the commit subjects on that commit since the last tag
    since: str = ""  # the last tag
    unreadable: str = ""  # the first thing that could not be read


Action = Literal["would-cut", "cut", "cut-failed", "skipped", "off"]


class Decision(Model):
    mode: str
    action: Action
    reason: str
    version: str = ""
    sha: str = ""
    at: str = ""
    slot: str = ""
    intro: str = ""  # live only: the --intro of the drive
    pid: int = 0  # live only: the started drive

    def line(self) -> str:
        if self.action == "would-cut":
            return f"would cut {self.version} on {self.sha[:8]}: {self.reason}"
        if self.action == "cut":
            return f"cut {self.version} on {self.sha[:8]} (sm release drive, pid {self.pid}): {self.reason}"
        if self.action == "cut-failed":
            return f"cut of {self.version} on {self.sha[:8]} failed: {self.reason}"
        return f"skipped: {self.reason}" if self.action == "skipped" else self.reason

    def render(self) -> list[str]:
        return [f"rc timer ({self.mode}): {self.line()}"]


# ----------------------------------------------------------------------------- the decision (pure)
def user_facing(subjects: list[str]) -> list[str]:
    return [s for s in subjects if USER_FACING.match(s)]


def intro(subjects: list[str]) -> str:
    """The --intro of a live cut: the releasable subjects since the last tag, by the release train's rule (`intro_from`)."""
    from .train_lib import train

    return train.intro_from([s for s in subjects if not train.NOT_RELEASABLE.match(s)])


def decide(mode: str, f: Facts) -> tuple[Action, str, str, str]:
    """(action, reason, version, sha) for the facts, in the order of the owner's rules; the first rule that holds wins."""
    if mode == "off":
        return "off", "rc_timer is off", "", ""
    if f.load > MAX_LOAD:
        return "skipped", f"load {f.load:.1f} is above {MAX_LOAD:.0f}", "", ""
    if f.frozen:
        return "skipped", f"merge freeze or a cut between freeze and tag: {f.frozen}", "", ""
    if f.drive:
        return "skipped", f.drive, "", ""
    if f.previous:
        return "skipped", f.previous, "", ""
    if f.unreadable:
        return "skipped", f"cannot read {f.unreadable} (fails closed)", "", ""
    if f.red:
        return "skipped", f"main is red: {f.red}", "", ""
    if not f.sha:
        return "skipped", f.no_green or "no main commit is green including the macOS lane yet", "", ""
    if not f.subjects:
        return "skipped", f"nothing new on {f.sha[:8]} since {f.since or 'the last tag'}", "", f.sha
    wanted = user_facing(f.subjects)
    if not wanted:
        return "skipped", f"only ci/docs/test/chore since {f.since} ({len(f.subjects)} commits)", "", f.sha
    shown = "; ".join(s.split(" (#")[0][:70] for s in wanted[:3]) + (f"; +{len(wanted) - 3} more" if len(wanted) > 3 else "")
    version = rc.next_rc(f.tags)
    if not rc.is_rc(version):  # never finals
        return "skipped", f"{version} is not a release candidate", "", f.sha
    return "would-cut", f"{len(wanted)} user-facing of {len(f.subjects)} commits since {f.since or 'the last tag'}: {shown}", version, f.sha


# ----------------------------------------------------------------------------- the facts (reads only)
def lock_held(path: Path) -> bool:
    """True while another process holds the flock on PATH (a probe: it takes and drops the lock at once)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def local_state(store: Any) -> tuple[str, str, str]:
    """(freeze, drive, previous) from the files the release writes: no GitHub call."""
    from .queue_lib import hzlib

    frozen = ""
    try:
        if hzlib.merge_frozen():
            frozen = f"scope {hzlib.freeze_scope()}"
    except Exception as error:  # noqa: BLE001 - unreadable state fails closed
        frozen = f"unreadable ({error!r})"
    drive = ""
    if lock_held(statedir.path("release.lock")):
        drive = "a release command is running"
    pending = (store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}).get("pending") if store is not None else None
    if not drive and pending:
        drive = f"an RC dispatch at {pending.get('at')} for {pending.get('version')} is unconfirmed"
    previous = ""
    receipts = []
    for path in statedir.path("release").glob("v*.json"):
        version = path.stem.removeprefix("v")
        if rc.is_rc(version):
            receipts.append((rc.key(version), version, path))
    if receipts:
        _, version, path = max(receipts)
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            previous = f"the receipt of {version} cannot be read"
        elif not data.get("finished"):
            if lock_held(path.with_suffix(".lock")):
                drive = drive or f"the release drive of {version} is running"
            else:
                previous = f"the previous RC {version} stopped unfinished"
        elif data.get("accepted") is False and not data.get("absorbed_by"):
            previous = f"the previous RC {version} failed and is unresolved"
    return frozen, drive, previous


def read_main(gh: Any, repo: str, workflow: str, pinned: Any) -> tuple[str, str, str]:
    """(red, sha, why-no-sha): main's red state and the newest commit green in its push run and in the macOS lane."""
    from .queue_lib import main_lanes

    rows, why = gh.try_json(["run", "list", "-R", repo, "--workflow", workflow, "--branch", "main", "-L", str(RUNS),
                             "--json", "status,conclusion,databaseId,headSha,displayTitle,event"])
    if not isinstance(rows, list) or not rows:
        return "", "", f"main's runs ({why or 'none'})"
    push, lane = main_lanes.split_runs(rows)
    done = [r for r in sorted(rows, key=lambda r: -int(r.get("databaseId") or 0)) if r.get("status") == "completed"]
    for run in done:
        if run.get("conclusion") == "cancelled" or run.get("conclusion") == "skipped":
            continue
        if run.get("conclusion") != "success":
            return f"run {run['databaseId']} at {str(run['headSha'])[:8]} {run.get('conclusion')}", "", ""
        break
    if isinstance(pinned, dict) and pinned.get("databaseId"):
        return f"pinned failure run {pinned['databaseId']} at {str(pinned.get('headSha'))[:8]}", "", ""
    # main is linear: a green lane run at a newer commit proves the lane for every older commit under it
    lane_ok = sorted((int(r["databaseId"]) for r in lane if r.get("status") == "completed" and r.get("conclusion") == "success"), reverse=True)
    split = bool(lane)
    for run in sorted((r for r in push if r.get("status") == "completed" and r.get("conclusion") == "success"), key=lambda r: -int(r["databaseId"])):
        sha = str(run["headSha"])
        at_sha = [r for r in lane if r.get("headSha") == sha]
        if not split:
            return "", sha, ""
        if any(r.get("conclusion") == "failure" for r in at_sha):
            continue
        if any(r.get("conclusion") == "success" and r.get("status") == "completed" for r in at_sha) or (lane_ok and lane_ok[0] > int(run["databaseId"]) and not at_sha):
            return "", sha, ""
    return "", "", f"none of main's last {len(rows)} runs is green in the push run and the macOS lane"


def gather(gh: Any, store: Any, repo: str, workflow: str, pinned: Any, load: float) -> Facts:
    f = Facts(load=load)
    f.frozen, f.drive, f.previous = local_state(store)
    if load > MAX_LOAD or f.frozen or f.drive or f.previous:
        return f  # a rule that needs no GitHub already decides
    f.red, f.sha, f.no_green = read_main(gh, repo, workflow, pinned)
    if f.red or not f.sha:
        f.unreadable = f.no_green if f.no_green.startswith("main's runs (") else ""
        return f
    f.tags, why = rc.tags(gh, repo)
    if why or not f.tags:
        f.unreadable = f"the tags ({why or 'none'})"
        return f
    f.since = max((t for t in f.tags if re.fullmatch(rc.RC.pattern + "|" + rc.FINAL.pattern, t)), key=lambda t: rc.key(t.removeprefix("v")), default="")
    if not f.since:
        f.unreadable = "the last tag"
        return f
    cmp, why = gh.try_json(["api", f"repos/{repo}/compare/{f.since}...{f.sha}"])
    if not isinstance(cmp, dict) or not isinstance(cmp.get("commits"), list):
        f.unreadable = f"the commits since {f.since} ({why or 'no answer'})"
        return f
    f.subjects = [str((c.get("commit") or {}).get("message") or "").splitlines()[0] for c in cmp["commits"] if isinstance(c, dict)]
    return f


# ----------------------------------------------------------------------------- one slot
def slot_of(now: float) -> str | None:
    """The 15-minute slot of NOW in Berlin as 'YYYY-MM-DD HH:MM', or None outside 07:00-23:00."""
    local = datetime.fromtimestamp(now, TZ)
    if not OPEN_HOUR <= local.hour < CLOSE_HOUR:
        return None
    return local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")


def evaluate(rt: Any, now: float, pinned: Any, workflow: str, load: float | None = None) -> Decision:
    from .release_lib.binding import core_repo
    from steuermaschine.github import Gh

    mode = str(rt.settings.get("rc_timer") or "shadow")
    stamp = datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d %H:%M")
    facts = Facts()
    if mode != "off":
        current = os.getloadavg()[0] if load is None else load
        holder = drive_running()
        if holder:
            facts = Facts(load=current, drive=holder)
        else:
            gh = Gh(rt.providers.commands, repo=core_repo(), timeout=20.0, clock=rt.providers.clock)
            facts = gather(gh, rt.providers.store, core_repo(), workflow, pinned, current)
    action, reason, version, sha = decide(mode, facts)
    text = intro(facts.subjects) if mode == "live" and action == "would-cut" else ""
    return Decision(mode=mode, action=action, reason=reason, version=version, sha=sha, at=stamp, slot=slot_of(now) or "", intro=text)


# ----------------------------------------------------------------------------- the live drive (lock, start, settle)
def read_lock() -> dict[str, Any] | None:
    try:
        data = json.loads(statedir.path(DRIVE_LOCK).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def exit_code() -> str:
    try:
        return statedir.path(DRIVE_EXIT).read_text().strip()
    except OSError:
        return ""


def alive(pid: int) -> bool:
    """True while PID runs; a finished child of this process is reaped first (else it stays a zombie). Tests replace this."""
    from steuermaschine import background

    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return background.alive(pid)
    return done == 0


def drive_running() -> str:
    """Who holds the timer's drive lock ('' when none, or when the drive it names has ended). Read only."""
    lock = read_lock()
    if lock is None:
        return ""
    pid = lock.get("pid")
    if not lock:
        return f"the RC timer's drive lock {DRIVE_LOCK} cannot be read (fails closed)"
    if pid == 0 and time.time() - float(lock.get("at") or 0) < STARTING_SECONDS:
        return f"the RC timer's drive of {lock.get('version')} is starting"
    if exit_code() or not (type(pid) is int and pid > 0 and alive(pid)):
        return ""
    return f"the RC timer's drive of {lock.get('version')} runs (pid {pid})"


def settle(log: Any, note: Any) -> str:
    """Every tick: '' when no drive of the timer runs; an ended one is recorded (audit, log, note) and its lock removed;
    one that did not end with exit 0 raises the ALERT, one that did clears it. Else who holds the lock."""
    from .queue_lib import edge, overrides

    lock = read_lock()
    if lock is None:
        return ""
    holder = drive_running()
    if holder:
        return holder
    code = exit_code()
    version, pid = lock.get("version"), lock.get("pid")
    outcome = "" if code == "0" else f"exit {code or 'unknown (it ended without writing its exit code)'}"
    statedir.path(DRIVE_LOCK).unlink(missing_ok=True)
    statedir.path(DRIVE_EXIT).unlink(missing_ok=True)
    line = f"rc timer (live): the drive of {version} (pid {pid}) " + (f"failed: {outcome}" if outcome else "ended with exit 0")
    log(line)
    note(line)
    overrides.auto_audit("rc-timer-drive-end", version=version, pid=pid, outcome=outcome or "exit 0")
    if outcome:
        edge.raise_alarm(FAILED_ALARM, "ALERT", f"RC TIMER DRIVE FAILED: sm release drive {version} {outcome}; see {DRIVE_LOG}; sm why {version}")
    else:
        edge.clear_alarm(FAILED_ALARM)
    return ""


def drive_argv(version: str, text: str) -> list[str]:
    """`sm release drive VERSION --intro TEXT` by this program's own interpreter, wrapped so its exit code lands in the
    exit file."""
    argv = [sys.executable, "-m", "steuermaschine.app", "release", "drive", version, "--intro", text]
    return ["/bin/sh", "-c", '"$@"; echo $? > "$0"', str(statedir.path(DRIVE_EXIT)), *argv]


def spawn(argv: list[str], log: Path) -> int:
    """Start ARGV detached (its own session, output to LOG) with this process's environment and directory; its pid.
    Tests replace this."""
    from steuermaschine import background
    from steuermaschine.config import child_environment

    return background.spawn_detached(argv, child_environment(), os.getcwd(), log)


def take_lock(data: dict[str, Any]) -> bool:
    """Create the drive lock with DATA atomically (complete or absent); False when it exists."""
    path = statedir.path(DRIVE_LOCK)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True) + "\n")
    try:
        os.link(tmp, path)
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)
    return True


def cut(decision: Decision, now: float) -> Decision:
    """Live, would-cut: start the one drive under the lock; the decision as it turned out."""
    from .queue_lib import edge, overrides

    base = decision.model_dump()
    if not take_lock({"pid": 0, "version": decision.version, "sha": decision.sha, "at": int(now)}):
        return Decision(**{**base, "action": "skipped", "reason": f"the RC timer's drive lock {DRIVE_LOCK} is held"})
    statedir.path(DRIVE_EXIT).unlink(missing_ok=True)
    try:
        pid = spawn(drive_argv(decision.version, decision.intro), statedir.path(DRIVE_LOG))
    except OSError as error:
        statedir.path(DRIVE_LOCK).unlink(missing_ok=True)
        edge.raise_alarm(FAILED_ALARM, "ALERT", f"RC TIMER DRIVE FAILED: sm release drive {decision.version} could not start: {error!r}")
        overrides.auto_audit("rc-timer-cut", version=decision.version, sha=decision.sha, pid=0, intro=decision.intro, outcome=f"not started: {error!r}")
        return Decision(**{**base, "action": "cut-failed", "reason": f"could not start: {error!r}"})
    path = statedir.path(DRIVE_LOCK)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"pid": pid, "version": decision.version, "sha": decision.sha, "at": int(now)}, sort_keys=True) + "\n")
    tmp.replace(path)
    overrides.auto_audit("rc-timer-cut", version=decision.version, sha=decision.sha, pid=pid, intro=decision.intro, outcome="started")
    return Decision(**{**base, "action": "cut", "pid": pid})


def slot(rt: Any, now: float, pinned: Any, workflow: str, log: Any, note: Any) -> Decision | None:
    """The tick's call: every tick it settles a drive the timer started (live); at most once per slot inside the working
    hours it decides, starts the drive in live mode, logs, writes the state row and notes a change."""
    settle(log, note)
    mark = slot_of(now)
    path = statedir.path(STATE_FILE)
    try:
        row = json.loads(path.read_text())
    except (OSError, ValueError):
        row = {}
    if mark is None or (isinstance(row, dict) and row.get("slot") == mark):
        return None
    decision = evaluate(rt, now, pinned, workflow)
    if decision.mode == "live" and decision.action == "would-cut":
        decision = cut(decision, now)
    log(f"rc timer ({decision.mode}): {decision.line()}")
    changed = (row or {}).get("line") != decision.line()
    if decision.action in ("cut", "cut-failed") or (changed and decision.action in ("would-cut", "skipped")):
        note(f"rc timer ({decision.mode}): {decision.line()}")
    # since when it would cut this very commit: the stall predicate rc-due (queue_lib/stall_wake.py) reads it
    same = isinstance(row, dict) and row.get("action") == "would-cut" and row.get("sha") == decision.sha and row.get("since")
    since = (int(row["since"]) if same else int(now)) if decision.action == "would-cut" else 0
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({**decision.model_dump(), "line": decision.line(), "written": int(now), "since": since}) + "\n")
    tmp.replace(path)
    return decision


@native("release rc-timer", writes=False, help=H(
    "What the RC timer would do right now: would it cut a Core release candidate, or why not (this command never cuts).",
    "Use when you want to see why the RC timer logged `skipped` or `would cut`, or to check its rules against today's main.",
    "nothing (read-only: Core's runs, tags and compare on GitHub, the release files and the load); it never dispatches an RC.",
    "sm release rc-timer", "sm release rc (the owner's manual request); the queue log holds the timer's line of every slot",
    "The queue tick decides every 15 minutes between 07:00 and 23:00 Europe/Berlin, in the queue log and the state row rc-timer.json.\n"
    "Setting rc_timer: off | shadow (default) | live; live: the tick starts one detached `sm release drive X.Y.ZrcN --intro ...`\n"
    "under the lock rc-timer-drive.lock when it would cut; a failed drive raises the ALERT rc-timer-drive-failed.\n"
    "Skips: load above 25, a merge freeze or a cut between freeze and tag, a release drive running, an unresolved failed RC, red main,\n"
    "no commit green including the macOS lane, nothing user-facing (feat, fix, perf) since the last tag, or the timer's own\n"
    "drive still running. Never finals."))
def rc_timer_cmd() -> Decision:
    from .queue import _queue  # the queue module bound to the configured records and state, as `sm queue` builds it

    rt = runtime()
    module = _queue()
    pinned = module.load().get("main_failure") or {}
    workflow = module.ci_workflow()
    return evaluate(rt, time.time(), pinned, workflow)
