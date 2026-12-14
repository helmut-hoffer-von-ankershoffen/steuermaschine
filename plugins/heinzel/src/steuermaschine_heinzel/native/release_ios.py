"""release ios: the iOS app of a Core release on TestFlight, one build per release version (logic: release_lib/ios.py).

`run(world, version)` is the importable step. `sm release resume X --live` starts it when the signed GitHub release is
published, beside PyPI, compose and acceptance (`Stage`): the build goes to the INTERNAL TestFlight group only, so it
does not wait for the verdict. Anything wider (an external group, beta review, the App Store) is not done here and
stays behind ACCEPTED. A failure is NOT-CLEAN and an alarm; it never touches the published release, the verdict or the
Mini update, and none of those stops it.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from pathlib import Path

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native

from .go import world
from .go_lib import probes
from .release_lib import ios


class IosSettings(BaseModel):
    ios_core_repo: Path | None = Field(None, description="The Core git repository the release tag is checked out from (a worktree per run). None: the setting queue_core_repo.")
    ios_developer_dir: Path | None = Field(None, description="DEVELOPER_DIR for xcodebuild. None: the Xcode that xcode-select names.")
    ios_wait_minutes: int = Field(30, description="How long `sm release ios` waits for App Store Connect to process the build until testers can install it; longer is NOT-CLEAN (stuck).")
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


def run(w: probes.World, version: str, *, supersede: str = "", expected_revision: str = "") -> ReleaseIos:
    s = w.settings or {}
    repo = s.get("ios_core_repo") or s.get("queue_core_repo") or w.core
    if not repo:  # NOT-CLEAN with a receipt, not a refusal: the release driver and the follower call this and must go on
        done = ios.IosResult(version=version, reason="`sm release ios` checks out the release tag: set ios_core_repo (or queue_core_repo) in [heinzel]")
        ios.write_receipt(w.state_dir, done, w.now())  # started and ended now: nothing ran
        return ReleaseIos(version=version, clean=False, uploaded=done.uploaded, state=done.state, reason=done.reason, lines=done.lines())
    done = ios.publish(w, version, Path(str(repo)).expanduser(), ios.receipt_dir(w.state_dir) / "work", int(s.get("ios_wait_minutes") or 30) * 60,
                       supersede=supersede, expected_revision=expected_revision)
    return ReleaseIos(version=done.version, clean=done.clean, build=done.build, revision=done.revision, uploaded=done.uploaded, state=done.state,
                      in_group=done.in_group, reason=done.reason, lines=done.lines())


@native("release ios", writes=True, help=H(
    "Put the iOS app of one Core release on TestFlight and confirm it reached the internal group.",
    "Use after a release is published when `sm release status` shows ios NOT-CLEAN; `sm release resume X --live` starts it itself at publish.",
    "checks the tag out in a worktree, archives with xcodebuild, verifies, uploads to App Store Connect, assigns to the internal group, sets What to Test; writes ios/vX.Y.Z.json.",
    "sm release ios 0.9.54", "sm release status",
    "Marketing version: the tag's pyproject version (must equal VERSION). Build number: one above the highest build App Store\n"
    "Connect holds. HEINZEL_SOURCE_REVISION: the tag's commit. Signing: the tag's ExportOptions-testflight.plist.\n"
    "Done means VALID, in the internal group, internal beta state IN_BETA_TESTING, and What to Test set from the tag's GitHub\n"
    "release notes. Processing longer than ios_wait_minutes (30), an invalid binary or a bad beta state is NOT-CLEAN and an alarm.\n"
    "Retries resume a verified submission. A pre-existing unbound build requires an explicit replacement pinned to its ASC ID and the tag revision.\n"
    "The last line is `IOS-OK X.Y.Z build N ...` (exit 0) or `IOS NOT-CLEAN X.Y.Z: reason` (exit 1)."))
def release_ios(version: str = typer.Argument(..., metavar="VERSION", help="The exact released Core version X.Y.Z; its tag vX.Y.Z must exist."),
        supersede: str = typer.Option("", "--supersede-build-id", help="Replace one existing build for VERSION by ASC ID: an unbound one, or the one a receipt from another revision records (a replaced tag)."),
        expected_revision: str = typer.Option("", "--expected-revision", help="Required final tag commit when replacing an unbound build.")) -> ReleaseIos:
    if not ios.VERSION.fullmatch(version):
        raise Refuse("VERSION must be an exact X.Y.Z", "sm release ios 0.9.54", code=2)
    return run(world(), version, supersede=supersede, expected_revision=expected_revision)


def stage(w: probes.World, version: str) -> list[str]:
    """The step as `sm release resume X --live` runs it: its lines. It never raises: a refusal (no repository set)
    or any other error is NOT-CLEAN with its reason, written to the receipt so that the alarm `ios:VERSION` holds."""
    try:
        return run(w, version).lines
    except Exception as exc:  # the published release and the Mini proof must survive any failure here
        failed = ios.IosResult(version=version, reason=f"{type(exc).__name__}: {str(exc)[:200]}")
        with contextlib.suppress(OSError):
            ios.write_receipt(w.state_dir, failed, w.now())
        return failed.lines()


class Stage:
    """The TestFlight step of one driver call, beside the release tail: `start` at publish returns at once (the step
    runs in its own thread with the caller's context), `lines` waits for it. Neither raises, and the tail between them
    never waits for it: a NOT-CLEAN build cannot hold PyPI, compose, acceptance or the Mini update, nor they the build."""

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.found: list[str] = []
        self.version = ""

    @property
    def started(self) -> bool:
        return self.thread is not None

    def start(self, version: str) -> None:
        if self.thread is not None:
            return
        try:
            w, context = world(), contextvars.copy_context()
        except Exception as exc:  # the release goes on; the fallback after ACCEPTED tries again
            self.found = [f"ios: not started at publish ({type(exc).__name__}: {str(exc)[:200]})"]
            return

        def work() -> None:
            try:
                self.found = context.run(stage, w, version)
            except BaseException as exc:  # `stage` catches every Exception: this is the rest, said and never lost
                self.found = [f"IOS NOT-CLEAN {version}: the TestFlight step died ({type(exc).__name__}: {str(exc)[:200]}); sm release ios {version}"]

        self.version = version

        self.thread = threading.Thread(target=work, name=f"release-ios-{version}")
        self.thread.start()

    def lines(self) -> list[str]:
        if self.thread is not None:
            self.thread.join()
        return self.found

    def still_running(self) -> str:
        """For a caller that stops with an error while the step runs: the line to say, so that the wait at the end of
        the process (the thread is not a daemon: an upload is never cut off) is not silent. Empty when nothing runs."""
        if self.thread is None or not self.thread.is_alive():
            return ""
        return (f"ios: the TestFlight step of v{self.version} is still running and this command waits for it; "
                f"its receipt ios/v{self.version}.json holds the result (sm release status)")
