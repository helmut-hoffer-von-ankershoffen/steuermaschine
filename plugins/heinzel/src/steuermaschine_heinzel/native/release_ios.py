"""release ios: the iOS app of a Core release on TestFlight, one build per release version (logic: release_lib/ios.py).

`run(world, version)` is the importable step. `sm release resume X --live` starts it when the release tag exists on its
merge commit (`Stage`): archive and upload of the tag's commit run while the Mac release is signed; confirming the build
(processing, the INTERNAL TestFlight group, What to Test) waits until the signed GitHub release is published and origin's
tag still peels to the archived commit. It does not wait for the verdict and marks no release (no LIVE-OK, acceptance or
Latest). The internal group takes builds by itself and holds only the owner's devices: a build of a tag not (yet)
published may reach it (owner decision 2026-12-15); the receipt and `sm why` say so (`ios.UNPUBLISHED`) until the
publish confirms it. Anything wider (an external group, beta review, the App Store) is not done here and
stays behind ACCEPTED. A failure is NOT-CLEAN and an alarm; it never touches the published release, the verdict or the
Mini update, and none of those stops it.
"""

from __future__ import annotations

import contextlib
import threading
import time
from pathlib import Path

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse, Wait
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, writers_beside, writers_paused

from .go import world
from .go_lib import probes
from .release_lib import ios, ios_reconcile

PUBLISH_WAIT_MINUTES = 45  # below ios.STUCK_SECONDS: a healthy wait never raises the stuck alarm


class IosSettings(BaseModel):
    ios_core_repo: Path | None = Field(None, description="The Core git repository the release tag is checked out from (a worktree per run). None: the setting queue_core_repo.")
    ios_developer_dir: Path | None = Field(None, description="DEVELOPER_DIR for xcodebuild. None: the Xcode that xcode-select names.")
    ios_wait_minutes: int = Field(ios.CONFIRM_WAIT_MINUTES, description=(
        "How long `sm release ios` waits for App Store Connect to process the build until testers can install it "
        "(Apple took 70 min for 0.9.99rc1); longer is NOT-CLEAN. The stuck alarm follows it."))
    ios_publish_wait_minutes: int = Field(45, description="Minutes a TestFlight step started at the tag waits for the published release (below the stuck alarm); longer is NOT-CLEAN.")
    ios_tool_ref: str | None = Field(None, description="A git ref of the Core repository for apple/scripts/testflight (tags older than its notes and beta verbs). None: the tag's own.")


class ReleaseIos(Model):
    """One release version on TestFlight. Exit 0 only when the build is VALID and in the internal group."""

    version: str
    clean: bool
    build: str = ""
    revision: str = ""
    uploaded: bool = Field(False, description="This call built and uploaded the build; False: App Store Connect held it already (verify only).")
    state: str = Field("", description="The App Store Connect processing state last seen.")
    in_group: bool = False
    reason: str = ""
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return 0 if self.clean else 1


def run(w: probes.World, version: str, *, supersede: str = "", expected_revision: str = "", gate: ios.Gate | None = None, proven: str = "") -> ReleaseIos:
    s = w.settings or {}
    repo = s.get("ios_core_repo") or s.get("queue_core_repo") or w.core
    if not repo:  # NOT-CLEAN with a receipt, not a refusal: the release driver and the follower call this and must go on
        done = ios.IosResult(version=version, reason="`sm release ios` checks out the release tag: set ios_core_repo (or queue_core_repo) in [heinzel]")
        ios.write_initial_failure(w.state_dir, done, w.now())  # started and ended now: nothing ran
        return ReleaseIos(version=version, clean=False, uploaded=done.uploaded, state=done.state, reason=done.reason, lines=done.lines())
    with writers_paused():  # an archive, an upload and Apple's processing take an hour: the lock is taken for each receipt
        done = ios.publish(w, version, Path(str(repo)).expanduser(), ios.receipt_dir(w.state_dir) / "work", int(s.get("ios_wait_minutes") or ios.CONFIRM_WAIT_MINUTES) * 60,
                       supersede=supersede, expected_revision=expected_revision, gate=gate, proven=proven)
    return ReleaseIos(version=done.version, clean=done.clean, build=done.build, revision=done.revision, uploaded=done.uploaded, state=done.state,
                      in_group=done.in_group, reason=done.reason, lines=done.lines())


@native("release ios", writes=True, help=H(
    "Put the iOS app of one Core release on TestFlight and confirm it reached the internal group.",
    "Use after a release is published when `sm release status` shows ios NOT-CLEAN; `sm release resume X --live` starts it itself at publish.",
    "checks the tag out in a worktree, archives with xcodebuild, verifies, uploads to App Store Connect, assigns to the internal group, sets What to Test; writes ios/vX.Y.Z.json.",
    "sm release ios 0.9.54", "sm release status",
    "Marketing version: the tag's pyproject version (must equal VERSION) without a candidate's rcN: 0.9.99rc1 uploads as 0.9.99.\n"
    "Build number: one above the highest build App Store Connect or the ledger holds, so a final after its candidate gets a higher one.\n"
    "HEINZEL_SOURCE_REVISION: the tag's commit. Signing: the tag's ExportOptions-testflight.plist.\n"
    "Done means VALID, in the internal group, internal beta state IN_BETA_TESTING, and What to Test set from the tag's GitHub\n"
    "release notes. Processing longer than ios_wait_minutes (120), an invalid binary or a bad beta state is NOT-CLEAN and an alarm;\n"
    "App Store Connect not answering (429, 5xx, timeout) is waited out with a back-off within that bound.\n"
    "Retries resume a verified submission. A pre-existing unbound build requires an explicit replacement pinned to its ASC ID and the tag revision.\n"
    "The last line is `IOS-OK X.Y.Z build N ...` (exit 0) or `IOS NOT-CLEAN X.Y.Z: reason` (exit 1)."))
def release_ios(version: str = typer.Argument(..., metavar="VERSION", help="The exact released Core version X.Y.Z or build X.Y.ZrcN; its tag vVERSION must exist."),
        supersede: str = typer.Option("", "--supersede-build-id", help=("Replace one existing build for VERSION by ASC ID: an unbound one, or the one a receipt from another revision records "
                    "(a replaced tag). Finals only: a replaced candidate tag is not superseded, cut the next candidate.")),
        expected_revision: str = typer.Option("", "--expected-revision", help="Required final tag commit when replacing an unbound build.")) -> ReleaseIos:
    if not ios.VERSION.fullmatch(version):
        raise Refuse("VERSION must be an exact X.Y.Z or X.Y.ZrcN", "sm release ios 0.9.54", code=2)
    return run(world(), version, supersede=supersede, expected_revision=expected_revision)


class IosReconciled(Model):
    """What App Store Connect shows for one uncertain upload, and whether it is settled now."""

    version: str
    settled: bool
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return 0 if self.settled else 1


@native("release ios-reconcile", writes=True, help=H(
    "Settle one uncertain TestFlight upload from what App Store Connect lists; until then no version gets a new build.",
    "Use when `sm release ios` says `uncertain upload`: first without an option (it only looks), then with the option its NEXT line names.",
    "with --build-id or --not-received: the upload ledger of VERSION on this machine; nothing at Apple. Without them: nothing.",
    "sm release ios-reconcile 0.9.99rc3", "the NEXT line it prints, then sm release ios VERSION",
    "--build-id ID: Apple received it. Accepted only when App Store Connect lists exactly this build number under this X.Y.Z with this ID.\n"
    "--not-received: Apple lists no build of this number 150 min after the upload was started and no process here still uploads it;\n"
    "the number is never used again. When Apple lists the build after all, --build-id settles that too.\n"
    "The ledger is this Mac's: a build with the same number uploaded from another Mac cannot be told apart.\n"
    "Exit 0 settled, 1 looked only or refused, 75 while another TestFlight step holds the lock."))
def release_ios_reconcile(version: str = typer.Argument(..., metavar="VERSION", help="The release version whose upload is uncertain: X.Y.Z or X.Y.ZrcN."),
        build_id: str = typer.Option("", "--build-id", metavar="ID", help="The App Store Connect build ID Apple lists for this upload: record it as received."),
        not_received: bool = typer.Option(False, "--not-received", help="Record that Apple never received this upload.")) -> IosReconciled:
    again = f"sm release ios-reconcile {version}"
    if not ios.VERSION.fullmatch(version) or (build_id and not_received):
        raise Refuse("give one exact version X.Y.Z or X.Y.ZrcN, and --build-id ID or --not-received, not both", "sm release ios-reconcile 0.9.54", code=2)
    w = world()
    s = w.settings or {}
    repo = s.get("ios_core_repo") or s.get("queue_core_repo") or w.core
    if not repo:
        raise Refuse("the release tag is read from the Core repository: set ios_core_repo (or queue_core_repo) in [heinzel]", "sm self config")
    work_root = ios.receipt_dir(w.state_dir) / "work"
    work_root.mkdir(parents=True, exist_ok=True)
    lock = ios.attempt_lock(work_root)
    if lock is None:
        raise Wait(ios.LOCK_REASON, "the running TestFlight step")
    try:
        settled, lines = ios_reconcile.reconcile(w, version, Path(str(repo)).expanduser(), work_root, build_id=build_id.strip(), not_received=not_received)
    except ios.IosFailed as refused:
        raise Refuse(str(refused), again) from None
    finally:
        lock.close()
    return IosReconciled(version=version, settled=settled, lines=lines)


def deferred(version: str) -> str:
    return f"ios: v{version} deferred because another TestFlight step held the lock"


def stage(w: probes.World, version: str, gate: ios.Gate | None = None, proven: str = "") -> list[str]:
    """The step (PROVEN: the candidate's proven commit, `ios.publish`) as `sm release resume X --live` runs it: its lines. It never raises: a refusal (no repository set)
    or any other error is NOT-CLEAN with its reason, written to the receipt so that the alarm `ios:VERSION` holds."""
    try:
        result = run(w, version, gate=gate, proven=proven)
        return [deferred(version)] if result.reason == ios.LOCK_REASON else result.lines
    except Exception as exc:  # the published release and the Mini proof must survive any failure here
        failed = ios.IosResult(version=version, reason=ios.fatal_reason(exc))
        with contextlib.suppress(Exception):
            ios.write_initial_failure(w.state_dir, failed, w.now())
        return failed.lines()


class Stage:
    """The TestFlight step of one driver call, beside the release: `start` at the tag returns at once (the step runs in
    its own thread with the caller's context) and archives and uploads the tag's commit; `at_published` lets it confirm
    the build; `release_ended` says the call is over, so a step whose release was never published stops NOT-CLEAN;
    `lines` waits for it. None of them raises, and the release never waits for the step: a NOT-CLEAN build cannot hold
    publishing, PyPI, compose, acceptance or the Mini update, nor they the build."""

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.found: list[str] = []
        self.blocked: tuple[probes.World, float] | None = None
        self.version = ""
        self.published = False
        self.ended = False
        self.changed = threading.Condition()

    @property
    def started(self) -> bool:
        return self.thread is not None

    def start(self, version: str, proven: str = "") -> None:
        if self.thread is not None:
            return
        try:  # the hook must never stop the release (the tag hook runs before the merge freeze lifts): any error is said
            w, context = world(), writers_beside()  # the caller may give the writers' lock back while the step runs
            limit = 60.0 * int((getattr(w, "settings", None) or {}).get("ios_publish_wait_minutes") or PUBLISH_WAIT_MINUTES)
            until = time.monotonic() + limit  # counted from the tag

            def work() -> None:
                try:
                    self.found = context.run(stage, w, version, lambda seconds: self.wait_published(version, until, seconds), proven)
                    if self.found == [deferred(version)]:
                        self.blocked = w, w.now()
                except BaseException as exc:  # `stage` catches every Exception: this is the rest, said and never lost
                    self.found = [f"IOS NOT-CLEAN {version}: {ios.fatal_reason(exc)}; sm release ios {version}"]

            thread = threading.Thread(target=work, name=f"release-ios-{version}")
            thread.start()
        except Exception as exc:  # the release goes on; the publish hook or the fallback after ACCEPTED tries again
            self.found = [f"ios: not started ({ios.safe_cause(exc)})"]
            return
        self.version, self.thread = version, thread

    def at_published(self, version: str) -> None:
        """The signed release is published: start the step if the tag hook did not (a resume past the tag), and let it confirm."""
        self.start(version)
        with self.changed:
            self.published = True
            self.changed.notify_all()

    def release_ended(self) -> None:
        """The release call is over (done, stopped or raised): a step still waiting for the publish stops."""
        with self.changed:
            self.ended = True
            self.changed.notify_all()

    def wait_published(self, version: str, until: float, seconds: float) -> str | None:
        """The gate of the step (release_lib/ios.Gate): waits at most `seconds`; "" once published, a reason when the
        release call ended without it or the wait from the tag passed `until`, None while it is still awaited."""
        with self.changed:
            self.changed.wait_for(lambda: self.published or self.ended, timeout=max(0.0, min(seconds, until - time.monotonic())))
            if self.published:
                return ""
            if self.ended:
                return f"the release v{version} was not published by this release call; sm release ios {version} once it is"
        if time.monotonic() >= until:
            return f"the release v{version} was not published in time after its tag; sm release ios {version} once it is"
        return None

    def lines(self) -> list[str]:
        self.release_ended()
        if self.thread is not None:
            self.thread.join()
        # A concurrent worker may have finished while the release ran. Show its receipt
        # only for this version and wait, never as success of this call.
        if self.blocked is not None:
            w, since = self.blocked
            data = ios.read_receipt(w.state_dir, self.version) or {}
            ended = data.get("ended")
            if (isinstance(ended, (int, float)) and since <= ended <= w.now() and data.get("running") is False
                    and data.get("clean") is True and data.get("state") == "VALID" and data.get("in_group") is True
                    and data.get("beta") == "IN_BETA_TESTING" and str(data.get("build", "")).isdigit()):
                return [*self.found, ios.summary(data)]
        return self.found

    def still_running(self) -> str:
        """For a caller that stops with an error while the step runs: the line to say, so that the wait at the end of
        the process (the thread is not a daemon: an upload is never cut off) is not silent. Empty when nothing runs."""
        if self.thread is None or not self.thread.is_alive():
            return ""
        return (f"ios: the TestFlight step of v{self.version} is still running and this command waits for it; "
                f"its receipt ios/v{self.version}.json holds the result (sm release status)")
