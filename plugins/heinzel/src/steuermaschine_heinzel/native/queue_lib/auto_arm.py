"""The queue's tick since 2026-11-22: arm GitHub auto-merge on every queued PR; GitHub merges it on green.

Owner decision 2026-11-22: GitHub merges a PR once armed; sm keeps the old checks as conditions of the arm (below), and a
red main is reverted (`auto_revert.py`). The serial loop that updated each branch, waited for its checks and merged it
(`merge_train.train`) no longer runs from the queue loop.

One tick, for each queued entry whose `after` PRs merged:

    MERGED on GitHub          -> the row is merged (merge commit recorded, bead stamped)
    CLOSED, or the head moved -> needs work (the diff guard read another head: ship it again)
    applicable merge freeze  -> auto-merge switched off on the PR; armed again once the freeze lifts
    main red or unknown       -> not armed (a PR that fixes main goes alone); an armed one is switched off
    main waits for its Mac    -> armed all the same under the conditions of `beside_lane`; a PR that lacks main's new tip
    lane alone                   takes it in at once
    checks not settled/failed -> `queue_daemon.assess` (the train's checks, every repository): wait, or needs work
    tool-required checks      -> `hzlib.tool_required_checks` (a private repository has no ruleset) not passed: wait
    another Core PR armed     -> not armed (one Core PR is armed at a time: its merge moves main before the next arms)
    merge rule not met        -> not armed: checks pending or unreadable wait, any other refusal needs work
    otherwise                 -> `gh pr merge N --squash --auto --match-head-commit PINNED --author-email NOREPLY`

The Core merge rule checks the required status checks on the pinned head, ancestry from main, and authorization for
protected paths. An operator-authorized PR uses an immediate merge and revalidates the authorization at the merge
boundary. The rule is read again every tick on an armed PR: one that no longer meets it is switched off. The red-main hold is the old `gate()`: main's latest run not green or unknown holds all
Core arming except a PR that fixes main (fixes_main, fix-forward, or a reviewed safety fix, mitigation, diagnostic).

An incident, verified release hold, or uncertain hold state freezes Core and its plugins; the tools' own repositories
merge through it, and one PR the operator queued with `--override merge-freeze --reason R` at its exact head does too.
One Core PR the operator queued with `--override main-red --reason R` at its exact head is armed while main is red
(main_red.py): only that hold is skipped; a ready main fix goes first, and a release PR never takes it.
An open release/* PR also holds Core. The reviewed release's exact candidate
uses an immediate protected squash after rechecking its evidence.

The pre-candidate fix lane (L1, 0.9.59): the release takes its hold before its gate reads main; when main is red the
gate stops and the hold stays, so the fixes that main needs for the candidate could not merge (#1012 and #1013 waited
from 13:46 until merged by hand). The owner rule is "scope freezes when the candidate starts": while the release's own
hold is the only freeze, its receipt shows no candidate yet (no release PR, candidate CI, tag or later step), no
release/* PR is open and main is red, a PR that fixes main (the same set the red-main hold admits) is armed.
Every other PR stays held.

While a batch of the batch queue (`batch_queue.py`, off by default) is open, its members and every other plain queued
Core PR are not armed alone: the batch merges the members, the others join the next batch. A batch with guard-authorized
members merges like an authorized single PR (immediate merge, the rule read again at the merge). A PR only diverged from
main that may join the next batch waits for it a while instead of its own branch update (`batch_queue.joins_batch`).

A queued PR (or one the merge rule took out) whose checks are all green and that is still not merged after
GREEN_WAIT_SECONDS (UNARMED_WAIT_SECONDS when it is not armed: bead giiuw) raises an ALERT `queue-green:KEY` naming what holds it and the command that clears it; it clears when
the PR merges or closes, or its checks run again or turn red.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Callable
from typing import Any

from steuermaschine.engine import Refuse
from steuermaschine.protocols import Busy

from ..release_lib import exact_queue
from ..why_lib import threads as review_threads
from . import beside_lane, branch_update, direct, held_main, hzlib, main_plan, main_red, merge_author, settled

ARMED = "auto-merge armed"
GREEN_WAIT_SECONDS = 15 * 60
UNARMED_WAIT_SECONDS = 10 * 60  # bead giiuw: green and NOT armed is a stall of the queue itself, said sooner
MAIN_RUN_WAIT_SECONDS = 75 * 60  # held for main's own run on its tip: its expected duration before that is a stall
MAIN_RUNS = "main's CI run"
GREEN = ("SUCCESS", "SKIPPED", "NEUTRAL")
PRE_CANDIDATE_KEYS = {"version", "freeze_token", "finished", "hold_events", "merge_route"}
PLUGIN_KEY = re.compile(r"plugin-heinzel-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9]+\.[0-9]+\.[0-9]+")
HELD = "merge freeze: auto-merge off until it lifts"
REFUSED_PROOF = "full PR evidence unavailable"  # merge_train's refusal of the protected full PR proof
SHA = re.compile(r"[0-9a-f]{40}")


def release_pr_open() -> str:
    """The open release/* PR of Core that holds merges, '' when none; unreadable counts as open (fails closed)."""
    rows = hzlib.ghj("pr", "list", "-R", hzlib.CORE, "--state", "open", "--limit", "100", "--json", "number,headRefName", default=None)
    if not isinstance(rows, list):
        return "the open pull requests of Core cannot be read"
    hit = next((r for r in rows if isinstance(r, dict) and str(r.get("headRefName", "")).startswith("release/")), None)
    return f"release PR #{hit.get('number')} is open" if hit else ""


def tooling(repo: str) -> bool:
    """The repositories of the tools themselves: nothing in them reaches Core's main or a Core release."""
    return repo.lower() in {hzlib.SM.lower(), f"{hzlib.OWNER}/heinzel-management".lower()}


def freeze_without_candidate(repo: str) -> str:
    """One hold policy for queued arms and direct merges outside the queue. A Core merge freeze (a release's hold or
    the incident sentinel) protects Core's main and what a release is built from: Core and its plugins. The tools'
    own repositories merge through it (owner 2026-12-08: a fix of the release tool could not land during the release
    it was needed for); the follower still swaps the installed tool only outside a Core release window."""
    if tooling(repo):
        return ""
    if hzlib.merge_frozen():
        return "merge freeze is on"
    return release_pr_open() if repo.lower() == hzlib.CORE.lower() else ""


def pre_candidate_release() -> str:
    """The version of the release whose own hold is the only freeze while its candidate has not started, else ''.
    Anything unreadable, unknown or later in the receipt is '' (the hold holds)."""
    from ... import state as statedir

    if hzlib.freeze_scope() != "release":
        return ""
    try:
        data = json.loads(statedir.path("release.json").read_text())
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("version"), str) or data.get("finished", False) is not False:
        return ""
    if any(key not in PRE_CANDIDATE_KEYS and not PLUGIN_KEY.fullmatch(key) for key in data):
        return ""
    return data["version"]


def fixes_main(q: Any, item: dict[str, Any]) -> bool:
    return bool(q.red_main_fixes([item]) or q.fix_forward_ready([item]) or q.red_main_exceptions([item]))


def hold_reason(q: Any, item: dict[str, Any]) -> str:
    """`freeze_without_candidate`, except the pre-candidate fix lane (module doc): a Core PR that fixes a red main is
    not held by a release hold whose candidate has not started."""
    if why := direct.refusal(direct.running_store(), item["repo"], item["pr"]):
        return why  # sm ship --hold: an entry armed before the hold is disarmed, no override lifts it
    why = freeze_without_candidate(item["repo"])
    if why and freeze_overridden(item):
        return ""
    if why != "merge freeze is on" or item["repo"].lower() != hzlib.CORE.lower():
        return why
    if not pre_candidate_release() or release_pr_open() or q.main_state() != "red" or not fixes_main(q, item):
        return why
    return ""


def freeze_overridden(item: dict[str, Any]) -> bool:
    """The operator's recorded `sm queue add --override merge-freeze` of exactly this PR at exactly its pinned head.
    It lifts the freeze (and the open release PR's hold) for this entry only; a moved head, the red-main hold, the
    checks and the merge rule are judged as for every other entry."""
    record = item.get("override")
    if not isinstance(record, dict) or record.get("gate") != "merge-freeze":
        return False
    identities = record.get("identities")
    pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
    return (isinstance(identities, dict) and bool(SHA.fullmatch(pinned)) and identities.get("head") == pinned
            and identities.get("repo") == item.get("repo") and str(identities.get("pr")) == str(item.get("pr"))
            and len(str(record.get("reason") or "").strip()) >= 10)


def green_checks(info: dict[str, Any], repo: str) -> bool:
    """Every latest check of the PR that gates a merge completed green (and there is one)."""
    advisory = hzlib.advisory_checks(repo)
    rollup = [c for c in hzlib.latest_checks(info.get("statusCheckRollup") or []) if not hzlib.non_blocking(c.get("name"), advisory)]
    return bool(rollup) and all((c.get("conclusion") or c.get("state") or "").upper() in GREEN
                                and (c.get("status") or "COMPLETED").upper() == "COMPLETED" for c in rollup)


LANES = (("reviewed_progress_main", "--reviewed-progress-main", "--progress-head"), ("diagnostics_main", "--diagnostics-main", "--diagnostic-head"),
         ("safety_fix_main", "--safety-fix-main", "--safety-head"), ("mitigation_main", "--mitigation-main", "--mitigation-head"))


def queue_command(item: dict[str, Any]) -> str:
    """The `sm queue add` that names the review of ITEM with its main-failure lane, and that it repairs main: a review and a
    lane are not kept when a command leaves them out (`marks`)."""
    head = item.get("reviewed_head") or item.get("guarded_head")
    words = [f"sm queue add {str(item.get('key') or item['pr']).replace('#', '')}"]  # `plugins 38`, as `sm queue add` reads it
    lane = next(((flag, option) for field, flag, option in LANES if item.get(field)), None)
    if lane:
        words += [f'{lane[0]} "PURPOSE"', f"{lane[1]} {head}", '--reviewed "REVIEW"']
        if item.get("mitigation_main"):
            words.append('--mitigation-evidence "EVIDENCE"')
        return " ".join(words)
    words += ["--fixes-main"] if item.get("fixes_main") else []
    words += ['--reviewed "REVIEW"', f"--reviewed-head {head}"] if item.get("reviewed_head") else []
    return " ".join(words)


def authorize_command(item: dict[str, Any]) -> str:
    """The whole `sm queue add` that authorizes ITEM's guard, pinned to its head: by its lane, by the review of a repair, else
    by --expected-head."""
    pinned = any(item.get(field) for field, _, _ in LANES) or (item.get("fixes_main") and item.get("reviewed_head"))
    pin = "" if pinned else f" --expected-head {item.get('reviewed_head') or item.get('guarded_head')}"
    return f'{queue_command(item)}{pin} --authorize-guard "REASON"'


def clearing_command(q: Any, item: dict[str, Any]) -> str:
    """The one command that clears what holds the green ITEM, from the reason the queue recorded."""
    detail, number = str(item.get("detail") or ""), item["pr"]
    behind = str(item.get("wait_reason") or "")
    if main_plan.FULL_PR_MARK in detail:
        return (f"drop the full PR execution input change from #{number}, then sm ship {number} --live "
                "(a reviewed full-PR record is the maintainer's decision)")
    if "changed protected paths" in detail:
        return f'{authorize_command(item)} (an operator decision: read the protected diff first)'
    if "diverged from main" in detail or detail.startswith("not armed: behind main"):
        if "update runs" in detail:
            return f"nothing yet: the queue's update runs (log: {branch_update.log_of(q, item) or 'see sm queue why'})"
        if "waits for the queue's update" in detail or "the queue updates it once" in detail:
            return "sm queue why"
        if "the queue does not update it" in detail or "updated it once at main" in detail:
            return branch_update.command(item) + " (then review the updated head and queue it again)"
        return branch_update.command(item) + ("" if "failed" in detail or "times in" in detail else " (then review the updated head and queue it again)")
    if MAIN_RUNS in detail and "has not completed" in detail:
        return "sm why main (main's own run on its tip decides; nothing to do while it runs)"
    if "against main" in detail:
        word = next((w for w, r in hzlib.queue_repos().items() if w and w != "core" and r.lower() == item["repo"].lower()), "")
        return f"sm pr update {number}" + (f" --repo {word}" if word and item["repo"].lower() != hzlib.CORE.lower() else "") + " (it queues the new head again)"
    if detail == HELD:
        return "sm queue why"
    if detail.startswith(held_main.HELD):
        runs = held_main.red_runs(q)
        if not runs:
            return "sm why main (no newest main run is red: an older recorded failure holds)"
        return (f"gh run rerun {runs[0]['databaseId']} --failed -R {hzlib.CORE} when the failure is flaky; "
                "a real one needs a fix queued with sm queue add PR --fixes-main")
    if armed := re.match(r"not armed: #(\d+) is armed", detail):
        return f"sm why {armed.group(1)}"
    if "sm pr update" in behind:
        return behind[behind.index("sm pr update"):].split("`")[0]
    return f"sm why {number}" if item["repo"].lower() == hzlib.CORE.lower() else "sm queue why"


def watched(item: dict[str, Any]) -> bool:
    """Queued, or taken out of the queue by the merge rule: both are a PR somebody expects to merge."""
    return item.get("status") == "queued" or (item.get("status") == "needs work" and str(item.get("detail") or "").startswith(main_plan.PREFIX))


def watch_green(q: Any, item: dict[str, Any], info: dict[str, Any] | None, now: float) -> None:
    """Raise `queue-green:KEY` when a queued PR has been green and unmerged longer than GREEN_WAIT_SECONDS (L1), naming
    why and the command that clears it. It stays until the PR is merged, closed, running or red again."""
    key = f"queue-green:{item['key']}"
    row = next((i for i in q.load()["items"] if i["key"] == item["key"]), None)
    pinned = (row or {}).get("reviewed_head") or (row or {}).get("guarded_head")
    if (row is None or not watched(row) or not isinstance(info, dict) or info.get("state") != "OPEN"
            or (row["status"] != "queued" and info.get("headRefOid") != pinned) or not green_checks(info, row["repo"])):
        if row is not None and row.get("green_waiting_since"):
            q.update(item["key"], green_waiting_since=None)
        q.wire.clear_alarm(key)
        return
    since = row.get("green_waiting_since")
    if not since:
        q.update(item["key"], green_waiting_since=int(now))
        since = now
    detail = str(row.get("detail") or "no reason recorded")
    if merge_author.SETTING in detail:  # it holds every PR, and the one ALERT of merge_author says so
        q.wire.clear_alarm(key)
        return
    if refused(row):  # a refusal does not pass with time: say it at once, not after the green wait
        q.wire.raise_alarm(key, "ALERT", f"queued PR {item['key']} has green checks and is refused: {detail}; clear it: {clearing_command(q, row)}")
        return
    minutes = int((now - since) / 60)
    armed = bool(info.get("autoMergeRequest"))
    wait = GREEN_WAIT_SECONDS if armed else UNARMED_WAIT_SECONDS
    if branch_update.log_of(q, row):
        wait = max(wait, branch_update.UPDATE_SECONDS)  # the queue's own update runs: no second one asked for
    elif MAIN_RUNS in detail and "has not completed" in detail:
        wait = max(wait, MAIN_RUN_WAIT_SECONDS)  # main's run on its tip decides; that is normal waiting
    if now - since <= wait:
        return
    holder = f" [{q.freeze_holder()}]" if detail == HELD else ""
    state = "" if armed else " (not armed)"
    text = (f"queued PR {item['key']} has green checks and is not merged after {minutes} min{state}: {detail}{holder}; "
            f"clear it: {clearing_command(q, row)}")
    q.wire.raise_alarm(key, "ALERT", text)


def refused(row: dict[str, Any]) -> bool:
    """The merge rule took the green ROW out, or the merge-time proof of its full PR evidence refused it."""
    detail = str(row.get("detail") or "")
    return (row.get("status") == "needs work" and detail.startswith(main_plan.PREFIX)) or REFUSED_PROOF in detail


SAID = 300  # characters of GitHub's reason in a queue entry


def arm(repo: str, number: str, head: str) -> tuple[bool, str]:
    """Switch GitHub auto-merge on for exactly HEAD (squash). (done, gh's error line)."""
    author, why = merge_author.read(repo)
    if why:
        return False, why
    store = direct.running_store()
    try:
        with store.lock(direct.MERGE_LOCK) if store is not None and direct.governs(repo) else contextlib.nullcontext():
            if why := direct.refusal(store, repo, number):  # directly before the call: with green checks it merges at once
                return False, why
            code, out = hzlib.gh("pr", "merge", number, "-R", repo, "--squash", "--auto", "--match-head-commit", head, "--author-email", author)
    except Busy:
        return False, "a hold or another merge is being written; the next tick looks again"
    if code:
        return False, (merge_author.refusal(repo, out) or f"gh exit {code}")[:SAID]
    merge_author.taken()
    return True, ""


def disarm(repo: str, number: str) -> bool:
    code, _ = hzlib.gh("pr", "merge", number, "-R", repo, "--disable-auto")
    return code == 0


def armed_on_github(repo: str) -> list[str] | None:
    """The numbers of the open PRs of REPO that have auto-merge on, read from GitHub; None when unreadable."""
    rows = hzlib.ghj("pr", "list", "-R", repo, "--state", "open", "--limit", "200", "--json", "number,autoMergeRequest", default=None)
    if not isinstance(rows, list):
        return None
    return [str(r.get("number")) for r in rows if isinstance(r, dict) and r.get("autoMergeRequest")]


def hold(q: Any, why: str, excepted: Callable[[dict[str, Any]], bool]) -> None:
    """`sm queue hold`: no tick runs, so switch auto-merge off on every PR armed ON GITHUB (queued or not, whatever sm
    recorded) but the hold's exceptions."""
    items = q.load()["items"]
    queued = {(i["repo"], str(i["pr"])): i for i in items if i["status"] == "queued"}
    for repo in sorted({hzlib.CORE, *(i["repo"] for i in queued.values())}):
        armed = armed_on_github(repo)
        if armed is None:
            q.log(f"queue held ({why}), and the armed PRs of {repo} cannot be read; the next tick tries again")
            armed = [pr for (r, pr), i in queued.items() if r == repo and i.get("detail") == ARMED]  # fall back to the record
        for pr in armed:
            item = queued.get((repo, pr))
            if item is not None and excepted(item):
                continue
            if disarm(repo, pr):
                if item is not None:
                    q.update(item["key"], detail=HELD)
                q.log(f"{repo}#{pr}: queue held ({why}); auto-merge is off")
            else:
                q.log(f"{repo}#{pr}: queue held ({why}), and auto-merge could not be switched off; the next tick tries again")


def authors() -> set[str]:
    """The logins whose PRs the queue may arm (the setting auto_queue_authors; default the owner)."""
    from . import wire

    return {str(a).lower() for a in (wire.setting("auto_queue_authors") or [hzlib.OWNER])}


def disarm_all(repo: str = hzlib.CORE) -> list[str]:
    """Switch auto-merge off on every open PR of REPO that has it, then read again: the PRs still armed (empty when none).
    The release cut calls this before it proceeds (8i4oi); an unreadable list is one entry that says so (fails closed)."""
    fields = ("pr", "list", "-R", repo, "--state", "open", "--limit", "200", "--json", "number,autoMergeRequest")
    rows = hzlib.ghj(*fields, default=None)
    if not isinstance(rows, list):
        return [f"the open pull requests of {repo} cannot be read"]
    for row in rows:
        if isinstance(row, dict) and row.get("autoMergeRequest"):
            disarm(repo, str(row.get("number")))
    rows = hzlib.ghj(*fields, default=None)
    if not isinstance(rows, list):
        return [f"the open pull requests of {repo} cannot be read again"]
    return [f"#{r.get('number')}" for r in rows if isinstance(r, dict) and r.get("autoMergeRequest")]


WENT: list[str] = []  # the Core PR this tick has armed or merged: main's next tip belongs to the next tick


def main_hold(q: Any, item: dict[str, Any], info: dict[str, Any] | None = None) -> str:
    """Why Core's red or unknown main holds ITEM (the old `gate()`), or ''. A PR that fixes main is not held, nor one that
    may merge while main's tip waits for its Mac lane alone (beside_lane; INFO: the PR as read)."""
    if item["repo"] != hzlib.CORE:
        return ""
    state = q.main_state()
    if state == "red" and q.strict_red_recovery():
        return "" if q.reviewed_red_recovery(item) else f"main is red; only a reviewed fix or measured mitigation is armed{q.pin_text()}"
    if state == "red" and q.main_tip.unproven():  # nothing on main's tip ran the cells: no waiver of an older pin applies
        if q.red_main_fixes([item]) or q.fix_forward_ready([item]) or q.red_main_exceptions([item]):
            return ""
        pending = q.main_tip.LAST[-1].pending if q.main_tip.LAST else None
        if pending and not main_red.applies(item):
            if not (waits := beside_lane.problem(q, item, info)):
                return ""
            where = "on" if pending.get("headSha") == q.main_tip.LAST[-1].tip else "below"
            return f"{MAIN_RUNS} {pending.get('databaseId')} {where} main's tip {str(pending.get('headSha'))[:8]} has not completed; arming waits for it ({waits})"
        why = main_red.hold(q, item)
        return f"{why} ({q.main_tip.LAST[-1].line()})" if why and q.main_tip.LAST else why
    if state == "red" and not q.main_checkpoint.permits(q.state_path(), q.load().get("main_failure", {})) and not q.later_main_passes() and not q.restored_by_rerun():
        if q.red_main_fixes([item]) or q.fix_forward_ready([item]) or q.red_main_exceptions([item]):
            return ""
        why = main_red.hold(q, item)  # the operator's recorded main-red override lifts this rule only (main_red.py)
        return f"{why} ({q.main_tip.LAST[-1].line()})" if why and q.main_tip.LAST else why
    if state not in ("green", "red"):
        return "main CI evidence is unknown"
    return ""


def merge_rule(q: Any, item: dict[str, Any], pinned: str) -> tuple[str, bool]:
    """(refusal, wait) of the merge rule for a Core PR at PINNED; ('', False) when it holds. WAIT: pending or unreadable."""
    if item["repo"] != hzlib.CORE:
        return "", False
    if item.get("guard_authorization"):
        refusal: list[str] = []
        if q.plan_guard(item, lambda: q.authorization_current(item), refusal)():
            return "", False
        reason = refusal[0] if refusal else "operator guard authorization changed or is unreadable; reassess and requeue"
        auth = item["guard_authorization"]
        # main moved under an authorization bound to the PR's own change (bead u4fit): when the head is the authorized
        # one and only behind main, the queue updates it (`sm pr update` re-checks the own diff)
        if (not refusal and branch_update.carried(item) and q.pr_head(item["repo"], item["pr"]) == auth.get("head") == pinned
                and branch_update.diverged(gap := main_plan.gap(item["pr"], pinned, bumps=False))):
            reason = gap
    else:  # a batch with guard-authorized members: its protected files must be theirs, byte for byte (batch_queue)
        covered = item.get("batch_authorized")
        reason = main_plan.gap(item["pr"], pinned, authorized_blobs=covered) if covered else main_plan.gap(item["pr"], pinned)
        if not reason and item.get("batch_findings"):  # as `authorization_current` for a single PR: read again before the merge
            found, _shown = q.guard_findings(item["repo"], item["pr"])
            if found is None or q.findings_digest(found) != item["guard_digest"]:
                reason = "the diff guard findings of the batch are not the ones that were read, or cannot be read"
    return reason, bool(reason) and ("required checks not green" in reason or "cannot" in reason)


def update_waits(q: Any, item: dict[str, Any]) -> str:
    """'' when the queue may start ITEM's update now (branch_update), else what it waits for: a main whose tip is green or
    has not failed yet (beside_lane.early; a PR that fixes main does not wait for that) and no other Core PR armed (its merge
    would make the update stale)."""
    tip = q.main_tip.LAST[-1] if q.main_tip.LAST else None
    if (tip is None or tip.state != q.main_tip.GREEN) and not fixes_main(q, item) and (why := beside_lane.early(q, item)):
        return f"main's tip is proven green ({why})"
    armed = armed_on_github(hzlib.CORE)
    if armed is None:
        return "the armed PRs of Core can be read"
    if others := [n for n in armed if n != str(item["pr"])]:
        return f"#{others[0]} (armed) merged"
    beside_lane.note(q, item["key"])
    return ""


def behind_main(q: Any, item: dict[str, Any], items: list[dict[str, Any]], info: dict[str, Any], reason: str) -> None:
    """ITEM is only diverged from main: it joins the next batch, or its branch update starts as soon as the rules allow it."""
    try:
        from . import batch_queue

        joins = batch_queue.joins_batch(q, item, items, time.time())
    except Exception as error:  # noqa: BLE001 - unreadable: the queue updates it as before
        q.log(f"{item['key']}: batch join unreadable: {error!r}")
        joins = ""
    if not joins:
        branch_update.keep(q, item, reason, info=info, may_start=lambda: update_waits(q, item))
    elif item.get("detail") != joins:
        q.update(item["key"], detail=joins)


def updated_early(q: Any, item: dict[str, Any], items: list[dict[str, Any]], info: dict[str, Any], pinned: str) -> bool:
    """Main's tip is not proven, and ITEM, green itself, lacks that tip: it takes it in now, not after the Mac lane."""
    if item["repo"] != hzlib.CORE or "revert_run" in item or not green_checks(info, item["repo"]) or beside_lane.early(q, item):
        return False
    reason, wait = merge_rule(q, item, pinned)
    if not reason or wait or not branch_update.diverged(reason):
        return False
    behind_main(q, item, items, info, reason)
    return True


def tip_moved(q: Any, item: dict[str, Any]) -> str:
    """Main's tip moved between its verdict and the merge rule's read in this tick: '' when not (or not known)."""
    tip = q.main_tip.LAST[-1].tip if q.main_tip.LAST else ""
    seen = main_plan._checked.get(str(item["pr"]), "")
    return f"main moved from {tip[:8]} to {seen[:8]} after its tip was judged; the next tick judges it" if tip and seen and tip != seen else ""


def one(q: Any, item: dict[str, Any], items: list[dict[str, Any]], seen: dict[str, Any] | None = None) -> None:
    """One queued entry through the rules above; `q` is the queue module (state, log, records). SEEN gets the PR as read."""
    from . import revert_recovery

    try:
        from . import batch_queue

        held = batch_queue.held_by_batch(q, item, items)
        competing = batch_queue.competing_batch(item, items)
    except Exception as error:  # noqa: BLE001 - a broken batch queue holds nobody; the single path stays
        q.log(f"{item['key']}: batch hold unreadable: {error!r}")
        held = competing = ""
    if held:  # the open batch merges it, or it joins the next one
        if item.get("detail") != held:
            q.update(item["key"], detail=held)
        return
    if not q.deps_met(item, items):
        return
    pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
    if not SHA.fullmatch(pinned):
        q.stuck_or_merged(item, "needs work", "no guarded head recorded; ship it again so the diff guard reads the head that merges")
        return
    info = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "state,baseRefName,headRefOid,mergeCommit,autoMergeRequest,author,statusCheckRollup,isDraft,isCrossRepository", default=None)
    if not isinstance(info, dict) or not info.get("state"):
        q.log(f"{item['key']}: the PR cannot be read; the next tick reads it again")
        return
    if seen is not None:
        seen["info"] = info
    if info["state"] == "MERGED":
        if not q.record_reviewed_main_fix(item, info):
            q.log(f"{item['key']}: merged fix cannot be bound to its reviewed head and squash commit; the red pin stays")
            return
        q.stuck_or_merged(item, "merged", pinned[:8])
        q.record_merge(item)
        return
    login = str((info.get("author") or {}).get("login") or "")
    if info["state"] == "OPEN" and login.lower() not in authors():
        if info.get("autoMergeRequest"):
            disarm(item["repo"], item["pr"])
        q.stuck_or_merged(item, "needs work", f"author {login or 'unknown'} is not on auto_queue_authors: the queue never arms it")
        return
    if info["state"] != "OPEN":
        q.stuck_or_merged(item, "needs work", f"the PR is {str(info['state']).lower()}")
        return
    if info.get("headRefOid") != pinned and branch_update.updating(q, item):
        if item.get("detail") != (detail := f"not armed: the queue's `{branch_update.command(item)}` pushed a new head; it queues it again"):
            q.update(item["key"], detail=detail)
        return  # the head moves on purpose: the update queues the new head with the flags (pr_update.requeue)
    if info.get("headRefOid") != pinned:
        if info.get("autoMergeRequest"):
            disarm(item["repo"], item["pr"])
        q.stuck_or_merged(item, "needs work", f"head moved from {pinned[:8]} after the diff guard read it; ship it again")
        return
    if green_checks(info, item["repo"]):
        branch_update.settle(q, item)  # the updated head's checks are green: the next update may start (any hold aside)
    armed = bool(info.get("autoMergeRequest"))
    candidate = None
    try:
        candidate = exact_queue.queue_candidate(item)
        why = "" if candidate else hold_reason(q, item)
        if candidate and armed:
            why = "reviewed releases require an immediate merge; disabling deferred auto-merge"
    except (Refuse, OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
        why = "cannot verify the exact release queue approval and owned hold"
    if why:
        if armed and not disarm(item["repo"], item["pr"]):
            q.log(f"{item['key']}: {why}, and auto-merge could not be switched off; the next tick tries again")
            return
        if item.get("detail") != HELD:
            q.update(item["key"], detail=HELD)
            q.log(f"{item['key']}: {why}; auto-merge is off")
        return
    if why := revert_recovery.hold(q, item) or main_hold(q, item, info):
        if armed and not disarm(item["repo"], item["pr"]):
            q.log(f"{item['key']}: {why}, and auto-merge could not be switched off; the next tick tries again")
            return
        if updated_early(q, item, items, info, pinned):
            return
        if item.get("detail") != f"not armed: {why}":
            q.update(item["key"], detail=f"not armed: {why}")
            q.log(f"{item['key']}: not armed: {why}")
        return
    verdict = q.assess(item, hzlib.load("merge_train"))  # the checks the serial train demanded before a merge: every repository
    if verdict == "done":  # it marked the row merged or needs work
        if armed:
            disarm(item["repo"], item["pr"])
        return
    if verdict == branch_update.BEHIND:  # another repository's PR, green and only behind main: the queue updates it (bead 767ww)
        if armed and not disarm(item["repo"], item["pr"]):
            q.log(f"{item['key']}: behind main, and auto-merge could not be switched off; the next tick tries again")
            return
        branch_update.keep_lane(q, item, info, green=green_checks(info, item["repo"]))
        return
    if verdict != "ready" and not armed:
        held = str(item.get("wait_reason") or "")
        detail = f"not armed: {held}" if review_threads.HOLD in held else settled.WAITING
        if item.get("detail") != detail:
            q.update(item["key"], detail=detail)
        return
    passed = {c.get("name") for c in info.get("statusCheckRollup") or [] if c.get("conclusion") == "SUCCESS"}
    if absent := hzlib.tool_required_checks(item["repo"]) - passed:
        if armed and not disarm(item["repo"], item["pr"]):
            q.log(f"{item['key']}: required by the tools, not passed: {', '.join(sorted(absent))}; auto-merge could not be switched off")
            return
        q.update(item["key"], detail=f"not armed: required by the tools, not passed: {', '.join(sorted(absent))}")
        return
    if item.get("reviewed_progress_main") and not q.progress_anchor_unchanged(item.get("progress_anchor")):
        if armed:
            disarm(item["repo"], item["pr"])
        q.stuck_or_merged(item, "needs work", "completed main observation changed or unavailable; reassessment and requeue required")
        return
    reason, wait = merge_rule(q, item, pinned)
    if reason and not wait and branch_update.diverged(reason):  # never out of the queue for that: updated, flags kept
        if armed and not disarm(item["repo"], item["pr"]):
            q.log(f"{item['key']}: {reason}, and auto-merge could not be switched off; the next tick tries again")
            return
        behind_main(q, item, items, info, reason)
        return
    if reason and not (armed and wait):  # an armed PR whose checks are pending or unreadable keeps its arm: GitHub waits for the checks itself
        if armed and not disarm(item["repo"], item["pr"]):
            q.log(f"{item['key']}: {reason}, and auto-merge could not be switched off; the next tick tries again")
            return
        if wait:
            if item.get("detail") != f"not armed: {reason}":
                q.update(item["key"], detail=f"not armed: {reason}")
                q.log(f"{item['key']}: not armed: {reason}")
        else:
            main_plan.register_review(item["pr"])  # a missing protected verdict becomes recordable: `sm review verdict` knows the digest
            q.stuck_or_merged(item, "needs work", reason)
        return
    if competing and not candidate and not armed:
        # Keep green solo PRs from racing the batch. A turn is only scheduling priority, never an authorization.
        detail = f"not armed: waits for batch #{competing}, then goes alone"
        if item.get("detail") != detail or item.get("batch_turn") != pinned:
            q.update(item["key"], detail=detail, batch_turn=pinned)
        return
    if item["repo"] == hzlib.CORE and not armed and (first := next((key for key in WENT if key != item["key"]), "")):
        q.update(item["key"], detail=f"not armed: #{first} went in this tick; the next one judges main's new tip")
        return
    if item["repo"] == hzlib.CORE:
        from . import full_pr

        try:
            obligation = full_pr.required(pinned)
        except Exception as error:  # noqa: BLE001 - unreadable evidence never authorizes an arm
            if armed:
                disarm(item["repo"], item["pr"])
            q.update(item["key"], detail=f"not armed: local full PR obligation unavailable: {error}")
            return
        operator_authorized = bool(item.get("guard_authorization") or item.get("batch_authorized") or item.get("batch_findings"))
        if obligation or operator_authorized:
            if armed:
                proof = "operator guard authorization" if operator_authorized else "full PR proof"
                if not disarm(item["repo"], item["pr"]):
                    q.update(item["key"], detail=f"{proof} requires auto-merge to be disabled")
                else:
                    q.update(item["key"], detail=f"auto-merge disabled; {proof} required before immediate merge")
                return
            if candidate:
                q.update(item["key"], detail="release candidate with deferred Vitest needs its dedicated release proof")
                return
            if verdict != "ready":
                q.update(item["key"], detail="not merged: checks not settled")
                return
            if armed_on_github(hzlib.CORE) != []:
                q.update(item["key"], detail="not merged: another Core PR is armed or the inventory is unreadable")
                return

            def guard():
                # Recheck the live rule after waiting; the train verifies protected CI before merging.
                from .. import queue_hold

                hold = queue_hold.current()
                if hold and not hold.lets([queue_hold.queued_key(row) for row in q.load()["items"] if row["status"] == "queued"]):
                    return False
                return not (revert_recovery.hold(q, item) or hold_reason(q, item) or main_hold(q, item)
                            or merge_rule(q, item, pinned)[0] or armed_on_github(hzlib.CORE) != [])

            done, detail = hzlib.load("merge_train").train(item["repo"], item["pr"], queue_core=True,
                                                             ignore_freeze=freeze_overridden(item),
                                                             expected_head=pinned, pre_merge_guard=guard,
                                                             immediate_merge=operator_authorized)
            if done:
                WENT.append(item["key"])
            q.update(item["key"], detail=f"{'merged' if done else 'not merged'}: {detail}")
            if done and (bumped := main_plan.BUMPED.get(str(item["pr"]))):
                q.log(f"{item['key']}: merged at {pinned[:8]} ({bumped})")
            return
    if candidate:
        WENT.append(item["key"])
        merge_release(q, item, candidate)
        return
    if armed:
        if item.get("detail") != ARMED:
            q.update(item["key"], detail=ARMED)
        return
    if item["repo"] == hzlib.CORE:
        armed_now = armed_on_github(hzlib.CORE)
        others = ["?"] if armed_now is None else [n for n in armed_now if n != str(item["pr"])]  # unreadable: fail closed
        if others:
            q.update(item["key"], detail=f"not armed: #{others[0]} is armed; one Core PR at a time")
            return
    if item["repo"] == hzlib.CORE and (moved := tip_moved(q, item)):
        q.update(item["key"], detail=f"not armed: {moved}")
        return
    if why := revert_recovery.hold(q, item):
        q.update(item["key"], detail=f"not armed: {why}")
        return
    if item["repo"] == hzlib.CORE and (moved := main_plan.moved(item["pr"])):  # read again: GitHub merges onto whatever main is
        q.update(item["key"], detail=f"not armed: {moved}")
        return
    done, error = arm(item["repo"], item["pr"], pinned)
    if done and item["repo"] == hzlib.CORE:
        WENT.append(item["key"])
    late_recovery = revert_recovery.hold(q, item) if done else ""
    late = (late_recovery or hold_reason(q, item)) if done else ""
    if late:
        # the freeze started between the check above and the arm, possibly after the cut's disarm_all: undo it now
        if disarm(item["repo"], item["pr"]):
            q.update(item["key"], detail=f"not armed: {late}" if late_recovery else HELD)
            q.log(f"{item['key']}: {late} began while it was armed; auto-merge is off again")
        else:
            q.update(item["key"], detail=ARMED)
            q.log(f"{item['key']}: {late} began while it was armed, and auto-merge could not be switched off; the next tick tries again")
    elif done:
        q.update(item["key"], detail=ARMED)
        bumped = main_plan.BUMPED.get(str(item["pr"]), "") if item["repo"] == hzlib.CORE else ""
        q.log(f"{item['key']}: {ARMED} at {pinned[:8]}" + (f" ({bumped})" if bumped else ""))
    else:
        q.update(item["key"], detail=f"auto-merge not armed: {error}")
        q.log(f"{item['key']}: auto-merge not armed: {error}")


def merge_release(q: Any, item: dict[str, Any], candidate: exact_queue.Candidate) -> None:
    """Preserve the release runner's immediate disarm, candidate proof and protected squash sequence."""
    if why := merge_author.read(hzlib.CORE)[1]:
        q.update(item["key"], detail=f"release merge held: {why}")
        return
    if remaining := disarm_all():
        q.update(item["key"], detail="release merge held: auto-merge still armed or unreadable: " + ", ".join(remaining))
        return
    refs = hzlib.ghj("api", f"repos/{hzlib.CORE}/git/matching-refs/tags/{candidate.tag}", default=None)
    if not isinstance(refs, list) or any(not isinstance(row, dict) or not isinstance(row.get("ref"), str)
                                         or row["ref"] == f"refs/tags/{candidate.tag}" for row in refs):
        q.update(item["key"], detail="release merge held: tag exists or tag inventory cannot be read")
        return
    try:
        exact_queue.verify_open(candidate)
        if exact_queue.queue_candidate(item) != candidate:
            raise exact_queue.ExactReleaseError("approval or owned hold changed")
    except (Refuse, OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError) as error:
        q.update(item["key"], detail=f"release merge held: {type(error).__name__}: {error}")
        return
    # gh pr merge can enqueue when main requires GitHub's merge queue, even without --auto.
    # The protected squash of the API accepts the exact PR head or refuses, without granting deferred merge authority.
    code, out = merge_author.merge_now(hzlib.gh, hzlib.CORE, str(candidate.pr), candidate.head, candidate.subject)
    if code:
        q.update(item["key"], detail=f"release merge result needs GitHub read-back: {(out or f'gh exit {code}')[:SAID]}")
    else:
        q.update(item["key"], detail="release merge requested; awaiting GitHub read-back")


def arm_all(q: Any, items: list[dict[str, Any]]) -> None:
    """Every queued entry once, and its green-wait alarm. A failure of one never stops the others."""
    for item in [i for i in items if i["status"] == "queued"]:
        seen: dict[str, Any] = {}
        try:
            one(q, item, items, seen)
        except Exception as error:  # noqa: BLE001 - one unreadable PR must not stop the others
            q.log(f"{item['key']}: arm failed: {error!r}")
        try:
            watch_green(q, item, seen.get("info"), time.time())
        except Exception as error:  # noqa: BLE001 - the alarm is extra; it never stops the arms
            q.log(f"{item['key']}: green-wait alarm failed: {error!r}")


def tick(q: Any) -> None:
    """Every queued entry once, then the auto-revert of a red Core main. A failure of one never stops the others."""
    items = q.load()["items"]
    q.main_tip.begin()  # one verdict on main per tick (each queued Core PR asks for it)
    WENT.clear()  # and one arm or merge of a Core PR
    merge_author.begin()  # and one question whether GitHub takes the author's address
    try:
        arm_all(q, items)
    finally:
        q.main_tip.end()
    for item in [i for i in q.load()["items"] if i["status"] != "queued" and watched(i)]:
        try:
            info = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "state,headRefOid,statusCheckRollup", default=None)
            if info is not None:
                watch_green(q, item, info, time.time())
        except Exception as error:  # noqa: BLE001 - the alarm is extra; it never stops the arms
            q.log(f"{item['key']}: green-wait alarm failed: {error!r}")
    from . import auto_revert

    try:
        auto_revert.check(q)
    except Exception as error:  # noqa: BLE001 - the revert is best effort; the alarm of a red main stays
        q.log(f"auto-revert failed: {error!r}")
