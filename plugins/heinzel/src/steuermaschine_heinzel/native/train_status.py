"""`sm release` bare (`sm release train status`): the release tails, as lines and as fields, and where the releases
stand: published (Core's Latest GitHub release), accepted (the newest ACCEPTED tail) and live (the newest LIVE-OK on the
Mini). Read-only: one GitHub read (the Latest release); the rest are this machine's receipts. The retired train's state
file is kept as `train_state`, history only."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .train_lib.names import translated

if TYPE_CHECKING:
    from .train import RcHandoff

VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def key(version: str) -> tuple[int, ...]:
    found = VERSION.fullmatch(version)
    return tuple(int(part) for part in found.groups()) if found else (-1,)


def tail_state(data: dict[str, Any]) -> str:
    if data.get("finished"):
        return "ACCEPTED" if data.get("accepted") else "NOT ACCEPTED"
    return "acceptance dispatched" if data.get("acceptance_requested") else "tail running"


def published(gh: Any, repo: str) -> str:
    """Core's Latest release on GitHub without its `v`; empty when GitHub does not answer."""
    data, why = gh.try_json(["release", "view", "-R", repo, "--json", "tagName"], timeout=20)
    return str(data.get("tagName") or "").removeprefix("v") if not why and isinstance(data, dict) else ""


def running_version(w: Any) -> str:
    """The Core version installed where the live service runs (there over ssh with the setting mini_host); empty when
    it cannot be read. Installed is not LIVE-OK: that stays the recorded proof."""
    from .go_lib.probes import setting
    from .mini_lib import host as mini_host

    binary = str(setting(w, "mini_cli", "hz"))
    host = mini_host.host_of(w.settings)
    try:
        said = w.sh(mini_host.argv(host, [binary, "--version"]) if host else [binary, "--version"], timeout=20 if host else 10)
    except (RuntimeError, OSError):
        return ""
    found = re.findall(r"^\S+ (\d+\.\d+\.\d+)$", said, re.MULTILINE)
    return found[0] if len(found) == 1 else ""


def candidate_clock(w: Any, real: Any, version: str) -> tuple[str, int | None, str]:
    """Read the unfinished receipt again to catch a concurrent handoff. Never infer a start from a PR or resume."""
    from .release_lib import rc, runner

    empty = ("", None, "")
    if not rc.is_rc(version):
        return empty
    now = w.now()
    try:
        receipt = real.receipt()
        if not isinstance(receipt, dict) or receipt.get("version") != version or receipt.get("finished"):
            return empty
        pr = runner.recorded_release_pr(receipt)
        opened = receipt["release_pr_opened"]["at"] if pr else ""
        limit = datetime.fromisoformat(opened).timestamp() if opened else now
        if limit > now:
            return empty
    except (runner.Stop, OSError, ValueError, OverflowError):
        return empty
    return _requested(w, version, limit), pr, opened


def _requested(w: Any, version: str, limit: float) -> str:
    from .release_lib import rc

    if w.journals is not None:
        try:
            first = rc.first_driver_event(w.journals, version)
            at = first.get("at")
            if first.get("event") == "requested" and isinstance(at, (int, float)) and not isinstance(at, bool) and 0 < at <= limit:
                return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            pass  # The pinned PR remains useful on a host without a readable journal.
    return ""


def recent_handoffs(w: Any, directory: Path) -> list[RcHandoff]:
    """Read only the eight newest RC receipts. Stable release control and acceptance stay independent."""
    from .release_lib import ios, rc, runner
    from .train import RcHandoff

    try:
        paths = (p for p in directory.iterdir() if ios.RECEIPT.fullmatch(p.name) and rc.is_rc(p.stem))
        recent = sorted(paths, key=lambda p: ios.vtuple(p.stem[1:]), reverse=True)[:8]
    except (OSError, ValueError):
        return []
    handoffs = []
    for path in recent:
        version = path.stem[1:]
        try:
            row = json.loads(path.read_text())
            if not isinstance(row, dict) or row.get("version") != version or not (pr := runner.recorded_release_pr(row)):
                continue
            at = row.get("freeze_lifted_at")
            opened = row["release_pr_opened"]["at"]
            if not isinstance(at, str) or not at.endswith("Z"):
                continue
            begin = datetime.fromisoformat(opened).timestamp()
            if not begin <= datetime.fromisoformat(at).timestamp() <= w.now():
                continue
            handoff = RcHandoff(version=version, pr=pr, pr_opened_at=opened, handed_off_at=at,
                                requested_at=_requested(w, version, begin), state="published" if row.get("hosted_tail") is True else "tagged")
            if row.get("finished") is True:
                if type(row.get("accepted")) is not bool:
                    continue
                handoff.state = "accepted" if row["accepted"] else "rejected"
            handoffs.append(handoff)
        except (runner.Stop, OSError, ValueError, OverflowError):
            continue  # An unreadable handoff cannot mask the next candidate or an older accepted tail.
    return handoffs


def status(module: Any) -> Any:
    from . import release_stages
    from .go import world
    from .train import TailRow, TrainRow, TrainStatus

    real = module.Real()
    text = module.status(real)
    head, _, tail = text.partition("\n{")
    lines = translated([line for line in head.splitlines() if line], module.STATE_DIR)
    old = json.loads("{" + tail) if tail else json.loads(text) if text.lstrip().startswith("{") else {}
    rows = [TrainRow(version=str(t["version"]), phase=str(t.get("phase") or ""), running=module.lock_busy(real, f"v{t['version']}.lock"),
                     attempts=int(t.get("attempts", 0) or 0), reason=str(t.get("reason") or "")) for t in module.active_trains()]
    candidate = next((line.split()[0] for line in lines if " candidate: " in line), "")
    w = world()
    try:
        receipts = real.tail_receipts()
    except (OSError, ValueError):
        receipts = []
    tails = [TailRow(version=v, state=tail_state(d), absorbed_by=str(d.get("absorbed_by") or ""),
                     acceptance_run=str(d.get("acceptance_run_id") or d.get("acceptance_run") or ""),
                     live_at=str(release_stages.read_record(w.state_dir, v).get("live_at") or "")) for v, d in receipts]
    accepted = max((t.version for t in tails if t.state == "ACCEPTED"), key=key, default="")
    live = max((t.version for t in tails if t.live_at), key=key, default="")
    latest = published(w.gh, w.repo) if w.repo else ""
    done = max((t.version for t in tails if t.state in ("ACCEPTED", "NOT ACCEPTED")), key=key, default="")
    running = ("tail running", "acceptance dispatched")
    flight = next((t.version for t in reversed(tails) if t.state in running and key(t.version) > key(done)), "") or candidate  # an older unfinished one is history
    state = {"phase": "in flight" if flight else "idle", "version": flight, "last_version": tails[-1].version if tails else "",
             "published": latest, "accepted": accepted, "live": live}
    running_on = running_version(w)
    if running_on:
        state["running"] = running_on
    where = f"published {latest or '?'}, accepted {accepted or '-'}, live {live or '-'}" + (f"; in flight: {flight}" if flight else "")
    if running_on and running_on != live:
        where += f"; the Mini runs {running_on}"
    start, pr, opened = candidate_clock(w, real, candidate)
    if start or pr:
        lines.append(" · ".join(part for part in (candidate, f"requested {start}" if start else "", f"PR #{pr} at {opened}" if pr else "") if part))
    handoffs = recent_handoffs(w, module.TAIL_DIR)
    if handoffs:
        latest_rc = handoffs[0]
        lines.append(f"{latest_rc.version} · {latest_rc.state} · PR #{latest_rc.pr} · handed off {latest_rc.handed_off_at}")
    return TrainStatus(rc_handoffs=handoffs, candidate_requested_at=start, candidate_pr=pr, candidate_pr_opened_at=opened,
                       trains=rows, tails=[line for line in lines if " tail: " in line], tail_rows=tails, candidate=candidate, published=latest,
                       accepted=accepted, live=live, running=running_on, state=state, train_state=old, lines=[*lines, where])
