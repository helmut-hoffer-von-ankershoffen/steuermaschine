"""The Mini's updater hold: which published Core release the installed product's automatic updates hold back.

The product's updater writes its state file (`core_held`: a newer release it does not install because the release has
no positive acceptance marker yet). sm only reads that file, never writes it: `sm go` names the hold in PHASE and
`sm mini verify` says `held: no acceptance marker` instead of a bare NOT-LIVE. When the release's own tail receipt says
the acceptance run rejected it (the marker says not accepted), both name that run, its reason and the recovery step
instead (`held: acceptance rejected`). No command of its own lives here.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
HELD = "held: no acceptance marker"
REJECTED = "held: acceptance rejected"


class UpdaterHoldSettings(BaseModel):
    mini_update_state: Path | None = Field(
        None, description="The installed product's updater state file (it records core_held); read only. Unset: no hold is reported.")


def held_version(settings: dict[str, Any] | None, read: Callable[[str], str | None] | None = None) -> str | None:
    """The exact version the updater holds back, or None (setting unset, file missing, unreadable or no hold). `read`
    returns the file's text for its path (None: unreadable); default: this machine's file."""
    path = (settings or {}).get("mini_update_state")
    if not path:
        return None
    text = (read or local_text)(str(path))
    try:
        data = json.loads(text) if text is not None else None
    except ValueError:
        return None
    held = data.get("core_held") if isinstance(data, dict) else None
    return held if isinstance(held, str) and VERSION.fullmatch(held) else None


def local_text(path: str) -> str | None:
    try:
        return Path(path).expanduser().read_text()
    except OSError:
        return None


def rejection(tail: dict[str, Any] | None) -> tuple[int | None, str] | None:
    """(acceptance run, first verdict line) when a release's finished tail receipt says NOT ACCEPTED, else None."""
    if not isinstance(tail, dict) or tail.get("finished") is not True or tail.get("accepted") is not False or tail.get("absorbed_by"):
        return None
    run = tail.get("acceptance_run") or tail.get("acceptance_run_id")
    lines = tail.get("verdict")
    reason = next((str(line).strip() for line in lines if str(line).strip()), "") if isinstance(lines, list) else ""
    return (run if type(run) is int and run > 0 else None), reason[:160]


def recovery(run: int | None) -> str:
    """The recovery step of a rejected release: its cause first, then a fix forward and the next release."""
    return (f"sm why {run}" if run else "sm release status") + " for the cause, then fix forward on main and release the next version"


def rejected_reason(version: str, installed: str, run: int | None, reason: str) -> str:
    """The NOT-LIVE reason when the acceptance of the held `version` failed: the updater never installs it."""
    return (f"{REJECTED}: v{version} NOT ACCEPTED by acceptance run {run or 'unknown'}" + (f" ({reason})" if reason else "")
            + f"; the updater never installs it (installed v{installed}); recovery: {recovery(run)}")


def held_reason(version: str, installed: str, tail: dict[str, Any] | None = None) -> str:
    """The NOT-LIVE reason when the updater holds `version` on a machine still on `installed`; `tail` is the version's
    release tail receipt (a rejected acceptance is named as such, never as a missing marker)."""
    if (found := rejection(tail)) is not None:
        return rejected_reason(version, installed, *found)
    return (f"{HELD}: v{version} is published, the updater holds it until its acceptance.json says accepted "
            f"(installed v{installed}); sm release status")
