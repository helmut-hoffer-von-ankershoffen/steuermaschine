"""`sm daemon tick` and `sm daemon install`: one service per Mac, the same on every Mac.

Every tick (launchd, every 5 minutes): run the release follower (the setting `daemon_follow_command`), pull the
management checkout (`git pull --ff-only`, never a stash, reset or force; a pull that cannot fast-forward writes one
`sm note` until it can again), then the sync of the tracker, pull and push, and the renewal of its export (`tasks_lib/export.py`), on the driver the
tracker mirror (setting `daemon_tracker_followers`: compare, copy to followers, ALARM when a follower holds beads the driver lacks), then the loops of the setting `daemon_loops` (`train`), where `config/hosts.toml` says so:
the release follower on the Mac with the role `release-test`, without such a Mac on the driver. The merge queue keeps its own loop (`sm daemon queue`), which idles on a Mac that
does not drive.
"""

from __future__ import annotations

import os
import plistlib
import shutil
from pathlib import Path
from typing import Any, cast

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import call, native, runtime

from . import driver
from .coord_lib import journal

PULL_KIND, PULL_KEY = "heinzel.daemon", "pull"
LOOPS = ("train", "backfill")
TRACKER_KIND, TRACKER_KEY = "heinzel.daemon", "tracker-mirror"


class DaemonSettings(BaseModel):
    """Settings of `sm daemon tick` (mixin of the plugin's settings table)."""

    daemon_follow_command: list[str] = Field(default=[], description="The release follower each tick runs first, as argv "
                                                                     "(e.g. python3 .../bin/release_ci.py follow); empty: none.")
    daemon_loops: list[str] = Field(default=[], description="The writing loops of each tick: `train` (runs on the release-test Mac, else on the driver), `backfill` (the driver). Empty: none "
                                                            "(their own launchd jobs run them).")
    daemon_tracker_followers: list[str] = Field(default=[], description="ssh aliases of the Macs whose bead tracker the driver keeps in step each tick "
                                                                        "(compare, copy `.beads`; ALARM when a follower holds beads the driver lacks). Empty: off. Name no personal laptop.")
    daemon_label: str = Field(default="sm.daemon", description="The launchd label `sm daemon install` writes and loads.")
    daemon_interval_seconds: int = Field(default=300, ge=60, description="Seconds between two ticks of the installed service.")


class DaemonTick(Model):
    follow: str = Field(default="", description="The follower's result: `ok`, `exit N`, or empty when none is set.")
    pull: str = Field(default="", description="`ok`, `not a fast-forward`, `failed: ...`, or empty without a management checkout.")
    driver: str = ""
    drives: bool = True
    loops: dict[str, int] = Field(default={}, description="Each loop run on this tick and its exit code.")
    tracker: dict[str, str] = Field(default={}, description="The tracker: `push` (ok or alarm), and on the driver each follower: ok, copied, waiting (its writes are on their way) or alarm.")
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


def _settings() -> dict[str, Any]:
    values = runtime().settings
    values = values.of("heinzel") if hasattr(values, "of") else values
    return values if isinstance(values, dict) else dict(values)


def pull(records: Path) -> str:
    """`git pull --ff-only` of the management checkout; one note per new failure, cleared when it pulls again."""
    rt = runtime()
    done = rt.providers.commands.run(["git", "-C", str(records), "pull", "--ff-only", "--quiet"], timeout=120)
    if done.rc == 0:
        rt.providers.store.save(PULL_KIND, PULL_KEY, {})
        return "ok"
    said = ((done.err or done.out).strip().splitlines() or [f"exit {done.rc}"])[-1][:160]
    why = "not a fast-forward" if "fast-forward" in said.lower() or "diverg" in said.lower() else f"failed: {said}"
    if (rt.providers.store.load(PULL_KIND, PULL_KEY) or {}).get("why") != why:
        rt.providers.store.save(PULL_KIND, PULL_KEY, {"why": why})
        journal.note(f"sm daemon: the management checkout {records} does not pull: {why}; it is left as it is")
    return why


@native("daemon tick", writes=True, tick=True, help=H(
    "One tick of this Mac's service: the release follower, the management checkout's pull, and the writing loops of this Mac.",
    "Use for the launchd job `sm daemon install` writes (every 5 minutes); by hand for one tick.",
    "runs the follower command (installs a new sm release), `git pull --ff-only` in the management checkout (a failed "
    "pull writes one `sm note`), and the loops of daemon_loops (`train`: makes an accepted Core release live, on the "
    "release-test Mac, else on the driver; `backfill`: `sm ci backfill --apply` on the driver); a pull and a push of the tracker when they are "
    "due, and a new export of it (tracker.json in the state directory); on the driver with `daemon_tracker_followers` "
    "set, a copy of the tracker's .beads to each follower that holds nothing the driver lacks (else an ALARM line and one `sm note`).",
    "sm daemon tick", "sm daemon install",
    "Every Mac runs the same service. Which Mac drives is `driver` in config/hosts.toml of the management checkout;\n"
    "the Mac with the role `release-test` follows releases (without one: the driver); another Mac says which Mac does."))
def daemon_tick() -> DaemonTick:
    s, rt = _settings(), runtime()
    out = DaemonTick()
    if follow := [str(word) for word in s.get("daemon_follow_command") or []]:
        done = rt.providers.commands.run(follow, timeout=900)
        out.follow = "ok" if done.rc == 0 else f"exit {done.rc}"
        out.lines.append(f"follow: {out.follow}")
    records = s.get("queue_records_dir")
    if records:
        out.pull = pull(Path(str(records)).expanduser())
        out.lines.append(f"pull {records}: {out.pull}")
    found = driver.current()
    out.driver, out.drives = found.driver, found.drives
    _sync(out, s)
    if found.drives and s.get("daemon_tracker_followers"):
        _tracker(out, s)
    if "backfill" in (s.get("daemon_loops") or []) and found.drives:  # idle VMs: the driver, whichever Mac follows releases
        _backfill(out)
    if not found.follows_releases:  # the follower is the only loop
        out.lines.append(found.follower_refusal())
        return out
    for loop in s.get("daemon_loops") or []:
        if loop not in LOOPS:
            out.lines.append(f"loop {loop}: unknown (known: {', '.join(LOOPS)})")
            continue
        if loop == "backfill":  # ran above, on the driver
            continue
        from . import train

        result = call(train.daemon_train.__sm_native__)
        out.loops[loop] = int(getattr(result, "exit", 0))
        out.lines += [f"loop {loop}: exit {out.loops[loop]}", *(f"  {line}" for line in result.render())]
    return out


def _backfill(out: DaemonTick) -> None:
    """`sm ci backfill --apply`; an error is the loop's exit 1 and a line, never the end of the tick."""
    from . import backfill

    try:
        result = call(cast(Any, backfill.ci_backfill).__sm_native__, apply=True)
    except Exception as error:  # the other loops of this tick still run
        out.loops["backfill"] = 1
        out.lines.append(f"loop backfill: exit 1: {error!r}"[:300])
        return
    out.loops["backfill"] = 0
    out.lines += ["loop backfill: exit 0", *(f"  {line}" for line in result.render())]


def plist(label: str, program: list[str], interval: int, log: Path) -> bytes:
    home = str(Path.home())
    env = {"PATH": f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": home}  # launchd's own PATH lacks gh and tart
    return plistlib.dumps({"Label": label, "ProgramArguments": program, "StartInterval": interval, "RunAtLoad": True, "EnvironmentVariables": env,
                           "StandardOutPath": str(log), "StandardErrorPath": str(log), "ProcessType": "Background"})


class Installed(Model):
    label: str
    plist: str
    program: list[str]
    loaded: bool = False
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


@native("daemon install", writes=True, help=H(
    "Install this Mac's service: one launchd agent that runs `sm daemon tick` every 5 minutes.",
    "Use when setting up a Mac, the same on every Mac; again after the label or interval changed.",
    "writes ~/Library/LaunchAgents/LABEL.plist (setting daemon_label) and loads it with launchctl in the user's session.",
    "sm daemon install --dry-run", "sm daemon tick",
    "It never removes another job: retire a job it replaces with `launchctl bootout gui/$(id -u)/LABEL` yourself."))
def daemon_install(dry_run: bool = typer.Option(False, "--dry-run", help="Print the plist; write and load nothing.")) -> Installed:
    s, rt = _settings(), runtime()
    label = str(s.get("daemon_label") or "sm.daemon")
    sm = shutil.which("sm") or str(Path.home() / ".local" / "bin" / "sm")
    program = [sm, "daemon", "tick"]
    path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    log = Path.home() / "Library" / "Logs" / f"{label}.log"
    body = plist(label, program, int(s.get("daemon_interval_seconds") or 300), log)
    found = Installed(label=label, plist=str(path), program=program)
    if dry_run:
        found.lines = [f"would write {path}:", *body.decode().splitlines()]
        return found
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    domain = f"gui/{os.getuid()}"
    rt.providers.commands.run(["launchctl", "bootout", f"{domain}/{label}"], timeout=30)  # a loaded older copy; absent is fine
    done = rt.providers.commands.run(["launchctl", "bootstrap", domain, str(path)], timeout=30)
    if done.rc:
        raise Refuse(f"launchctl bootstrap {domain} {path} failed: {(done.err or done.out).strip()[-200:]}", "sm daemon install --dry-run", code=1)
    found.loaded = True
    found.lines = [f"installed {path} ({label}: sm daemon tick every {int(s.get('daemon_interval_seconds') or 300)} s), loaded in {domain}"]
    return found


def _sync(out: DaemonTick, s: dict[str, Any]) -> None:
    """Every Mac: pull and push the tracker when that is due (the one place that does), renew the export that all reads use, and
    record the alarm when this Mac's writes do not reach the remote. A failure is one line, never the end of the tick."""
    from .alarm_lib import trackersync
    from .coord_lib.base import tracker_dir
    from .tasks_lib import export, sync

    rt = runtime()
    try:
        if not (tracker_dir(s) / ".beads").is_dir():
            return  # this Mac has no copy of the tracker
        tracker = sync.TrackerSync.of(rt)
        tracker.tick()
        if why := export.refresh(tracker):
            out.lines.append(f"tracker export not renewed: {why}"[:300])
        stuck = trackersync.record(rt, rt.providers.clock.now())
        out.tracker["push"] = "alarm" if stuck else "ok"
        if stuck:
            out.lines.append(f"ALARM    {stuck}")
    except Refuse:  # no tracker is configured
        return
    except Exception as error:  # the other loops of this tick still run
        out.lines.append(f"ALARM    tracker sync: {error!r}"[:300])


def _tracker(out: DaemonTick, s: dict[str, Any]) -> None:
    """The driver copies its tracker to each follower; the first line of a new alarm is one `sm note`, a recovery clears it."""
    from .coord_lib.base import child_env, tracker_dir
    from .tasks_lib import mirror

    rt = runtime()
    root = tracker_dir(s)
    env = {**child_env(s), "BEADS_DIR": str(root / ".beads")}
    try:
        results = mirror.Mirror(rt.providers.commands, root, env, [str(h) for h in s.get("daemon_tracker_followers") or []], rt.providers.clock.now()).run()
    except Exception as error:  # the tracker never ends the tick
        out.lines.append(f"ALARM    tracker mirror: {error!r}"[:300])
        return
    known = dict(rt.providers.store.load(TRACKER_KIND, TRACKER_KEY) or {})
    now: dict[str, str] = {}
    for name, (state, line) in results.items():
        out.tracker[name] = state
        if line:
            out.lines.append(line)
        if state == "alarm":
            now[name] = line
            if known.get(name) != line:
                journal.note(f"sm daemon: {line.strip()}")
    if now != known:
        rt.providers.store.save(TRACKER_KIND, TRACKER_KEY, now)
