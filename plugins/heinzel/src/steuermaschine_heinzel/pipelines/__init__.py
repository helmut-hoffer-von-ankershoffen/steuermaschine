"""The plugin's engine pipeline: one resumable command, composed of the existing native commands.

    sm head admit WORKTREE      check -> suite -> protected review STOP (only for protected paths) -> pr* -> queue*

(* writes outside this machine: only with --live.) The core engine keeps the state per head, stops at the
review stop with the file, its canonical sha256 and the reviewer brief, resumes with `--approved SHA256`, and voids
what was done for an older head or main. Every step calls a native command through `native.call`, so the review gate
of that command holds inside the pipeline too; nothing here reimplements a step.
"""

from __future__ import annotations

from typing import Any


def pipelines(settings: Any) -> list[Any]:
    from . import head_admit

    return [head_admit.pipeline()]
