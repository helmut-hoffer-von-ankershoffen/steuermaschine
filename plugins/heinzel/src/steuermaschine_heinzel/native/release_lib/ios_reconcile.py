"""Resolve one uncertain TestFlight upload (go90e F2) from what App Store Connect lists, never from a guess.

An upload is uncertain when its ledger (ios/submissions/vVERSION.json) still says `submitting`: the upload command died or
failed after the archive was handed to Apple. `sm release ios` then neither uploads again nor adopts a visible build, and
no later version gets a build number. An operator settles it here; nothing is uploaded, assigned or deleted at Apple:
- received (its App Store Connect ID given): Apple lists exactly this build number, under this X.Y.Z and this ID, no
  other ledger holds the number: the ledger becomes `submitted` with that ID, and `sm release ios VERSION` confirms it;
- not received: Apple lists no build of this number SILENT_SECONDS after the upload was tried: the ledger moves to
  submissions/history/ and its build number stays used (ios.highest_build), so a build Apple shows later is never taken
  for another one.
Without a decision it only looks and names the command that fits. Review unit: this file, with ios.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from steuermaschine.config import child_environment

from . import ios

SILENT_SECONDS = ios.CONFIRM_WAIT_MINUTES * 60  # Apple lists a received build within minutes; the wait of a confirmation is far past that


def uncertain(state_dir: Path, version: str) -> tuple[Path, dict[str, Any]]:
    """The ledger of VERSION's uncertain upload; IosFailed when there is none."""
    path = ios.submission_path(state_dir, version)
    try:
        known = json.loads(path.read_text())
    except FileNotFoundError:
        raise ios.IosFailed(f"no upload of {version} is recorded: nothing to reconcile") from None
    except (OSError, ValueError):
        raise ios.IosFailed(f"the upload ledger of {version} is unreadable") from None
    if not isinstance(known, dict) or known.get("version") != version or not str(known.get("build") or "").isdigit():
        raise ios.IosFailed(f"the upload ledger of {version} is malformed")
    if known.get("status") != "submitting":
        raise ios.IosFailed(f"the upload of {version} build {known['build']} is certain ({known.get('status')}): nothing to reconcile; sm release ios {version}")
    if not ios.verified_digests(known.get("artifacts")):
        raise ios.IosFailed(f"the upload ledger of {version} names no verified archive")
    return path, known


def inventory(w: Any, version: str, core_repo: Path, work_root: Path) -> dict[str, Any]:
    """App Store Connect's builds as VERSION's own tagged tool identifies the app (the script is read, never run)."""
    checkout = work_root / "reconcile"
    tool = checkout / ios.TESTFLIGHT
    tool.parent.mkdir(parents=True, exist_ok=True)
    shown = w.commands.run(["git", "-C", str(core_repo), "show", f"refs/tags/v{version}:{ios.TESTFLIGHT}"], timeout=30)
    if shown.rc or not shown.out:
        raise ios.IosFailed(f"{ios.TESTFLIGHT} is not readable at tag v{version}")
    tool.write_text(shown.out)
    ctx = ios.Context(w=w, version=version, checkout=checkout, work=checkout, env=child_environment(), result=ios.IosResult(version=version))
    found = json.loads(ctx.asc("inventory", timeout=180))
    if not isinstance(found, dict) or not isinstance(found.get("app"), str) or not isinstance(found.get("builds"), dict):
        raise ios.IosFailed("malformed ASC inventory")
    return found


def reconcile(w: Any, version: str, core_repo: Path, work_root: Path, *, build_id: str = "", not_received: bool = False) -> tuple[bool, list[str]]:
    """(whether the upload is settled now, the lines to say). The caller holds ios.lock. IosFailed: refused, nothing changed."""
    path, known = uncertain(w.state_dir, version)
    seen = inventory(w, version, core_repo, work_root)
    if known.get("app") != seen["app"]:
        raise ios.IosFailed("submission ledger belongs to a different app")
    build, marketing = str(known["build"]), ios.marketing_of(version)
    rows = {key: row for key, row in seen["builds"].items() if str(row.get("build")) == build}
    listed = ", ".join(f"{row.get('short')} ({build}) {row.get('state')} id={key}" for key, row in rows.items()) or "no build of this number"
    lines = [f"ios: {version} build {build}: the upload is uncertain; App Store Connect lists {listed}"]
    command = f"sm release ios-reconcile {version}"
    if build_id:
        if list(rows) != [build_id] or rows[build_id].get("short") != marketing:
            raise ios.IosFailed(f"App Store Connect does not list build {build} of {marketing} as exactly {build_id}: it lists {listed}")
        others = [p.stem for p in path.parent.glob("v*.json") if p != path and str(json.loads(p.read_text()).get("build")) == build]
        if others:
            raise ios.IosFailed(f"build {build} is also in the ledger of {', '.join(others)}")
        ios.save_submission(path, {**known, "status": "submitted", "asc_id": build_id, "reconciled": "received"})
        return True, [*lines, f"ios: recorded as received ({build_id}); confirm it: sm release ios {version}"]
    silent = int(w.now() - path.stat().st_mtime)
    if not_received:
        if rows:
            raise ios.IosFailed(f"App Store Connect lists it, so it was received: {listed}; {command} --build-id ID")
        if silent < SILENT_SECONDS:
            raise ios.IosFailed(f"the upload was tried {max(silent, 0) // 60} min ago; Apple may still list it: again after {SILENT_SECONDS // 60} min")
        ios.keep_history(path, {**known, "status": "not-received", "reconciled": "not-received"})
        path.unlink()
        return True, [*lines, f"ios: recorded as never received, build number {build} stays used; the next upload may start: sm release ios VERSION"]
    if len(rows) == 1 and next(iter(rows.values())).get("short") == marketing:
        return False, [*lines, f"NEXT     {command} --build-id {next(iter(rows))}"]
    if rows:
        return False, [*lines, "NEXT     none: another version holds this build number; a person decides"]
    return False, [*lines, f"NEXT     {command} --not-received" + ("" if silent >= SILENT_SECONDS else f"   ({SILENT_SECONDS // 60} min after the upload)")]
