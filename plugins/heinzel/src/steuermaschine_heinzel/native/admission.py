"""Native admission helpers: `sm head hash` (the digest an admission review approves) and the settings of `sm release admit`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, NoReturn

import typer
from pydantic import BaseModel, Field

from steuermaschine import verdicts
from steuermaschine import go as _go
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.native import native, runtime

from .admission_lib import focused_admit as _a
from .admission_lib import ops
from .admission_lib.focused_collect import CollectPlan


class AdmissionSettings(BaseModel):
    """Settings of the admission area (mixin of the plugin's settings model)."""

    admission_wait_max_minutes: float = Field(45.0, description="How long `sm release admit prepare` waits for a window without uncovered active runs before it exits 75.")
    admission_wait_poll_seconds: float = Field(90.0, description="Seconds between two looks at the active run inventory while `sm release admit prepare` waits.")
    admission_nonconsumers_file: Path | None = Field(None, description="Reviewed nonconsumer receipts file that `sm release admit prepare` and "
                                                                       "use when --nonconsumers is not given; none: no receipts.")
    admission_nonconsumers_dir: Path | None = Field(None, description="Directory of reviewed receipts files (*.json): when prepare waits for or refuses "
                                                                      "active runs, it names the newest file there that covers every one of them; none: no search.")
    queue_service_label: str | None = Field(None, description="The launchd label of the service that runs `sm daemon queue` on this machine; "
                                                              "`sm release admit apply` and `sm release admit apply` pause it around the registry write. "
                                                              "Unset: both refuse before they pause anything, naming this key.")


def register_prepared(digest: str, source: str) -> None:
    """Make the digest of a prepare reviewable: `sm review verdict` accepts it even when no run is waiting."""
    verdicts.register(runtime().providers.store, digest, source)


def require_verdict(digest: str) -> None:
    """Apply refuses unless an independent reviewer recorded an approval for the digest (the store `sm review verdict` writes)."""
    store = runtime().providers.store
    verdicts.require_independent(store, digest, _go.run_states(store), f"sm review verdict {digest} --approve --reviewer NAME")


ERRORS = (_a.AdmissionError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
def _refuse(error: Exception) -> NoReturn:
    raise Refuse(f"focused admission refused: {error}", "") from error


@native("head hash", writes=False, replaces=("hz-focused-admit",), help=H(
    "The canonical sha256 of a prepared admission: the digest a review approves.",
    "Use after `sm release admit prepare`, and by the reviewer on the same file.",
    "nothing (read-only).",
    "sm head hash PACKET_DIR/prepare.out",
    "sm release admit apply PACKET --approved SHA256 (after an independent review)"))
def head_hash(prepared: Path = typer.Argument(..., metavar="PREPARED", help="The stored prepared transaction (prepare.out).")) -> ops.HashResult:
    try:
        return ops.hash_file(prepared)
    except ERRORS as error:
        _refuse(error)


@native("head nonconsumers", writes=False, help=H(
    "Generate candidate stuck-queued receipts for the current active run inventory.",
    "Use when active runs block admission; independently review the JSON before using it.",
    "nothing (read-only); no cancel probe is sent.",
    "sm head nonconsumers --core-repo WORKTREE --format json",
    "Review the receipts, then pass the JSON file to sm release admit prepare --nonconsumers FILE (or release cut --set nonconsumers=FILE)."))
def head_nonconsumers(
    core_repo: Path = typer.Option(..., "--core-repo", help="The owned Core checkout."),
) -> ops.NonconsumerResult:
    try:
        return ops.nonconsumer_receipts(core_repo)
    except ERRORS as error:
        _refuse(error)



def _slot_io() -> tuple[Any, Any, Any, Any]:
    """The registry's readers and writer for `head slots collect`, through the process runner (gh)."""
    from steuermaschine.github import Gh
    from steuermaschine.statemove import MigrationError

    from .. import state as statedir
    from .admission_lib import focused_collect as fc
    from .admission_lib.identity import CORE

    rt = runtime()
    gh = Gh(rt.providers.commands, CORE, clock=rt.providers.clock)

    def read() -> dict[str, str]:
        rows, why = gh.try_json(["api", f"repos/{CORE}/actions/variables?per_page=100"])
        if not isinstance(rows, dict) or not isinstance(rows.get("variables"), list):
            raise fc.CollectError(f"cannot read the variables of {CORE}: {why or 'no list'}")
        found = {str(v.get("name")): str(v.get("value") or "") for v in rows["variables"] if isinstance(v, dict)}
        return {n: found.get(n, "") for n in fc.NAMES}

    def write(name: str, value: str) -> None:
        done = rt.providers.commands.run(["gh", "variable", "set", name, "-R", CORE, "--body", value], timeout=60)
        if done.rc != 0:
            raise fc.CollectError(f"writing {name} failed: {done.err.strip()[:200]}; read it back before anything else")

    def open_heads() -> set[str] | None:
        prs, _why = gh.try_json(["pr", "list", "-R", CORE, "--state", "open", "--limit", "300", "--json", "headRefOid"])
        if not isinstance(prs, list) or len(prs) >= 300:  # unreadable, or possibly truncated: keep everything
            return None
        return {str(p.get("headRefOid")) for p in prs if isinstance(p, dict)}

    def referenced() -> set[str]:
        texts = []
        for name in fc.REFERENCE_STATE:
            try:
                where = statedir.path(name)
            except MigrationError:
                raise fc.CollectError(f"the state {name} is not at its new path: nothing is collected (sm self migrate-state)") from None
            files = [where] if where.is_file() else (sorted(p for p in where.rglob("*") if p.is_file())[:2000] if where.is_dir() else [])
            for f in files:
                try:
                    texts.append(f.read_text(errors="replace")[:2_000_000])
                except OSError:
                    raise fc.CollectError(f"cannot read {f}: nothing is collected") from None
        return fc.references(texts)

    return read, write, open_heads, referenced


@native("head slots collect", writes=True, help=H(
    "Collect the focused plan slots: drop the registry entries of PR heads that are merged, closed or gone.",
    "Use when the slot alarm says a focused slot is filling (sm alarm list), before admissions and releases fail on it.",
    "nothing without --apply (dry run: removals, sizes, digest). With --apply --expected-sha256 DIGEST: rewrites the\n"
    "changed FOCUSED_CI_PLANS* variables of Core (removals only) and reads every one back.",
    "sm head slots collect", "sm review verdict DIGEST --approve --reviewer NAME, then sm head slots collect --apply --expected-sha256 DIGEST",
    "Kept: heads of open PRs, any SHA named in the queue, train or release state, every push-tree entry; when the open PRs\n"
    "cannot be read, everything. Apply refuses unless the recomputed digest is the reviewed one with an independent verdict."))
def head_slots_collect(apply: bool = typer.Option(False, "--apply", help="Write the reviewed plan; without it: a dry run."),
                       expected: str = typer.Option("", "--expected-sha256", metavar="DIGEST", help="With --apply: the digest of the reviewed dry run.")) -> CollectPlan:
    from .admission_lib import focused_collect as fc

    read, write, open_heads, referenced = _slot_io()
    try:
        if apply is not True:
            result, _writes = fc.plan(read(), open_heads(), referenced())
            if result.removals:
                register_prepared(result.digest, "head slots collect")
            return result
        if not expected:
            raise Refuse("--apply needs --expected-sha256 DIGEST: the digest of the reviewed dry run", "sm head slots collect", code=2)
        verdicts.require_independent(runtime().providers.store, expected, [], f"sm review verdict {expected} --approve --reviewer NAME")
        return fc.apply(read, write, open_heads, referenced, expected)
    except fc.CollectError as exc:
        raise Refuse(f"slots collect: {exc}", "sm head slots collect") from None
