"""Core's workflow "Release" and what follows a release: `sm release VERSION --dry-run` dispatches it and watches it, `sm
release status` reads its runs, and the release train's launchd tick only follows an accepted release on the Mini.

Core's `release-chain.yml` checks a cut and the tail; it refuses every real run (its Plan job: "hosted release writes
require the protected freeze and queue integration"), so a release is cut by the driver, `sm release drive VERSION`, and a
real `sm release VERSION` refuses before it dispatches anything. The Mini follows: when a release with an accepted `acceptance.json`
is Latest and the Mini is not proven on it yet, the tick runs the proof of `sm mini verify --minimum X` (read-only: the
Mini's own automatic updater installs the release) and then the iOS upload
(the command at path IOS, once the iOS builder has added it). The local step runner stays behind the hidden `--local` for one release.

Review unit of every command here: this file, `release.py` (the local fallback), `mini.py` (the follow step) and
`release_lib/binding.py` (repository and state paths).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import typer
from pydantic import Field

from steuermaschine.engine import Refuse
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import call, native, runtime

from .. import state as statedir
from . import mini, release_ios
from .go import world
from .release_lib import ios as ios_lib
from .release_lib import rc, rc_branch, stage
from .release_lib.binding import core_repo
from .release_lib.ios_acceptance import accepted_latest

WORKFLOW = "release-chain.yml"
EXACT = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
POLL = 30
FIND = 90  # seconds to find the run a dispatch created
IOS = "release ios"  # the iOS upload command; until it exists the follower reports the step as unavailable
IOS_ATTEMPTS = 3


def client() -> Gh:
    rt = runtime()
    return Gh(rt.providers.commands, repo=core_repo(), clock=rt.providers.clock)


def vkey(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


# ----------------------------------------------------------------------------- the chain's runs
class ChainJob(Model):
    name: str
    status: str
    conclusion: str = ""


class ChainRun(Model):
    """One run of Core's workflow "Release", as dispatched or read."""

    mode: str = Field("ci", description="ci: the workflow in GitHub Actions; local: the hidden fallback ran the local step runner.")
    version: str = ""
    dry_run: bool = False
    run_id: int | None = None
    url: str = ""
    title: str = ""
    status: str = ""
    conclusion: str = ""
    jobs: list[ChainJob] = []
    exit: int = 0
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


def job_line(job: dict[str, Any]) -> str:
    state = job.get("conclusion") or job.get("status") or "?"
    return f"{job.get('name', '?')}: {state}"


def read_run(gh: Gh, run_id: int) -> dict[str, Any]:
    data, why = gh.try_json(["run", "view", str(run_id), "-R", core_repo(), "--json", "databaseId,status,conclusion,displayTitle,url,jobs,event"])
    if not isinstance(data, dict):
        raise Refuse(f"cannot read the Release run {run_id}: {why}", f"gh run view {run_id} -R {core_repo()}", code=1)
    return data


def chain_model(data: dict[str, Any], lines: list[str], exit_code: int, version: str = "", dry: bool = False) -> ChainRun:
    jobs = [ChainJob(name=str(j.get("name", "")), status=str(j.get("status", "")), conclusion=str(j.get("conclusion") or "")) for j in data.get("jobs") or []]
    return ChainRun(version=version, dry_run=dry, run_id=data.get("databaseId"), url=str(data.get("url", "")), title=str(data.get("displayTitle", "")),
                    status=str(data.get("status", "")), conclusion=str(data.get("conclusion") or ""), jobs=jobs, exit=exit_code, lines=lines)


def dispatch(gh: Gh, version: str, intro: str, dry: bool) -> int:
    return start(gh, WORKFLOW, {"version": version, "intro": intro, "dry_run": str(dry).lower()})


def start(gh: Gh, workflow: str, inputs: dict[str, str], title: str = "") -> int:
    """Dispatch WORKFLOW on main and return the id of the run it created: the newest dispatch run since, with TITLE if given."""
    rt = runtime()
    before, _ = gh.try_json(["run", "list", "-R", core_repo(), "--workflow", workflow, "--event", "workflow_dispatch", "-L", "20", "--json", "databaseId"])
    seen = {r.get("databaseId") for r in before or [] if isinstance(r, dict)}
    args = ["workflow", "run", workflow, "-R", core_repo(), "--ref", "main", *(word for name, value in inputs.items() for word in ("-f", f"{name}={value}"))]
    done = gh.run(args, retry=False)
    if done.rc:
        raise Refuse(f"dispatching {workflow} failed: {gh.why(done)}", "sm release status", code=1)
    waited = 0
    while waited <= FIND:
        rows, _ = gh.try_json(["run", "list", "-R", core_repo(), "--workflow", workflow, "--event", "workflow_dispatch", "-L", "20", "--json", "databaseId,displayTitle"])
        fresh = [r for r in rows or [] if isinstance(r, dict) and r.get("databaseId") not in seen and title in ("", r.get("displayTitle"))]
        if fresh:
            return int(max(r["databaseId"] for r in fresh))
        rt.providers.clock.sleep(5)
        waited += 5
    raise Refuse(f"{workflow} was dispatched, but no new run appeared within {FIND} s; nothing is guessed", "sm release status", code=1)


def watch(gh: Gh, run_id: int, minutes: int) -> tuple[dict[str, Any], list[str]]:
    """Poll the run until it completes or `minutes` pass; every job change is shown once."""
    rt = runtime()
    lines: list[str] = []
    shown: dict[str, str] = {}
    waited = 0
    while True:
        data = read_run(gh, run_id)
        for job in data.get("jobs") or []:
            line = job_line(job)
            if shown.get(str(job.get("name"))) != line:
                shown[str(job.get("name"))] = line
                rt.say(line)
                lines.append(line)
        if data.get("status") == "completed" or waited >= minutes * 60:
            return data, lines
        rt.providers.clock.sleep(POLL)
        waited += POLL


@native("release run", writes=True, help=H(
    "Check the cut of one Core version in GitHub Actions (--dry-run); the release itself is cut by `sm release drive VERSION`.",
    "Use before a release is due, to see whether its cut and its tail would pass.",
    "with --dry-run dispatches Core's release-chain.yml on main, which prepares and checks and publishes nothing; without it: "
    "nothing, it names `sm release drive`.",
    "sm release 0.9.54 --dry-run", "sm release drive 0.9.54",
    "`sm release VERSION` is short for `sm release run VERSION`. VERSION: X.Y.Z; `next` means the release in flight or the\n"
    "next patch. Without --dry-run it refuses (exit 1): Core's workflow refuses every real run.\n"
    "--no-watch returns after the dispatch. Exit 0: the dry run passed; 1: it failed; 75: still running after --timeout\n"
    "(the same command again watches a new dispatch, which waits for the running one)."))
def release_run(
    version: str = typer.Argument(..., metavar="VERSION", help="X.Y.Z, or `next`."),
    intro: str = typer.Option("", "--intro", help="The release introduction; default: from the user-facing commit subjects."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Prepare and check, push and publish nothing."),
    no_watch: bool = typer.Option(False, "--no-watch", help="Return after the dispatch."),
    timeout: int = typer.Option(300, "--timeout", metavar="MINUTES", help="Minutes to watch (default 300)."),
    local: bool = typer.Option(False, "--local", hidden=True, help="Fallback for one release: the local step runner (sm release resume) instead of CI."),
) -> ChainRun:
    from .release_drive import guard, release_history

    if version in ("next", "patch"):
        version = "next"
    elif re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+rc[0-9]+", version):
        raise Refuse(f"{version} is a build: Core's cut job numbers and cuts builds", "sm release build", code=2)
    elif not EXACT.fullmatch(version):
        guard(version, None, "")  # refuses a non-version with the driver's own words
    if local:
        return run_local(version, intro, dry_run)
    gh = client()
    if version != "next" and not dry_run:  # a mistyped version refuses before anything is dispatched
        rows = release_history(core_repo(), lambda args: gh.try_json(args)[0])
        guard(version, rows, "")
    if not dry_run:
        raise Refuse("Core's workflow \"Release\" refuses every real run; the release driver cuts a release",
                     f"sm release drive {'patch' if version == 'next' else version}")
    wanted = "" if version == "next" else version
    run_id = dispatch(gh, wanted, intro, dry_run)
    runtime().say(f"dispatched {WORKFLOW}: run {run_id} (https://github.com/{core_repo()}/actions/runs/{run_id})")
    if no_watch:
        data = read_run(gh, run_id)
        return chain_model(data, [f"Release run {run_id}: {data.get('status')}; watch with: sm release status"], 0, wanted, dry_run)
    data, lines = watch(gh, run_id, timeout)
    if data.get("status") != "completed":
        return chain_model(data, [*lines, f"Release run {run_id} still {data.get('status')} after {timeout} min: sm release status"], 75, wanted, dry_run)
    good = data.get("conclusion") == "success"
    verdict = (f"DRY RUN OK (run {run_id})" if good
               else f"Release run {run_id} ended {data.get('conclusion')}: gh run view {run_id} --log-failed; dispatch again after the fix")
    return chain_model(data, [*lines, verdict], 0 if good else 1, wanted, dry_run)


def run_local(version: str, intro: str, dry_run: bool) -> ChainRun:
    """The hidden fallback: the local step runner, exactly as the release train started it."""
    if dry_run or not EXACT.fullmatch(version):
        raise Refuse("--local takes an exact X.Y.Z and no --dry-run", "sm release resume --help", code=2)
    from .release import release_resume

    done = call(release_resume.__sm_native__, version=version, intro=intro, snapshot_acceptance=True, candidate_gate=True, live=True)
    return ChainRun(mode="local", version=version, exit=done.exit, lines=[*done.render()])


# ----------------------------------------------------------------------------- status
def chain_status(gh: Gh, limit: int = 5) -> list[str]:
    """Lines on the newest runs of the workflow "Release": the running one with its jobs, else the last finished one."""
    rows, why = gh.try_json(["run", "list", "-R", core_repo(), "--workflow", WORKFLOW, "-L", str(limit), "--json", "databaseId,status,conclusion,displayTitle,event,createdAt"])
    if not isinstance(rows, list):
        return [f"CI release chain: unreadable ({why})"]
    rows = [r for r in rows if isinstance(r, dict) and r.get("event") != "pull_request"]
    if not rows:
        return ["CI release chain: no run yet (sm release VERSION --dry-run dispatches one; sm release drive VERSION cuts a release)"]
    rows = [r for r in rows if r.get("conclusion") != "skipped"]  # a skipped run did nothing: it says nothing
    active = [r for r in rows if r.get("status") != "completed"]
    lines = []
    for row in active or rows[:1]:
        head = f"CI release chain: run {row['databaseId']} {row.get('displayTitle', '')}: {row.get('conclusion') or row.get('status')}"
        lines.append(head)
        data, _ = gh.try_json(["run", "view", str(row["databaseId"]), "-R", core_repo(), "--json", "jobs"])
        for job in (data or {}).get("jobs") or []:
            if job.get("status") != "completed" or job.get("conclusion") not in ("success", "skipped"):
                lines.append(f"  {job_line(job)}")
    return lines


# ----------------------------------------------------------------------------- the Mini follows
class Follow(Model):
    """One tick of the Mini's follower: the newest accepted release made live here, then its iOS build."""

    version: str = ""
    live: bool = False
    ios: str = Field("", description="done, failed, unavailable (the iOS upload command does not exist yet) or empty.")
    rc: str = ""  # the release candidate whose iOS step this tick took (the driver only), else empty
    rc_ios: str = ""  # that candidate's iOS step: done, failed, or empty
    exit: int = 0
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


FOLLOW_KIND, FOLLOW_KEY = rc.FOLLOW_KIND, rc.FOLLOW_KEY  # the store record of what the Mini followed


IOS_FILE = "ios-upload.json"
"""The driver's record of the iOS upload ({version, ios, attempts}): a file in the state directory, so it moves with the
driver state (`sm daemon export-state`); whether a release is live is each Mac's own record in the store."""


def _ios_state(version: str, store_state: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    path = statedir.path(IOS_FILE)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    if data.get("version") != version:  # a new release, or the record still in the store from before the split
        old = store_state if store_state.get("version") == version else {}
        data = {"version": version, "ios": str(old.get("ios") or ""), "ios_attempts": int(old.get("ios_attempts") or 0)}
    return path, data


RC_IOS_FILE = "ios-upload-rc.json"
"""The driver's record of the iOS step of the newest release candidate ({version, ios, ios_attempts}), beside IOS_FILE."""


def newest_rc(gh: Gh, repo: str, latest: str | None) -> str:
    """The newest release candidate above every release and above Latest: a tag X.Y.ZrcN, or a plain X.Y.Z that was cut as a
    candidate; "" for none and when it cannot be read (the RC view of `sm status --metrics` says when TestFlight is missing)."""
    tags, why = rc.tags(gh, repo)
    if why:
        return ""
    names = [t.removeprefix("v") for t in tags]
    top = rc.key(latest) if latest else (0, 0, 0, 0.0)
    plain = max((n for n in names if EXACT.fullmatch(n) and rc.key(n) > top), key=rc.key, default="")
    if plain:  # above Latest: a candidate, or a release of the older path that waits for its acceptance
        try:
            if stage.exact(stage.reader(gh, repo), plain) == stage.CANDIDATE:
                return plain
        except stage.Unclear:
            return ""
        top = rc.key(plain)
    rcs = [n for n in names if rc.is_rc(n) and ios_lib.VERSION.fullmatch(n) and rc.key(n)[:3] > top[:3]]
    return max(rcs, key=rc.key, default="")


def running(receipt: dict[str, Any], now: float, confirm_minutes: int = ios_lib.CONFIRM_WAIT_MINUTES) -> bool:
    """The receipt of a step that runs now: `running` and its current part within the limit the stuck alarm uses
    (ios.stuck_part: a confirmation may run its whole bound; older: it died, the stuck alarm has it, and the follower may try again).
    A receipt whose heartbeat stopped (ios.dead, HEARTBEAT_STALE) is not running: its process died, the follower tries again."""
    return ios_lib.running_now(receipt, now, ios_lib.STUCK_SECONDS, confirm_minutes)


def publish_gate(gh: Gh, repo: str, version: str, limit: float) -> ios_lib.Gate:
    """The gate of a candidate's step started at its tag (release_lib/ios.Gate): "" once GitHub shows the release of
    vVERSION published (not a draft), a reason after LIMIT seconds from now, None while it is awaited (after a wait)."""
    clock = runtime().providers.clock
    until = clock.now() + limit

    def gate(seconds: float) -> str | None:
        data, _ = gh.try_json(["api", f"repos/{repo}/releases/tags/v{version}"])
        if isinstance(data, dict) and data.get("published_at") and not data.get("draft"):
            return ""
        left = until - clock.now()
        if left <= 0:
            return f"the release v{version} was not published in time after its tag; sm release ios {version} once it is"
        if seconds > 0:  # gate(0): one look, no wait
            clock.sleep(min(seconds, left))
        return None
    return gate


def follow_rc(gh: Gh, repo: str, latest: str | None, dry_run: bool) -> Follow:
    """The driver's iOS step of the newest release candidate: started at its tag (beside the signing of the Mac app),
    TestFlight X.Y.Z with the next build number (`sm release ios`), confirmed once the pre-release is published. A
    candidate is never made live here (that is the own updater of the Macs on Beta and Dev) and never goes beyond the internal group."""
    version = newest_rc(gh, repo, latest)
    if not version:
        return Follow.model_validate({})
    w = world()
    receipts = Path(str(w.state_dir))  # where `sm release ios` writes ios/vVERSION.json
    receipt = ios_lib.read_receipt(receipts, version) or {}
    if receipt.get("clean"):
        return Follow.model_validate({"rc": version, "rc_ios": "done"})
    if running(receipt, w.now(), ios_lib.confirm_minutes(w)):  # another `sm release ios` (the driver's `sm release X.Y.ZrcN`, a person) runs it: no attempt used
        return Follow.model_validate({"rc": version, "lines": [f"follow: the iOS step of {version} is running elsewhere; the next tick looks again"]})
    limit = 60.0 * int((getattr(w, "settings", None) or {}).get("ios_publish_wait_minutes") or release_ios.PUBLISH_WAIT_MINUTES)
    gate = publish_gate(gh, repo, version, limit)
    if ios_lib.unconfirmed(receipt) and gate(0) is None:  # not published yet, and waited for the publish once already: no second wait, no attempt
        return Follow.model_validate({"rc": version, "lines": [f"follow: the iOS step of {version} waits for the published pre-release; the next tick looks again"]})
    path = statedir.path(RC_IOS_FILE)
    try:
        upload = json.loads(path.read_text())
    except (OSError, ValueError):
        upload = {}
    if upload.get("version") != version:
        upload = {"version": version, "ios": "", "ios_attempts": 0}
    if int(upload.get("ios_attempts") or 0) >= IOS_ATTEMPTS:  # exit 1, as for the Latest's iOS upload
        return Follow.model_validate({"rc": version, "rc_ios": "failed", "exit": 1,  # model_validate: the strict debt counts Field defaults as missing
                                       "lines": [f"follow: the iOS step of {version} failed {IOS_ATTEMPTS} times; run sm release ios {version} after the fix"]})
    try:  # nothing of the tag is checked out or built before its origin is proven (a tag on main is reviewed code); only that commit is built
        proven = rc_branch.proven_commit(f"v{version}", repo, lambda path: gh.try_json(["api", f"repos/{repo}/{path}"])[0], w.commands, rc_branch.core_repository(w.settings or {}),
                                         lambda line: print(line, file=sys.stderr, flush=True))
    except rc_branch.Refused as refusal:  # no attempt used: the next tick looks again; the RC's own follower alarms
        return Follow.model_validate({"rc": version, "lines": [f"follow: the iOS step of {version} does not start: {refusal}"]})
    if dry_run:
        return Follow.model_validate({"rc": version, "lines": [f"dry-run: would start the iOS step of {version} (TestFlight {ios_lib.marketing_of(version)}, the next build)"]})
    upload["ios_attempts"] = int(upload.get("ios_attempts") or 0) + 1
    path.write_text(json.dumps(upload))  # counted before the step: a tick killed during the upload still counts
    lines = release_ios.stage(w, version, gate=gate, proven=proven)
    after = ios_lib.read_receipt(receipts, version) or {}
    active = running(after, w.now(), ios_lib.confirm_minutes(w))
    if active or lines == [release_ios.deferred(version)]:
        upload["ios_attempts"] -= 1
        path.write_text(json.dumps(upload))
        if not active:  # the lock is global, so a different version can hold it
            return Follow.model_validate({"rc": version, "lines": [*lines, f"follow: the next tick looks again for {version}"]})
        return Follow.model_validate({"rc": version, "lines": [*lines, f"follow: the iOS step of {version} is running elsewhere; the next tick looks again"]})
    ok = bool(after.get("clean"))
    upload["ios"] = "done" if ok else "failed"
    path.write_text(json.dumps(upload))
    return Follow.model_validate({"rc": version, "rc_ios": upload["ios"], "exit": 0 if ok else 1, "lines": [*lines, f"follow: iOS step of {version}: {upload['ios']}"]})


def follow(dry_run: bool, ios: bool = True) -> Follow:
    """The accepted Latest release (`follow_latest`); with IOS (the driver only) also the iOS step of the newest release
    candidate (`follow_rc`). Its lines follow the Latest's; the exit is the worse of the two."""
    gh = client()
    done = follow_latest(gh, dry_run, ios)
    if not ios:
        return done
    try:
        found = follow_rc(gh, core_repo(), done.version or None, dry_run)
    except Exception as error:  # the Latest's result of this tick stands; the candidate's step is said, and tried next tick
        found = Follow.model_validate({"rc": "?", "exit": 1, "lines": [f"follow: the build's iOS step failed ({type(error).__name__}: {str(error)[:200]})"]})
    if not found.rc:
        return done
    return done.model_copy(update={"rc": found.rc, "rc_ios": found.rc_ios, "exit": max(done.exit, found.exit), "lines": [*done.lines, *found.lines]})


def follow_latest(gh: Gh, dry_run: bool, ios: bool = True) -> Follow:
    """Prove the accepted Latest release live on this Mac (every Mac, its own hz); then, with IOS (the driver only), upload it to TestFlight.

    Only proves: each Mac's hz installs the release with its own automatic updater (owner, 2026-12-13: "the auto updater
    must work. some external update via ssh must not be necessary"). Running `hz system update` from here raced that
    updater, left change gates behind and held it off for hours; a Mac that is not live yet is the updater's to finish,
    and if it never does, that is a Core bug, not something the follower repairs."""
    version, why = accepted_latest(gh, core_repo())
    if version is None:
        return Follow(lines=[f"follow: nothing to follow: {why}"])
    store = runtime().providers.store
    state = store.load(FOLLOW_KIND, FOLLOW_KEY) or {}
    if state.get("version") != version:
        if state.get("version") and EXACT.fullmatch(str(state["version"])) and vkey(str(state["version"])) > vkey(version):
            return Follow(version=version, lines=[f"follow: this Mac followed v{state['version']} already, newer than Latest v{version}"])
        state = {"version": version, "live": False}
    path, upload = _ios_state(version, state)
    ios_done = upload.get("ios") == "done"
    if state.get("live") and (ios_done or not ios):
        where = "on TestFlight" if ios_done else "the iOS upload is the driver's"
        return Follow(version=version, live=True, ios=str(upload.get("ios", "")), lines=[f"follow: v{version} is live here; {where}"])
    if dry_run:
        todo = [step for step, done in (("sm mini verify", state.get("live")), ("iOS upload", ios_done or not ios)) if not done]
        return Follow(version=version, live=bool(state.get("live")), ios=str(upload.get("ios", "")), lines=[f"dry-run: would follow v{version}: {', '.join(todo)}"])
    lines: list[str] = []
    if not state.get("live"):
        here = world()
        proof = mini.verify(here, version)  # read-only: the Mac's own automatic updater installs (never ssh updates)
        mini.reconcile_update(here, proof)  # LIVE-OK is stamped when the follower proves it, not at a later manual command
        lines += proof.render()
        state["live"] = proof.exit_code == 0
        store.save(FOLLOW_KIND, FOLLOW_KEY, state)
        if not state["live"]:
            return Follow(version=version, exit=1, lines=[*lines, f"follow: v{version} is not live yet; its automatic update installs it, the next tick proves again"])
    if not ios:
        return Follow(version=version, live=True, ios=str(upload.get("ios", "")), lines=[*lines, f"follow: v{version} is live here; the iOS upload is the driver's"])
    cmd = next((c for c in runtime().commands() if getattr(c, "path", "") == IOS), None)
    if cmd is None:
        upload["ios"] = "unavailable"
        lines.append(f"follow: v{version} live; the iOS upload command does not exist yet, so no iOS build (the next tick looks again)")
    elif (ios_lib.read_receipt(Path(str(world().state_dir)), version) or {}).get("clean"):
        upload["ios"] = "done"  # it was a candidate under this number: the same build stays, nothing is uploaded again
        lines.append(f"follow: {version} is on TestFlight already, with the build of the candidate")
    elif int(upload.get("ios_attempts") or 0) >= IOS_ATTEMPTS:
        lines.append(f"follow: the iOS upload of {version} failed {IOS_ATTEMPTS} times; run it by hand after the fix")
    else:
        result = call(cmd, version=version)
        if getattr(result, "reason", "") == ios_lib.LOCK_REASON:
            return Follow(version=version, live=True, lines=[*lines, release_ios.deferred(version) + "; the next tick looks again"])
        upload["ios_attempts"] = int(upload.get("ios_attempts") or 0) + 1
        ok = int(getattr(result, "exit_code", 0) or 0) == 0
        upload["ios"] = "done" if ok else "failed"
        lines += list(result.render()) if hasattr(result, "render") else []
        lines.append(f"follow: iOS upload of {version}: {'done' if ok else 'failed'}")
    path.write_text(json.dumps(upload))
    return Follow(version=version, live=True, ios=str(upload["ios"]), exit=0 if upload["ios"] != "failed" else 1, lines=lines)

