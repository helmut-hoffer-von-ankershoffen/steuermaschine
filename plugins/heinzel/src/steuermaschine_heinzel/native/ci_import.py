"""`sm ci import-hosted RUN_ID --head SHA` (kvkq): record a hosted CI run as checked evidence of one head."""

from __future__ import annotations

import os
from pathlib import Path

import typer

from steuermaschine.engine import Refuse
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.native import native, runtime
from steuermaschine.protocols import BinaryCommands

from .admission_lib.identity import CORE
from .ci_import_lib import hosted
from .ci_import_lib.hosted import HostedImport


@native("ci import-hosted", writes=True, help=H(
    "Import one hosted CI run (web-1, web-2 ...) as checked evidence of a head: its JUnit, not its conclusion.",
    "Use when a head's hosted browser lanes ran green and admission should know it without trusting the run by hand.",
    "writes one receipt per head in the sm store (run, attempt, tree, every lane PASSED or WAIVED, artifact digests); nothing\n"
    "else. Admission does not read it yet.",
    "sm ci import-hosted 46153739686 --head FULL_SHA --worktree ~/Code/heinzel-fix",
    "sm why PR   (the receipt is listed with the head's evidence)",
    "Refuses: a run of another repository or head, a tree other than the worktree's HEAD tree, an artifact that differs from\n"
    "its recorded digest, missing or truncated JUnit, zero cases, a success conclusion over a failed case. A lane of the\n"
    "manifest without passing cases is WAIVED, never PASSED; skipped cases never pass."))
def ci_import_hosted(run: str = typer.Argument(..., metavar="RUN_ID", help="The hosted run."),
                     head: str = typer.Option(..., "--head", metavar="SHA", help="The full SHA of the head the run must be of."),
                     worktree: Path | None = typer.Option(None, "--worktree", metavar="DIR", help="The head's worktree (default: here); its HEAD must be --head.")) -> HostedImport:
    rt = runtime()
    if not run.isdigit() or len(head) != 40:
        raise Refuse("RUN_ID must be a run id and --head a full SHA", "sm ci import-hosted --help", code=2)
    commands, where = rt.providers.commands, str(Path(worktree).expanduser() if worktree else os.getcwd())
    at = commands.run(["git", "-C", where, "rev-parse", "HEAD", "HEAD^{tree}"], timeout=15)
    found = at.out.split() if at.rc == 0 else []
    if len(found) != 2 or found[0] != head:
        raise Refuse(f"the worktree {where} is not at {head[:12]} ({found[0][:12] if found else 'unreadable'})", "sm ci import-hosted --help", code=2)
    gh = Gh(commands, CORE, clock=rt.providers.clock)

    def api(path: str) -> object:
        data, why = gh.try_json(["api", path])
        if why:
            raise hosted.ImportError_(f"gh api {path}: {why}")
        return data

    def download(artifact: int) -> bytes:
        if not isinstance(commands, BinaryCommands):
            raise hosted.ImportError_("the process runner cannot return literal bytes: artifacts cannot be digested")
        rc, blob = commands.run_bytes(["gh", "api", f"repos/{CORE}/actions/artifacts/{artifact}/zip"], where, 300.0, {})
        if rc != 0:
            raise hosted.ImportError_(f"cannot download artifact {artifact}")
        return blob

    try:
        result = hosted.import_run(api, download, found[1], CORE, run, head)
    except hosted.ImportError_ as exc:
        raise Refuse(f"run {run} is not evidence for {head[:12]}: {exc}", "sm ci import-hosted --help") from None
    rt.providers.store.save(hosted.RECEIPT, head, result.model_dump())
    result.recorded = True
    return result
