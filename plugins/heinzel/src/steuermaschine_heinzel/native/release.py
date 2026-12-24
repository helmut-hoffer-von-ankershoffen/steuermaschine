"""Releases, the write commands: the resumable step runner, dropping a failed candidate, releasing a plugin.

The logic is the moved step runner in `release_lib/runner.py` (see `port/move.py verify`): its argument checks, its
locks, its receipts and its steps are unchanged. This module turns typed options into the runner's argument list,
runs it in process, shows its progress and returns a result model. Nothing here starts an old script.

Review unit of every command here: this file, `release_lib/`, and `queue_lib/` (the runner merges through the queue's
merge train, reads GitHub through the queue's shared library and Core's release policy through core_policy).
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import io
import json
import re
import sys
import types
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from pydantic import Field

from steuermaschine import WAITING
from steuermaschine.engine import Refuse
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime
from steuermaschine.protocols import Busy

from . import mini, release_ios, release_stages, release_window
from .coord_lib import journal
from .go import world
from .queue_lib import hzlib, overrides, wire
from .release_lib.binding import moved
from .release_lib.names import translate
from .release_lib.tag_plugin import TagRelease

EXACT = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:rc[1-9][0-9]*)?")  # a final X.Y.Z or a release candidate X.Y.ZrcN
IOS_AT_PUBLISH: contextvars.ContextVar[bool] = contextvars.ContextVar("release_ios_at_publish", default=False)
"""Set by `sm release drive VERSION` (release_drive): start the TestFlight step at publish without --live too."""
GAP_EXITS = (1, 70)  # a stop or a tool error, which can leave main frozen
_NOTED: contextvars.ContextVar[bool] = contextvars.ContextVar("release_gap_noted", default=False)
STEP = re.compile(r"^ok {3}(?P<name>.+?)(?P<already> \(already\))?$")


# For a pipeline that drives one release step at a time (`sm release cut`): the steps of a core release in the order
# the runner takes them, as the runner prints them, each with the functions of `runner()` that answer "is it done" and
# "do it". The pipeline holds the runner's lock itself: `acquire_global_lock` before the tag, `route_to_tail(version)`
# past it (`tail_receipt(version).exists()`), `free_global_lock` / `free_tail_lock` afterwards; `state()` and
# `remember(**fields)` read and write the receipt. `run(runner(), [...])` stays the way to take all steps at once.
CUT_STEPS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("freeze", ("has_tag", "owned_hold_exists"), ("acquire_snapshot_freeze",)),
    ("main gate (train path)", ("has_tag", "main_candidate_gate"), ()),
    ("main tip green", ("has_tag", "main_tip_green"), ()),
    ("release PR open", ("has_tag", "release_pr"), ("open_release_pr",)),
    ("previous release accepted", ("has_tag", "previous_ok"), ()),
    ("release PR merged", ("has_tag", "release_pr"), ("merge_release_pr",)),
    ("tag", ("has_tag",), ()),
    ("merge freeze lifted at tag", (), ("lift_freeze_at_tag",)),
    ("release published", ("release_published",), ()),
    ("PyPI", ("pypi_has",), ("compose_beside_pypi", "pypi_step")),
    ("compose", ("published_release",), ("compose_step",)),
    ("acceptance", (), ("pinned_snapshot", "acceptance_step")),
    ("verdict", ("verdict",), ("publish_acceptance", "promote_release", "remember")),
)


class Progress(io.TextIOBase):
    """Standard output of the moved runner: every finished line is shown at once (a release runs for hours) and kept."""

    def __init__(self, show):
        self.show, self.lines, self.rest = show, [], ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        *done, self.rest = (self.rest + text).split("\n")
        for line in done:
            self.lines.append(translate(line))
            self.show(self.lines[-1])
        return len(text)

    def finish(self) -> list[str]:
        if self.rest:
            self.write("\n")
        return self.lines


def runner() -> Any:
    """A fresh copy of the moved step runner. Its waits sleep on the clock provider; everything else is unchanged."""
    module = moved("release_lib.runner")
    bound = types.ModuleType(hzlib.__name__)
    bound.__dict__.update(vars(hzlib))
    bound.sleep = runtime().providers.clock.sleep  # type: ignore[attr-defined]
    module.hzlib = bound
    return module


def run(module, argv: list[str], *, before_actions: Callable[[], None] | None = None) -> tuple[int, list[str], list[str]]:
    """Run the moved command line in process: (exit code, stdout lines as shown, stderr lines). A refused argument
    combination (the moved parser's own check) is a refusal with exit 2."""
    say, shown_on = runtime().say, sys.stderr

    def show(text: str) -> None:  # progress goes where it went before the runner's own stderr was captured
        with contextlib.redirect_stderr(shown_on):
            say(text)

    out, err = Progress(show), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = int(module.main(argv, before_actions=before_actions) or 0)
        except SystemExit as stop:
            code = stop.code if isinstance(stop.code, int) else 1
    lines, errors = out.finish(), [translate(line) for line in err.getvalue().splitlines()]
    if code == 2 and any(": error: " in line for line in errors):
        raise Refuse(next(line.split(": error: ", 1)[1] for line in errors if ": error: " in line), "sm release resume --help", code=2)
    return code, lines, errors


def receipt_of(module, version: str) -> tuple[str, dict]:
    """(where the release stands, its receipt): `tail` past its tag, `candidate` before it, `none`."""
    for where, path in (("tail", module.tail_receipt(version)), ("candidate", module.global_receipt())):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("version") == version:
            return where, data
    return "none", {}


# ----------------------------------------------------------------------------- release resume
class ReleaseStep(Model):
    name: str
    already: bool = Field(False, description="The step was found done before this call.")


def publish_again(module: Any, version: str, reason: str) -> ReleaseRun | None:
    """--republish of a candidate cut on its release branch: it has no release receipt, but the request it was cut for; None
    when nobody here asked for such a cut."""
    import importlib

    # by name, as the queue does with the timer: an import would put the follower into the review digest of every release writer
    rc_follow = importlib.import_module("steuermaschine_heinzel.native.rc_follow")
    from .release_lib import republish as republish_lib

    if not rc_follow.tagged_request(runtime().providers.store, version):
        return None
    if len(reason.strip()) < 10:
        raise Refuse("--republish needs --reason with at least 10 characters", "sm release resume --help", code=2)

    def unpublished() -> None:
        try:
            republish_lib.refuse_published(module, version)
        except module.Stop as stop:
            raise Refuse(str(stop), f"sm why {version}") from None

    try:
        lines = rc_follow.republish(version, reason.strip(), unpublished)
    except Busy:
        raise Refuse(f"the follower of v{version} is at work: nothing was changed", f"sm why {version}", code=WAITING) from None
    return ReleaseRun.model_validate({"action": "republish", "version": version, "exit": 0, "lines": lines})


class ReleaseRun(Model):
    """What one call of the step runner did."""

    action: str = Field(description="resume, pause, prepare-only, absorb, reject, candidate-capacity, migrate-legacy, plugin or pr.")
    version: str = ""
    exit: int
    stopped: str = Field("", description="Why the runner stopped; the same command continues after that is resolved.")
    steps: list[ReleaseStep] = []
    stands: str = Field("none", description="candidate: before its tag (one at a time); tail: past its tag; none: no receipt.")
    finished: bool = False
    accepted: bool | None = Field(None, description="The verdict of a finished release; None while it is unfinished.")
    acceptance_run: int | None = None
    lines: list[str] = []
    live: list[str] = Field([], description="With --live: the lines of `sm mini update` after ACCEPTED; the last is LIVE-OK X.Y.Z or NOT-LIVE: reason.")
    ios: list[str] = Field([], description="With --live: the lines of `sm release ios`, started when the release was published; NOT-CLEAN is an alarm and leaves the exit code alone.")

    def render(self) -> list[str]:
        return closing(self.lines, self.stopped) + self.live + self.ios

    @property
    def exit_code(self) -> int:
        return self.exit


def closing(lines: list[str], stopped: str) -> list[str]:
    """The result in text form: why the runner stopped, else its last statement with the detail lines below it.
    The steps before it were shown as they happened (progress)."""
    if stopped:
        return [f"STOPPED: {stopped}"]
    last = max((i for i, line in enumerate(lines) if line and not line.startswith("  ")), default=None)
    return [] if last is None else lines[last:]


def outcome(module, action: str, version: str, code: int, lines: list[str], errors: list[str]) -> ReleaseRun:
    for line in lines:
        if not EXACT.fullmatch(version) and (found := re.fullmatch(r"release v([0-9.]+(?:rc[1-9][0-9]*)?)", line)):
            version = found[1]
    stands, receipt = receipt_of(module, version) if EXACT.fullmatch(version) else ("none", {})
    stopped = next((line.removeprefix("STOPPED: ") for line in errors if line.startswith("STOPPED: ")), "")
    steps = [ReleaseStep(name=found["name"], already=bool(found["already"])) for line in lines if (found := STEP.match(line))]
    accepted = receipt.get("accepted") if receipt.get("finished") else None
    run_id = receipt.get("acceptance_run")
    return ReleaseRun(action=action, version=version, exit=code, stopped=stopped, steps=steps, stands=stands, finished=bool(receipt.get("finished")),
                      accepted=accepted if isinstance(accepted, bool) else None, acceptance_run=run_id if isinstance(run_id, int) else None,
                      lines=lines + [line for line in errors if not line.startswith("STOPPED: ")])


def gap_noted(command: str) -> Callable[[Callable[..., ReleaseRun]], Callable[..., ReleaseRun]]:
    """For a command that runs a release: one line `sm gap: ...` in the log of the day (what `sm note` does) when it ends with 1
    or 70. The command that was typed writes it: `sm release drive` runs the resume, which then writes none of its own."""
    def wrap(fn: Callable[..., ReleaseRun]) -> Callable[..., ReleaseRun]:
        @functools.wraps(fn)
        def run(version: str, **options: Any) -> ReleaseRun:
            if _NOTED.get():
                return fn(version=version, **options)
            outer = _NOTED.set(True)
            try:
                done = fn(version=version, **options)
            except Refuse as refusal:
                gap_note(command, version, refusal.code, refusal.message)
                raise
            except Exception as error:  # a tool error ends with exit 70: the gap is written before it propagates
                gap_note(command, version, 70, f"{type(error).__name__}: {str(error)[:200]}")
                raise
            finally:
                _NOTED.reset(outer)
            if isinstance(done, ReleaseRun):  # the train's stand-ins and tests hand back other shapes: nothing to add
                gap_note(command, version, done.exit, done.stopped or next((line for line in reversed(done.lines + done.live) if line.strip()), "no reason shown"))
            return done

        return run

    return wrap


def gap_note(command: str, version: str, code: int, reason: str) -> None:
    """It never raises: the run's own exit stays."""
    if code in GAP_EXITS:
        with contextlib.suppress(Exception):
            journal.note(" ".join(f"sm gap: `sm {command} {version}` exited {code}: {reason}".split()))


def tell_ios_runs(testflight: release_ios.Stage) -> None:
    """The release call ends with an error while the TestFlight step it started still runs: a step still waiting for
    the publish stops; say so, and never let saying it replace the error."""
    testflight.release_ended()
    with contextlib.suppress(Exception):
        if line := testflight.still_running():
            runtime().say(line)


@native("release resume", writes=True, replaces=("hz-release",), help=H(
    "Take one core release through its steps; every step is checked first, so the same command continues where it stopped.",
    "Use when a release is due, stopped or paused; the release train calls it for every cut.",
    "freezes merges, opens and merges the release PR, dispatches PyPI, compose and acceptance, writes receipts, holds and the public verdict.",
    "sm release resume 0.9.40 --intro \"what changed for users\" --snapshot-acceptance",
    "sm release status   (after ACCEPTED: sm release verify VERSION, then sm release after VERSION)",
    "Steps: freeze, main gate, release PR open, previous release accepted, release PR merged, tag, freeze lifted, release\n"
    "published, PyPI, compose, acceptance, verdict. Exit 0: ACCEPTED. Exit 1: stopped (the line says why) or NOT ACCEPTED.\n"
    "Exit 75: GitHub did not answer, no release branch was pushed and main is open; the same command later goes on.\n"
    "VERSION is X.Y.Z, X.Y.ZrcN, `patch` (the unfinished release, else the next patch) or `migrate-legacy`. A release\n"
    "candidate X.Y.ZrcN stays a pre-release: never promoted, never Latest, and never with --live (the Mini follows stable).\n"
    "--live: after ACCEPTED, `sm mini update --minimum VERSION` too; exit 0 only at LIVE-OK (the release train's runs use it).\n"
    "It also starts `sm release ios VERSION` when the tag exists (archive and upload of the tag's commit while the Mac\n"
    "release is signed); the build is confirmed (internal TestFlight group only) once the signed release is published and\n"
    "the tag still names that commit. A TestFlight failure is IOS NOT-CLEAN and an alarm, never an un-publish, and it\n"
    "never holds the verdict or the Mini update.\n"
    "One action besides resuming at a time: --pause, --prepare-only, --absorb, --reject-release, --candidate-capacity, --recut,\n"
    "--withdraw, --replace-tag, --republish.\n"
    "--pause before the release PR also deletes the local-only release branch of the release checkout at its exact head.\n"
    "--withdraw --reason R: takes back an unpublished, untagged release, also after its release PR opened and while the\n"
    "candidate runs: comments R, cancels the candidate's runs, closes the PR, deletes the remote and local branch at the\n"
    "recorded head, lifts the freeze, archives the receipt with R and closes the release window; a later resume cuts again\n"
    "from main. Refuses when a tag, a GitHub release, a PyPI release or a merged release PR exists.\n"
    "--replace-tag --reason R: a tagged release whose publication failed and that no surface has (GitHub release or draft,\n"
    "PyPI, Standard app, acceptance marker or tail, iOS build): records the original tag object, commit, failed run and R,\n"
    "freezes merges, cuts a notes-only candidate on current main and needs its FIRST attempt green; just before the merge\n"
    "the old tag must still be the recorded object. Core's Release tag run on the merge replaces the tag; it verifies the\n"
    "new tag, its record of the old object and the publisher run, then continues the tail (with --live too). A failed\n"
    "candidate is closed and the freeze lifted: fix main, run the same command again. A published version is refused.\n"
    "--republish --reason R: a tagged build X.Y.ZrcN whose Publish failed and that no surface has, also one that `sm release build`\n"
    "or the timer cut on its release branch (its follower then checks origin and signing as the first time): reruns the failed\n"
    "jobs of the Release tag run that made the tag (same tag, same finished artifacts, at most 3 attempts), checks that the\n"
    "published manifest names that commit and a passed run, then continues the tail. A public release, a draft or a version on\n"
    "PyPI is refused with its next step; an unreadable answer refuses.\n"
    "--override GATE --reason R (operator): skips one named gate in this call; written to the receipt (overrides) and to the\n"
    "audit log overrides.jsonl of the state directory with the reason, the time and the exact version, PR, head, run and\n"
    "attempt it applied to. The gates:\n" + overrides.help_lines(overrides.RELEASE) + "\n"
    "It never skips publication integrity: tag and tree binding, signing, PyPI hash verification, acceptance.\n"
    "A failed candidate is rerun by sm once (attempt 1 only); a resume never reruns again, and a resume whose checks are\n"
    "still running only waits.\n"
    "--recut --reason R: for an unpublished, untagged candidate whose first attempt failed: verifies the PR head and the\n"
    "remote and local release branches equal the recorded head, comments R and closes the PR, deletes both branches at\n"
    "that head and cuts again from main's gated tip (the old PR's intro unless --intro). Refuses when anything differs\n"
    "or a tag, GitHub release or PyPI release exists.\n"
    "The candidate gate needs the candidate's first attempt green: never rerun a failed candidate job to pass it.\n"
    "A failed compose run is replaced once by a fresh compose (same inputs) when plugins main moved past it and a plugin\n"
    "version changed since is on PyPI; the receipt keeps the failed run under compose_replaced. Otherwise it stops.\n"
    "Every exit 1 or 70 writes its own gap note into the log of the day."))
@gap_noted("release resume")
def release_resume(
    version: str = typer.Argument(..., metavar="VERSION", help="X.Y.Z, `patch`, or `migrate-legacy`."),
    intro: str = typer.Option("", "--intro", help="What changed for users, for the release PR; default: drafted from the commit subjects since the latest release."),
    snapshot_acceptance: bool = typer.Option(False, "--snapshot-acceptance", help="Pin acceptance to the tag-pinned public snapshot; the release owns its hold."),
    reviewed_queue: bool = typer.Option(False, "--reviewed-queue", help="Queue the independently reviewed exact candidate; requires --snapshot-acceptance."),
    timeout: int | None = typer.Option(None, "--timeout", metavar="MINUTES", help="Minutes per step (default 120)."),
    wait_previous: int | None = typer.Option(None, "--wait-previous", metavar="MINUTES", help="Minutes to wait for the previous release's verdict (default --timeout)."),
    candidate_gate: bool = typer.Option(False, "--candidate-gate", help="Train path only: main may be unfinished or red by KNOWN failures; the candidate stays the gate."),
    refresh: bool = typer.Option(False, "--refresh", help="Tag-on-green-main only: after a refused candidate and its fix, cut the refresh commit at the same version."),
    recut: bool = typer.Option(False, "--recut", help="Drop the unpublished, untagged candidate whose first attempt failed (PR, remote and local branch verified at "
                               "its recorded head), then cut again from main's gated tip; needs --reason."),
    replace_tag: bool = typer.Option(False, "--replace-tag", help="Replace the unpublished tag of a failed publication, or tag a merged release whose Release tag "
                                     "run failed before any tag, after a fresh first-attempt candidate of current main passed; needs --reason."),
    republish: bool = typer.Option(False, "--republish", help="Build X.Y.ZrcN whose Publish failed after its tag: rerun the failed jobs of the run "
                                   "that made the tag; needs --reason."),
    withdraw: bool = typer.Option(False, "--withdraw", help="Take back an unpublished, untagged release, also after its release PR opened: PR closed, branches deleted at "
                                  "the recorded head, freeze lifted, window closed; needs --reason."),
    override: str | None = typer.Option(None, "--override", metavar="GATE", help="Operator: skip one named gate in this call (first-attempt, waiver-attempt, settle-timeout), "
                                        "recorded with --reason in the receipt and the audit log; never publication integrity."),
    pause: bool = typer.Option(False, "--pause", help="Pause an exact pre-tag release and remove only the hold it owns, or the freeze a driver set before it stopped ahead of its release PR."),
    prepare_only: bool = typer.Option(False, "--prepare-only", help="Resume the paused hold and PR readiness only, then exit."),
    absorb: bool = typer.Option(False, "--absorb", help="Record that the next release absorbs this finished NOT ACCEPTED release; needs --reason."),
    reason: str | None = typer.Option(None, "--reason", help="With --absorb: the fix PR (\"fixed in N+1 by #PR\") or `review: ...`. With --reject-release, --recut, --withdraw, "
                                      "--replace-tag, --republish or --override: the written reason."),
    acceptance_ref: str | None = typer.Option(None, "--acceptance-ref", metavar="REF", help="An explicit corrected acceptance harness ref (main)."),
    replace_acceptance_run: int | None = typer.Option(None, "--replace-acceptance-run", metavar="RUN", help="Replace this exact rejected acceptance attempt (not under Core's hosted tail)."),
    replace_reason: str | None = typer.Option(None, "--replace-reason", help="Written infra-only reason; needed when the rejected run was rerun after its bound attempt."),
    waive_job: str | None = typer.Option(None, "--waive-job", metavar="JOB=BEAD", help="Owner waiver for one in-date KNOWN flaky candidate job; needs --owner-quote."),
    owner_quote: str | None = typer.Option(None, "--owner-quote", help="The owner's own words that authorize --waive-job."),
    use_candidate_composite: int | None = typer.Option(None, "--use-candidate-composite", metavar="RUN", help="Verify audited original plus replacement execution; never first-attempt proof."),
    candidate_capacity: str | None = typer.Option(None, "--candidate-capacity", metavar="prepare|request", help="Infrastructure-only candidate audit or request; no release action."),
    candidate_run: int | None = typer.Option(None, "--candidate-run", metavar="RUN", help="With --candidate-capacity: the candidate run."),
    expected_audit_sha256: str | None = typer.Option(None, "--expected-audit-sha256", help="With --candidate-capacity request: the digest of the prepared audit."),
    expected_receipt_sha256: str | None = typer.Option(None, "--expected-receipt-sha256", help="With --candidate-capacity or --reject-release: the digest of the receipt."),
    expected_freeze_token: str | None = typer.Option(None, "--expected-freeze-token", help="With --candidate-capacity or --reject-release: the token of the owned hold."),
    reject_release: bool = typer.Option(False, "--reject-release", help="Close the exact reviewed published failure as REJECTED, never accepted."),
    failed_compose_run: int | None = typer.Option(None, "--failed-compose-run", metavar="RUN", help="With --reject-release: the failed compose run."),
    failed_compose_attempt: int | None = typer.Option(None, "--failed-compose-attempt", metavar="N", help="With --reject-release: its attempt."),
    expected_compose_head: str | None = typer.Option(None, "--expected-compose-head", metavar="SHA", help="With --reject-release: the compose head."),
    expected_core_source: str | None = typer.Option(None, "--expected-core-source", metavar="SHA", help="With --reject-release: the core source commit."),
    live: bool = typer.Option(False, "--live", help="After ACCEPTED: update the Mini and prove it (sm mini update); exit 0 only at LIVE-OK."),
) -> ReleaseRun:
    if absorb:  # the runner takes the version as the value of --absorb, and nothing but --reason besides
        argv, action = ["--absorb", version], "absorb"
    else:
        argv = [version]
        action = next((name for name, on in (("withdraw", withdraw), ("replace-tag", replace_tag), ("republish", republish), ("pause", pause), ("prepare-only", prepare_only),
                                             ("reject", reject_release), ("candidate-capacity", bool(candidate_capacity)),
                                             ("migrate-legacy", version == "migrate-legacy")) if on), "resume")
    if reviewed_queue:
        argv.append("--reviewed-queue")
    argv += [flag for flag, on in (("--snapshot-acceptance", snapshot_acceptance), ("--candidate-gate", candidate_gate), ("--refresh", refresh), ("--recut", recut),
                                   ("--withdraw", withdraw), ("--replace-tag", replace_tag), ("--republish", republish), ("--pause", pause),
                                   ("--prepare-only", prepare_only), ("--reject-release", reject_release)) if on]
    for flag, value in (("--intro", intro or None), ("--timeout", timeout), ("--wait-previous", wait_previous), ("--override", override), ("--reason", reason), ("--acceptance-ref", acceptance_ref),
                        ("--replace-acceptance-run", replace_acceptance_run), ("--replace-reason", replace_reason), ("--waive-job", waive_job), ("--owner-quote", owner_quote),
                        ("--use-candidate-composite", use_candidate_composite), ("--candidate-capacity", candidate_capacity), ("--candidate-run", candidate_run),
                        ("--expected-audit-sha256", expected_audit_sha256), ("--expected-receipt-sha256", expected_receipt_sha256),
                        ("--expected-freeze-token", expected_freeze_token), ("--failed-compose-run", failed_compose_run), ("--failed-compose-attempt", failed_compose_attempt),
                        ("--expected-compose-head", expected_compose_head), ("--expected-core-source", expected_core_source)):
        if value is not None:
            argv += [flag, str(value)]
    publishing = action in ("resume", "replace-tag", "republish")  # all end in the normal tail of an exact release
    if live and (not publishing or not EXACT.fullmatch(version)):
        raise Refuse("--live goes with resuming an exact X.Y.Z only", "sm release resume 0.9.53 --live", code=2)
    commands: Any = world().commands if live else None
    if live and (why := mini.held_back(Gh(commands, timeout=20.0), version)):  # before anything runs: a candidate is never handed to the live Mini
        raise Refuse(why, f"sm release resume {version}", code=2)
    module = runner()
    if republish and not live and module.state().get("version") != version and (again := publish_again(module, version, reason or "")):
        return again
    if publishing:  # its candidate gate reads the known failures and beads of the records checkout
        wire.require_records()
    exact = publishing and bool(EXACT.fullmatch(version))
    opened = False
    testflight = release_ios.Stage()
    if publishing and (live or IOS_AT_PUBLISH.get()):  # the internal TestFlight build starts at the tag, beside signing;
        module.AT_TAGGED = testflight.start  # the hooks get the resolved version, so `patch` starts it too
        module.AT_PUBLISHED = testflight.at_published  # confirming the build waits for the published release

    def protect_release_window() -> None:
        nonlocal opened
        if exact and not receipt_of(module, version)[1].get("finished"):
            opened = release_stages.open_window(version, world().now())

    # A withdrawal holds the cut's own engine lock like a drop: an advancing cut would bring the withdrawn run back.
    cut = runtime().providers.store.lock(f"release.cut.{version}") if action in ("withdraw", "replace-tag", "republish") else contextlib.nullcontext()
    try:
        with cut:
            code, lines, errors = run(module, argv, before_actions=protect_release_window)
    except Busy:
        tell_ios_runs(testflight)
        raise Refuse(f"`sm release cut {version}` is advancing and holds its lock: nothing was {'withdrawn' if action == 'withdraw' else 'changed'}. Run the same command again when it has stopped",
                     f"sm release resume {version} --{action} --reason ...", code=WAITING) from None
    except BaseException:  # a refused combination ran nothing: it leaves no window behind
        tell_ios_runs(testflight)
        if opened:
            release_stages.close_window(version)
        raise
    if opened and code == 2:
        release_stages.close_window(version)
    done = outcome(module, action, version, code, lines, errors)
    if exact and done.finished and not done.accepted:
        release_stages.close_window(version)
    if action in ("pause", "withdraw") and code == 0:  # nothing is in flight, and only a newer sm may be able to resume it
        release_stages.close_window(version)
    if action == "withdraw" and code == 0:
        done.lines = after_drop(version, done.lines)
    accepted = done.exit == 0 and done.finished and bool(done.accepted)
    if live and accepted:
        proof = mini.update(world(), done.version)
        done.live, done.exit = proof.render(), proof.exit_code
        if proof.live:
            release_stages.mark_live(world().state_dir, done.version, world().now())
            release_stages.close_window(done.version)
    if testflight.started:  # started at publish: its result is reported whatever the verdict and the Mini say
        done.ios = testflight.lines()
    elif live and accepted:  # this call did not pass the publish step: the step still runs for an accepted release
        done.ios = testflight.lines() + release_ios.stage(world(), done.version)
    return done


class AcceptanceCapacity(Model):
    version: str
    failed_run: int
    audit_sha256: str
    replacement_marker: str | None
    head: str
    mac_job: int
    linux_artifact: int
    request_recorded: bool = False

    def render(self) -> list[str]:
        if self.request_recorded:
            return [f"Capacity request already recorded for {self.version}: {self.replacement_marker}",
                    "No dispatch repeated. Reconcile this exact marker and resume normally; intent is not acceptance proof."]
        if self.replacement_marker is None:
            return [f"Prepared capacity audit {self.audit_sha256} for {self.version} run {self.failed_run}",
                    f"Tagged head {self.head}. Unacquired Mac job {self.mac_job}. Linux receipt {self.linux_artifact}."]
        return [f"Requested fresh acceptance for {self.version} with marker {self.replacement_marker}",
                f"Original rejection {self.failed_run} preserved. Audit {self.audit_sha256}."]


@native("release acceptance-capacity", writes=True, help=H(
    "Audit or request one fresh tagged public acceptance run after an unacquired Mac runner.",
    "Use when the exact published release was rejected and its Mac job never received a runner.",
    "prepare reads evidence. request archives the rejection and dispatches one fresh run on the same tagged snapshot.",
    "sm release acceptance-capacity 0.9.40 --mode prepare --failed-run 123 --failed-attempt 1 --receipt-sha256 SHA",
    "Review each failed run's audit, then request with its digest and unchanged receipt. Repeated requests never redispatch. Resume for both OS verdicts.",
))
def release_acceptance_capacity(
    version: str = typer.Argument(..., metavar="VERSION", help="Exact Core release version X.Y.Z."),
    mode: str = typer.Option(..., "--mode", metavar="prepare|request", help="Audit only or request after review."),
    failed_run: int = typer.Option(..., "--failed-run", min=1, help="Original rejected acceptance run ID."),
    failed_attempt: int = typer.Option(..., "--failed-attempt", min=1, help="The bound original attempt. Must be 1."),
    receipt_sha256: str = typer.Option(..., "--receipt-sha256", help="SHA-256 of the unchanged release tail receipt."),
    audit_sha256: str | None = typer.Option(None, "--audit-sha256", help="Reviewed audit digest. Required for request."),
) -> AcceptanceCapacity:
    from .release_lib import acceptance_capacity
    from .release_lib.candidate_capacity import InvalidCapacity

    module = runner()
    if not EXACT.fullmatch(version) or mode not in ("prepare", "request") or (
        (mode == "request") != bool(audit_sha256)
    ) or (audit_sha256 is not None and not acceptance_capacity.DIGEST.fullmatch(audit_sha256)):
        raise Refuse("Use an exact release version and request only with the reviewed audit digest.",
                     "sm release acceptance-capacity --help")
    try:
        if not module.tail_receipt(version).is_file():
            raise module.Stop("the exact release tail receipt is absent")
        module.route_to_tail(version)
        module.rejection_guard(version)
        result = acceptance_capacity.recover(module, version, failed_run, failed_attempt, receipt_sha256, audit_sha256)
    except (module.Stop, InvalidCapacity) as exc:
        raise Refuse(f"acceptance capacity refused: {exc}", "sm release acceptance-capacity --help") from None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        raise Refuse("Acceptance capacity evidence could not be authenticated.", "sm release acceptance-capacity --help") from exc
    finally:
        module.free_tail_lock()
        module.RECEIPT_OVERRIDE = None
    return AcceptanceCapacity(version=version, failed_run=failed_run, **result)


class ComposeReplacement(Model):
    version: str
    failed_run: int
    reviewed_head: str

    def render(self) -> list[str]:
        return [f"compose replacement requested for {self.version}; preserved failed run {self.failed_run}"]


@native("release replace-compose", writes=True, help=H(
    "Request one fresh compose after an exact failed run and independently reviewed test-only fix.",
    "Use when a completed compose failed because of a reviewed acceptance-test bug.",
    "records the failed compose and dispatches one fresh compose; does not accept a release.",
    "sm release replace-compose 0.9.40 --failed-run 123 --failed-attempt 1 --reviewed-head SHA --core-source SHA --receipt-sha256 DIGEST --reason 'review: test fixture fix'",
    "sm release resume VERSION --snapshot-acceptance",
    "Requires an exact unfinished tail, unchanged receipt, Core source and current reviewed Plugins main.\n"
    "Only acceptance-test changes are permitted; the old run and full receipt are retained."))
def release_replace_compose(
    version: str = typer.Argument(..., metavar="VERSION", help="Exact Core release version X.Y.Z."),
    failed_run: int = typer.Option(..., "--failed-run", min=1, help="Exact failed compose run ID."),
    failed_attempt: int = typer.Option(..., "--failed-attempt", min=1, help="Exact failed compose attempt."),
    reviewed_head: str = typer.Option(..., "--reviewed-head", help="Independently reviewed Plugins main SHA."),
    core_source: str = typer.Option(..., "--core-source", help="Exact Core release tag commit SHA."),
    receipt_sha256: str = typer.Option(..., "--receipt-sha256", help="SHA-256 of the unchanged tail receipt."),
    reason: str = typer.Option(..., "--reason", help="Written reason identifying the independent review."),
) -> ComposeReplacement:
    from .release_lib import compose_harness

    module = runner()
    try:
        if not EXACT.fullmatch(version):
            raise module.Stop("an exact release version is required")
        if not module.tail_receipt(version).is_file():
            raise module.Stop("the exact release tail receipt is absent")
        module.route_to_tail(version)
        module.rejection_guard(version)
        compose_harness.replace(module, version, failed_run, failed_attempt, reviewed_head, core_source, receipt_sha256, reason)
    except (module.Stop, module.release_rejection.InvalidRejection, OSError, ValueError, TypeError, KeyError) as exc:
        raise Refuse(f"compose replacement refused: {exc}", "sm release replace-compose --help") from exc
    finally:
        module.free_tail_lock()
        module.RECEIPT_OVERRIDE = None
    return ComposeReplacement(version=version, failed_run=failed_run, reviewed_head=reviewed_head)


@native("release plugin", writes=True, replaces=("hz-release",), help=H(
    "Status of a plugin release: is the version on the plugins repository's main on PyPI; --redispatch re-runs its release.",
    "Use after a plugin PR with a version bump merged: the plugins CI publishes it by itself; this reads and, if asked, re-runs.",
    "nothing without --redispatch (a dispatch recorded earlier is followed) but a corrected run ID in the receipt; --forget-run\n"
    "clears it. With --redispatch: one dispatch of the plugins\n"
    "repository's release workflow, recorded with its run ID in the plugin release receipt.",
    "sm release plugin audio", "sm release plugin audio again until it says released",
    "A rerun follows only the run of its own dispatch (by its recorded ID), never the newest release run of another plugin.\n"
    "Success needs the version on PyPI AND that run's RELEASE_TAG equal to heinzel-NAME/vVERSION.\n"
    "On PyPI but the recorded run released another tag: a recent release run that released this one is recorded instead;\n"
    "when none shows it, check with sm release verify --surface pypi, then --forget-run clears the recorded run.\n"
    "A failed run is never dispatched again by itself (a failure can repeat; a second dispatch costs a CI run): after the fix,\n"
    "--redispatch dispatches once more; it refuses while the recorded run has not completed. Without a recorded dispatch, --redispatch\n"
    "is the first dispatch. Exit 0: released, or (without --redispatch) the read-only status line \"NOT RELEASED: ... not on PyPI yet\"; 1: stopped."))
def release_plugin(name: str = typer.Argument(..., metavar="NAME", help="The plugin, with or without the `heinzel-` prefix."),
                   timeout: int | None = typer.Option(None, "--timeout", metavar="MINUTES", help="Minutes to wait for PyPI (default 120)."),
                   redispatch: bool = typer.Option(False, "--redispatch", help="Dispatch the release (CI did not publish it), or again after the recorded run completed without it "
                                                   "(or an older sm left only a dispatch time)."),
                   forget_run: bool = typer.Option(False, "--forget-run", help="Clear the recorded run of a version that is on PyPI, when no release run shows its tag; "
                                                   "dispatches nothing."),
                   live: bool = typer.Option(False, "--live", help="A plugin released by tag (setting release_repos): dispatch its release.yml, or follow the "
                                             "recorded run, check its release PR and, after the merge, the tag and the GitHub release."),
                   new: bool = typer.Option(False, "--new", help="A plugin released by tag: start the next release after the recorded one was released.")) -> ReleaseRun | TagRelease:
    from . import release_tools
    from .release_lib import tag_plugin

    rt = runtime()
    if (tagged := tag_plugin.entry(rt.settings, name)) is not None:
        if forget_run:
            raise Refuse(f"{name} is released by tag ({tagged.repo}): --forget-run is for plugins of the plugins repository", f"sm release plugin {name} --live", code=2)
        if redispatch:
            raise Refuse(f"{name} is released by tag ({tagged.repo}): --redispatch is for plugins of the plugins repository", f"sm release plugin {name} --live", code=2)
        try:
            return tag_plugin.release(rt, name.removeprefix("heinzel-"), tagged, live is True, float(timeout or 120), new is True)
        except release_tools.Stop as stop:
            raise Refuse(f"{name}: {stop}", f"sm release plugin {name} --live") from None
    if live or new:
        raise Refuse(f"{name} is released through the plugins repository: --live and --new are for plugins released by tag", f"sm release plugin {name}", code=2)
    if forget_run and redispatch:
        raise Refuse("--forget-run and --redispatch are two steps: clear the recorded run first", f"sm release plugin {name} --forget-run", code=2)
    module = runner()
    argv = ["--plugin", name, *(["--timeout", str(timeout)] if timeout is not None else [])]
    argv += [flag for flag, on in (("--redispatch", redispatch), ("--forget-run", forget_run)) if on]
    code, lines, errors = run(module, argv)
    return outcome(module, "plugin", "", code, lines, errors)


@native("release pr", writes=True, help=H(
    "Push the reviewed, prepared release branch and open its release PR; never merges it.",
    "Use when the release branch release/vX.Y.Z was prepared in the release checkout and its exact head was reviewed\n"
    "(resume refuses to touch an existing branch and preserves it).",
    "pushes release/vX.Y.Z under the run lock with the release-only hook selectors, opens \"chore(release): vX.Y.Z\" with the\n"
    "release notes as body and checks the opened PR; writes the PR into this release's receipt.",
    "sm release pr 0.9.41 --head FULL_SHA --dry-run",
    "sm release resume VERSION --intro \"what changed for users\" --snapshot-acceptance   (it merges the PR)",
    "Checks before the push: no tag, no release PR in any state, the receipt is this release or none, the release checkout\n"
    "(setting release_dir) is on release/vX.Y.Z, clean, one commit on origin/main, only the reviewed release files and the\n"
    "version changed, its head is exactly --head, the release notes name every combined PR and are not empty, the\n"
    "remote branch is absent. After: the remote branch is exactly --head; the PR is open against main, titled\n"
    "\"chore(release): vX.Y.Z\", has a body and no auto-merge. Branches are never deleted. Exit 0: opened (or dry run passed)."))
def release_pr(version: str = typer.Argument(..., metavar="VERSION", help="The exact version X.Y.Z of the prepared release."),
               head: str = typer.Option(..., "--head", metavar="SHA", help="The full SHA of the reviewed release commit."),
               dry_run: bool = typer.Option(False, "--dry-run", help="Check everything, push nothing, open nothing.")) -> ReleaseRun:
    if not EXACT.fullmatch(version):
        raise Refuse(f"VERSION must be X.Y.Z, not {version!r}", "sm release pr --help", code=2)
    module = runner()
    code, lines, errors = run(module, [version, "--open-pr", "--reviewed-head", head, *(["--dry-run"] if dry_run else [])])
    return outcome(module, "pr", version, code, lines, errors)


@native("release repair-receipt", writes=True, replaces=("hz-release",), help=H(
    "Move plugin release stamps out of the core release receipt into their own file (one-time repair).",
    "Use when `sm release verify --mini` says the global release receipt has no exact version.",
    "with --apply: copies the core receipt to a backup, writes the stamps to the plugin receipt and removes them from the core\n"
    "receipt (which is then absent when nothing else was left, as after a tag handoff). Without --apply it writes nothing.",
    "sm release repair-receipt --dry-run", "sm release repair-receipt --apply",
    "The core release proof stays the tail receipt of each release (its version, finished, accepted, acceptance run): the\n"
    "repair never invents a core version and never touches a tail receipt."))
def release_repair_receipt(apply: bool = typer.Option(False, "--apply/--dry-run", help="Write the repair (default: print the plan only).")) -> ReleaseRun:
    module = runner()
    code, lines, errors = run(module, ["--repair-receipt", *(["--apply"] if apply else [])])
    return outcome(module, "repair-receipt", "", code, lines, errors)


# ----------------------------------------------------------------------------- release drop
CUT_KIND, CUT_ARCHIVE_KIND = "runs.release.cut", "runs.release.cut.dropped"


class ReleaseReplan(Model):
    """Read-only proof, or archived local cut replaced with a fresh full-route generation."""

    proof: dict[str, Any]

    def render(self) -> list[str]:
        action = "REPLANNED" if self.proof["live"] else "READY to replan"
        return [f"{action} {self.proof['version']}: {self.proof['head']} on {self.proof['base']}; main_ci=full",
                f"state {self.proof['state_sha256']}; archive {self.proof['archive'] or '(dry run)'}",
                "Next: sm release cut VERSION; fresh source, admission and publish reviews are required."]


@native("release replan", writes=True, help=H(
    "Replan a stopped local focused cut to full CI before any external release work.",
    "Use after a pre-external input/evidence refusal, never after a candidate or admission attempt.",
    "with --live: archives the exact local cut state and replaces it with a fresh full-route generation; no remote writes, artifact or receipt edits.",
    "sm release replan 0.9.51 --head SHA --packet /new/packet.json --main-ci full --reason 'full candidate requested'",
    "Repeat with --live after inspecting the proof; then sm release cut VERSION for fresh reviews.",
    "Requires an identical pair packet in a separate artifact-free output directory. Proves no admission receipt/journal, release receipt, tag, publication, PR, branch or candidate run exists for this release. Unknown refuses. --lane never creates a fresh run for an existing version."))
def release_replan(version: str = typer.Argument(..., metavar="VERSION", help="Exact version of the stopped pre-external cut."),
                   head: str = typer.Option(..., "--head", help="Exact reviewed release commit."),
                   packet: Path = typer.Option(..., "--packet", help="Identical pair packet in a separate fresh output directory."),
                   main_ci: str = typer.Option(..., "--main-ci", help="Only full is supported."),
                   reason: str = typer.Option(..., "--reason", help="Why the pre-external cut must be replanned."),
                   live: bool = typer.Option(False, "--live/--dry-run", help="Archive and replace local cut state (default: prove only).")) -> ReleaseReplan:
    from .admission_lib.focused_admit import AdmissionError
    from .release_lib import replan

    if not EXACT.fullmatch(version) or main_ci != "full":
        raise Refuse("replan needs an exact release version and --main-ci full")
    module = runner()
    try:
        with runtime().providers.store.lock(f"release.cut.{version}"):
            proof = replan.execute(runtime(), module, version, head, packet, reason, live)
        return ReleaseReplan(proof=proof)
    except Busy:
        raise Refuse("release cut is advancing; replan changed nothing", code=WAITING) from None
    except (module.Stop, AdmissionError, OSError, ValueError, KeyError, TypeError) as exc:
        raise Refuse(f"release replan refused: {exc}") from None


def reset_cut_state(version: str) -> str:
    """After a drop: the saved state of `sm release cut VERSION` (steps done, the adopted prepare, the inputs) belongs to
    the dropped candidate. Copy it to the archive kind first, then delete it, so a later cut starts fresh and the old
    run stays readable. Returns the archive key, or "" when there was no cut state."""
    store = runtime().providers.store
    state = store.load(CUT_KIND, version)
    if state is None:
        return ""
    key = f"{version}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    store.save(CUT_ARCHIVE_KIND, key, state)
    store.delete(CUT_KIND, version)
    return f"{CUT_ARCHIVE_KIND}/{key}"


class ReleaseDrop(Model):
    """A candidate that was provably before publication, dropped so that a fresh cut starts clean."""

    version: str
    dropped: bool
    exit: int
    stopped: str = Field("", description="The exact unmet condition; nothing was dropped.")
    archive: str = Field("", description="Where the receipt went, with the reason and the evidence.")
    hold: str = Field("", description="owned: the release's own hold was removed; paused: a pause had removed it; none: it owned no hold.")
    closed_pull_requests: list[int] = Field([], description="Release PRs this drop closed (--close-pr).")
    branch_deleted: bool = False
    other_holds_remain: bool = False
    cut_state_archived: str = Field("", description="Where the state of `sm release cut VERSION` went (kept, not deleted); a later cut starts fresh.")
    lines: list[str] = []

    def render(self) -> list[str]:
        return [f"STOPPED: {self.stopped}"] if self.stopped else [line for line in self.lines if line.startswith(("DROPPED ", "note: "))]

    @property
    def exit_code(self) -> int:
        return self.exit


@native("release drop", writes=True, replaces=("hz-release",), help=H(
    "Drop a candidate that is provably before publication, so that a fresh cut of the same version starts clean.",
    "Use when a candidate failed and will be cut again (first-attempt rule: a failed candidate is never rerun green).",
    "removes ONLY the hold this release owns (and the release window its admit prepare left) and archives its receipt; with "
    "--close-pr it conditionally deletes the exact release branch and verifies PR closure. Removes the matching local "
    "branch only at the proven PR head in a clean release checkout with no remote branch.",
    "sm release drop 0.9.40 --reason \"candidate red: Coverage, fix in #812\" --close-pr",
    "sm release resume VERSION --intro ...   (the fresh cut)",
    "Proves first, from typed replies: no tag, no GitHub release, PyPI answers 404, no merged release PR, the release PR\n"
    "closed or absent, the branch absent, no workflow run on that branch still active. A transport failure is never read as\n"
    "absence. It cancels no run: wait for a running candidate or cancel it yourself. Never touches the incident hold or\n"
    "another release's hold. For a legacy reviewed receipt lacking the PR pin, use --close-pr and "
    "--bind-owned-candidate PR,HEAD,BASE,TREE,HOLD with independently verified full identities. When cleanup stops "
    "after the pin is recorded, retry without the binding option. Not for a release past its tag (reject or absorb), "
    "a finished one, or tag-on-green-main."))
def release_drop(version: str = typer.Argument(..., metavar="VERSION", help="The exact version X.Y.Z of the candidate."),
                 reason: str = typer.Option(..., "--reason", help="Why the candidate is dropped; kept with the archived receipt."),
                 close_pr: bool = typer.Option(False, "--close-pr", help="Delete the branch only at its verified head, then verify PR closure and release state."),
                 adopt_pr: int | None = typer.Option(None, "--adopt-pr", help="Recover a missing receipt for this exact open PR."),
                 adopt_head: str | None = typer.Option(None, "--adopt-head", help="Full commit SHA for --adopt-pr."),
                 bind_owned_candidate: str | None = typer.Option(None, "--bind-owned-candidate", metavar="PR,HEAD,BASE,TREE,HOLD",
                                                                help="Bind a legacy unpinned reviewed receipt using exact PR number, three full SHAs and its owned hold token.")) -> ReleaseDrop:
    # The cut's own engine lock, held for the whole drop: a cut that is advancing saves its state after every step and would
    # bring the dropped run back. Busy: nothing is dropped, wait and run the same command again.
    try:
        store = runtime().providers.store
        with store.lock(f"release.cut.{version}"):
            if (adopt_pr is not None or adopt_head is not None or bind_owned_candidate is not None) and store.load(CUT_KIND, version) is not None:
                raise Refuse(f"candidate adoption refused: release cut state exists for {version}")
            return _drop(version, reason, close_pr, adopt_pr, adopt_head, bind_owned_candidate)
    except Busy:
        raise Refuse(f"`sm release cut {version}` is advancing and holds its lock: nothing was dropped. Run the same command again when it has stopped",
                     f"sm release drop {version} --reason ...", code=WAITING) from None


def _drop(version: str, reason: str, close_pr: bool, adopt_pr: int | None = None, adopt_head: str | None = None,
          bind_owned_candidate: str | None = None) -> ReleaseDrop:
    module = runner()
    args = [version, "--drop-candidate", "--reason", reason]
    if close_pr:
        args.append("--close-pr")
    if adopt_pr is not None:
        args.extend(["--adopt-pr", str(adopt_pr)])
    if adopt_head is not None:
        args.extend(["--adopt-head", adopt_head])
    if bind_owned_candidate is not None:
        args.extend(["--bind-owned-candidate", bind_owned_candidate])
    code, lines, errors = run(module, args)
    stopped = next((line.removeprefix("STOPPED: ") for line in errors if line.startswith("STOPPED: ")), "")
    record: dict = {}
    done = next((line for line in lines if line.startswith(f"DROPPED {version}:")), "")
    archive = found[1] if (found := re.search(r"receipt archived at (\S+?)\. ", done)) else ""
    if archive:
        with contextlib.suppress(OSError, ValueError):
            record = json.loads(Path(archive).read_text()).get("drop") or {}
    evidence = record.get("evidence") or {}
    archived_cut = ""
    if done:
        lines = after_drop(version, lines)
        archived_cut = next((found[1] for line in lines if (found := re.search(r"was archived at (\S+); a later cut starts fresh", line))), "")
    return ReleaseDrop(version=version, dropped=bool(done), exit=code, stopped=stopped, archive=archive, hold=str(record.get("hold") or ""),
                       closed_pull_requests=list(evidence.get("closed_by_drop") or []), branch_deleted=bool(evidence.get("branch_deleted_by_drop")),
                       cut_state_archived=archived_cut, other_holds_remain=any(line.startswith("note: other merge holds remain") for line in lines),
                       lines=lines + [e for e in errors if not e.startswith("STOPPED: ")])


def after_drop(version: str, lines: list[str]) -> list[str]:
    """What a finished drop or withdrawal leaves for a fresh cut: the saved state of `sm release cut VERSION` archived and
    the release window its admit prepare held given back. Returns the lines with one note per thing done."""
    try:
        if archived_cut := reset_cut_state(version):
            lines = [*lines, f"note: the state of `sm release cut {version}` was archived at {archived_cut}; a later cut starts fresh"]
    except OSError as exc:  # the drop itself is done: say so, and that the cut state must be cleared by hand
        lines = [*lines, f"note: the drop is done, but the state of `sm release cut {version}` could not be archived ({exc}); delete it before a new cut"]
    if release_window.give_back_dropped(runtime(), version):
        lines = [*lines, f"note: the release window the admit prepare of {version} held was given back"]
    return lines


class RecoveryPullRequest(Model):
    version: str
    head: str
    base: str
    original_pr: int
    opened_pr: int | None

    def render(self) -> list[str]:
        action = f"Opened #{self.opened_pr}" if self.opened_pr else "Dry run passed"
        return [f"{action} for v{self.version}: {self.head} on {self.base}; original PR #{self.original_pr}"]


@native("release recovery-pr", writes=True, help=H(
    "Check and open the notes-only candidate for an unpublished same-version recovery.",
    "Use after the protected signing fix and while the merge queue is held.",
    "Dry run by default; --apply pushes through ordinary release hooks and opens one PR with auto-merge off.",
    "sm release recovery-pr VERSION --worktree PATH --tag-object SHA --commit SHA --failed-run ID --original-pr N --base SHA --head SHA",
    "Verify the first original candidate run before any release or tag action."))
def recovery_pull_request(
    version: str = typer.Argument(..., metavar="VERSION", help="The unpublished release version, for example 0.9.59."),
    worktree: Path = typer.Option(..., "--worktree", metavar="PATH", help="The prepared release checkout on release/vVERSION."),
    tag_object: str = typer.Option(..., "--tag-object", metavar="SHA", help="The full SHA of the existing annotated tag object."),
    commit: str = typer.Option(..., "--commit", metavar="SHA", help="The full SHA of the tagged release commit."),
    failed_run: int = typer.Option(..., "--failed-run", metavar="ID", help="The release-tag run that failed to publish the tag."),
    original_pr: int = typer.Option(..., "--original-pr", metavar="N", help="The merged original release PR of this version."),
    base: str = typer.Option(..., "--base", metavar="SHA", help="The full SHA of the corrected protected main."),
    head: str = typer.Option(..., "--head", metavar="SHA", help="The full SHA of the prepared notes-only release head."),
    apply: bool = typer.Option(False, "--apply/--dry-run", help="Push the head and open the PR (default: check only)."),
) -> RecoveryPullRequest:
    from .release_lib import recovery_pr

    runner()  # configure the ordinary release publisher's run-lock and paths
    number = recovery_pr.open_candidate(str(worktree.resolve()), version, tag_object, commit, failed_run, original_pr, base, head, apply)
    return RecoveryPullRequest(version=version, base=base, head=head, original_pr=original_pr, opened_pr=number)
