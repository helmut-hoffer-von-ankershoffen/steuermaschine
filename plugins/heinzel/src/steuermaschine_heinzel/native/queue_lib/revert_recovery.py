"""Withdraw an unchanged SM revert only after the cited main push itself recovers."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from . import hzlib, main_plan, main_tip, wire

SHA = re.compile(r"[0-9a-f]{40}")
NUMBER = re.compile(r"[1-9][0-9]*")


def digest(title: str, body: str) -> str:
    return hashlib.sha256((title + "\0" + body.replace("\r\n", "\n")).encode()).hexdigest()


def _same_queue(data: dict[str, Any], rid: str, record: dict[str, Any]) -> bool:
    if data.get("auto_reverts", {}).get(rid) != record:
        return False
    rows = [item for item in data["items"] if item.get("key") == record["pr"]]
    if not record.get("queued"):
        return not rows
    return (len(rows) == 1 and rows[0].get("repo") == hzlib.CORE and rows[0].get("pr") == record["pr"]
            and rows[0].get("revert_run") == rid and rows[0].get("guarded_head") == record["head"]
            and not any(rows[0].get(field) for field in ("guard_authorization", "override", "after", "reviewed_head", "expected_head")))


def _run(q: Any, rid: str, sha: str) -> dict[str, Any]:
    """Read the latest attempt directly, never the tick's cached main verdict."""
    data = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{rid}")
    if (isinstance(data, dict) and str(data.get("id")) == rid and data.get("head_sha") == sha
            and data.get("head_branch") == "main" and data.get("event") == "push" and data.get("status") == "completed"
            and data.get("path") == f".github/workflows/{q.ci_workflow()}" and type(data.get("run_attempt")) is int):
        return data
    return {}


def hold(q: Any, item: dict[str, Any]) -> str:
    """An SM revert must not arm on a green, rerunning or unreadable source run."""
    if "revert_run" not in item:
        return ""
    rid = str(item["revert_run"])
    try:
        data = q.load()
        record = data.get("auto_reverts", {}).get(rid)
        if (NUMBER.fullmatch(rid) and isinstance(record, dict) and record.get("queued") and not record.get("recovered")
                and record.get("head") == item["guarded_head"] and record.get("pr") == item["pr"] and _same_queue(data, rid, record)):
            run = _run(q, rid, record["sha"])
            if run.get("conclusion") in ("failure", "timed_out") and run["run_attempt"] == record["attempt"]:
                return ""
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, AttributeError):
        pass
    return f"auto-revert source main run {rid} is no longer proven red at the cited attempt"


def follow(data: dict[str, Any], item: dict[str, Any], old: str) -> None:
    """sm merged main into its own revert, which stood at the head OLD: its record in DATA goes along to the head of ITEM. Else
    the revert would be nobody's: `hold` holds it for good, and `reconcile` never withdraws it."""
    record = data.get("auto_reverts", {}).get(str(item.get("revert_run")))
    if isinstance(record, dict) and record.get("pr") == item["pr"] and record.get("head") == old:
        record["head"] = item["guarded_head"]


def _pull(record: dict[str, Any]) -> dict[str, Any]:
    fields = "number,state,headRefName,headRefOid,baseRefName,isCrossRepository,isDraft,author,title,body,autoMergeRequest"
    pr = hzlib.ghj("pr", "view", record["pr"], "-R", hzlib.CORE, "--json", fields)
    if (isinstance(pr, dict) and str(pr.get("number")) == record["pr"] and pr.get("baseRefName") == "main"
            and pr.get("headRefOid") == record["head"] and pr.get("headRefName") == record["branch"]
            and pr.get("isCrossRepository") is False and pr.get("isDraft") is False and "autoMergeRequest" in pr
            and isinstance(pr.get("author"), dict) and pr["author"].get("login") == hzlib.OWNER
            and isinstance(pr.get("title"), str) and isinstance(pr.get("body"), str) and digest(pr["title"], pr["body"]) == record["content"]):
        return pr
    return {}


def reconcile(q: Any, green: dict[str, Any]) -> None:
    """The newest completed push is green. Only its own, still SM-owned revert is eligible."""
    from . import auto_arm

    rid, attempt = str(green["databaseId"]), green.get("attempt")
    data = q.load()
    record = data.get("auto_reverts", {}).get(rid)
    if (not isinstance(record, dict) or record.get("recovered") or type(attempt) is not int
            or type(record.get("attempt")) is not int or not 0 < record["attempt"] < attempt
            or not NUMBER.fullmatch(rid) or not NUMBER.fullmatch(str(record.get("pr"))) or not SHA.fullmatch(str(record.get("head")))
            or not SHA.fullmatch(str(record.get("sha")))
            or not re.fullmatch(r"revert/pr-[1-9][0-9]*", str(record.get("branch"))) or not record.get("content")
            or record.get("sha") != green["headSha"] or not _same_queue(data, rid, record)):
        return
    number = record["pr"]
    tip = main_tip.read(q)
    proof = tip.run or {}
    if (tip.state != main_tip.GREEN or tip.tip != record["sha"] or proof.get("databaseId") != green["databaseId"]
            or proof.get("headSha") != record["sha"] or proof.get("event") != "push" or proof.get("attempt") != attempt):
        return
    pr = _pull(record)
    if pr.get("state") not in ("OPEN", "CLOSED"):
        return
    if pr["state"] == "OPEN" and pr["autoMergeRequest"] is not None and not auto_arm.disarm(hzlib.CORE, number):
        q.log(f"auto-revert #{number}: could not disable auto-merge; checking again next tick")
        return
    latest = _run(q, rid, record["sha"])
    if latest.get("conclusion") != "success" or latest["run_attempt"] != attempt or main_plan.main_tip() != record["sha"]:
        return
    ready = _pull(record)
    if ready.get("state") != pr["state"] or ready["autoMergeRequest"] is not None:
        return
    why = f"Main CI run {rid} passed on attempt {attempt} at {record['sha']}. Closing the automatic revert."
    if ready["state"] == "OPEN":
        with q.state_lock():
            if not _same_queue(q.load(), rid, record):
                return
            hzlib.gh("pr", "close", number, "-R", hzlib.CORE, "--comment", why)
        if _pull(record).get("state") != "CLOSED":
            q.log(f"auto-revert #{number}: close not confirmed; checking again next tick")
            return
    with q.state_lock():
        state = q.load()
        if not _same_queue(state, rid, record):
            return
        state["items"] = [item for item in state["items"] if item.get("key") != number]
        state["auto_reverts"][rid]["recovered"] = attempt
        q.save(state)
    q.log(f"auto-revert #{number} confirmed closed after main run {rid} recovered")
    wire.clear_alarm(f"main-red:{rid}")
