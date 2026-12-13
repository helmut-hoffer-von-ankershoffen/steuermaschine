"""The batch queue: up to `queue_batch_max` ready Core PRs go onto main in one `batch/*` PR and one CI run.

Design: research/ci-15min.md, "Proposal". Without it every merge makes each other ready PR behind main, so N ready PRs
cost N times (CI + arm). With it they cost one cycle while the batch is green. Off by default: `queue_batch_max` 0 (any
value below 2 is off); `sm queue batch` prints what a tick would combine now and starts nothing.

1. A member is a plain queued Core entry: no lane, override, operator authorization or expected head, review pin, `after`
   or full PR obligation, a clean diff guard digest and no branch update of the queue in flight; open at its guarded head
   on main, from no `release/`, `integrate/` or `batch/` branch, every gating check green and none missing (read only,
   never `queue_daemon.assess`), a conventional title, and no protected path changed (`main_plan.protected_blobs`).
   Anything else, or anything unreadable, goes alone through the unchanged single-PR path. A member behind main is fine:
   the batch is built on main's tip; one that conflicts goes alone, and there the queue's update of a diverged PR applies.
2. A batch forms only while no batch is open, main is green (`q.main_state()`: the queue's one judgment of main, nothing
   of its own), no merge freeze or open release PR holds Core, no Core PR is armed and Core squashes with the PR body
   (the changelog below lives there). GitHub merges each member's guarded head onto a new `batch/*` branch from main's tip
   (a member that conflicts or adds nothing stays queued alone); with two or more in, one PR opens. Its body has one
   `Combines #N type(scope): title` line per member: Core's changelog_combines.py writes one release-notes entry each.
3. The batch PR is a queue entry like any other: the diff guard reads it before it is queued, and `auto_arm.one` applies
   every rule to it (red or unknown main holds it, freezes, its own checks, the merge rule with ancestry, required checks
   and a protected verdict over the COMBINED diff). Members are not armed on their own while in a batch.
4. Merged: each member row is merged with the batch's merge commit, its bead stamped `merged_in: PR #N via #B` with the
   label merged-B (the release sweep finds the merged batch by it), and its PR closed with a comment. A member whose head
   moved is not closed: it needs work.
5. Red (checks failed): the batch closes. A first-round batch of three or more is split in two halves that batch again
   once, so the failing member is dropped in one more cycle; anything else goes alone. Main moved, behind or conflicted:
   it closes and its members batch again. Any other refusal: the members go alone.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from . import auto_arm, bead_stamp, combine_notes, edge, hzlib, main_plan

BRANCH = "batch/"
MIN_MEMBERS, MAX_MEMBERS = 2, 5
BISECT_FROM = 3  # a red batch of at least this many members is split in two halves once; smaller ones go alone
SHA = re.compile(r"[0-9a-f]{40}")
SUFFIX = re.compile(r" \(#\d+\)$")
CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]+\))?!?: \S.*$")
LANES = ("fixes_main", "fix_forward", "diagnostics_main", "safety_fix_main", "mitigation_main", "reviewed_progress_main",
         "guard_authorization", "expected_head", "override", "reviewed_head", "after")
SOLO_BRANCHES = ("release/", "integrate/", BRANCH)  # a release, an integration or a batch never joins a batch
UPDATE_STATE = "branch_update"  # the queue's one branch update in flight (branch_update.KEY): that head moves on purpose
# a member refusal that its head keeps: it goes alone at that head, and is not held behind the next batches
PERSISTENT = ("its branch ", "its title ", "its local check left", "it changes protected paths")
FREE = ("against main", "moved", "merge conflicts")  # a refusal that a fresh batch from the new main clears


def limit() -> int:
    """The setting queue_batch_max (default 0: off); below MIN_MEMBERS the batch queue is off; unreadable is off."""
    try:
        value = int(edge.setting("queue_batch_max") or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(value, MAX_MEMBERS))


def is_batch(item: dict[str, Any]) -> bool:
    return bool(item.get("batch_members"))


def open_batch(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((i for i in items if is_batch(i) and not i.get("batch_done")), None)


def held_by_batch(q: Any, item: dict[str, Any], items: list[dict[str, Any]]) -> str:
    """Why the tick does not arm ITEM alone while a batch is open ('' when it may): a member waits for its batch; any
    other plain Core row waits to join the next one, since its own merge would make the open batch stale."""
    batch = open_batch(items)
    if batch is None or item["key"] == batch["key"]:
        return ""
    if item.get("in_batch") == batch["key"]:
        return f"in batch #{batch['pr']}"
    if item.get("repo") != hzlib.CORE or item.get("status") != "queued" or is_batch(item):
        return ""
    record = q.load().get(UPDATE_STATE) or {}
    updating = str(record.get("key") or "") if isinstance(record, dict) else ""
    return "" if plain(item, updating, q.findings_digest([])) else f"not armed: waits for batch #{batch['pr']}, then joins the next batch"


def plain(item: dict[str, Any], updating: str = "", clean: str | None = None) -> str:
    """Why ITEM goes alone by its queue entry, '' when it may join a batch. UPDATING: the key of the queue's branch update
    in flight; CLEAN: the guard digest of no findings (None: not checked)."""
    if item.get("repo") != hzlib.CORE or item.get("status") != "queued" or is_batch(item):
        return "not a queued Core entry"
    if lane := next((name for name in LANES if item.get(name)), ""):
        return f"queued with {lane}"
    pin = item.get("guarded_head") or ""
    if not SHA.fullmatch(pin):
        return "no guarded head"
    if item.get("batch_solo") == pin:
        return "goes alone after a batch"
    if clean is not None and item.get("guard_digest") != clean:
        return "queued past diff guard findings"
    if updating and item["key"] == updating:
        return "the queue updates its branch"
    return ""


def member_facts(q: Any, item: dict[str, Any]) -> dict[str, Any] | str:
    """The facts of a batch member read from GitHub, or why it goes alone. Read only; fail closed: unreadable is alone."""
    pin = item["guarded_head"]
    pull = hzlib.ghj("api", f"repos/{hzlib.CORE}/pulls/{item['pr']}", default=None)
    if not isinstance(pull, dict):
        return "the PR cannot be read"
    head, base = (pull.get("head") or {}), (pull.get("base") or {})
    title = str(pull.get("title") or "")
    if pull.get("state") != "open" or pull.get("draft") or head.get("sha") != pin or base.get("ref") != "main" or not SHA.fullmatch(str(base.get("sha") or "")):
        return "not open on main at its guarded head"
    if not isinstance(head.get("ref"), str) or head["ref"].startswith(SOLO_BRANCHES):
        return f"its branch {head.get('ref')} never joins a batch"
    if not CONVENTIONAL.fullmatch(title) or combine_notes.COMBINE_HINT.search(title):
        return "its title is no conventional single change"
    info = hzlib.ghj("pr", "view", item["pr"], "-R", hzlib.CORE, "--json", "headRefOid,statusCheckRollup", default=None)
    if not isinstance(info, dict) or info.get("headRefOid") != pin:
        return "its checks cannot be read at its guarded head"
    rollup = info.get("statusCheckRollup") or []
    if not auto_arm.green_checks(info, hzlib.CORE) or hzlib.missing_required(hzlib.advisory_checks(hzlib.CORE), rollup):
        return "its checks are not green"
    passed = {c.get("name") for c in rollup if c.get("conclusion") == "SUCCESS"}
    if hzlib.tool_required_checks(hzlib.CORE) - passed:
        return "a check the tools require has not passed"
    from . import full_pr

    try:
        if full_pr.required(pin):
            return "its local check left the whole suite to PR CI"
        if protected := main_plan.protected_blobs(item["pr"], pin, base["sha"]):
            return f"it changes protected paths ({', '.join(sorted(protected)[:3])}): it needs an authorization"
    except Exception as error:  # noqa: BLE001 - unreadable evidence never joins a batch
        return f"its evidence is unreadable: {error}"
    return {"key": item["key"], "pr": str(item["pr"]), "head": pin, "bead": item.get("bead") or "", "title": title}


def squash_body() -> bool:
    """Core squashes with the PR's title and body: the `Combines` lines reach main's commit (fail closed)."""
    repo = hzlib.ghj("api", f"repos/{hzlib.CORE}", default=None)
    return isinstance(repo, dict) and repo.get("squash_merge_commit_message") == "PR_BODY" and repo.get("squash_merge_commit_title") == "PR_TITLE"


def candidates(q: Any, items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """The rows that may join a batch by their queue entry, and (key, why) of the queued Core rows that may not."""
    data = q.load()
    record = data.get(UPDATE_STATE) or {}
    updating = str(record.get("key") or "") if isinstance(record, dict) else ""
    clean = q.findings_digest([])
    rows, alone = [], []
    for item in items:
        if item.get("repo") != hzlib.CORE or item.get("status") != "queued" or is_batch(item):
            continue
        why = plain(item, updating, clean)
        if why:
            alone.append((item["key"], why))
        else:
            rows.append(item)
    return rows, alone


def blocked(q: Any, items: list[dict[str, Any]], *, dry: bool = False) -> str:
    """Why no batch forms now, '' when one may. DRY: the plan of `sm queue batch` reads past the switch."""
    if limit() < MIN_MEMBERS and not dry:
        return "off"
    if open_batch(items):
        return "a batch is open"
    if len(candidates(q, items)[0]) < MIN_MEMBERS:  # before any GitHub read: a lone PR costs the tick nothing
        return "fewer than two plain queued Core PRs"
    if q.main_state() != "green":
        return "main is not green"
    if why := auto_arm.freeze_without_candidate(hzlib.CORE):
        return why
    if auto_arm.armed_on_github(hzlib.CORE) != []:
        return "a Core PR is armed or the armed PRs cannot be read"
    if not squash_body():
        return "Core does not squash with the PR title and body (or it cannot be read): the changelog would lose the members"
    return ""


@dataclass
class Plan:
    """What a tick would batch now (`sm queue batch`): read only."""

    limit: int
    blocked: str = ""
    members: list[dict[str, Any]] = field(default_factory=list)
    round: int = 0
    alone: list[tuple[str, str]] = field(default_factory=list)  # (key, why) of queued Core rows that go alone
    solo: list[tuple[str, str]] = field(default_factory=list)  # (key, group) of a bisected half that cannot form: alone from now

    def lines(self) -> list[str]:
        state = f"on, at most {self.limit} members" if self.limit >= MIN_MEMBERS else "off (setting queue_batch_max below 2)"
        out = [f"batch queue: {state}"]
        if self.blocked:
            out.append(f"no batch now: {self.blocked}")
        elif len(self.members) >= MIN_MEMBERS:
            out.append(f"would batch{' a bisected half' if self.round else ''}: " + ", ".join(f"#{m['pr']} {m['title']}" for m in self.members))
        else:
            out.append("no batch now: fewer than two members are ready")
        out += [f"alone: #{key}: {why}" for key, why in self.alone]
        return out


def plan(q: Any, items: list[dict[str, Any]], *, dry: bool = False) -> Plan:
    """The members of the next batch and its round (a bisected group first, else the queue order); writes nothing."""
    found = Plan(limit())
    rows, found.alone = candidates(q, items)
    found.blocked = blocked(q, items, dry=dry)
    if found.blocked:
        return found
    size = found.limit if found.limit >= MIN_MEMBERS else MAX_MEMBERS  # a dry plan of a switched-off queue shows the most
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in rows:
        if item.get("batch_group"):
            groups.setdefault(item["batch_group"], []).append(item)
    for name, group in groups.items():
        read = [(r, member_facts(q, r)) for r in group]
        ready = [f for _r, f in read if isinstance(f, dict)]
        if len(ready) >= MIN_MEMBERS:
            found.members, found.round = ready[:size], 1
            found.alone += [(r["key"], f) for r, f in read if isinstance(f, str)]
            return found
        found.solo += [(r["key"], name) for r in group]  # a half that cannot batch again goes alone: it was in a red batch
    for item in (i for i in rows if not i.get("batch_group")):
        if len(found.members) == size:
            found.alone.append((item["key"], f"the batch is full ({size})"))
            continue
        facts = member_facts(q, item)
        if isinstance(facts, dict):
            found.members.append(facts)
        else:
            found.alone.append((item["key"], facts))
    return found


def choose(q: Any, items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """The members of the next batch and its round; a bisected half that cannot form goes alone from now."""
    found = plan(q, items)
    rows = {i["key"]: i for i in items}
    for key, name in found.solo:
        q.update(key, batch_solo=rows[key]["guarded_head"], batch_group=None, detail=f"goes alone: its bisected batch half {name} cannot form")
    for key, why in found.alone:
        if why.startswith(PERSISTENT):
            q.update(key, batch_solo=rows[key]["guarded_head"])
    return (found.members, found.round) if not found.blocked else ([], 0)


def title(members: list[dict[str, Any]]) -> str:
    kinds = {m["title"].split(":")[0].split("(")[0].rstrip("!") for m in members}
    kind = "feat" if "feat" in kinds else "fix" if "fix" in kinds else min(kinds)
    return f"{kind}: combine of {len(members)} queued changes: " + ", ".join(f"#{m['pr']}" for m in members)


def body(members: list[dict[str, Any]], base: str, branch: str) -> str:
    lines = [f"Combines #{m['pr']} {SUFFIX.sub('', m['title'])}" for m in members]
    heads = [f"- #{m['pr']} at {m['head']}" for m in members]
    return "\n".join([*lines, "", f"Batch of the queue on main {base} ({branch}); one CI run over the union of the changes.",
                      "Members at their guarded heads:", *heads])


def batch_api(*args: str) -> tuple[int, Any]:
    code, out = hzlib.gh("api", *args)
    try:
        return code, json.loads(out) if out.strip() else {}
    except ValueError:
        return code, {}


def assemble_batch(q: Any, members: list[dict[str, Any]], base: str) -> tuple[str, str, list[dict[str, Any]]]:
    """(branch, head, members in) of a new batch branch from BASE with each member's guarded head merged by GitHub."""
    branch = f"{BRANCH}{base[:8]}-" + "-".join(m["pr"] for m in members)
    code, _ = batch_api("-X", "POST", f"repos/{hzlib.CORE}/git/refs", "-f", f"ref=refs/heads/{branch}", "-f", f"sha={base}")
    if code:
        q.log(f"batch: the branch {branch} cannot be created")
        return branch, "", []
    head, went = base, []
    for member in members:
        code, merged = batch_api("-X", "POST", f"repos/{hzlib.CORE}/merges", "-f", f"base={branch}", "-f", f"head={member['head']}",
                           "-f", f"commit_message=Merge #{member['pr']} into {branch}: {member['title']}")
        sha = merged.get("sha") if isinstance(merged, dict) else None
        if code or not isinstance(sha, str) or not SHA.fullmatch(sha):
            why = "adds nothing" if not code else "conflicts with main or an earlier member"
            q.log(f"batch: #{member['pr']} {why}; it stays queued alone")
            q.update(member["key"], batch_solo=member["head"])
            continue
        head = sha
        went.append(member)
    if len(went) < MIN_MEMBERS:
        batch_api("-X", "DELETE", f"repos/{hzlib.CORE}/git/refs/heads/{branch}")
        return branch, "", went
    return branch, head, went


def form_batch(q: Any, now: float) -> str:
    """Open one batch PR and queue it; returns its key, '' when none formed."""
    items = q.load()["items"]
    members, round_ = choose(q, items)
    if len(members) < MIN_MEMBERS:
        return ""
    base = main_plan.main_tip()
    if not SHA.fullmatch(base):
        return ""
    branch, head, members = assemble_batch(q, members, base)
    if not head:
        return ""
    name, text = title(members), body(members, base, branch)
    code, out = hzlib.gh("pr", "create", "-R", hzlib.CORE, "--base", "main", "--head", branch, "--title", name, "--body", text)
    number = re.search(r"/pull/(\d+)", out or "")
    if code or not number:
        q.log(f"batch: the PR of {branch} cannot be opened; its members stay queued alone this tick")
        batch_api("-X", "DELETE", f"repos/{hzlib.CORE}/git/refs/heads/{branch}")
        return ""
    pr = number.group(1)
    found, _shown = q.guard_findings(hzlib.CORE, pr)
    problems = combine_notes.problems(name, text)
    if found is None or found or problems or q.pr_head(hzlib.CORE, pr) != head:
        why = "the diff guard cannot read it" if found is None else problems[0] if problems else "its head moved" if not found else "the diff guard has findings"
        close_batch(q, pr, branch, f"not queued: {why}; the members go alone")
        for member in members:
            q.update(member["key"], batch_solo=member["head"])
        return ""
    row = {"key": pr, "repo": hzlib.CORE, "pr": pr, "after": [], "status": "queued", "detail": "", "reruns": 0, "noted": "",
           "added": int(now), "reviewed_head": "", "guarded_head": head, "bead": "", "guard_digest": q.findings_digest([]),
           "batch_members": members, "batch_base": base, "batch_branch": branch, "batch_round": round_}
    with q.state_lock():
        data = q.load()
        data["items"] = [i for i in data["items"] if i["key"] != pr] + [row]
        for item in data["items"]:
            if any(item["key"] == m["key"] for m in members):
                item.update(in_batch=pr, detail=f"in batch #{pr}")
        q.save(data)
    q.log(f"batch #{pr}: {', '.join('#' + m['pr'] for m in members)} on main {base[:8]} at {head[:8]}")
    return pr


def close_batch(q: Any, pr: str, branch: str, why: str) -> None:
    hzlib.gh("pr", "close", pr, "-R", hzlib.CORE, "--comment", f"Batch closed by the queue: {why}")
    batch_api("-X", "DELETE", f"repos/{hzlib.CORE}/git/refs/heads/{branch}")
    q.log(f"batch #{pr} closed: {why}")


def stamp_member(bead: str, member: str, batch: str) -> int | None:
    """The merge stamp of a member's bead: `merged_in: PR #MEMBER via #BATCH sha=... at=...`, label merged-BATCH (the
    release sweep reads the merge commit of the newest merged PR a bead is labelled with; the member PR is closed)."""
    try:
        facts = bead_stamp.pr_facts(batch, hzlib.CORE)
        if not facts or bead_stamp.has_label(bead, f"merged-{batch}"):
            return None
        sha, at = facts
        return int(bead_stamp.stamp(bead, f"merged_in: PR #{member} via #{batch} sha={sha[:8]} at={at}", f"merged-{batch}"))
    except Exception:  # noqa: BLE001 - as edge.stamp_merged: the merge is recorded whether or not the stamp worked
        return None


def finish_batch(q: Any, batch: dict[str, Any]) -> None:
    """The batch merged: each member merged with it, stamped and closed."""
    info = hzlib.ghj("pr", "view", batch["pr"], "-R", hzlib.CORE, "--json", "mergeCommit", default={}) or {}
    sha = str((info.get("mergeCommit") or {}).get("oid") or "") if isinstance(info, dict) else ""
    if not SHA.fullmatch(sha):
        q.log(f"batch #{batch['pr']}: merged, and its merge commit cannot be read; the next tick reads it again")
        return
    rows = {i["key"]: i for i in q.load()["items"]}
    for member in batch["batch_members"]:
        row = {**rows.get(member["key"], {}), "key": member["key"], "repo": hzlib.CORE, "pr": member["pr"]}
        now = hzlib.ghj("pr", "view", member["pr"], "-R", hzlib.CORE, "--json", "state,headRefOid", default={}) or {}
        if now.get("headRefOid") != member["head"]:
            q.update(member["key"], in_batch=None)
            q.stuck_or_merged(row, "needs work", f"batch #{batch['pr']} merged its guarded head {member['head'][:8]}, and its head moved since: ship the rest again")
            continue
        q.update(member["key"], merge_sha=sha[:8], in_batch=None)
        q.stuck_or_merged(row, "merged", f"via batch #{batch['pr']}")
        if member.get("bead"):
            stamp_member(member["bead"], member["pr"], batch["pr"])
        if now.get("state") == "OPEN":
            hzlib.gh("pr", "close", member["pr"], "-R", hzlib.CORE, "--comment", f"Merged via #{batch['pr']} at {sha[:9]} (batch of the queue).")
    q.update(batch["key"], batch_done=True)
    q.log(f"batch #{batch['pr']}: merged at {sha[:8]}: {', '.join('#' + m['pr'] for m in batch['batch_members'])}")


def release_batch(q: Any, batch: dict[str, Any], why: str) -> None:
    """The batch did not merge: close it and decide per member (module doc, step 5)."""
    members, detail = batch["batch_members"], str(batch.get("detail") or "")
    close_batch(q, batch["pr"], batch.get("batch_branch") or "", why)
    red = detail.startswith("checks ")
    rows = {i["key"]: i for i in q.load()["items"]}
    halves = [members[: len(members) // 2], members[len(members) // 2:]] if red and not batch.get("batch_round") and len(members) >= BISECT_FROM else []
    for member in members:
        fields: dict[str, Any] = {"in_batch": None}
        if (rows.get(member["key"]) or {}).get("status") != "queued":
            pass  # it left the queue (needs work, dropped): only the batch mark goes
        elif halves:
            fields.update(batch_group=f"{batch['pr']}{'ab'[member in halves[1]]}", detail=f"batch #{batch['pr']} red: batches again with its half")
        elif red or not any(word in detail or word in why for word in FREE):
            fields.update(batch_solo=member["head"], batch_group=None, detail=f"batch #{batch['pr']} did not merge ({why}): goes alone")
        else:
            fields.update(detail=f"batch #{batch['pr']} closed ({why}): batches again")
        q.update(member["key"], **fields)
    q.update(batch["key"], batch_done=True)


def settle_batch(q: Any) -> None:
    """The open batch, once per tick before the arms: merged, refused, main moved, or a member that left it. Fail closed:
    a batch PR that cannot be read keeps its members held until a later tick reads it."""
    batch = open_batch(q.load()["items"])
    if batch is None:
        return
    if batch["status"] == "merged":
        finish_batch(q, batch)
        return
    if batch["status"] != "queued":
        release_batch(q, batch, str(batch.get("detail") or batch["status"]))
        return
    pull = hzlib.ghj("pr", "view", batch["pr"], "-R", hzlib.CORE, "--json", "state,headRefOid", default=None)
    if not isinstance(pull, dict) or not pull.get("state"):
        q.log(f"batch #{batch['pr']} cannot be read; its members stay held")
        return
    if pull["state"] == "MERGED":  # merged before the arms recorded it: the members merged with it, never again alone
        q.update(batch["key"], status="merged", detail="merged")
        finish_batch(q, {**batch, "status": "merged"})
        return
    if pull["state"] != "OPEN":  # closed by hand: its members go alone
        release_batch(q, batch, f"the batch PR is {str(pull['state']).lower()}")
        return
    if pull.get("headRefOid") != batch["guarded_head"]:
        release_batch(q, batch, "the batch head moved")
        return
    rows = {i["key"]: i for i in q.load()["items"]}
    for member in batch["batch_members"]:
        row = rows.get(member["key"])
        if row is None or row.get("status") != "queued" or row.get("guarded_head") != member["head"]:
            release_batch(q, batch, f"#{member['pr']} left the queue or was queued again at another head")
            return
        now = hzlib.ghj("pr", "view", member["pr"], "-R", hzlib.CORE, "--json", "state,headRefOid", default=None)
        if isinstance(now, dict) and (now.get("state") != "OPEN" or now.get("headRefOid") != member["head"]):
            q.stuck_or_merged(row, "needs work", f"head moved from {member['head'][:8]} while in batch #{batch['pr']}; ship it again")
            release_batch(q, batch, f"#{member['pr']} moved")
            return
    tip = main_plan.main_tip()
    if SHA.fullmatch(tip or "") and tip != batch.get("batch_base"):  # never updated: a new batch from the new tip costs the same
        release_batch(q, batch, f"main moved from {str(batch.get('batch_base'))[:8]} to {tip[:8]}")


def batch_tick(q: Any) -> None:
    """Settle the open batch, then form a new one. A failure never stops the single-PR arms."""
    try:
        settle_batch(q)
        form_batch(q, time.time())
    except Exception as error:  # noqa: BLE001 - the batch queue is a shortcut; the single path stays
        q.log(f"batch queue failed: {error!r}")
