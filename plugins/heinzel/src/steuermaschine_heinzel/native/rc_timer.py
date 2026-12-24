"""The RC timer: every 15 minutes in its hours it decides whether to cut a Core release candidate; in shadow mode
it only says so (owner decision 2026-12-20, bead zpp4m), in live mode it starts the cut (owner decision 2026-12-21).

`sm release rc-timer` evaluates one slot now (read-only). The queue supervisor tick calls `slot()` once per 15-minute
slot inside the setting `rc_timer_hours`: it logs "would cut X.Y.ZrcN on <sha>: <reason>" or "skipped: <reason>" to the
queue log, writes the machine-readable row `rc-timer.json` in the state directory and, when the decision changed, one
`sm note` line. No new LaunchAgent: the tick is the scheduler (owner rule 12-12).

Setting `rc_timer_hours`: "OPEN-CLOSE" in Europe/Berlin wall-clock hours, default "0-24" (round the clock); "7-23" has slots
from 07:00 up to and including 22:45, "22-6" runs over midnight.

Setting `rc_timer`: "off" | "shadow" (default) | "live". "live" decides by the same rules as shadow; when they say
"would cut", the tick starts exactly one detached `sm release drive X.Y.ZrcN --intro TEXT` (the coordinator's path; the
intro drafted from the releasable commit subjects since the last tag by the release train's rule; none when the compare
is cut off, then the drive drafts its own). The lock `rc-timer-drive.lock` (pid, the process's start time, version,
start; created atomically) keeps a second drive from starting while one runs; every tick settles it (`settle`):
- exit 0 (in `rc-timer-drive.exit`; output in `rc-timer-drive.log`) clears the ALERTs and the backoff;
- exit 75 ("a fact is not true yet") runs the same drive again at the next slot, at most RETRIES times;
- any other end, a drive that cannot start, or exit 75 past RETRIES raises the ALERT `rc-timer-drive-failed` and backs
  off: no new drive of that version until the ALERT is acknowledged (`sm alarm ack rc-timer-drive-failed`);
- a reused pid (another start time) counts as an ended drive; a drive older than DRIVE_MAX_SECONDS is stopped (its
  process group, SIGTERM then SIGKILL) and a lock that cannot be read is removed, both with the ALERT
  `rc-timer-drive-stuck`; nothing needs a hand edit.
Setting `rc_path`: "main" (default; the drive above) or "branch": the timer starts `sm release build` instead, which cuts the
candidate on its own release branch (Core ADR 0114). Main is not frozen and gets no commit, so the rules are fewer: the
commit is main's tip (Core's cut takes the newest tested base), a red main still holds the cut, main's running lanes and
an RC still being published do not. A cut without a tag yet holds the next one, and so does a failed one until
`sm alarm ack rc-branch-failed`, unless GitHub was the cause: then the timer asks for the cut once more (`rc.asked_again`), and
the ALERT `rc-not-asked-again` says when it did not within ASK_SECONDS. That drive only asks Core for the cut, so its exit 0 is no
candidate: `tell` writes to the queue log how each cut ended and why. No load holds this cut: what it runs here is GitHub calls, git and short scripts, and the
iOS archive some minutes later, which the load at the slot says nothing about. Every tick starts a stopped follower of an open request again (`rc_follow.resume`).

Load: the drive of the path "main" runs full local gates here, so it starts below the run lock's own start bar only (setting
`lock_start_load`, measured by `startload.start_load`, as a cut by hand). A slot skipped for the load alone is decided again
every LOAD_RETRY_SECONDS until it closes; every other skip stands until the next slot.

Start and end go to the queue log, the state row, the day's log and the audit log auto-actions.jsonl. Finals are never
cut here and `release_train_auto_cut` is never read.

Review unit: this file.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator

from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime
from steuermaschine.protocols import Busy

from .. import state as statedir
from . import lock, rc_follow
from .release_lib import rc, rc_branch
from .startload import start_load

TZ = ZoneInfo("Europe/Berlin")
SLOT_SECONDS = 15 * 60
HOURS = "0-24"  # the default of rc_timer_hours: round the clock
NO_RUNS = "main's runs ("  # how `read_main` begins when it could not read them
LOAD_RETRY_SECONDS = 180  # a slot skipped for the load alone is decided again this often
RUNS = 40  # main's newest CI runs read for the green commit
USER_FACING = re.compile(r"^(feat|fix|perf)(\([^)]*\))?!?:")
STATE_FILE = "rc-timer.json"
DRIVE_LOCK, DRIVE_EXIT, DRIVE_LOG = "rc-timer-drive.lock", "rc-timer-drive.exit", "rc-timer-drive.log"
DRIVE_PID, DRIVE_STATE = "rc-timer-drive.pid", "rc-timer-drive.json"  # the wrapper's own pid; the re-run and the backoff
FAILED_ALARM, STUCK_ALARM = "rc-timer-drive-failed", "rc-timer-drive-stuck"
NOT_ASKED_ALARM = "rc-not-asked-again"
ASK_SECONDS = 3600  # a cut that GitHub ended is asked for again at the next slot; a red main or closed hours may take longer
STARTING_SECONDS = 300  # a lock without a pid this young is a drive being started
DRIVE_MAX_SECONDS = 12 * 3600  # a drive older than this is stuck (it includes the iOS stage: generous)
RETRIES = 4  # exit 75 ("a fact is not true yet"): the same drive runs again at the next slot, at most this often


def parse_hours(value: str) -> tuple[int, int]:
    """(open, close) of an rc_timer_hours value; ValueError when it is not one."""
    found = re.fullmatch(r"([0-9]{1,2})-([0-9]{1,2})", value)
    first, last = (int(found[1]), int(found[2])) if found else (0, 0)
    if first > 23 or last > 24 or first == last:
        raise ValueError(f'rc_timer_hours must be "OPEN-CLOSE" in Europe/Berlin hours (OPEN 0 to 23, CLOSE 0 to 24, not equal), '
                         f'like "0-24" (round the clock), "7-23" or "22-6" (over midnight); got {value!r}')
    return first, last


class RcTimerSettings(BaseModel):
    """Settings of the RC timer (mixin of the plugin's table)."""

    rc_timer: Literal["off", "shadow", "live"] = Field("shadow", description="The build timer on the queue tick: off, shadow (log what it would cut, "
                                                       "cut nothing; the default) or live (start one detached `sm release drive` of the next build when it would cut).")
    rc_path: Literal["main", "branch"] = Field("main", description="How a Core build is cut: main (`sm release drive`: a release PR into a frozen "
                                               "main; the default) or branch (`sm release build`: Core's cut on release/vX.Y.ZrcN, main stays open).")
    rc_timer_hours: str = Field(HOURS, description='The hours of the build timer\'s 15-minute slots, "OPEN-CLOSE" in Europe/Berlin: "0-24" (round '
                                'the clock; the default), "7-23" (07:00 up to and including 22:45) or "22-6" (over midnight).')

    @field_validator("rc_timer_hours")
    @classmethod
    def _hours(cls, value: str) -> str:
        parse_hours(value)
        return value


class Facts(Model):
    """Everything one decision reads; gathered once, so the decision itself is a pure function."""

    load: float = 0.0
    bar: float = 0.0  # no cut at or above this load; 0: the load holds nothing
    frozen: str = ""  # who holds a merge freeze or a release in flight; "" when none
    drive: str = ""  # a release command or tail is running now, or an RC dispatch is unconfirmed
    previous: str = ""  # the previous RC failed or stopped and nothing resolved it
    red: str = ""  # why main is red; "" when it is not
    sha: str = ""  # the newest main commit that is green including the macOS lane
    no_green: str = ""  # why there is none
    tags: list[str] = []
    subjects: list[str] = []  # the commit subjects on that commit since the last tag
    since: str = ""  # the last version that is out, or on its way out
    never_out: list[str] = []  # the tags above it whose Publish failed: their content is still new
    unreadable: str = ""  # the first thing that could not be read
    version: str = ""  # the next candidate; "" with `no_number`: why there is none
    no_number: str = ""
    cutoff: bool = False  # the compare listed fewer commits than it counts: no basis for an intro

    def waits_main(self) -> bool:
        """Whether main alone holds the cut: it is red, or none of its commits is green yet."""
        return bool(self.red or not self.sha) and not (self.busy() or self.frozen or self.drive or self.previous or self.unreadable)

    def busy(self) -> str:
        """Why the load holds the cut ('' when it does not)."""
        return f"load {self.load:.1f} is at or above {self.bar:.0f} (lock_start_load)" if self.bar and self.load >= self.bar else ""


Action = Literal["would-cut", "cut", "cut-failed", "skipped", "off"]


class Decision(Model):
    mode: str
    action: Action
    reason: str
    version: str = ""
    sha: str = ""
    at: str = ""
    slot: str = ""  # "" outside the hours
    hours: str = HOURS  # the setting rc_timer_hours
    intro: str = ""  # live only: the --intro of the drive
    pid: int = 0  # live only: the started drive
    path: str = "main"  # the setting rc_path
    busy: bool = False  # skipped for the load alone: decided again within the slot
    waits_main: bool = False  # skipped for main alone: decided again at each tick, and the queue's loop looks at main (settled.py)
    due: bool = False  # the rules would cut (in live mode also when the cut could not start): the stall rc-due reads it

    def line(self) -> str:
        if self.action == "would-cut":
            return f"would cut {self.version} on {self.sha[:8]}: {self.reason}"
        if self.action == "cut":
            if self.path == "branch":
                return f"cut {self.version} on its release branch from main at {self.sha[:8]} or before (sm release build, pid {self.pid}): {self.reason}"
            return f"cut {self.version}, main green at {self.sha[:8]} when decided (sm release drive, pid {self.pid}): {self.reason}"
        if self.action == "cut-failed":
            return f"cut of {self.version} failed: {self.reason}"
        return f"skipped: {self.reason}" if self.action == "skipped" else self.reason

    def render(self) -> list[str]:
        return [f"rc timer ({self.mode}): {self.line()}",
                f"slots: {self.hours} Europe/Berlin (rc_timer_hours), {'open' if self.slot else 'closed'} now"]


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
    if f.busy():
        return "skipped", f.busy(), "", ""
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
    spent = f" ({', '.join(f.never_out)} never came out)" if f.never_out else ""
    shown = "; ".join(s.split(" (#")[0][:70] for s in wanted[:3]) + (f"; +{len(wanted) - 3} more" if len(wanted) > 3 else "")
    if f.no_number:
        return "skipped", f.no_number, "", f.sha
    version = f.version or rc.next_rc(f.tags)
    return "would-cut", f"{len(wanted)} user-facing of {len(f.subjects)} commits since {f.since or 'the last tag'}{spent}: {shown}", version, f.sha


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
        drive = f"a build dispatch at {pending.get('at')} for {pending.get('version')} is unconfirmed"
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
                previous = f"the previous build {version} stopped unfinished"
        elif data.get("accepted") is False and not data.get("absorbed_by"):
            previous = f"the previous build {version} failed and is unresolved"
    return frozen, drive, previous


def previous_open(previous: str) -> str:
    """PREVIOUS as `local_state` says it, unless it is an RC whose drive stopped before its receipt was finished while
    GitHub finished the release: '' when that RC is published and its hosted tail is not red (`runner.tail_state`, the
    rule the next drive itself waits by), else PREVIOUS with what is missing. Unreadable keeps it."""
    found = re.fullmatch(r"the previous build (\S+) stopped unfinished", previous)
    if not found:
        return previous
    from .release_lib import runner

    try:
        why = runner.tail_state(found[1], json.loads((statedir.path("release") / f"v{found[1]}.json").read_text()))
    except runner.Stop as stop:
        why = str(stop)
    except Exception as error:  # unreadable state fails closed
        why = f"its release is unreadable ({error!r})"
    return f"{previous}: {why}" if why else ""


def main_runs(gh: Any, repo: str, workflow: str) -> tuple[list[dict[str, Any]], str]:
    """(main's newest CI runs, why there are none)."""
    rows, why = gh.try_json(["run", "list", "-R", repo, "--workflow", workflow, "--branch", "main", "-L", str(RUNS),
                             "--json", "status,conclusion,databaseId,headSha,displayTitle,event"])
    return (rows, "") if isinstance(rows, list) and rows else ([], str(why or "none"))


def ended(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The runs that ended with a result, the newest first; a cancelled or skipped one has none."""
    return sorted((r for r in rows if r.get("status") == "completed" and r.get("conclusion") not in ("cancelled", "skipped")), key=lambda r: -int(r.get("databaseId") or 0))


def read_main(gh: Any, repo: str, workflow: str, pinned: Any) -> tuple[str, str, str]:
    """`judge_main` of main's newest runs as GitHub lists them now."""
    rows, why = main_runs(gh, repo, workflow)
    return judge_main(rows, pinned) if rows else ("", "", f"{NO_RUNS}{why})")


def judge_main(rows: list[dict[str, Any]], pinned: Any) -> tuple[str, str, str]:
    """(red, sha, why-no-sha): main's red state and the newest commit green in its push run and in the macOS lane. The newest
    push run and the newest lane decide each for itself: a green push run of a commit merged beside a lane hides no red lane."""
    from .queue_lib import main_lanes

    push, lane = main_lanes.split_runs(rows)
    pushes, lanes = [r for r in ended(rows) if not main_lanes.is_macos_lane(r)], [r for r in ended(rows) if main_lanes.is_macos_lane(r)]
    if red := next((r for r in (*pushes[:1], *lanes[:1]) if r.get("conclusion") != "success"), None):
        return f"run {red['databaseId']} at {str(red['headSha'])[:8]} {red.get('conclusion')}", "", ""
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


def cutting(store: Any) -> str:
    """The cut on a release branch that has no tag yet ('' when none); only the branch path waits for it."""
    rows = [r for r in rc.open_requests(store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)) if r["state"] == rc.CUTTING] if store is not None else []
    return f"the cut of {rows[0].get('version')} requested at {rows[0].get('at')} has no tag yet" if rows else ""


def branch_failed(store: Any) -> str:
    """The newest cut on a release branch that failed and was not acknowledged since ('' when none, and when it is asked for once more)."""
    data = (store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}) if store is not None else {}
    if rc.asked_again(data):
        return ""
    rows = data.get("requests") or []
    newest: dict[str, Any] = next((r for r in rows if r.get("state")), {})
    if newest.get("state") != rc.FAILED:
        return ""
    acked = acked_at(store, rc_follow.ALARM)
    if acked is not None and acked >= float(newest.get("ended") or 0):
        return ""
    return f"the build {newest.get('version')} was not published ({newest.get('why')}): sm alarm ack {rc_follow.ALARM}"


def main_tip(gh: Any, repo: str) -> str:
    data, _ = gh.try_json(["api", f"repos/{repo}/commits/main"])
    return str(data.get("sha") or "") if isinstance(data, dict) else ""


def gather(gh: Any, store: Any, repo: str, workflow: str, pinned: Any, load: float, path: str = "main", bar: float = 0.0) -> Facts:
    f = Facts(load=load, bar=bar)
    held_here(f, store, path)
    if f.busy() or f.frozen or f.drive or f.previous:
        return f  # a rule that needs no GitHub already decides
    f.red, f.sha, f.no_green = read_main(gh, repo, workflow, pinned)
    if isinstance(pinned, dict) and pinned.get("sonar"):  # Core signs nothing on such a base, and the job tells it long before the run ends
        f.red = f.red or str(pinned["sonar"])
    if path == "branch" and not f.red and not f.no_green.startswith(NO_RUNS):
        f.sha = main_tip(gh, repo)  # Core's cut finds the tested base at or before it; main's running lanes hold nothing
        f.no_green = "" if f.sha else f"{NO_RUNS}its tip gave no answer)"
    if not f.red and f.sha:
        since_last_tag(f, gh, repo, store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) if store is not None else None)
        if path == "branch" and f.tags and not f.unreadable:
            number(f, gh, repo)
    elif f.no_green.startswith(NO_RUNS):
        f.unreadable = f.no_green
    return f


def number(f: Facts, gh: Any, repo: str) -> None:
    """The next candidate as Core would number it: X.Y.ZrcN, or a plain X.Y.Z when RELEASE_CHANNELS names beta. Only on the
    branch path: a plain number on the older path would be a release cut from main, and the timer never makes one."""
    plain, why = rc.plain_numbers(gh, repo)
    if why:
        f.unreadable = f"how Core numbers a candidate ({why})"
        return
    f.version, f.no_number = rc.next_version(gh, repo, f.tags, plain)


def cuttable(version: Any, path: str) -> bool:
    """Whether the timer may start a drive of VERSION on PATH: a candidate, never a release."""
    return isinstance(version, str) and (rc.is_rc(version) or (path == "branch" and rc.FINAL.fullmatch(version) is not None))


def held_here(f: Facts, store: Any, path: str) -> None:
    """What this machine knows holds the cut: a freeze, a drive, a build before it."""
    f.frozen, f.drive, f.previous = local_state(store)
    if path == "branch":  # an RC of the old path that stopped or failed holds nothing: this cut has a branch of its own
        f.drive, f.previous = f.drive or cutting(store), branch_failed(store)
    elif f.previous and not f.busy() and not f.frozen and not f.drive:
        f.previous = previous_open(f.previous)


def since_last_tag(f: Facts, gh: Any, repo: str, requests: Any = None) -> None:
    """The tags and what was merged since the last version that is out, or what of it could not be read. A tag whose Publish
    failed is no such version (v0.9.99rc35, 23 Dec 2026: "nothing new since" a build nobody ever got); one that a request of
    REQUESTS brought out is, also after a person withdrew it, and so is one still on its way, whoever cut it: its Publish runs."""
    f.tags, why = rc.tags(gh, repo)
    if why or not f.tags:
        f.unreadable = f"the tags ({why or 'none'})"
        return
    out, why = rc.out_now(gh, repo, requests)
    if why:
        f.unreadable = f"the published versions ({why})"
        return
    versions = sorted((t for t in f.tags if re.fullmatch(rc.RC.pattern + "|" + rc.FINAL.pattern, t)), key=lambda t: rc.key(t.removeprefix("v")), reverse=True)
    f.since = next((t for t in versions if t in out), "")
    for tag in versions[:versions.index(f.since)] if f.since else []:  # one that somebody cut in Core's own workflow has no request here
        runs, why = gh.api(f"actions/workflows/{rc_branch.PUBLISH.rpartition('/')[2]}/runs", {"branch": tag, "event": "push", "per_page": 5})
        rows = runs.get("workflow_runs") if isinstance(runs, dict) else None
        if not isinstance(rows, list):
            f.unreadable = f"the Publish run of {tag} ({why or 'no answer'})"
            return
        if any(isinstance(r, dict) and r.get("status") != "completed" for r in rows):
            f.since = tag  # on its way out
            break
    f.never_out = versions[:versions.index(f.since)] if f.since else []
    if not f.since:
        f.unreadable = "the last tag"
        return
    cmp, why = gh.try_json(["api", f"repos/{repo}/compare/{f.since}...{f.sha}"])
    if not isinstance(cmp, dict) or not isinstance(cmp.get("commits"), list):
        f.unreadable = f"the commits since {f.since} ({why or 'no answer'})"
        return
    f.subjects = [str((c.get("commit") or {}).get("message") or "").splitlines()[0] for c in cmp["commits"] if isinstance(c, dict)]
    total = cmp.get("total_commits")
    f.cutoff = type(total) is int and total > len(cmp["commits"])


# ----------------------------------------------------------------------------- one slot
def hours_of(rt: Any) -> str:
    return str(rt.settings.get("rc_timer_hours") or HOURS)


def path_of(rt: Any) -> str:
    return str(rt.settings.get("rc_path") or "main")


def load_bar(rt: Any) -> float:
    """The load at or above which the timer starts no cut (0: none): the run lock's start bar for the drive, whose full
    gates run here; nothing for a cut on a release branch, which GitHub's runners do."""
    return 0.0 if path_of(rt) == "branch" else lock.start_bar(rt.settings)


def load_now(rt: Any) -> float:
    """The load a cut by hand is measured by. Tests replace this."""
    return start_load(rt.settings, rt.providers.commands)


def slot_of(now: float, hours: str = HOURS) -> str | None:
    """The 15-minute slot of NOW in Berlin as 'YYYY-MM-DD HH:MM', or None outside HOURS. The hour that the end of summer
    time repeats is marked ' CET' the second time, so each of its slots has its own name."""
    local = datetime.fromtimestamp(now, TZ)
    first, last = parse_hours(hours)
    if not (first <= local.hour < last if first < last else local.hour >= first or local.hour < last):
        return None
    mark = local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")
    return f"{mark} CET" if local.fold else mark


def row_max_age(hours: str, written: float, now: float) -> float:
    """How old the state row WRITTEN may be at NOW: the closed hours (no slots; an hour longer or shorter over a
    daylight-saving switch) and one hour."""
    first, last = parse_hours(hours)
    closed = (first - last) % 24 * 3600
    offsets = [datetime.fromtimestamp(at, TZ).utcoffset() or timedelta() for at in (written, now)]
    return 3600 + (closed + (offsets[0] - offsets[1]).total_seconds() if closed else 0)


def evaluate(rt: Any, now: float, pinned: Any, workflow: str, load: float | None = None) -> Decision:
    from steuermaschine.github import Gh

    from .release_lib.binding import core_repo

    mode = str(rt.settings.get("rc_timer") or "shadow")
    stamp = datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d %H:%M")
    facts = Facts()
    if mode != "off":
        current, bar = load_now(rt) if load is None else load, load_bar(rt)
        holder = drive_running(now)
        if holder:
            facts = Facts(load=current, bar=bar, drive=holder)
        else:
            gh = Gh(rt.providers.commands, repo=core_repo(), timeout=20.0, clock=rt.providers.clock)
            facts = gather(gh, rt.providers.store, core_repo(), workflow, pinned, current, path_of(rt), bar)
    action, reason, version, sha = decide(mode, facts)
    due = action == "would-cut"
    text = ""
    if mode == "live" and action == "would-cut":
        held = backoff(rt.providers.store, version)
        if held:
            action, reason = "skipped", held
        else:
            text = "" if facts.cutoff else safe_intro(intro(facts.subjects))
    return Decision(mode=mode, action=action, reason=reason, version=version, sha=sha, at=stamp, slot=slot_of(now, hours_of(rt)) or "",
                    hours=hours_of(rt), intro=text, due=due, path=path_of(rt), busy=bool(facts.busy()), waits_main=action == "skipped" and facts.waits_main())


# ----------------------------------------------------------------------------- the live drive (lock, start, settle)
def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True) + "\n")
    tmp.replace(path)


def read_lock(now: float) -> dict[str, Any] | None:
    """The drive lock: None when there is none, {} when it cannot be read or is malformed, else its fields."""
    path = statedir.path(DRIVE_LOCK)
    if not path.exists():
        return None
    data = read_json(path)
    if not isinstance(data, dict):
        return {}
    pid, at, version = data.get("pid"), data.get("at"), data.get("version")
    if type(pid) is not int or pid < 0 or not isinstance(at, int | float) or isinstance(at, bool) or at > now + 60:
        return {}
    if not cuttable(version, str(data.get("path") or "main")):
        return {}
    if not isinstance(data.get("started", ""), str) or type(data.get("retries", 0)) is not int:
        return {}
    return data


def exit_code() -> str:
    try:
        return statedir.path(DRIVE_EXIT).read_text().strip()
    except OSError:
        return ""


def pid_file() -> int:
    """The pid the drive's wrapper wrote itself (its first act), 0 when none: a tick that died after the spawn still knows it."""
    try:
        return int(statedir.path(DRIVE_PID).read_text().strip())
    except (OSError, ValueError):
        return 0


def alive(pid: int) -> bool:
    """True while PID runs; a finished child of this process is reaped first (else it stays a zombie). Tests replace this."""
    from steuermaschine import background

    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return background.alive(pid)
    return done == 0


def proc_start(pid: int) -> str:
    """The start time of process PID as `ps` prints it ('' when it cannot be read): a reused pid has another. Tests replace this."""
    try:
        done = runtime().providers.commands.run(["ps", "-o", "lstart=", "-p", str(pid)], timeout=10)
    except Exception:  # unknown start time: the pid alone decides
        return ""
    return str(done.out or "").strip() if not done.rc else ""


def stop(pid: int, sig: int) -> None:
    """Signal the drive's whole process group (it runs in a session of its own). Tests replace this."""
    with contextlib.suppress(OSError):
        os.killpg(pid, sig)


def when(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, TZ).strftime("%m-%d %H:%M")


def lock_state(now: float) -> tuple[str, dict[str, Any], str]:
    """(kind, lock, text) of the drive lock. kind: none | bad (text: why) | running, stuck (text: who holds it) |
    ended (text: the exit code, or 'unknown (why)')."""
    lock = read_lock(now)
    if lock is None:
        return "none", {}, ""
    if not lock:
        return "bad", {}, f"the build timer's drive lock {DRIVE_LOCK} cannot be read or is malformed"
    code = exit_code()
    if code:
        return "ended", lock, code
    version, pid = lock["version"], lock["pid"] or pid_file()
    if not pid:
        if now - lock["at"] < STARTING_SECONDS:
            return "running", lock, f"the build timer's drive of {version} is starting"
        return "ended", lock, "unknown (it never recorded its pid)"
    if not alive(pid):
        return "ended", lock, "unknown (it ended without writing its exit code)"
    started = str(lock.get("started") or "")
    current = proc_start(pid) if started else ""
    if started and current and current != started:
        return "ended", lock, f"unknown (pid {pid} now belongs to another process)"
    holder = f"the build timer's drive of {version} runs (pid {pid} since {when(lock['at'])})"
    if now - lock["at"] > DRIVE_MAX_SECONDS:
        return "stuck", lock, f"{holder}, longer than {DRIVE_MAX_SECONDS // 3600} h"
    return "running", lock, holder


def drive_running(now: float) -> str:
    """Who holds the timer's drive lock ('' when none, or when the drive it names has ended). Read only."""
    kind, _, text = lock_state(now)
    if kind == "bad":
        return f"{text} (fails closed)"
    return text if kind in ("running", "stuck") else ""


def acked_at(store: Any, key: str) -> float | None:
    acks = (store.load("alarms", "acks") or {}) if store is not None else {}
    at = acks.get(key) if isinstance(acks, dict) else None
    return float(at) if isinstance(at, int | float) and not isinstance(at, bool) else None


def unack(store: Any, key: str) -> None:
    """A new failure after an ack: the ack goes, so the ALERT is pushed again and the backoff holds again."""
    if store is None or acked_at(store, key) is None:
        return
    with store.lock("alarms.acks"):
        data = store.load("alarms", "acks") or {}
        data.pop(key, None)
        store.save("alarms", "acks", data)


def backoff(store: Any, version: str) -> str:
    """Why the timer starts no new drive of VERSION ('' when it may): a drive of it failed and the ALERT was not
    acknowledged since."""
    failed = (read_json(statedir.path(DRIVE_STATE)) or {}).get("failed")
    if not isinstance(failed, dict) or failed.get("version") != version:
        return ""
    at = float(failed["at"]) if type(failed.get("at")) in (int, float) else 0.0
    acked = acked_at(store, FAILED_ALARM)
    if acked is not None and acked >= at:
        return ""
    return (f"the build timer's drive of {version} failed ({failed.get('outcome')}) at {when(at)}: no new drive of it until "
            f"sm alarm ack {FAILED_ALARM}")


def failure(store: Any, ds: dict[str, Any], version: str, sha: str, outcome: str, now: float) -> dict[str, Any]:
    """Record a failed drive (backoff) and push the ALERT again; the new drive state."""
    from .queue_lib import wire

    unack(store, FAILED_ALARM)
    wire.raise_alarm(FAILED_ALARM, "ALERT", f"BUILD TIMER DRIVE FAILED: sm release drive {version} {outcome}; see {DRIVE_LOG}; sm why {version}; "
                     f"no new drive of {version} until sm alarm ack {FAILED_ALARM}")
    return {**ds, "retry": None, "failed": {"version": version, "sha": sha, "at": int(now), "outcome": outcome}}


def remove_lock() -> None:
    for name in (DRIVE_LOCK, DRIVE_EXIT, DRIVE_PID):
        statedir.path(name).unlink(missing_ok=True)


def settle(store: Any, now: float, log: Any, note: Any) -> str:
    """Every tick: '' when no drive of the timer runs (an ended one recorded and its lock removed), else who holds the
    lock. Exit 0 clears the ALERTs and the backoff; exit 75 runs the same drive again at the next slot, at most RETRIES
    times; anything else, or a stopped drive, raises the ALERT rc-timer-drive-failed and backs off. A lock that cannot be
    read is removed with the ALERT rc-timer-drive-stuck; a drive past DRIVE_MAX_SECONDS is stopped (SIGTERM, then SIGKILL)
    with the same ALERT."""
    from .queue_lib import overrides, wire

    kind, lock, text = lock_state(now)
    if kind == "none":
        return ""
    if kind == "running":
        return text
    if kind == "bad":
        remove_lock()
        line = f"rc timer (live): {text}: removed (the release's own locks still stop a second cut)"
        log(line)
        note(line)
        overrides.auto_audit("rc-timer-drive-end", outcome="malformed lock removed")
        wire.raise_alarm(STUCK_ALARM, "ALERT", f"BUILD TIMER DRIVE STUCK: {text}; removed it; see {DRIVE_LOG}; sm release rc-timer")
        return ""
    pid = int(lock["pid"] or pid_file())
    if kind == "stuck":
        stopped = bool(lock.get("stopped"))
        stop(pid, signal.SIGKILL if stopped else signal.SIGTERM)
        if not stopped:
            write_json(statedir.path(DRIVE_LOCK), {**lock, "pid": pid, "stopped": int(now)})
            line = f"rc timer (live): {text}: stopped (SIGTERM)"
            log(line)
            note(line)
            overrides.auto_audit("rc-timer-drive-stuck", version=lock["version"], pid=pid, outcome="SIGTERM")
            wire.raise_alarm(STUCK_ALARM, "ALERT", f"BUILD TIMER DRIVE STUCK: {text}; stopped it; see {DRIVE_LOG}; sm why {lock['version']}")
        return text
    version, sha = str(lock["version"]), str(lock.get("sha") or "")
    stopped = bool(lock.get("stopped"))
    hours = int((now - lock["at"]) / 3600)
    outcome = f"stopped after {hours} h (over the {DRIVE_MAX_SECONDS // 3600} h limit)" if stopped else ("" if text == "0" else f"exit {text}")
    remove_lock()
    asked = lock.get("path") == "branch"  # that drive only asks Core for the cut; `tell` says how the cut ended
    line = (f"rc timer (live): Core was asked for the cut of {version} (pid {pid}); how it ends follows here" if asked and not outcome else
            f"rc timer (live): the drive of {version} (pid {pid}) " + (f"failed: {outcome}" if outcome else "ended with exit 0"))
    overrides.auto_audit("rc-timer-drive-end", version=version, pid=pid, outcome=outcome or "exit 0")
    ds = read_json(statedir.path(DRIVE_STATE))
    ds = ds if isinstance(ds, dict) else {}
    retries = int(lock.get("retries") or 0)
    if not outcome:
        ds = {}
        wire.clear_alarm(FAILED_ALARM)
        wire.clear_alarm(STUCK_ALARM)
    elif text == "75" and not stopped and retries < RETRIES:
        ds = {**ds, "retry": {"version": version, "sha": sha, "intro": str(lock.get("intro") or ""), "count": retries + 1}}
        line = f"rc timer (live): the drive of {version} (pid {pid}) ended with exit 75 (a fact is not true yet): it runs again at the next slot ({retries + 1}/{RETRIES})"
    else:
        if text == "75" and not stopped:
            outcome = f"exit 75 after {RETRIES} re-runs"
        ds = failure(store, ds, version, sha, outcome, now)
    write_json(statedir.path(DRIVE_STATE), ds)
    log(line)
    note(line)
    return ""


def tell(store: Any, now: float, log: Any, note: Any) -> None:
    """Every tick: how each cut on a release branch ended, once, with the reason of a failed one (its follower runs on its own and
    writes only its own log); and the ALERT rc-not-asked-again while a cut that GitHub ended waits longer than ASK_SECONDS."""
    from .queue_lib import wire

    data = (store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}) if store is not None else {}
    rows = [r for r in data.get("requests") or [] if isinstance(r, dict) and r.get("ended") and r.get("told") is False]
    if rows:
        with store.lock(rc.REQUEST_KIND):  # marked first: a line is written once, also when this tick dies
            fresh = store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}
            for row in fresh.get("requests") or []:
                if any((row.get("at"), row.get("version"), row.get("ended")) == (r.get("at"), r.get("version"), r["ended"]) for r in rows):
                    row["told"] = True
            store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, fresh)
    for row in reversed(rows):
        version, why = row.get("version"), row.get("why")
        line = "rc timer: " + {rc.FAILED: f"the cut of {version} FAILED: {why}", rc.NOTHING: f"{version} was not cut: {why}"}.get(str(row.get("state")), f"{version} is published")
        log(line)
        if row.get("state") == rc.FAILED:
            note(line)
    waiting = rc.asked_again(data)
    if waiting and now - float(waiting["ended"]) > ASK_SECONDS:
        last = (read_json(statedir.path(STATE_FILE)) or {}).get("line")
        wire.raise_alarm(NOT_ASKED_ALARM, "ALERT", f"BUILD NOT ASKED FOR AGAIN: v{waiting.get('version')}: {waiting.get('why')}, but not within {ASK_SECONDS // 60} min "
                         f"(its last slot: {last or 'none'}); sm release rc-timer, then sm release build")
    else:
        wire.clear_alarm(NOT_ASKED_ALARM)


def safe_intro(text: str) -> str:
    """An intro the drive's option parser reads as a value, never as an option."""
    return f"Changes: {text}" if text.startswith("-") else text


def drive_argv(version: str, text: str, path: str = "main") -> list[str]:
    """`sm release drive VERSION [--intro TEXT]`, or `sm release build` on the branch path (Core numbers it), by this program's own interpreter, wrapped so that the wrapper first
    writes its pid to the pid file and at the end the exit code to the exit file. No intro: the drive drafts its own."""
    if not cuttable(version, path):
        raise ValueError(f"the build timer never cuts a release: {version} on the path {path}")
    command = ["build"] if path == "branch" else ["drive", version, *(["--intro", text] if text else [])]
    argv = [sys.executable, "-m", "steuermaschine.app", "release", *command]
    return ["/bin/sh", "-c", 'p=$0; e=$1; shift; echo $$ > "$p"; "$@"; echo $? > "$e"', str(statedir.path(DRIVE_PID)),
            str(statedir.path(DRIVE_EXIT)), *argv]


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


def cut(store: Any, decision: Decision, now: float, retries: int = 0) -> Decision:
    """Live: start the one drive of DECISION under the lock (RETRIES: the exit-75 re-runs before it); the decision as it
    turned out. A drive that cannot start is a failure (ALERT, backoff)."""
    from .queue_lib import overrides

    base = decision.model_dump()
    lock = {"pid": 0, "version": decision.version, "sha": decision.sha, "at": int(now), "intro": decision.intro, "retries": retries, "path": decision.path}
    if not take_lock(lock):
        return Decision(**{**base, "action": "skipped", "reason": f"the build timer's drive lock {DRIVE_LOCK} is held"})
    for name in (DRIVE_EXIT, DRIVE_PID):
        statedir.path(name).unlink(missing_ok=True)
    ds = read_json(statedir.path(DRIVE_STATE))
    ds = {**(ds if isinstance(ds, dict) else {}), "retry": None}
    try:
        pid = spawn(drive_argv(decision.version, decision.intro, decision.path), statedir.path(DRIVE_LOG))
    except OSError as error:
        remove_lock()
        outcome = f"could not start: {error!r}"
        write_json(statedir.path(DRIVE_STATE), failure(store, ds, decision.version, decision.sha, outcome, now))
        overrides.auto_audit("rc-timer-cut", version=decision.version, green_sha=decision.sha, pid=0, intro=decision.intro, outcome=outcome)
        return Decision(**{**base, "action": "cut-failed", "reason": outcome})
    write_json(statedir.path(DRIVE_LOCK), {**lock, "pid": pid, "started": proc_start(pid)})
    write_json(statedir.path(DRIVE_STATE), ds)
    overrides.auto_audit("rc-timer-cut", version=decision.version, green_sha=decision.sha, pid=pid, intro=decision.intro, retries=retries,
                         outcome="started")
    return Decision(**{**base, "action": "cut", "pid": pid})


def rerun(rt: Any, retry: dict[str, Any], now: float, load: float | None = None, pinned: Any = None) -> Decision:
    """Live, after exit 75: the same drive again, unless the load, a freeze, a release running, red Sonar ratings of main
    (PINNED; Core signs nothing on such a base) or another failed RC stops it (its own unfinished receipt does not: that is what the re-run resumes)."""
    version, count = str(retry.get("version") or ""), int(retry.get("count") or 0)
    stamp = datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d %H:%M")
    decision = Decision(mode="live", action="skipped", reason="", version=version, sha=str(retry.get("sha") or ""), at=stamp,
                        slot=slot_of(now, hours_of(rt)) or "", hours=hours_of(rt), intro=str(retry.get("intro") or ""), due=True)
    decision.path = path_of(rt)
    busy = Facts(load=load_now(rt) if load is None else load, bar=load_bar(rt)).busy()
    frozen, drive, previous = local_state(rt.providers.store)
    if decision.path == "branch":
        drive, previous = drive or cutting(rt.providers.store), branch_failed(rt.providers.store)
    held = busy or (frozen and f"merge freeze or a cut between freeze and tag: {frozen}") or drive or drive_running(now)
    if not held and isinstance(pinned, dict) and pinned.get("sonar"):
        held = f"main is red: {pinned['sonar']}"
    if not held and previous and not (version in previous and "unfinished" in previous):
        held = previous_open(previous)
    if held:
        return Decision(**{**decision.model_dump(), "reason": f"the re-run of {version} after exit 75 waits: {held}", "busy": bool(busy)})
    decision = Decision(**{**decision.model_dump(), "reason": f"re-run after exit 75 ({count}/{RETRIES})"})
    return cut(rt.providers.store, decision, now, retries=count)


def slot(rt: Any, now: float, pinned: Any, workflow: str, log: Any, note: Any) -> Decision | None:
    """The tick's call: every tick it settles a drive the timer started (live); at most once per slot inside
    rc_timer_hours (again every LOAD_RETRY_SECONDS while only the load holds it) it decides, starts the drive (or its re-run after exit 75) in live mode, logs, writes the state row
    and notes a change."""
    store = rt.providers.store
    settle(store, now, log, note)
    try:
        tell(store, now, log, note)
    except (OSError, Busy) as error:
        log(f"rc timer: how the last cut ended could not be written down ({error!r}); the next tick looks again")
    try:
        if rc_follow.resume(store):
            log("rc follow: started again for an open build")
    except OSError as error:
        log(f"rc follow did not start: {error!r}")
    if path_of(rt) == "branch":
        try:
            for line in rc_follow.unasked_tags(rt):
                log(line)
        except Exception as error:  # noqa: BLE001 - a failed look is repeated at the next tick, the timer goes on
            log(f"rc follow: the candidate tags could not be compared ({error!r})")
    mark = slot_of(now, hours_of(rt))
    path = statedir.path(STATE_FILE)
    row = read_json(path)
    seen = isinstance(row, dict) and row.get("slot") == mark
    if mark is None or (seen and not row.get("waits_main") and not (row.get("busy") and now - float(row.get("written") or 0) >= LOAD_RETRY_SECONDS)):
        return None
    mode = str(rt.settings.get("rc_timer") or "shadow")
    retry = (read_json(statedir.path(DRIVE_STATE)) or {}).get("retry") if mode == "live" else None
    if isinstance(retry, dict) and cuttable(retry.get("version"), path_of(rt)):
        decision = rerun(rt, retry, now, pinned=pinned)
    else:
        decision = evaluate(rt, now, pinned, workflow)
        if decision.mode == "live" and decision.action == "would-cut":
            decision = cut(store, decision, now)
    quiet = (decision.busy and bool((row or {}).get("busy"))) or (decision.waits_main and (row or {}).get("line") == decision.line())  # still the same: one line per slot, no new note
    if not (quiet and seen):
        log(f"rc timer ({decision.mode}): {decision.line()}")
    changed = not quiet and (row or {}).get("line") != decision.line()
    if decision.action in ("cut", "cut-failed") or (changed and decision.action in ("would-cut", "skipped")):
        note(f"rc timer ({decision.mode}): {decision.line()}")
    # since when it would cut this very commit: the stall predicate rc-due (queue_lib/stall_wake.py) reads it
    same = isinstance(row, dict) and row.get("action") == "would-cut" and row.get("sha") == decision.sha and row.get("since")
    since = (int(row["since"]) if same else int(now)) if decision.action == "would-cut" else 0
    # since when the rules would cut at all (any commit; live: also when its cut could not start): the stall rc-due
    was_due = int(row.get("due_since") or 0) if isinstance(row, dict) else 0
    due_since = (was_due or int(now)) if decision.due else 0
    write_json(path, {**decision.model_dump(), "line": decision.line(), "written": int(now), "since": since, "due_since": due_since})
    return decision


# ----------------------------------------------------------------------------- the daemon's mode against the setting
MODE_ALARM = "rc-timer-mode-mismatch"
MODES = ("off", "shadow", "live")


def configured_mode() -> str:
    """The rc_timer setting as the files and the environment say NOW ('' when they cannot be read): the daemon keeps
    the settings it started with, so a changed file is only seen by a fresh read."""
    from steuermaschine import config

    value = config.prefixed("SM_HEINZEL__").get("rc_timer")  # the environment layer wins over the files, as in the stack
    if not value:
        try:
            project = config.load()
        except config.ConfigError:
            return ""
        value = str(((project.raw_settings.get("heinzel") if project else None) or {}).get("rc_timer") or "shadow")
    return value if value in MODES else ""


def mode_mismatch(configured: str, running: str, row: Any) -> str:
    """Why the daemon must restart ('' when not): the setting CONFIGURED differs from the mode the queue log last
    printed (the state row's mode, written by the daemon) and from the mode the daemon RUNNING holds. Pure."""
    printed = str(row.get("mode") or "") if isinstance(row, dict) else ""
    if not configured or configured == running or (printed and printed == configured):
        return ""
    at = f" at {row.get('at')}" if isinstance(row, dict) and row.get("at") else ""
    shown = f"its log last printed `rc timer ({printed})`{at}" if printed else f"it runs `rc timer ({running})`"
    return (f"BUILD TIMER MODE MISMATCH: the setting rc_timer is {configured}, but the queue daemon runs {running} ({shown}): "
            f"restart the queue daemon; the switch is done when the queue log prints `rc timer ({configured})`")


def check_mode(rt: Any, configured: str | None = None) -> str:
    """Every tick: raise or clear the ALERT rc-timer-mode-mismatch; its text ('' when the modes agree)."""
    from .queue_lib import wire

    running = str(rt.settings.get("rc_timer") or "shadow")
    text = mode_mismatch(configured_mode() if configured is None else configured, running, read_json(statedir.path(STATE_FILE)))
    if text:
        wire.raise_alarm(MODE_ALARM, "ALERT", text)
    else:
        wire.clear_alarm(MODE_ALARM)
    return text


@native("release rc-timer", writes=False, help=H(
    "What the build timer would do right now: would it cut a Core build, or why not (this command never cuts).",
    "Use when you want to see why the build timer logged `skipped` or `would cut`, or to check its rules against today's main.",
    "nothing (read-only: Core's runs, tags and compare on GitHub, the release files and the load); it never dispatches a build.",
    "sm release rc-timer", "sm release build (the owner's manual request); the queue log holds the timer's line of every slot",
    "The queue tick decides every 15 minutes, in the queue log and the state row rc-timer.json.\n"
    "Setting rc_timer_hours: the hours with slots, OPEN-CLOSE in Europe/Berlin; default 0-24 (round the clock), 7-23 pauses at night.\n"
    "Setting rc_timer: off | shadow (default) | live; live: the tick starts one detached `sm release drive X.Y.ZrcN --intro ...`\n"
    "under the lock rc-timer-drive.lock when it would cut; exit 75 re-runs it (at most 4 times); a failed drive raises the ALERT\n"
    "rc-timer-drive-failed and no new drive of that version starts until it is acknowledged; a stuck one rc-timer-drive-stuck.\n"
    "Setting rc_path: main (default; that drive) or branch: the tick starts `sm release build`, Core cuts on release/vX.Y.ZrcN, main stays open.\n"
    "Skips: a load at or above lock_start_load (at most 40; rc_path main only, decided again every 3 minutes),\n"
    "a merge freeze or a cut between freeze and tag, a release drive running, an unresolved failed build, red main,\n"
    "no commit green including the macOS lane, nothing user-facing (feat, fix, perf) since the last tag, or the timer's own\n"
    "drive still running. Never finals."))
def rc_timer_cmd() -> Decision:
    from .queue import _queue  # the queue module bound to the configured records and state, as `sm queue` builds it

    rt = runtime()
    module = _queue()
    from .queue_lib import sonar_main

    pinned = {**(module.load().get("main_failure") or {}), "sonar": sonar_main.red(module)}
    workflow = module.ci_workflow()
    return evaluate(rt, time.time(), pinned, workflow)
