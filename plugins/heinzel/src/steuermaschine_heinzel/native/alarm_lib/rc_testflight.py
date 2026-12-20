"""Missing TestFlight starts for release candidates handed off by this driver."""

import json
from pathlib import Path
from typing import Any

from ..release_lib import ios
from . import rules


def _receipt(path: Path, version: str) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("version") != version:
        raise ValueError(f"invalid {path.parent.name} receipt for v{version}")
    return data


def missing_start(root: Path, stable: str | None, now: float) -> dict[str, Any] | None:
    # The runner moves release.json into release/vVERSION.json at the tag. A pre-tag
    # candidate in release.json must neither alarm nor supersede the last tagged RC.
    try:
        tails = (p for p in (root / "release").iterdir() if ios.RECEIPT.fullmatch(p.name))
        tail = max(tails, key=lambda p: ios.vtuple(p.stem[1:]), default=None)
    except FileNotFoundError:
        return None
    if tail is None:
        return None
    version = tail.stem[1:]
    if "rc" not in version or (stable and ios.vtuple(version) <= ios.vtuple(stable)):
        return None
    receipt = _receipt(tail, version)
    if not receipt or receipt.get("absorbed_by") or (receipt.get("finished") and receipt.get("accepted") is not True):
        return None
    latest_ios = ios.latest_receipt(root)
    if latest_ios and ios.vtuple(latest_ios["version"]) > ios.vtuple(version):
        return None  # The follower has already reached a newer tag.
    own = _receipt(ios.receipt_dir(root) / tail.name, version)
    if own:
        if not isinstance(own.get("clean"), bool) and own.get("running") is not True:
            raise ValueError(f"unreadable iOS start for v{version}")
        return None
    submission = _receipt(ios.submission_path(root, version), version)
    if submission:
        if submission.get("status") not in {"submitting", "submitted"}:
            raise ValueError(f"unreadable iOS submission for v{version}")
        return None  # A submission proves a start even if the ordinary iOS receipt was lost.
    tagged_at = rules.stamp(receipt.get("freeze_lifted_at"))
    if tagged_at is None:
        raise ValueError(f"tag handoff time for v{version} is unreadable")
    age = rules.minutes(tagged_at, now)
    if age < rules.IOS_MISSING_MIN:
        return None
    return rules.alarm("ALERT", f"ios:{version}:missing",
                       f"IOS v{version} tag handoff {age} min ago, no TestFlight start receipt; sm why {version}")
