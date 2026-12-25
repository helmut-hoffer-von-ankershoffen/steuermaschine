"""The batch queue: up to `queue_batch_max` ready Core PRs go onto main in one `batch/*` PR and one CI run.

Design: research/ci-15min.md, "Proposal". Without it every merge makes each other ready PR behind main, so N ready PRs
cost N times (CI + arm). With it they cost one cycle while the batch is green. Off by default: `queue_batch_max` 0 (any
value below 2 is off); `sm queue batch` prints what a tick would combine now and starts nothing.

1. A member is a plain queued Core entry by the owner's identity from Core itself (no fork): no lane, override, operator
   authorization, review pin, expected head other than its guarded head, `after`
   or full PR obligation, a clean diff guard digest and no branch update of the queue in flight; open at its guarded head
   on main, from no `release/`, `integrate/` or `batch/` branch, every gating check green and none missing (read only,
   never `queue_daemon.assess`), a conventional title, and no protected path changed (`main_plan.protected_blobs`).
   Anything else, or anything unreadable, goes alone through the unchanged single-PR path. A member behind main is fine:
   the batch is built on main's tip; one that conflicts goes alone, and there the queue's update of a diverged PR applies.
   An operator guard authorization joins too when it covers the member's head (`authorized`: bound to the guarded head
   and to the PR's own diff), and no independent review is required: its protected
   files (path and blob) go into the batch row (`batch_authorized`), and the batch merges only while every protected
   file of the COMBINED diff is byte-identical to one a member's authorization covers (`main_plan.gap`), through the
   same immediate merge as an authorized single PR. Two members changing one protected file are not covered: the batch
   needs work and its members go alone. Every such batch is written to the audit log.
   Diff guard findings the operator read with that authorization do not keep the member alone: they are read again when
   the batch forms, and the batch is queued only when every finding of the COMBINED diff is one of those, the same line of
   a file that is byte-identical to the member's (`unread`). A finding nobody read sends the PRs that touch it alone.
   While batching is on and Core's ruleset does not require an up-to-date branch, a member that is only diverged from
   main waits for the next batch (at most JOIN_SECONDS) instead of a branch update of its own (`joins_batch`): its head,
   so its own and its protected diff, is unchanged, and the batch's combined CI on main's tip is the test.
2. A batch forms only while no batch is open, main is green (`q.main_state()`: the queue's one judgment of main, nothing
   of its own) or its tip has not failed yet (`beside_lane.early`), no merge freeze or open release PR holds Core, no Core PR is armed and Core squashes with the PR body
   (the changelog below lives there). GitHub merges each member's guarded head onto a new `batch/*` branch from main's tip
   (a member that conflicts or adds nothing stays queued alone); with two or more in, one PR opens. Its body has one
   `Combines #N type(scope): title` line per member: Core's changelog_combines.py writes one release-notes entry each.
3. The batch PR is a queue entry like any other: the diff guard reads it before it is queued, and `auto_arm.one` applies
   every rule to it (red or unknown main holds it, freezes, its own checks, the merge rule with ancestry, required checks
   and a protected verdict over the COMBINED diff). Members are not armed on their own while in a batch.
   A ready single PR may keep testing or updating, but must not invalidate an open batch by merging first. It gets an
   ordinary turn before the next batch. Release candidates, explicit overrides and main repairs keep priority.
4. Merged: each member row is merged with the batch's merge commit, its bead stamped `merged_in: PR #N via #B` with the
   label merged-B (the release sweep finds the merged batch by it), and its PR closed with a comment. A member whose head
   moved is not closed: it needs work.
5. Settling reads the batch PR first: MERGED always finishes it. Releasing takes the row out of every arm at once
   (`needs work`, "batch closed: WHY"), switches auto-merge off, closes and reads the close back; only a confirmed close
   frees the members (an ALERT after CLOSE_TRIES ticks). Once closed unmerged, the queue attempts to cancel its exact
   active CI run. An open batch older than OPEN_SECONDS is released with an
   ALERT; RED_STOP red batches in a row stop batching until `sm queue batch --resume`.
   Red (checks failed): the batch closes, and it does so as soon as one gating job names a failing test, while other jobs
   still run (`batch_red.early`). When every failing test file was changed by exactly one member, those members go alone
   and the others batch again at once (`batch_red.culprits`). Otherwise a first-round batch of three or more is split in two
   halves that batch again once, so the failing member is dropped in one more cycle; anything else goes alone. Main moved,
   behind or conflicted: it closes and its members batch again. Any other refusal: the members go alone.
6. A batch PR whose queue row is gone while a member still names it is closed with its branch (`settle_lost`). A branch of
   an earlier batch that nobody names any more is freed when the next batch needs its name (`free_branch`).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from . import auto_arm, batch_red, bead_stamp, beside_lane, combine_notes, core_facts, hzlib, main_plan, main_tip, merge_author, wire

BRANCH = "batch/"
MIN_MEMBERS, MAX_MEMBERS = 2, 5
SYNTHETIC_BRANCH = re.compile(rf"{BRANCH}[0-9a-f]{{8}}(?:-[1-9][0-9]*){{{MIN_MEMBERS},{MAX_MEMBERS}}}")
BISECT_FROM = 3  # a red batch of at least this many members is split in two halves once; smaller ones go alone
SHA = re.compile(r"[0-9a-f]{40}")
SUFFIX = re.compile(r" \(#\d+\)$")
CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]+\))?!?: \S.*$")
REPAIR_LANES = ("fixes_main", "fix_forward", "diagnostics_main", "safety_fix_main", "mitigation_main", "reviewed_progress_main")
LANES = (*REPAIR_LANES, "guard_authorization", "override", "reviewed_head", "after")
SOLO_BRANCHES = ("release/", "integrate/", BRANCH)  # a release, an integration or a batch never joins a batch
UPDATE_STATE = "branch_update"  # the queue's one branch update in flight (branch_update.KEY): that head moves on purpose
# a member refusal that its head keeps: it goes alone at that head, and is not held behind the next batches
PERSISTENT = ("its branch ", "its title ", "its local check left", "it changes protected paths", "its diff guard findings")
FREE = ("against main", "moved", "merge conflicts")  # a refusal that a fresh batch from the new main clears
CLOSE_TRIES = 3  # a batch the queue cannot close raises an ALERT after this many ticks (its members stay held)
OPEN_SECONDS = 90 * 60  # an open batch older than this is released (members alone) with an ALERT: nobody waits behind it
RED_STOP = 2  # this many red batches in a row, no merged batch between them: batching stops (ALERT) until re-enabled
STOP_STATE = "batch_stop"  # queue state: {"red": [batch PRs red in a row], "stopped": why}; cleared by a merged batch
JOIN_SECONDS = 30 * 60  # a diverged member waits this long for a batch instead of its own branch update, then updates
JOIN_WAIT = "batch_join"  # row field: {"head": the head that waits, "at": since when}


def limit() -> int:
    """The setting queue_batch_max (default 0: off); below MIN_MEMBERS the batch queue is off; unreadable is off."""
    try:
        value = int(wire.setting("queue_batch_max") or 0)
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
    return "" if plain(item, updating, q.findings_digest([]), guard_ok=True) else f"not armed: waits for batch #{batch['pr']}, then joins the next batch"


SOLO_TURN = "a ready single PR waited for the previous batch"


def competing_batch(item: dict[str, Any], items: list[dict[str, Any]]) -> str:
    """A competing Core single. Check readiness separately so branch updates and failing checks still advance."""
    if item.get("repo") != hzlib.CORE or is_batch(item):
        return ""
    if any(item.get(name) for name in (*REPAIR_LANES, "override")):
        return ""
    batch = open_batch(items)
    return str(batch["pr"]) if batch else ""


def turns(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One chance to run normal admission, only at the head that waited. No approval or merge rights."""
    return [i for i in items if i.get("repo") == hzlib.CORE and i.get("status") == "queued" and i.get("batch_turn")
            and i["batch_turn"] == (i.get("reviewed_head") or i.get("guarded_head")) and not is_batch(i)]


def authorized(item: dict[str, Any], clean: str | None) -> bool:
    """ITEM's operator guard authorization covers its head for a batch: bound to the guarded head and to the PR's own
    diff (`own_diff`), given over no diff guard findings (CLEAN; None: not checked) or over exactly those ITEM was queued
    with, and no independent review is required (then only a verdict counts, and the authorization never did)."""
    auth = item.get("guard_authorization")
    if not isinstance(auth, dict) or not SHA.fullmatch(str(item.get("guarded_head") or "")):
        return False
    if auth.get("head") != item["guarded_head"] or not auth.get("own_diff") or not auth.get("base"):
        return False
    if clean is not None and auth.get("digest") != clean and (not auth.get("digest") or auth["digest"] != item.get("guard_digest")):
        return False
    return not hzlib.requires_independent_review(hzlib.CORE)


def plain(item: dict[str, Any], updating: str = "", clean: str | None = None, *, guard_ok: bool = False) -> str:
    """Why ITEM goes alone by its queue entry, '' when it may join a batch. UPDATING: the key of the queue's branch update
    in flight; CLEAN: the guard digest of no findings (None: not checked); GUARD_OK: an operator guard authorization
    that covers the head (`authorized`) may join (the batch queue; RC preparation keeps it alone)."""
    if item.get("repo") != hzlib.CORE or item.get("status") != "queued" or is_batch(item):
        return "not a queued Core entry"
    lanes = tuple(name for name in LANES if not (guard_ok and name == "guard_authorization" and authorized(item, clean)))
    if lane := next((name for name in lanes if item.get(name)), ""):
        return f"queued with {lane}"
    pin = item.get("guarded_head") or ""
    if not SHA.fullmatch(pin):
        return "no guarded head"
    if item.get("expected_head") and item["expected_head"] != pin:  # the ship pin equal to the guarded head is no decision
        return "queued with an expected head other than its guarded head"
    if item.get("batch_solo") == pin:
        return "goes alone after a batch"
    if clean is not None and item.get("guard_digest") != clean and not (guard_ok and authorized(item, clean)):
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
    login = str((pull.get("user") or {}).get("login") or "")
    if not login or login.lower() not in auto_arm.authors():
        return f"its author {login or 'unknown'} is not on auto_queue_authors"
    if str(((head.get("repo") or {}).get("full_name")) or "").lower() != hzlib.CORE.lower():
        return "it comes from a fork or its repository cannot be read"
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

    guarded = authorized(item, q.findings_digest([]))
    try:
        if full_pr.required(pin):
            return "its local check left the whole suite to PR CI"
        protected = main_plan.protected_blobs(item["pr"], pin, base["sha"])
        if protected and not guarded:
            return f"it changes protected paths ({', '.join(sorted(protected)[:3])}): it needs an authorization"
        read = read_findings(q, item, pin, base["sha"]) if guarded else {}
        if isinstance(read, str):
            return read
    except Exception as error:  # noqa: BLE001 - unreadable evidence never joins a batch
        return f"its evidence is unreadable: {error}"
    facts = {"key": item["key"], "pr": str(item["pr"]), "head": pin, "bead": item.get("bead") or "", "title": title}
    return {**facts, "protected": dict(protected), **read} if guarded else facts


def read_findings(q: Any, item: dict[str, Any], head: str, base: str) -> dict[str, Any] | str:
    """What the operator read when ITEM was authorized over diff guard findings: them and the files they are in (path:
    blob at HEAD); {} when there were none. Or why the PR goes alone at this head: its findings now are not the ones that
    were authorized (another guard rule since), and only its own turn asks to have them read again.

    Raises:
        ValueError: The findings or the changed files cannot be read now.
    """
    digest = item["guard_authorization"].get("digest")
    if digest == q.findings_digest([]):
        return {}
    found, _shown = q.guard_findings(hzlib.CORE, item["pr"])
    if found is None:
        raise ValueError("the diff guard cannot read it")
    if q.findings_digest(found) != digest:
        return "its diff guard findings are not the ones that were authorized"
    changed = main_plan.changed_blobs(item["pr"], head, base)
    if missing := sorted({f[0] for f in found} - set(changed)):
        return f"its diff guard findings name {missing[0]}, which is not among its changed files"
    return {"digest": digest, "findings": [list(f) for f in found], "flagged": {f[0]: changed[f[0]] for f in found}}


def unread(pr: str, head: str, base: str, found: list[Any], members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The members to send alone because the combined diff has a finding nobody read: each finding must be one a member was
    authorized over (the same path, line, rule and text), in a file that is that member's byte for byte. Those that touch
    such a file; every member with read findings when it is no member's or the files cannot be read. [] when all were read."""
    readers = [m for m in members if m.get("findings")]
    try:
        blobs = main_plan.changed_blobs(pr, head, base)
    except Exception:  # noqa: BLE001 - unreadable: nobody can say what the combined files are
        return readers or members
    known = {(tuple(f), m["flagged"].get(f[0])) for m in readers for f in m["findings"]}
    paths = {f[0] for f in found if (tuple(f), blobs.get(f[0])) not in known}
    return ([m for m in readers if paths & set(m["flagged"])] or readers or members) if paths else []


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
        why = plain(item, updating, clean, guard_ok=True)
        if why:
            alone.append((item["key"], why))
        else:
            rows.append(item)
    return rows, alone


def blocked(q: Any, items: list[dict[str, Any]], *, dry: bool = False) -> str:
    """Why no batch forms now, '' when one may. DRY: the plan of `sm queue batch` reads past the switch."""
    if limit() < MIN_MEMBERS and not dry:
        return "off"
    if stopped := str((q.load().get(STOP_STATE) or {}).get("stopped") or ""):
        return f"stopped: {stopped}; `sm queue batch --resume` after a look"
    if open_batch(items):
        return "a batch is open"
    if len(candidates(q, items)[0]) < MIN_MEMBERS:  # before any GitHub read: a lone PR costs the tick nothing
        return "fewer than two plain queued Core PRs"
    if q.main_state() != "green" and (not main_tip.unproven() or beside_lane.early(q)):
        return "main is not green"
    if why := auto_arm.freeze_without_candidate(hzlib.CORE):
        return why
    if auto_arm.armed_on_github(hzlib.CORE) != []:
        return "a Core PR is armed or the armed PRs cannot be read"
    if turns(items):
        return SOLO_TURN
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
    if found.blocked == SOLO_TURN:
        for waiting in turns(items):
            q.update(waiting["key"], batch_turn=None)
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


def free_branch(q: Any, branch: str) -> None:
    """BRANCH is left from an earlier batch and none is open here: close its PR and delete it, so the next tick can form."""
    pulls = hzlib.ghj("pr", "list", "-R", hzlib.CORE, "--head", branch, "--state", "open", "--json", "number,headRefOid", default=None)
    if not isinstance(pulls, list):
        return  # it cannot be read: nothing is touched, the next tick asks again
    for pull in pulls:
        close_batch(q, str(pull["number"]), branch, "it is not in the queue any more; its members batch again", expected_head=str(pull.get("headRefOid") or ""))
    if not pulls:
        batch_api("-X", "DELETE", f"repos/{hzlib.CORE}/git/refs/heads/{branch}")
        q.log(f"batch: the branch {branch} of an earlier batch had no open PR: deleted")


def assemble_batch(q: Any, members: list[dict[str, Any]], base: str) -> tuple[str, str, list[dict[str, Any]]]:
    """(branch, head, members in) of a new batch branch from BASE with each member's guarded head merged by GitHub."""
    branch = f"{BRANCH}{base[:8]}-" + "-".join(m["pr"] for m in members)
    code, said = batch_api("-X", "POST", f"repos/{hzlib.CORE}/git/refs", "-f", f"ref=refs/heads/{branch}", "-f", f"sha={base}")
    if code:
        q.log(f"batch: the branch {branch} cannot be created")
        if isinstance(said, dict) and "already exists" in str(said.get("message")):
            free_branch(q, branch)
        return branch, "", []
    head, went = base, []
    for member in members:
        code, out, sha = merge_author.merge_branch(hzlib.gh, hzlib.CORE, branch, member["head"], f"Merge #{member['pr']} into {branch}: {member['title']}")
        if SHA.fullmatch(sha):
            head = sha
            went.append(member)
            continue
        nothing = merge_author.nothing_new(code, out)
        if nothing or code and re.search(r"merge conflict", out, re.IGNORECASE):
            why = "adds nothing" if nothing else "conflicts with main or an earlier member"
            q.log(f"batch: #{member['pr']} {why}; it stays queued alone")
            q.update(member["key"], batch_solo=member["head"])
            continue
        q.log(f"batch: GitHub's merge of #{member['pr']} failed ({(out or '').strip()[:auto_arm.SAID]}); no batch this tick, nothing pinned")
        batch_api("-X", "DELETE", f"repos/{hzlib.CORE}/git/refs/heads/{branch}")
        return branch, "", []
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
    if why := merge_author.read(hzlib.CORE)[1]:
        q.log(f"batch: {why}")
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
    if found is None or problems or q.pr_head(hzlib.CORE, pr) != head:
        why = "the diff guard cannot read it" if found is None else problems[0] if problems else "its head moved"
        close_batch(q, pr, branch, f"not queued: {why}; the members go alone")
        for member in members:
            q.update(member["key"], batch_solo=member["head"])
        return ""
    if found and (stale := unread(pr, head, base, found, members)):
        close_batch(q, pr, branch, "not queued: the diff guard has a finding in the combined diff that was not read with a member's guard "
                    f"authorization; {', '.join('#' + m['pr'] for m in stale)} go alone, the others batch again")
        for member in stale:
            q.update(member["key"], batch_solo=member["head"])
        return ""
    covered = covered_blobs(members)
    guarded = [m for m in members if "protected" in m]
    if guarded and (stale := uncovered(pr, head, base, covered, guarded)):
        close_batch(q, pr, branch, "not queued: a protected file of the combined diff is not one a member's guard authorization "
                    f"covers; {', '.join('#' + m['pr'] for m in stale)} go alone, the others batch again")
        for member in stale:
            q.update(member["key"], batch_solo=member["head"])
        return ""
    row = {"key": pr, "repo": hzlib.CORE, "pr": pr, "after": [], "status": "queued", "detail": "", "reruns": 0, "noted": "",
           "added": int(now), "reviewed_head": "", "guarded_head": head, "bead": "", "guard_digest": q.findings_digest(found),
           "batch_members": members, "batch_base": base, "batch_branch": branch, "batch_round": round_, "batch_opened": int(now),
           **({"batch_authorized": covered} if guarded else {}), **({"batch_findings": sorted({f[2] for f in found})} if found else {})}
    if guarded:  # the audit line comes first: no guarded batch is ever queued unaudited
        from . import overrides

        try:
            overrides.auto_audit("batch-guard-authorization", repo=hzlib.CORE, pr=pr, head=head, base=base,
                                 members=[{"pr": m["pr"], "head": m["head"], "paths": sorted(m["protected"]),
                                           **({"findings": [f"{f[0]}:{f[1]} {f[2]}" for f in m["findings"]]} if m.get("findings") else {})} for m in guarded],
                                 reason="guard-authorized members join a batch; the combined protected and flagged files must match theirs byte for byte")
        except OSError as error:
            close_batch(q, pr, branch, f"not queued: its audit line cannot be written ({error}); the members stay queued")
            return ""
    with q.state_lock():
        data = q.load()
        data["items"] = [i for i in data["items"] if i["key"] != pr] + [row]
        for item in data["items"]:
            if any(item["key"] == m["key"] for m in members):
                item.update(in_batch=pr, detail=f"in batch #{pr}")
        q.save(data)
    beside_lane.note(q, pr)
    q.log(f"batch #{pr}: {', '.join('#' + m['pr'] for m in members)} on main {base[:8]} at {head[:8]}")
    return pr


def uncovered(pr: str, head: str, base: str, covered: dict[str, str], guarded: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The guarded members to send alone because the batch PR's protected files (read now, before any CI) are not all
    covered: those that changed an uncovered path (two members on one file, or main changed it under a stale member);
    every guarded member when the uncovered path is no member's or the files cannot be read. [] when covered."""
    try:
        blobs = main_plan.protected_blobs(pr, head, base)
    except Exception:  # noqa: BLE001 - unreadable: no guarded member joins this time
        return guarded
    if not blobs or main_plan.covered(blobs, covered):
        return []
    paths = {path for path, blob in blobs.items() if covered.get(path) != blob}
    return [m for m in guarded if paths & set(m["protected"])] or guarded


def covered_blobs(members: list[dict[str, Any]]) -> dict[str, str]:
    """The protected files (path: blob) the members' guard authorizations cover. A path two members change with other
    blobs is left out: the merged file is neither authorized one, so the merge rule asks for it again."""
    found: dict[str, str] = {}
    clash: set[str] = set()
    for member in members:
        for path, blob in (member.get("protected") or {}).items():
            if found.get(path, blob) != blob:
                clash.add(path)
            found[path] = blob
    return {path: blob for path, blob in found.items() if path not in clash}


def strict_policy() -> bool:
    """Core's ruleset on main requires an up-to-date branch (strict_required_status_checks_policy); unreadable: True."""
    rules = hzlib.ghj("api", f"repos/{hzlib.CORE}/rules/branches/main", default=None)
    if not isinstance(rules, list):
        return True
    found = [r.get("parameters") for r in rules if isinstance(r, dict) and r.get("type") == "required_status_checks"]
    policies = [p.get("strict_required_status_checks_policy") for p in found if isinstance(p, dict)]
    return not found or len(policies) != len(found) or any(policy is not False for policy in policies)


def joins_batch(q: Any, item: dict[str, Any], items: list[dict[str, Any]], now: float) -> str:
    """The detail of ITEM, only diverged from main, that waits for the next batch instead of a branch update of its own
    ('' when it updates as before): batching is on, ITEM may join by its entry, another row may join with it, nothing
    lasting blocks a batch, the ruleset does not require an up-to-date branch, and it has waited less than JOIN_SECONDS
    at this head. Its head did not move, so its own and protected diff are the ones queued (and authorized)."""
    pin = str(item.get("guarded_head") or "")
    if limit() < MIN_MEMBERS or not SHA.fullmatch(pin):
        return ""
    rows, _alone = candidates(q, items)
    if item["key"] not in {r["key"] for r in rows} or len(rows) < MIN_MEMBERS:
        return ""
    if blocked(q, items) not in ("", "a batch is open"):
        return ""
    recorded = item.get(JOIN_WAIT)
    wait: dict[str, Any] = recorded if isinstance(recorded, dict) else {}
    since = float(wait["at"]) if wait.get("head") == pin and isinstance(wait.get("at"), (int, float)) else now
    if now - since >= JOIN_SECONDS or strict_policy():
        return ""
    if wait.get("head") != pin:
        q.update(item["key"], **{JOIN_WAIT: {"head": pin, "at": int(now)}})
    return (f"not armed: diverged from main; joins the next batch (its combined CI on main tests it; the ruleset does not "
            f"require an up-to-date branch), else the queue updates it after {JOIN_SECONDS // 60} min")


def _object(row: dict[str, Any], key: str) -> dict[str, Any]:
    value = row.get(key)
    return value if isinstance(value, dict) else {}


def _closed_batch_pr(pull: Any, number: int, branch: str, head: str) -> bool:
    if not isinstance(pull, dict) or type(pull.get("number")) is not int or pull["number"] != number:
        return False
    base, source = _object(pull, "base"), _object(pull, "head")
    return (pull.get("state") == "closed" and pull.get("merged") is False and "merged_at" in pull and pull["merged_at"] is None
            and (_object(base, "repo").get("full_name"), base.get("ref")) == (hzlib.CORE, "main")
            and (_object(source, "repo").get("full_name"), source.get("ref"), source.get("sha")) == (hzlib.CORE, branch, head))


def _active_batch_run(run: dict[str, Any], number: int, branch: str, head: str, workflow: str) -> bool:
    if (type(run.get("id")) is not int or run["id"] <= 0 or type(run.get("run_attempt")) is not int or run["run_attempt"] <= 0
            or (run.get("event"), run.get("head_branch"), run.get("head_sha"), run.get("path")) != ("pull_request", branch, head, workflow)
            or (_object(run, "repository").get("full_name"), _object(run, "head_repository").get("full_name")) != (hzlib.CORE, hzlib.CORE)
            or run.get("status") not in ("queued", "in_progress", "waiting", "requested", "pending")
            or "conclusion" not in run or run["conclusion"] is not None):
        return False
    pulls = run.get("pull_requests")
    if not isinstance(pulls, list) or len(pulls) != 1 or not isinstance(pull := pulls[0], dict):
        return False
    source = _object(pull, "head")
    return (type(pull.get("number")) is int and pull["number"] == number and _object(pull, "base").get("ref") == "main"
            and (source.get("ref"), source.get("sha")) == (branch, head))


def _cancel_batch_run(q: Any, pr: str, branch: str, head: str) -> None:
    """Best effort on one fully identified run of a closed, unmerged synthetic batch PR."""
    if not (re.fullmatch(r"[1-9][0-9]*", pr) and SYNTHETIC_BRANCH.fullmatch(branch) and SHA.fullmatch(head)):
        return
    policy = core_facts.safe(head)
    if policy is None:
        q.log(f"batch #{pr}: CI cancellation skipped because Core's policy at the batch head is unreadable")
        return
    prefix = f"repos/{hzlib.CORE}"
    filters = urlencode({"event": "pull_request", "branch": branch, "head_sha": head, "per_page": 100})
    listed = hzlib.ghj("api", f"{prefix}/{policy.workflow_runs}?{filters}", default=None)
    rows = listed.get("workflow_runs") if isinstance(listed, dict) else None
    if (not isinstance(rows, list) or type(listed.get("total_count")) is not int or listed["total_count"] != len(rows)
            or any(not isinstance(run, dict) for run in rows)):
        q.log(f"batch #{pr}: CI cancellation skipped because the run list is incomplete or unreadable")
        return
    number = int(pr)
    candidates = [run for run in rows if _active_batch_run(run, number, branch, head, policy.workflow)]
    if len(candidates) != 1:
        if candidates:
            q.log(f"batch #{pr}: CI cancellation skipped because several active runs match")
        return
    candidate = candidates[0]
    endpoint = f"{prefix}/actions/runs/{candidate['id']}"
    run = hzlib.ghj("api", endpoint, default=None)
    if (not isinstance(run, dict) or not _active_batch_run(run, number, branch, head, policy.workflow)
            or (run["id"], run["run_attempt"]) != (candidate["id"], candidate["run_attempt"])):
        q.log(f"batch #{pr}: CI cancellation skipped because the active run could not be reconfirmed")
        return
    pull = hzlib.ghj("api", f"{prefix}/pulls/{pr}", default=None)
    if not _closed_batch_pr(pull, number, branch, head):
        q.log(f"batch #{pr}: CI cancellation skipped because the closed, unmerged batch identity could not be reconfirmed")
        return
    code, _ = hzlib.gh("api", "-X", "POST", f"{endpoint}/cancel")
    if code:
        q.log(f"batch #{pr}: could not request cancellation of CI run {run['id']} (exit {code})")
    else:
        q.log(f"batch #{pr}: cancellation requested for CI run {run['id']}")


def close_batch(q: Any, pr: str, branch: str, why: str, *, expected_head: str = "") -> bool:
    """Switch auto-merge off, close the batch PR, read it back: True only when GitHub reports it CLOSED (then its branch
    goes). False: it may still be open, and the caller keeps the batch open with its members held."""
    hzlib.gh("pr", "merge", pr, "-R", hzlib.CORE, "--disable-auto")
    hzlib.gh("pr", "close", pr, "-R", hzlib.CORE, "--comment", f"Batch closed by the queue: {why}")
    back = hzlib.ghj("pr", "view", pr, "-R", hzlib.CORE, "--json", "state", default=None)
    if not isinstance(back, dict) or back.get("state") != "CLOSED":
        q.log(f"batch #{pr}: the close is not confirmed (GitHub says {back.get('state') if isinstance(back, dict) else 'nothing'}); the next tick tries again")
        return False
    if expected_head:
        try:
            _cancel_batch_run(q, pr, branch, expected_head)
        except Exception:  # noqa: BLE001 - cleanup cannot hold the members of a confirmed closed batch
            q.log(f"batch #{pr}: CI cancellation could not be checked")
    if branch:
        batch_api("-X", "DELETE", f"repos/{hzlib.CORE}/git/refs/heads/{branch}")
    q.log(f"batch #{pr} closed: {why}")
    return True


def stamp_member(bead: str, member: str, batch: str) -> int | None:
    """The merge stamp of a member's bead: `merged_in: PR #MEMBER via #BATCH sha=... at=...`, label merged-BATCH (the
    release sweep reads the merge commit of the newest merged PR a bead is labelled with; the member PR is closed)."""
    try:
        facts = bead_stamp.pr_facts(batch, hzlib.CORE)
        if not facts or bead_stamp.has_label(bead, f"merged-{batch}"):
            return None
        sha, at = facts
        return int(bead_stamp.stamp(bead, f"merged_in: PR #{member} via #{batch} sha={sha[:8]} at={at}", f"merged-{batch}"))
    except Exception:  # noqa: BLE001 - as wire.stamp_merged: the merge is recorded whether or not the stamp worked
        return None


def finish_batch(q: Any, batch: dict[str, Any]) -> None:
    """The batch merged: each member merged with it, stamped and closed."""
    info = hzlib.ghj("pr", "view", batch["pr"], "-R", hzlib.CORE, "--json", "mergeCommit", default={}) or {}
    sha = str((info.get("mergeCommit") or {}).get("oid") or "") if isinstance(info, dict) else ""
    if not SHA.fullmatch(sha):
        q.log(f"batch #{batch['pr']}: merged, and its merge commit cannot be read; the next tick reads it again")
        return
    rows = {i["key"]: i for i in q.load()["items"]}
    done = set(batch.get("batch_recorded") or [])
    for member in batch["batch_members"]:
        row = {**rows.get(member["key"], {}), "key": member["key"], "repo": hzlib.CORE, "pr": member["pr"]}
        now = hzlib.ghj("pr", "view", member["pr"], "-R", hzlib.CORE, "--json", "state,headRefOid", default=None)
        if not isinstance(now, dict) or not now.get("state"):
            q.log(f"batch #{batch['pr']}: merged, and #{member['pr']} cannot be read; the next tick records it")
            return  # not done: the batch stays open (its members held) until every member is recorded
        if member["key"] in done:
            continue
        if now.get("headRefOid") != member["head"]:
            q.update(member["key"], in_batch=None)
            q.stuck_or_merged(row, "needs work", f"batch #{batch['pr']} merged its guarded head {member['head'][:8]}, and its head moved since: ship the rest again")
            done.add(member["key"])
            q.update(batch["key"], batch_recorded=sorted(done))
            continue
        q.update(member["key"], merge_sha=sha[:8], in_batch=None)
        q.stuck_or_merged(row, "merged", f"via batch #{batch['pr']}")
        if member.get("bead"):
            stamp_member(member["bead"], member["pr"], batch["pr"])
        if now.get("state") == "OPEN":
            hzlib.gh("pr", "close", member["pr"], "-R", hzlib.CORE, "--comment", f"Merged via #{batch['pr']} at {sha[:9]} (batch of the queue).")
        done.add(member["key"])
        q.update(batch["key"], batch_recorded=sorted(done))
    q.update(batch["key"], batch_done=True)
    if (q.load().get(STOP_STATE) or {}).get("red"):
        q.update(**{STOP_STATE: {}})  # a merged batch ends a run of red ones
    q.log(f"batch #{batch['pr']}: merged at {sha[:8]}: {', '.join('#' + m['pr'] for m in batch['batch_members'])}")


def _decide(batch: dict[str, Any], why: str) -> dict[str, Any]:
    """Why the batch is released, whether it is red, and the members its failing tests point to ({} for nobody)."""
    red = str(batch.get("detail") or "").startswith("checks ")
    return {"why": why, "red": red, "culprits": batch_red.culprits(batch["batch_members"], why) if red else {}}


def release_batch(q: Any, batch: dict[str, Any], why: str) -> None:
    """The batch did not merge: decide once (red or not, recorded on the row), take the row out of every arm at once
    (`needs work`, "batch closed: WHY": the arms and the needs-work re-check never read it), close it and read the close
    back. Only a confirmed close frees the members (module doc, step 5); until then the batch stays open and holds them."""
    members = batch["batch_members"]
    release = batch.get("batch_release") or _decide(batch, why)
    tries = int(release.get("tries") or 0) + 1
    q.update(batch["key"], status="needs work", detail=f"batch closed: {release['why']}", batch_release={**release, "tries": tries})
    head = batch.get("guarded_head") if batch.get("repo") == hzlib.CORE else None
    if not close_batch(q, batch["pr"], batch.get("batch_branch") or "", release["why"], expected_head=head or ""):
        if tries >= CLOSE_TRIES:
            q.wire.raise_alarm(f"queue-batch:{batch['pr']}", "ALERT", f"batch #{batch['pr']} cannot be closed after {tries} ticks "
                               f"({release['why']}); its members stay held: close it by hand (gh pr close {batch['pr']})")
        return
    q.wire.clear_alarm(f"queue-batch:{batch['pr']}")
    red, why = bool(release["red"]), str(release["why"])
    if red:
        record_red(q, batch["pr"])
    rows = {i["key"]: i for i in q.load()["items"]}
    culprits = release.get("culprits") or {}
    split = red and not culprits and not batch.get("batch_round") and len(members) >= BISECT_FROM
    halves = [members[: len(members) // 2], members[len(members) // 2:]] if split else []
    for member in members:
        fields: dict[str, Any] = {"in_batch": None}
        if (rows.get(member["key"]) or {}).get("status") != "queued":
            pass  # it left the queue (needs work, dropped): only the batch mark goes
        elif test := culprits.get(member["key"]):
            fields.update(batch_solo=member["head"], batch_group=None, detail=f"batch #{batch['pr']} red in {test}, which only this PR changes: goes alone")
        elif culprits:
            fields.update(batch_group=None, detail=f"batch #{batch['pr']} red: batches again without {', '.join('#' + m['pr'] for m in members if m['key'] in culprits)}")
        elif halves:
            fields.update(batch_group=f"{batch['pr']}{'ab'[member in halves[1]]}", detail=f"batch #{batch['pr']} red: batches again with its half")
        elif red or not any(word in why for word in FREE):
            fields.update(batch_solo=member["head"], batch_group=None, detail=f"batch #{batch['pr']} did not merge ({why}): goes alone")
        else:
            fields.update(detail=f"batch #{batch['pr']} closed ({why}): batches again")
        q.update(member["key"], **fields)
    q.update(batch["key"], batch_done=True)


def record_red(q: Any, pr: str) -> None:
    """One more red batch in a row; RED_STOP of them stop batching (ALERT) until `sm queue batch --resume`."""
    stop = dict(q.load().get(STOP_STATE) or {})
    red = [*[p for p in stop.get("red") or [] if p != pr], pr]
    stop["red"] = red
    if len(red) >= RED_STOP and not stop.get("stopped"):
        stop["stopped"] = f"{len(red)} red batches in a row ({', '.join('#' + p for p in red)})"
        q.wire.raise_alarm("queue-batch-stop", "ALERT", f"the batch queue stopped: {stop['stopped']}; every PR goes alone until "
                           "`sm queue batch --resume`")
    q.update(**{STOP_STATE: stop})


def settle_batch(q: Any) -> None:
    """The open batch, once per tick before the arms. GitHub first, whatever the row says: MERGED always finishes it (its
    members merged with it, never again alone); CLOSED or a recorded refusal releases it; then the members and main.
    Fail closed: a batch PR that cannot be read keeps its members held until a later tick reads it."""
    batch = open_batch(q.load()["items"])
    if batch is None:
        settle_lost(q)
        return
    pull = hzlib.ghj("pr", "view", batch["pr"], "-R", hzlib.CORE, "--json", "state,headRefOid,statusCheckRollup", default=None)
    if not isinstance(pull, dict) or not pull.get("state"):
        q.log(f"batch #{batch['pr']} cannot be read; its members stay held")
        return
    if pull["state"] == "MERGED":
        if batch["status"] != "merged":
            q.update(batch["key"], status="merged", detail="merged", batch_release=None)
        finish_batch(q, {**batch, "status": "merged"})
        return
    if batch["status"] == "merged":  # the arms saw it merged and GitHub does not say so now: wait, never release
        q.log(f"batch #{batch['pr']} is recorded merged and GitHub says {pull['state']}; its members stay held")
        return
    if batch.get("batch_release"):  # decided before: only the close is still open
        release_batch(q, batch, str(batch["batch_release"].get("why") or "released"))
        return
    if pull["state"] != "OPEN":  # closed by hand: its members go alone
        release_batch(q, batch, f"the batch PR is {str(pull['state']).lower()}")
        return
    if batch["status"] != "queued":
        release_batch(q, batch, str(batch.get("detail") or batch["status"]))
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
        given = row.get("guard_authorization") or {}
        if "protected" in member and not (authorized(row, q.findings_digest([])) and given.get("head") == member["head"]
                                          and given.get("digest") == member.get("digest", q.findings_digest([]))):
            release_batch(q, batch, f"#{member['pr']} was queued again without the guard authorization the batch relies on")
            return
        now = hzlib.ghj("pr", "view", member["pr"], "-R", hzlib.CORE, "--json", "state,headRefOid", default=None)
        if isinstance(now, dict) and (now.get("state") != "OPEN" or now.get("headRefOid") != member["head"]):
            q.stuck_or_merged(row, "needs work", f"head moved from {member['head'][:8]} while in batch #{batch['pr']}; ship it again")
            release_batch(q, batch, f"#{member['pr']} moved")
            return
    if red := batch_red.early(q, pull.get("statusCheckRollup") or []):
        q.log(f"batch #{batch['pr']}: red before its last job ended: {red}")
        release_batch(q, {**batch, "detail": red}, red)
        return
    tip = main_plan.main_tip()
    if SHA.fullmatch(tip or "") and tip != batch.get("batch_base"):  # never updated: a new batch from the new tip costs the same
        release_batch(q, batch, f"main moved from {str(batch.get('batch_base'))[:8]} to {tip[:8]}")
        return
    opened = batch.get("batch_opened") or batch.get("added") or 0
    if opened and time.time() - float(opened) > OPEN_SECONDS:
        q.wire.raise_alarm(f"queue-batch-age:{batch['pr']}", "ALERT", f"batch #{batch['pr']} open for over {OPEN_SECONDS // 60} min "
                           f"({batch.get('detail') or 'no detail'}): released, its members go alone")
        release_batch(q, batch, f"open for over {OPEN_SECONDS // 60} min")


def settle_lost(q: Any) -> None:
    """No batch is open here, and a queued row still names one: its queue row is gone (`sm queue drop`), its PR may not be.
    Only a PR on a `batch/` branch is closed; one that cannot be read, or whose close is not confirmed, is asked again."""
    items = q.load()["items"]
    known = {i["key"] for i in items}
    lost: dict[str, list[str]] = {}
    for item in items:
        if item.get("status") == "queued" and item.get("in_batch") and item["in_batch"] not in known:
            lost.setdefault(str(item["in_batch"]), []).append(item["key"])
    for pr, members in lost.items():
        pull = hzlib.ghj("pr", "view", pr, "-R", hzlib.CORE, "--json", "state,headRefName,headRefOid", default=None)
        if not isinstance(pull, dict) or not pull.get("state"):
            q.log(f"batch #{pr} is not in the queue any more and cannot be read; the next tick asks again")
            continue
        branch = str(pull.get("headRefName") or "")
        if pull["state"] == "OPEN" and SYNTHETIC_BRANCH.fullmatch(branch) and not close_batch(
                q, pr, branch, "it is not in the queue any more; its members batch again", expected_head=str(pull.get("headRefOid") or "")):
            continue
        for key in members:
            q.update(key, in_batch=None)


def resume(q: Any) -> str:
    """`sm queue batch --resume`: clear the stop after red batches; what was cleared ('' when nothing was stopped)."""
    stopped = str((q.load().get(STOP_STATE) or {}).get("stopped") or "")
    q.update(**{STOP_STATE: {}})
    q.wire.clear_alarm("queue-batch-stop")
    return stopped


def batch_tick(q: Any) -> None:
    """Settle the open batch, then form a new one. A failure never stops the single-PR arms."""
    try:
        settle_batch(q)
        form_batch(q, time.time())
    except Exception as error:  # noqa: BLE001 - the batch queue is a shortcut; the single path stays
        q.log(f"batch queue failed: {error!r}")
