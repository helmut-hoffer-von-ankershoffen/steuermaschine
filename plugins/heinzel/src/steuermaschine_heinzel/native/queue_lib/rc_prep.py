"""Plan one local branch update on a tagged RC squash while main CI runs.

A suggestion is a snapshot, never a queue decision. No calls to assess, branch_update.current
or the train: those can write state. The local merge needs new checks before shipping.
"""

from __future__ import annotations

import json
import re
from typing import Any

from steuermaschine.engine import Refuse, Wait

from ... import state
from .. import queue_hold
from . import auto_arm, batch_queue, branch_update, hzlib, main_lanes


def api(path: str) -> Any:
    return hzlib.ghj("api", f"repos/{hzlib.CORE}/{path}", default=None)


def tagged_tip(version: str) -> str:
    """Bind the annotated or lightweight tag to the handed-off candidate tree and its one parent."""
    root = state.root()
    if (root / "release.json").exists():
        return ""
    receipt = json.loads((root / "release" / f"v{version}.json").read_text())
    if receipt["version"] != version or not receipt["freeze_lifted_at"] or receipt.get("rejection") or receipt.get("accepted") is False:
        return ""
    if receipt.get("release_status") in {"REJECTING", "REJECTED"} or (receipt.get("finished") and receipt.get("accepted") is not True):
        return ""
    proof = receipt["candidate_ci"]
    if proof["run_attempt"] != 1 or proof["event"] != "pull_request" or proof["head"] != receipt["release_pr_opened"]["head"]:
        return ""
    tag = api(f"commits/refs/tags/v{version}")
    tip = tag["sha"]
    if not all(batch_queue.SHA.fullmatch(sha) for sha in (tip, proof["tree"], proof["base"], proof["head"])):
        return ""
    if [p["sha"] for p in tag["parents"]] != [proof["base"]] or tag["commit"]["tree"]["sha"] != proof["tree"]:
        return ""
    return tip if api("git/ref/heads/main")["object"]["sha"] == tip else ""


def pending(q: Any, tip: str) -> bool:
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", q.ci_workflow(), "--branch", "main", "--commit", tip,
                    "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event", default=None)
    if not isinstance(rows, list) or not all(q.valid_main_run(r) and r["headSha"] == tip and r["attempt"] == 1 for r in rows):
        return False
    push, mac = main_lanes.split_runs(rows)
    if mac and mac[0]["displayTitle"] != f"{main_lanes.MACOS_TITLE} {tip}":
        return False
    if len(push) != 1 or push[0]["event"] != "push" or len(mac) > 1 or len(rows) != len(push) + len(mac):
        return False
    waiting = [r for r in rows if r["status"] in {"queued", "in_progress"} and not r["conclusion"]]
    return bool(waiting) and all(r in waiting or (r["status"] == "completed" and r["conclusion"] == "success") for r in rows)


def available(data: dict[str, Any]) -> bool:
    return (not any(data.get(k) for k in (branch_update.KEY, "main_failure", "red_batch", "pin_hold"))
            and not any(i.get("status") == "queued" and batch_queue.is_batch(i) for i in data["items"])
            and not queue_hold.current() and not auto_arm.freeze_without_candidate(hzlib.CORE)
            and auto_arm.armed_on_github(hzlib.CORE) == [])


def ready(q: Any, data: dict[str, Any], item: dict[str, Any], tip: str, now: float) -> bool:
    if item.get("in_batch") or batch_queue.plain(item, clean=q.findings_digest([])) or branch_update.bound(item):
        return False
    number, head = str(item["pr"]), item["guarded_head"]
    if not re.fullmatch(r"[1-9][0-9]*", number):
        return False
    history = data.get(branch_update.HISTORY, {}).get(item["key"], {})
    if history.get("failed") == head or sum(now - t < branch_update.STARTS_WINDOW for t in history.get("starts", [])) >= branch_update.MAX_STARTS:
        return False
    if not isinstance(batch_queue.member_facts(q, item), dict):
        return False
    pull = api(f"pulls/{number}")
    return (pull["head"]["sha"] == head and pull["base"]["sha"] == tip and pull["state"] == "open" and pull["draft"] is False
            and pull["mergeable"] is True and pull["auto_merge"] is None and api(f"compare/{tip}...{head}")["status"] == "diverged")


def suggest(q: Any, data: dict[str, Any], version: str, now: float) -> str:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+rc[1-9][0-9]*", version):
        return "Build preparation needs a version like 1.2.3rc4."
    try:
        if not available(data):
            return "Build preparation waits for holds, armed PRs, batches and updates to clear."
        tip = tagged_tip(version)
        if not tip or not pending(q, tip):
            return "Build preparation needs pending original main CI on the exact build tag."
        for item in data["items"]:
            if not ready(q, data, item, tip, now):
                continue
            if q.load() != data or not available(data) or not pending(q, tip) or tagged_tip(version) != tip:
                return "Build preparation evidence changed. Check again."
            return (f"Local preparation only while main CI runs on v{version} ({tip}): "
                    "Verify the merge used that main SHA and run sm check on the new head. All gates still apply. "
                    f"Local command: sm pr update {item['pr']} --expected-head {item['guarded_head']} --no-push")
        return "No eligible queued PR for local build preparation."
    except (Refuse, Wait, OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError):
        return "Build preparation evidence unreadable. No update suggested."
