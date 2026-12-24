"""The queue and a red main: the rerun of KNOWN failures and the recovery of a lost macOS runner.

The rerun is `queue_lib/queue_daemon.py: main_rerun`, reached through the queue's own argument parser. A separate module
so that a change here does not touch the reviewed queue commands; its review unit names what it executes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

import typer
from pydantic import Field

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from . import queue as area
from . import queue_hold
from .queue_lib import hzlib, main_capacity, main_capacity_recovery, main_runs


class QueueMain(Model):
    """What `main-rerun` printed, or the proof of `main-capacity`."""

    action: str
    lines: list[str] = []
    errors: list[str] = Field([], description="What the command wrote to stderr (a refusal names its reason here).")
    proof: dict | None = Field(None, description="main-capacity: the lost jobs of the original run, or the replacement run.")
    exit: int = 0

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


def _call(action: str, argv: list[str]) -> QueueMain:
    module = area._queue()
    try:
        code, lines, errors = area._run(module, argv)
    except (ValueError, OSError, KeyError) as error:  # the moved code raises on evidence it cannot accept
        raise Refuse(f"{action} refused: {error}", "sm queue why") from None
    errors = area._translate(errors)
    for line in errors:
        runtime().say(line)
    return QueueMain(action=action, lines=area._translate(lines), errors=errors, exit=code)


@native("queue main-rerun", writes=True, replaces=("hz-queue",), help=H(
    "Rerun main's failed jobs once when every failing job is KNOWN; a fully green second attempt lets merges proceed.",
    "Use when main is red by KNOWN non-focused failures only and the loop has not rerun it yet; --dry-run shows the plan.",
    "nothing with --dry-run. Otherwise: one `gh run rerun --failed` of main's run, queue state, log and one note.",
    "sm queue main-rerun --dry-run", "sm queue why",
    "Refused when a focused job would run again (failed, or a repaired main): Core's focused jobs accept run attempt 1 only,\n"
    "so such a run cannot pass on attempt 2. A repair ends in a fresh attempt-1 push run on main: merge one fix-forward PR\n"
    "(sm queue add --fix-forward --for \"JOB=BEAD\" PR).\n"
    "Never twice per run, never while a release run, a merge freeze or an unfinished release holds. It restores merging only,\n"
    "never a release: a release still needs a first-attempt full green main run. Exit 1: refused, the reason is printed.\n"
    "While the loop runs it owns the lock and does the same check each tick; this command then says so and exits 1."))
def queue_main_rerun(dry_run: bool = typer.Option(False, "--dry-run", help="Print what would be rerun, start nothing.")) -> QueueMain:
    return _call("main-rerun", ["main-rerun", *(["--dry-run"] if dry_run else [])])


@native("queue main-capacity", writes=True, help=H(
    "Verify a macOS runner capacity failure and optionally dispatch fresh main CI.",
    "Use for an exact original split-main pair or a scheduled full run before a replacement exists.",
    "Without --dispatch, reads evidence only. With --dispatch, records one intent and requests the macos or all lane on main.",
    "sm queue main-capacity --head SHA --push-run RUN --macos-run RUN --dispatch", "sm queue why",
    "Use --scheduled-run RUN instead of the split pair to dispatch lane=all. "
    "A replay only reads back the recorded run. An ambiguous response never sends another request. Queue and release "
    "admission still use their existing rules."))
def queue_main_capacity(
    head: str = typer.Option(..., "--head", help="Exact current main commit."),
    push_run: Annotated[int | None, typer.Option("--push-run", min=1, help="Original Linux push run.")] = None,
    macos_run: Annotated[int | None, typer.Option("--macos-run", min=1, help="Original coalesced macOS dispatch.")] = None,
    dispatch: Annotated[bool, typer.Option("--dispatch", help="Send one official replacement dispatch.")] = False,
    scheduled_run: Annotated[int | None, typer.Option("--scheduled-run", min=1, help="Original failed scheduled full main run.")] = None,
) -> QueueMain:
    split_pair = push_run is not None and macos_run is not None
    if (scheduled_run is None and not split_pair) or (scheduled_run is not None and (push_run is not None or macos_run is not None)):
        raise Refuse("supply --scheduled-run or both --push-run and --macos-run", "sm queue main-capacity --help", code=2)
    rt = runtime()
    lane = "all" if scheduled_run is not None else "macos"

    def authorize() -> None:
        if hzlib.merge_frozen() or queue_hold.current(rt):
            raise Refuse("a release, incident or operator hold blocks the dispatch", "sm queue why")

    def post(workflow: str):
        return hzlib.ghj(
            "api", "--method", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10",
            f"repos/{hzlib.CORE}/actions/workflows/{workflow}/dispatches", "-f", "ref=main",
            "-f", f"inputs[lane]={lane}", default=None,
        )

    try:
        args = {"api": main_runs.get, "read_log": main_capacity.read_aggregate_log}
        dispatch_args = {**args, "now": lambda: datetime.fromtimestamp(rt.providers.clock.now(), UTC),
                         "authorize": authorize, "post": post}
        if scheduled_run is not None:
            original = f"scheduled main run {scheduled_run}"
            if dispatch:
                found = main_capacity_recovery.dispatch_scheduled(rt.providers.store, head, scheduled_run, **dispatch_args)
            else:
                proof = main_capacity_recovery.assess_scheduled(head, scheduled_run, **args)
        else:
            assert push_run is not None and macos_run is not None
            original = f"macOS run {macos_run}"
            if dispatch:
                found = main_capacity_recovery.dispatch(rt.providers.store, head, push_run, macos_run, **dispatch_args)
            else:
                proof = main_capacity_recovery.assess(head, push_run, macos_run, **args)
        if not dispatch:
            return QueueMain(action="main-capacity", lines=[f"Capacity-only original {original}."],
                             proof={"head": head, "jobs": list(proof.jobs), "inventory_sha256": proof.inventory_sha256})
        scope = "main CI" if scheduled_run is not None else "macOS"
        return QueueMain(action="main-capacity", proof=found, lines=[f"Bound full {scope} replacement run {found['run']} ({found['status']}): {found['url']}"])
    except (ValueError, OSError, KeyError, TypeError) as error:
        raise Refuse(f"main capacity recovery refused: {error}", "sm queue why") from None
