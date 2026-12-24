"""The iOS app of a Core release on TestFlight: build, verify, upload and confirm one build per release version.

`publish(world, version)` is the importable step (`sm release ios` and `sm release resume X --live` use it). It reads
every Heinzel fact from the reviewed source at the release tag, never from a copy here:
- the tag's pyproject.toml `version` must equal VERSION. The marketing version is VERSION without a release candidate's
  `rcN` (Apple takes three integers only): 0.9.99rc1 and 0.9.99 both upload as 0.9.99, tag, receipt and ledger stay
  per VERSION, and each upload gets a new, strictly higher build number;
- HEINZEL_SOURCE_REVISION is the tag's commit, and the local tag must peel to the commit origin's tag peels to;
- the signing team and the provisioning profile of each bundle come from the tag's
  apple/distribution/ExportOptions-testflight.plist;
- App Store Connect identity comes from the tag's apple/scripts/testflight. The tagged helper uploads the archive.
  The installed ASC client verifies the inventory and internal group and handles exact build-ID operations.
The build number is the next one above the highest build App Store Connect or the ledger holds for the app (monotonic):
a final after a release candidate of the same X.Y.Z never reuses the candidate's build number.

Reuse requires a durable record of an upload from the verified release source. Every call writes the receipt ios/vX.Y.Z.json in the state directory: `clean` true only
when the build is VALID, unexpired and in the internal group. A false `clean` is an alarm (alarm_lib.rules.ios_alarm);
it never touches the published release.
"""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import tempfile
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from steuermaschine import fetching
from steuermaschine.config import child_environment
from steuermaschine.native import writers_beside, writers_turn

from . import ios_inventory
from .ios_acceptance import require_replacement_authority

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:rc[1-9][0-9]*)?")
"""A release version: final X.Y.Z or release candidate X.Y.ZrcN (N >= 1, no leading zero; never RC1, rc0, rc01 or .dev)."""
RECEIPT = re.compile(r"v(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:rc[1-9][0-9]*)?)\.json")


def marketing_of(version: str) -> str:
    """The TestFlight marketing version of release VERSION: X.Y.Z (a candidate's rcN is never sent to Apple)."""
    if not VERSION.fullmatch(version):
        raise ValueError(f"not a release version: {version!r}")
    return version.split("rc", 1)[0]


def testflight_name(version: str, build: str) -> str:
    """What App Store Connect calls the build of release VERSION: `0.9.99 (61)`; empty without a build or a valid VERSION."""
    return f"{marketing_of(version)} ({build})" if build and VERSION.fullmatch(version) else ""


def mapping(data: dict[str, Any] | None) -> str:
    """The receipt's release version as TestFlight knows it: `0.9.99rc1 = TestFlight 0.9.99 (61)`; empty before a build."""
    version, build = str((data or {}).get("version") or ""), str((data or {}).get("build") or "")
    name = testflight_name(version, build)
    return f"{version} = TestFlight {name}" if name else ""
ROW = re.compile(r"^(?P<short>\S+) \((?P<build>[0-9]+)\) (?P<state>[A-Z_]+) expired=(?P<expired>True|False) (?P<group>in-group|NOT-in-group) id=(?P<id>\S+)$")
TESTFLIGHT = "apple/scripts/testflight"
VERIFIER = "apple/scripts/widget_configuration.py"
EXPORT_OPTIONS = "apple/distribution/ExportOptions-testflight.plist"
RELEASE_KEY = "HeinzelReleaseVersion"  # the app's Info.plist: the full release version it shows (0.9.99rc1)
PROJECT = "apple/Heinzel.xcodeproj"
DONE_STATES = ("VALID",)
BAD_STATES = ("FAILED", "INVALID")
CONFIRM_POLL_SECONDS = 15  # App Store Connect is read this often while the build is confirmed (G1: testers get it within one poll)
CONFIRM_WAIT_MINUTES = 120  # the default bound of the confirmation (ios_wait_minutes): Apple took 70 min after the upload for 0.9.99rc1
CONFIRM_STUCK_MARGIN = 900  # a confirmation still `running` this long past its bound: it died or hangs
BACKOFF_SECONDS = 15  # the first wait after App Store Connect did not answer (5xx, timeout); doubled per failed read, at most BACKOFF_MAX
RATE_LIMITED_SECONDS = 60  # the first wait after HTTP 429; doubled per failed read, at most BACKOFF_MAX
BACKOFF_MAX = 300
UNAVAILABLE = re.compile(r"request failed(?:: HTTP (?P<code>429|5[0-9]{2})(?:; retry after (?P<after>[0-9]+) s)?)?$|request deadline exhausted$")
"""An App Store Connect read that may answer on the next try: a rate limit, a server error, a timeout or no connection
(release_lib/ios_inventory.py). Any other refusal (401, 403, 404, a 422 other than the known group refusal) stays final."""
NOTES_WAIT_SECONDS = 600  # how long What to Test is retried while App Store Connect does not answer
POLLS_KEPT = 200  # the newest entries a receipt keeps (`polls`): one per change, repeated reads counted in it (`reads`, `last`)
HEARTBEAT_SECONDS = 30  # a running step stamps `heartbeat` in its receipt this often, also while xcodebuild or the upload runs
HEARTBEAT_STALE = 120  # a `running` receipt whose heartbeat is older: the step died (the follower tries again, the alarm says so)
BETA_OK = "IN_BETA_TESTING"
BETA_BAD = ("MISSING_EXPORT_COMPLIANCE", "PROCESSING_EXCEPTION", "EXPIRED", "INVALID")
PHASES = ("requested", "lock", "checkout", "archive_start", "archive_end", "upload_start", "upload_end", "publish_wait", "published",
          "listed", "valid", "group", "notes")
"""The phase stamps of a receipt (`phases`, ISO UTC), in order: the lock asked for and held, the release worktree ready,
xcodebuild archive, the upload, the wait for the signed Mac release (a step started at the tag), App Store Connect listing
the build, processing VALID, the internal group with IN_BETA_TESTING, What to Test set. A stage a run skips (a resume of a
submitted build has no archive) has no stamp."""
STUCK_SECONDS = 3600  # a receipt still `running` this long after its start: the step died or hangs
UPLOAD_SECONDS = 1800  # the upload command is stopped after this; its child process may go on
ARCHIVE_LOG = "xcodebuild-archive.log"  # the whole archive output, kept in the work directory of the version
COMPILE_ERROR = re.compile(r"^(?P<file>[^\s:][^:]*):(?P<line>[0-9]+)(?::[0-9]+)?: (?:fatal )?error: (?P<message>.+)$")
ERRORS_SHOWN = 5
LOCK_HELD = "another `sm release ios` holds the lock"
LOCK_REASON = LOCK_HELD + "; run the same command again when it is done"


class IosFailed(Exception):
    """The step could not finish; the message is the reason in the receipt."""


class GroupAssignmentRefused(IosFailed):
    """The exact ASC internal-group refusal that requires a fresh membership read."""


class AscUnavailable(IosFailed):
    """App Store Connect did not answer this time (UNAVAILABLE): the confirmation waits and reads again within its bound."""

    def __init__(self, message: str, rate_limited: bool, retry_after: int = 0) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited
        self.retry_after = retry_after  # App Store Connect's Retry-After in seconds (0: none sent)


def backoff(error: AscUnavailable, failures: int) -> int:
    """Seconds to wait after the FAILURES-th failed read in a row: doubling, longer after a rate limit, at most BACKOFF_MAX;
    never shorter than the Retry-After App Store Connect sent (the caller cuts every wait to its bound)."""
    first = RATE_LIMITED_SECONDS if error.rate_limited else BACKOFF_SECONDS
    return max(error.retry_after, int(min(BACKOFF_MAX, first * 2 ** min(failures - 1, 8))))


def dead(receipt: dict[str, Any], now: float) -> bool:
    """A `running` receipt whose step stopped beating (HEARTBEAT_STALE): its process died. Receipts from before the
    heartbeat have none and are judged by stuck_part alone."""
    if not receipt.get("running") or not receipt.get("heartbeat"):
        return False
    try:
        beat = datetime.datetime.fromisoformat(str(receipt["heartbeat"])).timestamp()
    except ValueError:
        return True
    return now - beat >= HEARTBEAT_STALE


def archiving(state_dir: Path, now: float) -> str:
    """The version whose app a living step archives now ('' when none): the one part of the step that needs this Mac's cores.
    An unreadable receipt, one without a heartbeat and one whose heartbeat stopped say nothing."""
    try:
        names = [p.name[1:-5] for p in receipt_dir(state_dir).iterdir() if RECEIPT.fullmatch(p.name)]
    except OSError:
        return ""
    for version in names:
        data = read_receipt(state_dir, version) or {}
        phases = data.get("phases")
        if (data.get("running") and data.get("heartbeat") and not dead(data, now) and isinstance(phases, dict)
                and phases.get("archive_start") and not phases.get("archive_end")):
            return version
    return ""


def confirm_minutes(w: Any) -> int:
    """The bound of the confirmation on this Mac: the setting ios_wait_minutes, else CONFIRM_WAIT_MINUTES."""
    try:
        return int((getattr(w, "settings", None) or {}).get("ios_wait_minutes") or CONFIRM_WAIT_MINUTES)
    except (TypeError, ValueError):
        return CONFIRM_WAIT_MINUTES


def running_now(receipt: dict[str, Any], now: float, stuck: int = STUCK_SECONDS, confirm_minutes: int = CONFIRM_WAIT_MINUTES) -> bool:
    """The receipt of a step that runs now: `running` and its current part (stuck_part) not past its limit."""
    if not receipt.get("running") or dead(receipt, now):
        return False
    part, limit = stuck_part(receipt, stuck, confirm_minutes)
    try:
        since = datetime.datetime.fromisoformat(part).timestamp() if part else float(receipt.get("started") or 0)
    except (TypeError, ValueError):
        return False
    return now - since < limit


def stuck_part(receipt: dict[str, Any], stuck: int = STUCK_SECONDS, confirm_minutes: int = CONFIRM_WAIT_MINUTES) -> tuple[str, int]:
    """The stamp the current part of a running step counts from and its limit in seconds: the confirmation after the
    publish (its bound plus CONFIRM_STUCK_MARGIN), the wait for the publish (`stuck`), else the whole run from its start
    (archive, upload and a confirmation without a gate: `stuck` plus the bound). Never below `stuck`."""
    raw = receipt.get("phases")
    phases: dict[str, Any] = raw if isinstance(raw, dict) else {}
    confirm = 60 * int(confirm_minutes or CONFIRM_WAIT_MINUTES)
    if phases.get("published"):
        return str(phases["published"]), max(stuck, confirm + CONFIRM_STUCK_MARGIN)
    if phases.get("publish_wait"):
        return str(phases["publish_wait"]), stuck
    return str(receipt.get("at") or ""), stuck + confirm


@dataclass
class IosResult:
    version: str
    clean: bool = False
    build: str = ""
    revision: str = ""
    uploaded: bool = False  # this call built and uploaded the build (False: it was there already)
    state: str = ""  # the App Store Connect processing state last seen
    in_group: bool = False
    beta: str = ""  # the internal beta state last seen (IN_BETA_TESTING: testers can install it)
    notes: bool = False  # the What to Test text was set from the release notes
    reason: str = ""
    delivered: str = ""  # when testers got this build: the end of the run that found it clean first (kept by later verify-only runs)
    steps: list[str] = field(default_factory=list)
    phases: dict[str, str] = field(default_factory=dict)  # PHASES: when each one was reached, ISO UTC
    polls: list[dict[str, Any]] = field(default_factory=list)  # every read of the build: {at, last, reads, state, in_group, beta[, error, assign, wait]}
    heartbeat: float = 0.0  # the last sign of life of a running step (HEARTBEAT_SECONDS)

    def lines(self) -> list[str]:
        out = [f"ios: {step}" for step in self.steps]
        if self.clean:
            shown = "" if self.version == marketing_of(self.version) else f" (TestFlight {testflight_name(self.version, self.build)})"
            out.append(f"IOS-OK {self.version} build {self.build}{shown} {self.beta} in the internal TestFlight group")
        else:
            out.append(f"IOS NOT-CLEAN {self.version}: {self.reason}")
        return out

    def receipt(self, started: float, ended: float | None = None) -> dict[str, Any]:
        """`at` is the END of the step (`ended`: App Store Connect processing and the group check are over) once it
        has one; while the step runs it is the start. `started` is always the start. Receipts written before `ended`
        existed carry the start in `at` (see `finished_at`)."""
        stamp = datetime.datetime.fromtimestamp(started if ended is None else ended, datetime.UTC).isoformat(timespec="seconds")
        marketing = {"marketing": marketing_of(self.version)} if VERSION.fullmatch(self.version) else {}  # the rc -> TestFlight mapping
        return {"version": self.version, **marketing, "clean": self.clean, "build": self.build, "revision": self.revision, "uploaded": self.uploaded,
                "state": self.state, "in_group": self.in_group, "beta": self.beta, "notes": self.notes, "reason": self.reason,
                "at": stamp, "started": started, **({} if ended is None else {"ended": ended}), **({"delivered": self.delivered} if self.delivered else {}),
                **({"phases": dict(self.phases)} if self.phases else {}), **({"polls": list(self.polls)} if self.polls else {}),
                **({"heartbeat": iso(self.heartbeat)} if self.heartbeat and ended is None else {})}


def iso(seconds: float) -> str:
    return datetime.datetime.fromtimestamp(seconds, datetime.UTC).isoformat(timespec="seconds")


# ----------------------------------------------------------------------------- receipts
def receipt_dir(state_dir: Path) -> Path:
    return state_dir / "ios"


def submission_path(state_dir: Path, version: str) -> Path:
    return receipt_dir(state_dir) / "submissions" / f"v{version}.json"


def read_receipt(state_dir: Path, version: str) -> dict[str, Any] | None:
    try:
        data = json.loads((receipt_dir(state_dir) / f"v{version}.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("version") == version else None


def latest_receipt(state_dir: Path) -> dict[str, Any] | None:
    """The receipt of the highest version; None when there is none."""
    try:
        names = [p.name[1:-5] for p in receipt_dir(state_dir).iterdir() if RECEIPT.fullmatch(p.name)]
    except OSError:
        return None
    for version in sorted(names, key=vtuple, reverse=True):
        if (data := read_receipt(state_dir, version)) is not None:
            return data
    return None


def vtuple(version: str) -> tuple[int, ...]:
    """The order of release versions: X.Y.ZrcN below X.Y.Z, candidates by N (0.9.99rc1 < 0.9.99rc2 < 0.9.99 < 0.9.100)."""
    final, _, rc = version.partition("rc")
    return (*(int(x) for x in final.split(".")), 0, int(rc)) if rc else (*(int(x) for x in final.split(".")), 1, 0)


def all_receipts(state_dir: Path) -> list[dict[str, Any]]:
    """Every receipt, the highest version first."""
    try:
        names = [p.name[1:-5] for p in receipt_dir(state_dir).iterdir() if RECEIPT.fullmatch(p.name)]
    except OSError:
        return []
    found = (read_receipt(state_dir, v) for v in sorted(names, key=vtuple, reverse=True))
    return [d for d in found if d is not None]


def superseded_by(state_dir: Path, data: dict[str, Any] | None) -> dict[str, Any] | None:
    """The receipt of a newer version that has a build assigned, when `data` is a NOT-CLEAN one that it replaces; else None."""
    if not data or data.get("clean") or data.get("running"):
        return None
    mine = vtuple(str(data.get("version")))
    return next((d for d in all_receipts(state_dir) if vtuple(str(d["version"])) > mine and d.get("build") and (d.get("clean") or d.get("running"))), None)


def superseded_line(state_dir: Path) -> str:
    """`ios: v0.9.54 NOT-CLEAN superseded by v0.9.55 build 7`, for the newest older NOT-CLEAN receipt that a newer build replaced; else empty."""
    for data in all_receipts(state_dir):
        if (newer := superseded_by(state_dir, data)) is not None:
            return f"ios: v{data['version']} NOT-CLEAN superseded by v{newer['version']} build {newer['build']}"
    return ""


def summary(data: dict[str, Any] | None) -> str:
    """One line for `sm release status` and `sm why`; empty before the first run."""
    if not data:
        return ""
    if data.get("running") and unconfirmed(data) and data.get("build"):
        return f"ios: v{data.get('version')} TestFlight build {data.get('build')} {UNPUBLISHED}, waiting for the publish since {data['phases']['publish_wait']}"
    if data.get("running"):
        return f"ios: v{data.get('version')} TestFlight step running since {data.get('at')}"
    if data.get("clean"):
        name = testflight_name(str(data.get("version") or ""), str(data.get("build") or ""))
        shown = f" ({name})" if name and data.get("version") != marketing_of(str(data.get("version"))) else ""
        return f"ios: v{data.get('version')} TestFlight build {data.get('build')}{shown} {data.get('beta') or data.get('state')}, in the internal group"
    return f"ios: v{data.get('version')} NOT-CLEAN: {str(data.get('reason') or '?')[:REASON_SHOWN]}; {retry(data)}"


REASON_SHOWN = 600  # room for the compile errors of a failed archive


def retry(data: dict[str, Any]) -> str:
    """The next command for a NOT-CLEAN receipt: a code error is fixed forward in a new release, never run again."""
    if str(data.get("reason") or "").startswith("code error"):
        return f"fix forward in Core and release again; do not rerun sm release ios {data.get('version')}"
    return f"sm release ios {data.get('version')}"


PHASE_SPANS = (("lock wait", "requested", "lock"), ("checkout", "lock", "checkout"), ("archive", "archive_start", "archive_end"),
               ("verify", "archive_end", "upload_start"), ("upload", "upload_start", "upload_end"), ("wait for publish", "publish_wait", "published"),
               ("ASC listing", "upload_end", "listed"), ("ASC processing", "listed", "valid"), ("internal group", "valid", "group"),
               ("What to Test", "group", "notes"))


def phase_spans(data: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    """(name, start, end) of each phase the receipt stamped, for the iOS rows of `sm why VERSION`; a phase that began
    and has no end yet (the step runs or stopped there) has an empty end. A receipt without phases has none."""
    phases = (data or {}).get("phases")
    if not isinstance(phases, dict):
        return []
    found = []
    for name, first, last in PHASE_SPANS:
        if start := str(phases.get(first) or ""):
            found.append((name, start, str(phases.get(last) or "")))
    return found


def finished_at(data: dict[str, Any] | None) -> str:
    """When the step ended, as the receipt's ISO stamp; empty while it runs or without a receipt. A receipt from before
    `ended` existed has only its start time: that is returned, so old releases keep the figure they had."""
    if not data or data.get("running"):
        return ""
    return str(data.get("at") or "")


def accepted_at(data: dict[str, Any] | None) -> str:
    """When TestFlight accepted the upload: App Store Connect listed the build (phase `listed`), else the upload's end; "" when the receipt has neither."""
    phases = (data or {}).get("phases")
    if not isinstance(phases, dict):
        return ""
    return str(phases.get("listed") or phases.get("upload_end") or "")


def delivered_at(data: dict[str, Any] | None) -> str:
    """When testers got the build (the clock of G1): the end of the run that first found it processed and in the internal
    group. Empty while the step runs and for a NOT-CLEAN one. A receipt from before `ended` existed says only when its
    uploading run started: that is returned, as before."""
    if not data or data.get("running"):
        return ""
    if "ended" not in data:
        return str(data.get("at") or "") if data.get("uploaded") else ""
    return str(data.get("delivered") or "") if data.get("clean") else ""


def attempt_lock(work_root: Path) -> TextIO | None:
    """The same non-blocking lock for an attempt and for reporting a failure before it starts."""
    lock = (work_root / "ios.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def write_initial_failure(state_dir: Path, result: IosResult, started: float) -> None:
    """A setup failure may create an alarm but has no authority to replace any attempt's receipt."""
    if not VERSION.fullmatch(result.version):
        return
    folder = receipt_dir(state_dir)
    work_root = folder / "work"
    work_root.mkdir(parents=True, exist_ok=True)
    lock = attempt_lock(work_root)
    if lock is not None:
        with lock:
            try:
                (folder / f"v{result.version}.json").lstat()
            except FileNotFoundError:
                write_receipt(state_dir, result, started)


def write_receipt(state_dir: Path, result: IosResult, started: float, running: bool = False, ended: float | None = None) -> None:
    """A running receipt carries the start; a final one (`running` false) its end: `ended`, else `started` for a step
    that failed before it began."""
    if not running and ended is None:
        ended = started
    folder = receipt_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"v{result.version}.json"
    with WRITING, writers_turn():  # the heartbeat thread writes the same receipt
        partial = target.with_suffix(".json.partial")
        partial.write_text(json.dumps({**result.receipt(started, ended), "running": running}, indent=2) + "\n")
        partial.replace(target)


WRITING = threading.Lock()


def write_running(w: Any, result: IosResult, started: float) -> None:
    """The running receipt, with a fresh heartbeat."""
    result.heartbeat = w.now()
    write_receipt(w.state_dir, result, started, running=True)


class Heartbeat:
    """Stamps the running receipt every HEARTBEAT_SECONDS from its own thread, so that a step blocked in xcodebuild, the
    upload or a wait still says it lives, and a step whose process died is seen within HEARTBEAT_STALE (`dead`)."""

    def __init__(self, w: Any, result: IosResult, started: float) -> None:
        self.stop = threading.Event()
        self.thread = threading.Thread(target=writers_beside().run, args=(self.beat, w, result, started), name=f"ios-heartbeat-{result.version}", daemon=True)

    def beat(self, w: Any, result: IosResult, started: float) -> None:
        while not self.stop.wait(HEARTBEAT_SECONDS):
            try:
                write_running(w, result, started)
            except Exception:  # a full disk, a removed directory or anything else: the next beat tries again
                continue

    def __enter__(self) -> Heartbeat:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        self.thread.join()


def stamp_phase(w: Any, result: IosResult, started: float, name: str) -> None:
    if name in result.phases:
        return
    result.phases[name] = iso(w.now())
    write_running(w, result, started)


# ----------------------------------------------------------------------------- App Store Connect, through the tag's tool
def parse_status(text: str) -> list[dict[str, Any]]:
    rows = []
    for line in text.splitlines():
        if found := ROW.match(line.strip()):
            rows.append({"short": found["short"], "build": found["build"], "state": found["state"], "expired": found["expired"] == "True",
                         "in_group": found["group"] == "in-group", "id": found["id"]})
    return rows


def next_build(rows: list[dict[str, Any]]) -> str:
    return str(max((int(r["build"]) for r in rows), default=0) + 1)


def internal_group_refusal(text: str) -> bool:
    """Match the exact relationship POST and single Apple error observed during automatic assignment."""
    match = re.match(r"^POST /v1/betaGroups/[^/\s]+/relationships/builds: HTTP 422\s+", text)
    if match is None:
        return False
    try:
        body = json.loads(text[match.end():])
    except json.JSONDecodeError:
        return False
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list) or len(errors) != 1 or not isinstance(errors[0], dict):
        return False
    error = errors[0]
    return (
        error.get("code") == "ENTITY_UNPROCESSABLE"
        and error.get("title") == "Builds cannot be assigned to this internal group."
        and error.get("detail") == "Cannot add internal group to a build."
    )


@dataclass
class Context:
    w: Any
    version: str  # the release version: X.Y.Z or X.Y.ZrcN (tag, receipt, ledger)
    checkout: Path  # the clean release worktree
    work: Path  # archive and export, outside the worktree
    env: dict[str, str]
    result: IosResult
    tool: Path | None = None  # the testflight tool; None: the tag's
    before_upload: Callable[[], None] | None = None  # waits until the archived build may be uploaded; None: at once
    asc_id: str = ""
    started: float = 0.0  # the start of the step: the running receipt keeps it

    @property
    def marketing(self) -> str:
        """What App Store Connect knows: X.Y.Z, also for a release candidate."""
        return marketing_of(self.version)

    def phase(self, name: str) -> None:
        """Stamp PHASE `name` once (the first time it is reached) and show it in the running receipt."""
        stamp_phase(self.w, self.result, self.started, name)

    def run(self, argv: list[str], timeout: float, what: str, cwd: Path | None = None) -> str:
        res = self.w.commands.run(argv, cwd=str(cwd or self.checkout), timeout=timeout, env=self.env)
        if res.rc:
            text = (res.err or res.out or "").strip()
            lines = [line for line in text.splitlines() if line.strip()]
            # The last line, unless the tool ended with a multi-line JSON error: then the whole error on one line.
            shown = " ".join(text.split())[-240:] if lines and lines[-1].strip() in ("}", "]") else (lines[-1][:200] if lines else "")
            raise IosFailed(f"{what} exited {res.rc}: {shown}")
        return res.out or ""

    def testflight(self, *args: str, timeout: float = 120) -> str:
        tool = self.tool or self.checkout / TESTFLIGHT
        return self.run(["uv", "run", "--quiet", "--script", str(tool), *args], timeout, f"testflight {args[0]}")

    def asc(self, action: str, *args: str, timeout: float = 120) -> str:
        tag_tool = self.checkout / TESTFLIGHT
        if self.tool is not None:
            try:
                matches_tag = ios_inventory.tag_identity(self.tool) == ios_inventory.tag_identity(tag_tool)
            except (OSError, SyntaxError, ValueError):
                raise IosFailed("cannot verify the TestFlight tool override's tagged ASC identity") from None
            if not matches_tag:
                raise IosFailed("TestFlight tool override does not match the tagged ASC identity")
        try:
            return ios_inventory.invoke(tag_tool, action, *args, timeout=timeout)
        except ios_inventory.AscRequestError as exc:
            text = str(exc).strip()
            if action == "assign" and internal_group_refusal(text):
                raise GroupAssignmentRefused(f"testflight {action} failed: {exc}") from exc
            if found := UNAVAILABLE.search(text):
                raise AscUnavailable(f"testflight {action} failed: {exc}", found["code"] == "429", int(found["after"] or 0)) from exc
            raise IosFailed(f"testflight {action} failed: {exc}") from exc

    def asc_build(self, action: str, build: str, *args: str) -> str:
        if not self.asc_id:
            raise IosFailed("TestFlight action needs a verified ASC build ID")
        return self.asc(action, build, self.marketing, self.asc_id, *args)

    def rows(self, build: str) -> list[dict[str, Any]]:
        return parse_status(self.asc("status", build))


def builds_of(rows: list[dict[str, Any]], version: str) -> list[dict[str, Any]]:
    return [r for r in rows if r["short"] == version and not r["expired"]]


# ----------------------------------------------------------------------------- the step
def tag_facts(ctx: Context) -> tuple[str, dict[str, Any]]:
    """The marketing version (X.Y.Z of the tag's pyproject version) and the tag's export options; refuses a mismatch."""
    project = tomllib.loads((ctx.checkout / "pyproject.toml").read_text())
    tagged = str(project.get("project", {}).get("version") or "")
    if tagged != ctx.version:
        raise IosFailed(f"pyproject.toml at v{ctx.version} says version {tagged or '?'}, not {ctx.version}")
    marketing = ctx.marketing
    options = plistlib.loads((ctx.checkout / EXPORT_OPTIONS).read_bytes())
    if not isinstance(options, dict) or not isinstance(options.get("provisioningProfiles"), dict) or not options.get("teamID"):
        raise IosFailed(f"{EXPORT_OPTIONS} at v{ctx.version} names no team or provisioning profiles")
    return marketing, options


def signing_xcconfig(options: dict[str, Any], marketing: str, build: str, revision: str, release: str = "") -> str:
    """Manual App Store signing as in the tag's export options: one profile per bundle identifier. RELEASE (the release
    version, X.Y.ZrcN for a candidate) goes to HEINZEL_RELEASE_VERSION, which the app shows (Info.plist HeinzelReleaseVersion)."""
    lines = ["CODE_SIGN_STYLE = Manual", f"DEVELOPMENT_TEAM = {options['teamID']}", "CODE_SIGN_IDENTITY = Apple Distribution"]
    for bundle, profile in sorted(options["provisioningProfiles"].items()):
        lines.append(f"HZ_PROFILE_{re.sub(r'[^A-Za-z0-9]', '_', str(bundle))} = {profile}")
    lines += ["PROVISIONING_PROFILE_SPECIFIER = $(HZ_PROFILE_$(PRODUCT_BUNDLE_IDENTIFIER:c99extidentifier))",
              f"MARKETING_VERSION = {marketing}", f"CURRENT_PROJECT_VERSION = {build}", f"HEINZEL_SOURCE_REVISION = {revision}",
              f"HEINZEL_RELEASE_VERSION = {release or marketing}"]
    return "\n".join(lines) + "\n"


def save_submission(path: Path, record: dict[str, Any]) -> None:
    """Persist the submission boundary before invoking Apple, independently of the mutable status receipt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    with writers_turn():
        with partial.open("w") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        partial.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def verified_digests(artifacts: Any) -> bool:
    if not isinstance(artifacts, dict) or set(artifacts) != {"Heinzel.app", "HeinzelWidgets.appex"}:
        return False
    return all(isinstance(entry, dict) and set(entry) == {"info_sha256", "executable_sha256"}
               and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in entry.values())
               for entry in artifacts.values())


def compile_errors(text: str, limit: int = ERRORS_SHOWN) -> list[str]:
    """The first distinct compiler errors of an xcodebuild output as `File.swift:LINE: message` (base name only)."""
    found: list[str] = []
    for raw in text.splitlines():
        if (m := COMPILE_ERROR.match(raw.strip())) and (line := f"{Path(m['file']).name}:{m['line']}: {m['message'].strip()}") not in found:
            found.append(line)
            if len(found) == limit:
                break
    return found


def archive_app(ctx: Context, argv: list[str]) -> None:
    """xcodebuild archive with its whole output kept in the work directory. A compile error is deterministic: the
    reason names the errors and says to fix forward, never to run it again."""
    ctx.phase("archive_start")
    res = ctx.w.commands.run(argv, cwd=str(ctx.checkout), timeout=3600, env=ctx.env)
    text = "\n".join(part for part in (res.out or "", res.err or "") if part)
    log = ctx.work / ARCHIVE_LOG
    log.write_text(text)
    if not res.rc:
        ctx.phase("archive_end")
        return
    where = f"log: ios/work/v{ctx.version}/work/{ARCHIVE_LOG} in the state directory"
    if errors := compile_errors(text):
        more = len({line for line in text.splitlines() if COMPILE_ERROR.match(line.strip())}) > len(errors)
        raise IosFailed(f"code error, fix forward, do not rerun: {'; '.join(errors)}{' (more in the log)' if more else ''}; "
                        f"xcodebuild archive exited {res.rc}; {where}")
    lines = [line for line in text.splitlines() if line.strip()]
    raise IosFailed(f"xcodebuild archive exited {res.rc}: {lines[-1][:200] if lines else ''}; {where}")


def build_and_upload(ctx: Context, marketing: str, options: dict[str, Any], build: str, path: Path, record: dict[str, Any]) -> None:
    r = ctx.result
    archive = ctx.work / f"Heinzel-{ctx.version}-{build}.xcarchive"
    if archive.exists():  # preserve signing diagnostics from an earlier failure before submission
        archive = Path(tempfile.mkdtemp(prefix="retry-", dir=ctx.work)) / archive.name
    config = ctx.work / "signing.xcconfig"
    config.write_text(signing_xcconfig(options, marketing, build, r.revision, ctx.version))
    archive_app(ctx, ["xcodebuild", "archive", "-project", str(ctx.checkout / PROJECT), "-scheme", "Heinzel", "-configuration", "Release",
                      "-destination", "generic/platform=iOS", "-archivePath", str(archive), "-derivedDataPath", str(ctx.work / "derived"),
                      "-xcconfig", str(config), "-quiet"])
    r.steps.append(f"archived {marketing} ({build}) at {r.revision[:12]}")
    info = plistlib.loads((archive / "Products/Applications/Heinzel.app/Info.plist").read_bytes())
    if info.get("CFBundleShortVersionString") != marketing:
        raise IosFailed(f"the archive says version {info.get('CFBundleShortVersionString')}, not {marketing}")
    if RELEASE_KEY in info and info[RELEASE_KEY] != ctx.version:  # tags before the app showed it have no such key
        raise IosFailed(f"the archive says release {info[RELEASE_KEY]!r}, not {ctx.version}")
    ctx.run(["uv", "run", "--quiet", "--no-project", "--python", "3.12", "python", str(ctx.checkout / VERIFIER), "archive", str(archive),
             "--build", build, "--revision", r.revision], 300, "widget_configuration.py archive")
    r.steps.append("archive verified (widget_configuration.py archive)")
    upload = dict(options, manageAppVersionAndBuildNumber=False)  # the verified archive's numbers are the uploaded ones
    plist = ctx.work / "ExportOptions-upload.plist"
    plist.write_bytes(plistlib.dumps(upload))
    app = archive / "Products/Applications/Heinzel.app"
    digests = {}
    for bundle in (app, app / "PlugIns/HeinzelWidgets.appex"):
        info_bytes = (bundle / "Info.plist").read_bytes()
        info = plistlib.loads(info_bytes)
        executable = info["CFBundleExecutable"]
        if info.get("CFBundleShortVersionString") != marketing or not executable or Path(executable).name != executable:
            raise IosFailed("unexpected signed bundle marketing version or executable")
        digests[bundle.name] = {"info_sha256": hashlib.sha256(info_bytes).hexdigest(),
                                "executable_sha256": hashlib.sha256((bundle / executable).read_bytes()).hexdigest()}
    if ctx.before_upload is not None:
        ctx.before_upload()
    record.update(status="submitting", artifacts=digests)
    save_submission(path, record)
    ctx.phase("upload_start")
    ctx.testflight("upload", str(archive), "--plist", str(plist), "--export-path", str(ctx.work / "export"), timeout=UPLOAD_SECONDS)
    record["status"] = "submitted"
    save_submission(path, record)
    ctx.phase("upload_end")
    r.uploaded = True
    r.steps.append(f"uploaded build {build}")


@dataclass
class Confirmation:
    """What one confirmation remembers between its reads."""
    deadline: float
    assigned: bool = False  # the group was asked (once; a read App Store Connect did not answer does not count)
    refusal: GroupAssignmentRefused | None = None
    failures: int = 0  # reads in a row App Store Connect did not answer


def confirm(ctx: Context, build: str, wait_seconds: int, path: Path, record: dict[str, Any]) -> None:
    """Confirm TestFlight readiness: read App Store Connect every CONFIRM_POLL_SECONDS until VALID, in the internal
    group and IN_BETA_TESTING, at most `wait_seconds`. The group is asked for the build at the first VALID read (once;
    a group that takes its builds by itself makes that a no-op). A read App Store Connect does not answer (429, 5xx,
    timeout) is waited out with a back-off within the same bound; any other error ends it. Each change of what a read
    saw goes into the receipt."""
    r = ctx.result
    clock: Any = ctx.w.clock
    c = Confirmation(deadline=ctx.w.now() + wait_seconds)
    while True:
        try:
            outcome = confirm_read(ctx, build, path, record, c)
        except AscUnavailable as exc:
            c.failures += 1
            poll_seen(ctx, error=str(exc)[-120:])
            remaining = c.deadline - ctx.w.now()
            if remaining <= 0:
                raise IosFailed(f"{exc}; App Store Connect did not answer {c.failures} read(s) in a row until the end of {wait_seconds // 60} min") from exc
            clock.sleep(min(backoff(exc, c.failures), remaining))
            continue
        c.failures = 0
        if outcome == "done":
            return
        if outcome == "again":
            continue
        remaining = c.deadline - ctx.w.now()
        if remaining <= 0:
            where = f"{r.state}, beta {r.beta or '?'}" if r.in_group else f"{r.state}{', not in the internal group' if r.state == 'VALID' else ''}"
            if c.refusal and not r.in_group:
                raise IosFailed(f"{c.refusal}; build {build} did not appear in the group before the deadline")
            raise IosFailed(f"build {build} is {where} after {wait_seconds // 60} min; run the same command again")
        clock.sleep(min(CONFIRM_POLL_SECONDS, remaining))


def confirm_read(ctx: Context, build: str, path: Path, record: dict[str, Any], c: Confirmation) -> str:
    """One read of the confirmation: "done" (testers can install it), "again" (read at once: the group was just asked)
    or "wait" (the next poll). Raises IosFailed for a final state, AscUnavailable for a read to repeat."""
    r = ctx.result
    matches = [x for x in ctx.rows(build) if x["build"] == build]
    if len(matches) > 1 or (matches and matches[0]["short"] not in ("None", ctx.marketing)):
        raise IosFailed("ASC build number identifies another or ambiguous version")
    row = matches[0] if matches and matches[0]["short"] == ctx.marketing else None
    if row:
        listed(ctx, row, path, record)
    r.state = row["state"] if row else "NOT-LISTED"
    r.in_group = bool(row and row["in_group"])
    if not r.in_group:
        r.beta = ""
    if row and row["state"] in BAD_STATES:
        poll_seen(ctx)
        raise IosFailed(f"App Store Connect processing of build {build} ended {row['state']}")
    if row and row["expired"]:
        poll_seen(ctx)
        raise IosFailed(f"build {build} is expired")
    if row and row["state"] in DONE_STATES:
        ctx.phase("valid")
        if row["in_group"]:
            try:
                ready = beta_ready(ctx, build)
            except AscUnavailable:
                raise
            except IosFailed:
                poll_seen(ctx)  # the bad beta state is in the log before the stop
                raise
            poll_seen(ctx)
            if ready:
                ctx.phase("group")
                return "done"
            return "wait"
        if not c.assigned and ctx.w.now() < c.deadline:
            poll_seen(ctx)
            try:
                added = ctx.asc_build("assign", build)
            except GroupAssignmentRefused as exc:
                c.refusal = exc
                poll_seen(ctx, assign=f"refused: {str(exc)[-200:]}")
            else:
                if added:  # empty: already a member, or the group takes its builds by itself
                    r.steps.append(f"assigned build {build} to the internal group")
                poll_seen(ctx, assign=added.strip()[:200] or "nothing to add (a member already, or the group takes its builds by itself)")
            c.assigned = True
            return "again" if ctx.w.now() < c.deadline else "wait"  # re-read ASC at once after the assignment or the known refusal
    poll_seen(ctx)
    return "wait"


POLL_COUNTS = ("at", "last", "reads")


def poll_seen(ctx: Context, error: str = "", assign: str = "", wait: str = "") -> None:
    """Log what this read of the build saw (G1: where the wait for testers goes) in the running receipt: processing state,
    group, beta state; ERROR: App Store Connect did not answer; ASSIGN: its answer to the group request; WAIT: read while
    the publish was awaited. A read that saw what the entry before it saw (same run) is counted there (`reads`, `last`),
    anything else is a new entry `at` its time; the newest POLLS_KEPT entries are kept. Every read rewrites the receipt."""
    r = ctx.result
    now = iso(ctx.w.now())
    seen: dict[str, Any] = {"state": r.state, "in_group": r.in_group, "beta": r.beta, "run": iso(ctx.started),
                            **{k: v for k, v in (("error", error), ("assign", assign), ("wait", wait)) if v}}
    if r.polls and {k: v for k, v in r.polls[-1].items() if k not in POLL_COUNTS} == seen:
        last = r.polls[-1]
        r.polls = [*r.polls[:-1], {**last, "last": now, "reads": int(last.get("reads") or 1) + 1}]
    else:
        r.polls = [*r.polls, {"at": now, "last": now, "reads": 1, **seen}][-POLLS_KEPT:]
    write_running(ctx.w, r, ctx.started)


def listed(ctx: Context, row: dict[str, Any], path: Path, record: dict[str, Any]) -> None:
    """App Store Connect lists the build with its marketing version: stamp it and pin its ASC ID in the ledger."""
    ctx.phase("listed")
    if record.get("asc_id", row["id"]) != row["id"]:
        raise IosFailed("ASC build ID differs from the submitted build receipt")
    if "asc_id" not in record:
        record["asc_id"] = row["id"]
        save_submission(path, record)
    ctx.asc_id = row["id"]


def watch_before_publish(ctx: Context, build: str, path: Path, record: dict[str, Any]) -> AscUnavailable | None:
    """While the step waits for the publish, from the end of the upload on: read the build as the confirmation does
    (processing state, the group, the internal beta state) and log every read, so that `listed` and `valid` are Apple's
    times and the ledger knows the ASC ID of a build whose release never comes (a supersede names it). Read only: the
    group is never asked and nothing is confirmed before the publish. A failed read is logged, never a failure; one
    App Store Connect did not answer is returned, so that the wait before the next read backs off."""
    r = ctx.result
    try:
        rows = [x for x in ctx.rows(build) if x["build"] == build and x["short"] == ctx.marketing]
    except IosFailed as exc:
        poll_seen(ctx, error=str(exc)[-120:], wait="publish")
        return exc if isinstance(exc, AscUnavailable) else None
    row = rows[0] if len(rows) == 1 else None
    if row:
        listed(ctx, row, path, record)
    r.state = row["state"] if row else "NOT-LISTED"
    r.in_group = bool(row and row["in_group"])
    r.beta = r.beta if r.in_group else ""
    if row and row["state"] in DONE_STATES and not row["expired"]:
        ctx.phase("valid")
        if r.in_group:
            try:
                beta_ready(ctx, build)
            except IosFailed as exc:  # the confirmation after the publish reads it again and ends on a bad state
                poll_seen(ctx, error=str(exc)[-120:], wait="publish")
                return exc if isinstance(exc, AscUnavailable) else None
    poll_seen(ctx, wait="publish")
    return None


def beta_ready(ctx: Context, build: str) -> bool:
    """Testers can install it: IN_BETA_TESTING. A state that never becomes it fails at once."""
    r = ctx.result
    found = re.search(r"internalBuildState=(\S+)", ctx.asc_build("beta", build))
    r.beta = found[1] if found else "?"
    if r.beta in BETA_BAD:
        raise IosFailed(f"build {build} beta state is {r.beta}")
    return r.beta == BETA_OK


def set_notes(ctx: Context, build: str) -> None:
    """The release notes of the tag's GitHub release as the build's What to Test text."""
    res = ctx.w.commands.run(["gh", "release", "view", f"v{ctx.version}", "-R", ctx.w.repo, "--json", "body", "-q", ".body"], timeout=60)
    if res.rc or not (res.out or "").strip():
        raise IosFailed(f"the release notes of v{ctx.version} are unreadable (gh release view exited {res.rc})")
    notes = ctx.work / "what-to-test.txt"
    notes.write_text(f"Heinzel {ctx.version}\n\n{res.out.strip()}\n")
    until = ctx.w.now() + NOTES_WAIT_SECONDS
    failures = 0
    while True:
        try:
            ctx.asc_build("notes", build, str(notes))
            break
        except AscUnavailable as exc:  # testers have the build already: What to Test is retried briefly, then NOT-CLEAN
            failures += 1
            remaining = until - ctx.w.now()
            if remaining <= 0:
                raise IosFailed(f"{exc}; What to Test not set after {failures} tries") from exc
            ctx.w.clock.sleep(min(backoff(exc, failures), remaining))
    ctx.result.notes = True
    ctx.phase("notes")
    ctx.result.steps.append(f"What to Test set from the v{ctx.version} release notes")


def tool_of(w: Any, core_repo: Path, ref: str | None, work: Path) -> Path | None:
    """The testflight tool at REF of the core repository (setting ios_tool_ref); None: the tag's own."""
    if not ref:
        return None
    res = w.commands.run(["git", "-C", str(core_repo), "show", f"{ref}:{TESTFLIGHT}"], timeout=30)
    if res.rc or not res.out:
        raise IosFailed(f"{TESTFLIGHT} is not at {ref} in {core_repo}")
    tool = work / "testflight"
    tool.write_text(res.out)
    return tool


def stale_superseded(known: dict[str, Any], builds: dict[str, Any], version: str, supersede: str, revision: str) -> bool:
    """A certain upload of this version from another revision (a replaced tag, 0.9.83 build 58), and --supersede-build-id
    names exactly its recorded ASC build, which App Store Connect still lists as that build of this version. The caller
    has bound --expected-revision to the tag's commit and checked the replacement authority."""
    row = builds.get(supersede)
    return (known.get("revision") != revision and known.get("version") == version and known.get("status") == "submitted"
            and known.get("asc_id") == supersede and isinstance(row, dict) and row.get("build") == known.get("build")
            and row.get("short") == marketing_of(version))


def keep_history(path: Path, known: dict[str, Any]) -> None:
    """The superseded receipt, unchanged, under submissions/history/ before the replacement upload overwrites it."""
    kept = path.parent / "history" / f"{path.stem}-build{known['build']}.json"
    if kept.exists():
        if json.loads(kept.read_text()) != known:
            raise IosFailed(f"the history of {path.stem} already holds another receipt of build {known['build']}; reconcile it before retrying")
        return
    save_submission(kept, known)


def highest_build(builds: dict[str, Any], ledger: Path) -> int:
    """The highest build number App Store Connect or the ledger directory ever held; a superseded or never received
    upload (history/) keeps its number used."""
    kept = [json.loads(item.read_text()) for item in (*ledger.glob("v*.json"), *(ledger / "history").glob("v*.json"))]
    return max((int(row["build"]) for row in (*builds.values(), *kept)), default=0)


def received_late(ledger: Path, version: str, app: str, builds: dict[str, Any]) -> set[str]:
    """The ASC build IDs of uploads of VERSION or an earlier candidate of its X.Y.Z that were recorded as never received and
    that `ios-reconcile --build-id` settled when Apple listed them after all: bound to their source by that receipt."""
    found = set()
    for item in (ledger / "history").glob("v*.json"):
        known = json.loads(item.read_text())
        other, row = str(known.get("version") or ""), builds.get(str(known.get("asc_id") or ""))
        if (known.get("reconciled") == "received-late" and known.get("app") == app and VERSION.fullmatch(other) and marketing_of(other) == marketing_of(version)
                and vtuple(other) <= vtuple(version) and isinstance(row, dict) and str(row.get("build")) == str(known.get("build"))
                and row.get("short") == marketing_of(version)):
            found.add(str(known["asc_id"]))
    return found


def reconcile_hint(version: object) -> str:
    return f"reconcile it: sm release ios-reconcile {version}"


def source_build(ctx: Context, marketing: str, options: dict[str, Any], supersede: str) -> tuple[str, Path, dict[str, Any]]:
    inventory = json.loads(ctx.asc("inventory", timeout=180))
    app, builds = inventory["app"], inventory["builds"]
    if not isinstance(app, str) or not app or not isinstance(builds, dict):
        raise IosFailed("malformed ASC inventory")
    path = submission_path(ctx.w.state_dir, ctx.version)  # per release version: a candidate's ledger is never the final's
    submissions = {item: json.loads(item.read_text()) for item in path.parent.glob("v*.json")}
    for known in submissions.values():
        if known["app"] != app:
            raise IosFailed("submission ledger belongs to a different app")
    if path in submissions and supersede and stale_superseded(submissions[path], builds, ctx.version, supersede, ctx.result.revision):
        known = submissions.pop(path)
        keep_history(path, known)
        ctx.result.steps.append(f"superseding build {known['build']} of {str(known['revision'])[:12]}, not the tag's commit; its receipt kept as history")
    if path in submissions:
        known = submissions[path]
        if (known["revision"] != ctx.result.revision or known["version"] != ctx.version or known["status"] != "submitted"
                or not verified_digests(known.get("artifacts"))):
            fix = (f"supersede it with sm release ios {ctx.version} --supersede-build-id {known.get('asc_id')} --expected-revision {ctx.result.revision}"
                   if ctx.version == marketing else  # a pre-release never has the replacement authority (snapshot refuses it)
                   "a replaced candidate tag is not superseded: cut the next candidate")
            hint = (f"; build {known['build']} is from {str(known['revision'])[:12]}, not the tag's commit {ctx.result.revision[:12]}: {fix}"
                    if known.get("revision") != ctx.result.revision and known.get("status") == "submitted" and known.get("asc_id") else "")
            if known["status"] == "submitting":
                hint = f"; {reconcile_hint(ctx.version)}"
            raise IosFailed(f"existing submission has different source or an uncertain upload; reconcile it before retrying{hint}")
        if supersede and known.get("superseded_id") != supersede:
            raise IosFailed("replacement ASC ID differs from the submitted build receipt")
        build = known["build"]
        ids = [key for key, row in builds.items() if row["build"] == build]
        if len(ids) > 1 or ("asc_id" in known and ids != [known["asc_id"]]):
            raise IosFailed("submitted build ID is missing or ambiguous in ASC")
        ctx.result.steps.append(f"resuming verified {marketing} ({build}) at {ctx.result.revision[:12]}")
        return build, path, known
    if unsettled := [known for known in submissions.values() if known["status"] != "submitted"]:
        raise IosFailed(f"another release has an uncertain upload; reconcile it before allocating: {reconcile_hint(unsettled[0].get('version'))}")
    if any(not row["short"] and not row["expired"] for row in builds.values()):
        raise IosFailed("ASC has a build without a marketing version; wait for its identity before allocating")
    candidates, unlisted = earlier_candidates(submissions, path, ctx.version, builds)
    late = received_late(path.parent, ctx.version, app, builds)
    mine = [r for r in builds_of([dict(row, id=key) for key, row in builds.items()], marketing) if r["id"] not in candidates | late]
    if mine and all(r["state"] in BAD_STATES for r in mine):
        raise IosFailed(f"every build of {marketing} in App Store Connect failed processing ({', '.join(r['build'] for r in mine)}); a person decides")
    if (mine or supersede) and (len(mine) != 1 or mine[0]["id"] != supersede):
        if len(mine) == 1 and (previous := unlisted.get(mine[0]["id"])):
            revision = submissions[submission_path(ctx.w.state_dir, previous)].get("revision")
            if published_candidate(ctx, previous, revision):
                raise IosFailed(f"existing build has no verified source receipt; rerun sm release ios {previous} to confirm its App Store Connect ID")
            raise IosFailed(f"existing build has no verified source receipt; publication of v{previous} at the submitted commit is unverified")
        lost = [str(json.loads(item.read_text()).get("version")) for item in (path.parent / "history").glob(f"v*-build{mine[0]['build']}.json")
                if json.loads(item.read_text()).get("status") == "not-received"] if mine else []
        if lost:
            raise IosFailed(f"existing build has no verified source receipt; Apple lists build {mine[0]['build']} of {lost[0]}, recorded as never received: {reconcile_hint(lost[0])}")
        raise IosFailed("existing build has no verified source receipt; explicitly supersede its exact ASC ID and pin the release revision")
    build = str(highest_build(builds, path.parent) + 1)  # above every ASC and ledger build: a final never reuses its candidates' numbers
    record = {"app": app, "version": ctx.version, "revision": ctx.result.revision, "build": build}
    if supersede:
        record["superseded_id"] = supersede
    ctx.result.build = build
    build_and_upload(ctx, marketing, options, build, path, record)
    return build, path, record


def published_candidate(ctx: Context, version: str, revision: object) -> bool:
    """Direct confirmation has no publish gate. Offer it only after publication with the original tag still in place."""
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
        return False
    tag = f"v{version}"
    try:
        res = ctx.w.commands.run(["gh", "release", "view", tag, "-R", ctx.w.repo, "--json", "tagName,isDraft,publishedAt"], timeout=60)
        data = json.loads(res.out) if not res.rc else None
        if not isinstance(data, dict) or data.get("tagName") != tag or data.get("isDraft") is not False:
            return False
        published = datetime.datetime.fromisoformat(str(data.get("publishedAt")))
        return published.tzinfo is not None and remote_tag_commit(ctx.w, ctx.checkout, version) == revision
    except (IosFailed, OSError, ValueError):
        return False


def earlier_candidates(submissions: dict[Path, dict[str, Any]], path: Path, version: str, builds: dict[str, Any]) -> tuple[set[str], dict[str, str]]:
    """The ASC build IDs of the certain uploads of earlier release candidates of VERSION's marketing version (0.9.99rc1
    for 0.9.99rc2 or 0.9.99): App Store Connect lists them under the same X.Y.Z, and their own ledger binds them to their
    source, so they are not unbound builds of VERSION. A candidate's ledger counts only when it is as good as one this tool
    would resume: submitted, verified artifact digests, and its recorded asc_id the one ASC row of its build number under
    this X.Y.Z. Anything else under that X.Y.Z (a later candidate, a final before a candidate, an uncertain, unlisted,
    forged or contradicted receipt) stays unbound and refuses allocation; a candidate uploaded but never listed is run once
    more so that it is confirmed. The second mapping is advice only: no missing ID exempts a build."""
    marketing, mine = marketing_of(version), vtuple(version)
    found = set()
    unlisted: dict[str, str] = {}
    for item, known in submissions.items():
        other = str(known.get("version") or "")
        if not (item != path and VERSION.fullmatch(other) and other != marketing_of(other) and marketing_of(other) == marketing
                and vtuple(other) < mine and known.get("status") == "submitted" and item.name == f"v{other}.json"
                and verified_digests(known.get("artifacts"))):
            continue
        rows = [key for key, row in builds.items() if isinstance(row, dict) and row.get("build") == str(known.get("build"))]
        if len(rows) == 1 and builds[rows[0]].get("short") == marketing:
            if known.get("asc_id") == rows[0]:
                found.add(rows[0])
            elif "asc_id" not in known and sum(str(s.get("build")) == str(known["build"]) for s in submissions.values()) == 1:
                unlisted[rows[0]] = other
    return found, unlisted


Gate = Callable[[float], "str | None"]
"""The wait of a step started at the tag: called with at most how long to wait now; "" once the release is published,
a reason when it never will be in this call, None while it is still awaited."""
UNPUBLISHED = "of an unpublished tag, internal group only"
"""Owner decision 2026-12-15 (zh04n): the internal group takes builds by itself and holds only the owner's devices, so a
build of a tag that is not (yet) published may reach it; it is said, never gated or hidden."""


def unconfirmed(data: dict[str, Any] | None) -> bool:
    """A receipt of a step started at the tag that has not seen its release published: its build (if uploaded) is one
    of an unpublished tag, in the internal group at most."""
    phases = (data or {}).get("phases")
    return isinstance(phases, dict) and "publish_wait" in phases and "published" not in phases


def unconfirmed_build(state_dir: Path, version: str, commit: str) -> dict[str, str] | None:
    """The build of an ended step that started at the tag COMMIT and never saw its release published, with a certain
    upload of that commit (or none); None for anything else (a published, clean, running or foreign build). Such a build
    is no release surface: `--replace-tag` may replace the tag and supersedes it (`mark_superseded`)."""
    data = read_receipt(state_dir, version)
    if not data or data.get("running") or data.get("clean"):
        return None
    path = submission_path(state_dir, version)
    raw = data.get("phases")
    phases: dict[str, Any] = raw if isinstance(raw, dict) else {}
    never_uploaded = not data.get("uploaded") and "upload_start" not in phases and not path.exists()  # the ledger is written before any upload
    if never_uploaded and "published" not in phases and data.get("revision") in ("", commit):
        return {"build": "", "revision": commit, "asc_id": ""}  # it stopped before any upload (checkout, inventory, archive): no build exists
    if not unconfirmed(data) or data.get("revision") != commit:
        return None
    try:
        sub = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        return None
    if not isinstance(sub, dict) or (sub and (sub.get("revision") != commit or sub.get("status") != "submitted")):
        return None
    return {"build": str(data.get("build") or ""), "revision": commit, "asc_id": str(sub.get("asc_id") or "")}


def mark_superseded(state_dir: Path, version: str, why: str) -> None:
    """NOT-CLEAN and superseded, evidence kept: the receipt as it was goes to ios/history/ first, the submission ledger
    is not touched (a later run of the new tag names its build and ASC ID to supersede)."""
    target = receipt_dir(state_dir) / f"v{version}.json"
    data = json.loads(target.read_text())
    if data.get("superseded"):
        return  # marked already (a rerun): idempotent
    kept = receipt_dir(state_dir) / "history" / f"v{version}-build{data.get('build') or 'none'}.json"
    if not kept.exists():
        save_submission(kept, data)
    data.update(clean=False, running=False, superseded=why, reason=f"{why} (was: {str(data.get('reason') or '')[:300]})")
    partial = target.with_suffix(".json.partial")
    partial.write_text(json.dumps(data, indent=2) + "\n")
    partial.replace(target)


def held_before_upload(ctx: Context, core_repo: Path, gate: Gate) -> None:
    """A candidate with a proven commit: archived and signed beside the Mac release, uploaded only once that is
    published. The internal group gets every uploaded build by itself (Apple: hasAccessToAllBuilds cannot be changed), so
    a build uploaded earlier would reach testers before, or without, its release. A withdrawn or refused one is never uploaded."""
    ctx.phase("publish_wait")
    while (reason := gate(CONFIRM_POLL_SECONDS)) is None:
        pass  # the gate itself waits, and ends the wait at its own limit
    if reason:
        raise IosFailed(f"{reason}; archived, nothing uploaded")
    if (now := remote_tag_commit(ctx.w, core_repo, ctx.version)) != ctx.result.revision:
        raise IosFailed(f"at publish origin's v{ctx.version} is {now[:12]}, not the archived {ctx.result.revision[:12]}; nothing uploaded")
    ctx.phase("published")


def held_for_publish(ctx: Context, core_repo: Path, gate: Gate, path: Path, record: dict[str, Any]) -> None:
    """A step started at the tag: the uploaded build waits for the signed Mac release (reading App Store Connect only),
    then is proved to be its source before anything confirms it. Origin's tag must still peel to the commit this build
    was archived from (a tag deleted or moved after the upload: the build is not the release, NOT-CLEAN, and a later
    run supersedes it as for a replaced tag)."""
    ctx.phase("publish_wait")
    build = ctx.result.build
    wait, failures = CONFIRM_POLL_SECONDS, 0
    while (reason := gate(wait)) is None:  # the gate cuts every wait to its own limit and ends it at the publish
        if (failed := watch_before_publish(ctx, build, path, record)) is None:
            wait, failures = CONFIRM_POLL_SECONDS, 0
        else:  # App Store Connect did not answer: back off (and honour Retry-After) as the confirmation does
            failures += 1
            wait = backoff(failed, failures)
    if reason:
        raise IosFailed(f"{reason}; build {build} {UNPUBLISHED}, uploaded and not confirmed")
    ctx.phase("published")
    try:
        now = remote_tag_commit(ctx.w, core_repo, ctx.version)
    except IosFailed:
        raise IosFailed(f"at publish origin's v{ctx.version} is unreadable (deleted?); build {build} {UNPUBLISHED}, not confirmed") from None
    if now != ctx.result.revision or record.get("revision") != ctx.result.revision:
        raise IosFailed(f"at publish origin's v{ctx.version} is {now[:12]}, but build {build} was archived from "
                        f"{str(record.get('revision') or ctx.result.revision)[:12]}: it is not the release (a build of a moved tag, internal group only), nothing confirmed")
    ctx.result.steps.append(f"release v{ctx.version} published at {now[:12]}, the commit of build {build}")


def safe_cause(exc: BaseException) -> str:
    """Only public termination reasons and numeric exit statuses: a worker's exception text may contain secrets."""
    cause = "unexpected termination"
    for known in (RuntimeError, ValueError, TypeError, KeyError, OSError):
        if isinstance(exc, known):
            cause = known.__name__
            break
    if isinstance(exc, SystemExit):
        code = exc.code
        cause = f"SystemExit: {code}" if type(code) is int and 0 <= code <= 255 else "SystemExit"
    elif isinstance(exc, KeyboardInterrupt):
        cause = "KeyboardInterrupt"
    elif isinstance(exc, GeneratorExit):
        cause = "GeneratorExit"
    return cause


def fatal_reason(exc: BaseException) -> str:
    return f"the TestFlight step died ({safe_cause(exc)})"


def publish(w: Any, version: str, core_repo: Path, work_root: Path, wait_seconds: int = 1800, *, supersede: str = "", expected_revision: str = "",
            gate: Gate | None = None, proven: str = "") -> IosResult:
    """The whole step; never raises for a failure: the result (and its receipt) says why. `gate`: the step started at
    the tag (`held_for_publish`): archive and upload run at once, confirming waits for the published release. `proven`: the
    candidate's commit after the check of its tag (`rc_branch.proven_commit`): only that commit is checked out, and the
    upload waits for the published release too (`held_before_upload`)."""
    result = IosResult(version=version)
    if not VERSION.fullmatch(version):
        result.reason = "VERSION must be X.Y.Z or X.Y.ZrcN"
        return result
    work_root.mkdir(parents=True, exist_ok=True)
    requested = w.now()
    lock = attempt_lock(work_root)
    if lock is None:
        result.reason = LOCK_REASON
        return result
    base = work_root / f"v{version}"
    checkout, work = base / "src", base / "work"
    started = w.now()
    result.phases.update(requested=iso(requested), lock=iso(started))  # the lock is never waited for: held or NOT-CLEAN at once
    before = read_receipt(w.state_dir, version)
    write_running(w, result, started)
    beat = Heartbeat(w, result, started).__enter__()
    try:
        result.revision = commit_of(w, core_repo, version)
        if bool(supersede) != bool(expected_revision) or (expected_revision and expected_revision != result.revision):
            raise IosFailed("superseding requires the exact ASC build ID and matching official release revision")
        path = submission_path(w.state_dir, version)
        prior = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(prior, dict):
            raise IosFailed("malformed iOS submission ledger")
        if supersede or prior.get("superseded_id"):
            try:
                require_replacement_authority(w, version, result.revision, core_repo)
            except ValueError as exc:
                raise IosFailed(str(exc)[:200]) from exc  # the acceptance checks explain which proof failed
        if proven and proven != result.revision:
            raise IosFailed(f"tag v{version} is {result.revision[:12]}, but {proven[:12]} was proven; nothing checked out")
        fresh_checkout(w, core_repo, checkout, result.revision)
        stamp_phase(w, result, started, "checkout")
        work.mkdir(parents=True, exist_ok=True)
        developer = w.settings.get("ios_developer_dir")
        env = child_environment(DEVELOPER_DIR=str(Path(str(developer)).expanduser())) if developer else child_environment()
        ctx = Context(w=w, version=version, checkout=checkout, work=work, env=env, result=result,
                      tool=tool_of(w, core_repo, w.settings.get("ios_tool_ref"), work), started=started)
        if proven and gate is not None:
            ctx.before_upload = lambda: held_before_upload(ctx, core_repo, gate)
        marketing, options = tag_facts(ctx)
        build, path, record = source_build(ctx, marketing, options, supersede)
        result.build = build
        if before and before.get("build") == build and before.get("revision") == result.revision and isinstance(before.get("phases"), dict):
            kept = {k: str(before["phases"][k]) for k in ("archive_start", "archive_end", "upload_start", "upload_end", "listed", "valid")
                    if before["phases"].get(k)}
            merged = {**kept, **result.phases}  # a resume keeps when its build was archived, uploaded, listed and VALID
            result.phases = {k: merged[k] for k in PHASES if k in merged}
            if isinstance(before.get("polls"), list):  # and what the runs before it read (each entry names its run)
                result.polls = [p for p in before["polls"] if isinstance(p, dict)][-POLLS_KEPT:]
        if gate is not None:
            held_for_publish(ctx, core_repo, gate, path, record)
        confirm(ctx, build, wait_seconds, path, record)
        set_notes(ctx, build)
        result.clean = True
    except IosFailed as exc:
        result.reason = str(exc)
    except Exception as exc:
        result.reason = fatal_reason(exc)
    except BaseException as exc:
        # Finalize this attempt under ios.lock before the worker reports the interruption.
        result.reason = fatal_reason(exc)
        raise
    finally:
        beat.__exit__()  # stopped before the final receipt: no beat overwrites it with `running`
        drop_checkout(w, core_repo, checkout)
        if result.clean:
            shutil.rmtree(work, ignore_errors=True)  # a failed run keeps its archive and logs for the person who looks
        ended = w.now()
        if result.clean:  # a later run that only verifies the same build keeps the time testers got it
            same = before is not None and before.get("clean") is True and before.get("build") == result.build and before.get("revision") == result.revision
            result.delivered = (delivered_at(before) if same else "") or datetime.datetime.fromtimestamp(ended, datetime.UTC).isoformat(timespec="seconds")
        write_receipt(w.state_dir, result, started, ended=ended)
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    return result


def commit_of(w: Any, core_repo: Path, version: str) -> str:
    verify = ["git", "-C", str(core_repo), "rev-parse", "--verify", f"refs/tags/v{version}^{{commit}}"]
    res = w.commands.run(verify, timeout=30)
    if res.rc:  # the release tagged on GitHub: this checkout has not fetched it yet
        fetching.fetch(["git", "-C", str(core_repo), "fetch", "--no-tags", "origin", f"refs/tags/v{version}:refs/tags/v{version}"], run=w.commands.run, timeout=300)
        res = w.commands.run(verify, timeout=30)
    sha = (res.out or "").strip()
    if res.rc or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise IosFailed(f"tag v{version} is not in {core_repo}, and fetching it from origin did not bring it")
    remote = remote_tag_commit(w, core_repo, version)
    if remote != sha:
        raise IosFailed(f"the local tag v{version} is {sha[:12]}, but origin's v{version} is {remote[:12]} (the tag was replaced); "
                        f"nothing archived. Fetch it: git -C {core_repo} fetch --no-tags origin +refs/tags/v{version}:refs/tags/v{version}, "
                        "then run the same command again")
    return sha


def remote_tag_commit(w: Any, core_repo: Path, version: str) -> str:
    """The commit origin's vX peels to, read before anything is archived: a local tag that a replacement left behind
    (git never moves an existing tag on a plain fetch) would put another source on TestFlight (0.9.83, build 58)."""
    ref = f"refs/tags/v{version}"
    res = fetching.fetch(["git", "-C", str(core_repo), "ls-remote", "origin", ref, f"{ref}^{{}}"], run=w.commands.run, timeout=60)
    rows = {name: sha for sha, _, name in (line.partition("\t") for line in (res.out or "").splitlines())}
    sha = rows.get(f"{ref}^{{}}") or rows.get(ref) or ""
    if res.rc or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise IosFailed(f"cannot read origin's tag v{version} (git ls-remote exited {res.rc}); nothing archived")
    return sha


def fresh_checkout(w: Any, core_repo: Path, checkout: Path, sha: str) -> None:
    drop_checkout(w, core_repo, checkout)
    res = w.commands.run(["git", "-C", str(core_repo), "worktree", "add", "--detach", "-f", str(checkout), sha], timeout=300)
    if res.rc:
        raise IosFailed(f"git worktree add of {sha[:12]} exited {res.rc}")


def drop_checkout(w: Any, core_repo: Path, checkout: Path) -> None:
    if checkout.exists():
        w.commands.run(["git", "-C", str(core_repo), "worktree", "remove", "--force", str(checkout)], timeout=120)
    shutil.rmtree(checkout, ignore_errors=True)
    w.commands.run(["git", "-C", str(core_repo), "worktree", "prune"], timeout=60)
