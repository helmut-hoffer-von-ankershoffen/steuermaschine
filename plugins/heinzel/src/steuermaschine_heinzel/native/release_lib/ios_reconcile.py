"""Resolve one uncertain TestFlight upload (go90e F2) from what App Store Connect lists, never from a guess.

An upload is uncertain when its ledger (ios/submissions/vVERSION.json) still says `submitting`: the upload command died or
failed after the archive was handed to Apple. `sm release ios` then neither uploads again nor adopts a visible build, and
no later version gets a build number. An operator settles it here; nothing is uploaded, assigned or deleted at Apple:
- received (its App Store Connect ID given): Apple lists exactly this build number, under this X.Y.Z and this ID, no
  other ledger holds the number: the ledger becomes `submitted` with that ID, and `sm release ios VERSION` confirms it;
- not received: Apple lists no build of this number SILENT_SECONDS after the upload was stopped at the latest, and no
  process on this Mac still uses its archive: the ledger moves to submissions/history/ and its build number stays used
  (ios.highest_build), so a build Apple shows later is never taken for another one;
- received late: Apple lists the build after all. The same --build-id settles the receipt in history/: it is the ledger
  again, or, when VERSION has a newer upload, a known build that blocks no later version (ios.received_late).
The ledger is this Mac's own: a build of the same number uploaded elsewhere cannot be told apart here.
Without a decision it only looks and names the command that fits. Review unit: this file, with ios.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from steuermaschine.config import child_environment

from . import ios

SILENT_SECONDS = ios.UPLOAD_SECONDS + ios.CONFIRM_WAIT_MINUTES * 60  # from the start of the upload; Apple lists a received build within minutes; the wait of a confirmation is far past that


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


def lost(state_dir: Path, version: str) -> list[tuple[Path, dict[str, Any]]]:
    """VERSION's receipts recorded as never received."""
    found = []
    for item in sorted((ios.submission_path(state_dir, version).parent / "history").glob(f"v{version}-build*.json")):
        known = json.loads(item.read_text())
        if isinstance(known, dict) and known.get("status") == "not-received" and known.get("version") == version:
            found.append((item, known))
    return found


def still_uploading(w: Any, version: str, build: str) -> bool:
    """Whether a process of this Mac still names the archive (an upload stopped by its timeout leaves its child running)."""
    seen = w.commands.run(["pgrep", "-f", f"Heinzel-{version}-{build}.xcarchive".replace(".", r"\.")], timeout=30)
    if seen.rc not in (0, 1):
        raise ios.IosFailed(f"cannot tell whether the upload of {version} build {build} still runs (pgrep exited {seen.rc})")
    return bool(seen.rc == 0)


def settle_late(w: Any, version: str, core_repo: Path, work_root: Path, build_id: str) -> tuple[bool, list[str]] | None:
    """An upload recorded as never received that Apple lists after all; None when VERSION has no such build."""
    receipts = lost(w.state_dir, version)
    if not receipts:
        return None
    seen = inventory(w, version, core_repo, work_root)
    marketing = ios.marketing_of(version)
    for item, known in receipts:
        build = str(known["build"])
        ids = [key for key, row in seen["builds"].items() if str(row.get("build")) == build]
        if known.get("app") != seen["app"] or len(ids) != 1 or seen["builds"][ids[0]].get("short") != marketing:
            continue
        line = f"ios: {version} build {build}: recorded as never received, but App Store Connect lists it (id={ids[0]})"
        if not build_id:
            return False, [line, f"NEXT     sm release ios-reconcile {version} --build-id {ids[0]}"]
        if build_id != ids[0]:
            continue
        ledger = ios.submission_path(w.state_dir, version)
        if ledger.exists():  # a newer upload of VERSION: this one is only known, so it blocks nothing
            ios.save_submission(item, {**known, "asc_id": build_id, "status": "submitted", "reconciled": "received-late"})
            return True, [line, "ios: recorded as received late; it blocks no later version"]
        ios.save_submission(ledger, {**known, "asc_id": build_id, "status": "submitted", "reconciled": "received"})
        item.unlink()
        return True, [line, f"ios: recorded as received ({build_id}); confirm it: sm release ios {version}"]
    return None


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
    if not not_received and (late := settle_late(w, version, core_repo, work_root, build_id)):
        return late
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
        if still_uploading(w, version, build):
            raise ios.IosFailed(f"a process on this Mac still uses the archive of build {build}: the upload may still arrive; again when it ended")
        ios.keep_history(path, {**known, "status": "not-received", "reconciled": "not-received"})
        path.unlink()
        return True, [*lines, f"ios: recorded as never received, build number {build} stays used; the next upload may start: sm release ios VERSION"]
    if len(rows) == 1 and next(iter(rows.values())).get("short") == marketing:
        return False, [*lines, f"NEXT     {command} --build-id {next(iter(rows))}"]
    if rows:
        return False, [*lines, "NEXT     none: another version holds this build number; a person decides"]
    return False, [*lines, f"NEXT     {command} --not-received" + ("" if silent >= SILENT_SECONDS else f"   ({SILENT_SECONDS // 60} min after the upload)")]
