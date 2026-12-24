#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""hz-queue add [--after PR]... [--reviewed "reason"] [--reviewed-head SHA] [--fixes-main | --diagnostics-main "reason" | --safety-fix-main "reason" | --mitigation-main "reason"] <pr>...  |  list  |  why  |  drop <pr>...  |  main-rerun [--dry-run]  |  run [--once] [--interval SECONDS]

One merge queue that runs by itself. `add 393 385 "plugins 38"` queues PRs (core by number, others with a prefix);
`add --after 390 "plugins 38"` holds a PR until 390 has merged. `run` loops (launchd or a background job) and each tick:
reads every queued PR, updates a BEHIND branch outside core, and marks a failing PR `needs work` with the failing checks and tests. Ready PRs merge as one
batch (up to 5 core PRs) every 5 minutes through hz-merge-train, only onto a main whose latest completed run is green and while ~/.cache/hz-merge-freeze is
absent. Only the checks the ruleset of main requires hold a PR (queue_lib/ruleset.py). State: ~/.cache/hz-queue.json (HZ_QUEUE_STATE overrides), log:
~/.cache/hz-queue.log. The idle interval wakes early on a local queue edit, the last merge hold being released,
or tool edits; this does not shorten the five-minute batch cadence. Only one `run` works at a time (flock on ~/.cache/hz-queue.lock); a second waits for the first to
exit, so launchd's instance takes over when a session's ends. `hz-note` gets one line when a PR merges or is stuck. Add a PR again to retry it. `add` runs hz-diff-guard on each diff and refuses a PR that raises timeouts, skips or deletes tests, adds retries
or continue-on-error, lowers a threshold and the like, unless `--reviewed "reason"` is given (the reason is logged with hz-note).
For one normal PR (any repository), --reviewed-head FULL_SHA with --reviewed pins admission to the independently reviewed commit.
The normal queue gates still apply. A changed head needs independent review and requeue.
Owner 11-03: --diagnostics-main permits one independently reviewed, head-pinned core diagnostic PR while main is red.
It requires --reviewed and --diagnostic-head SHA, preserves all PR gates, holds and cadence, and neither claims a fix
nor replaces the failed batch. Example: add --diagnostics-main "measure timeout cause" --diagnostic-head FULL_SHA
--reviewed "independent reviewer NO weakening at FULL_SHA" 481. This does not close the flake or resume a release.
Owner 11-03: --safety-fix-main permits one independently reviewed, head-pinned core safety fix while main is red.
It requires --reviewed and --safety-head FULL_SHA and preserves the same checks, holds and failed-main evidence.
It fixes a separately established safety defect, without claiming to fix the red CI or close the flake.
Owner 11-03: --mitigation-main admits one independently reviewed measured mitigation, with --mitigation-head FULL_SHA
and --mitigation-evidence recording its observed improvement. It preserves the same checks, holds and failed-main
evidence. The cause remains unresolved; mitigation PR green alone cannot resume a release. The later owner
progress policy permits independently verified full first-attempt descendant-main recovery without closing incidents.
Owner 11-03 fast-track: --reviewed-progress-main with --progress-head admits independently reviewed, owner-approved
exact-head PRs in batches up to five despite the already-observed main failure. All real PR checks, holds and cadence
stay required. A changed completed-main anchor stops this admission until fresh review and requeue. This is an
intentional main-admission policy change, not a fix or authority to release; incidents and failed batches remain.
All red-main exceptions require proven failed completed CI; unavailable or inconclusive main evidence holds core.
Owner 11-07 FIX-FORWARD LANE (bead ox6): add --fix-forward --for "JOB=BEAD[@PR]" [--reviewed R] [--dry-run] N lets one
core fix PR merge while main is red, through the normal train (GitHub's required checks, no --admin, no force-push).
It is admitted only when: PR CI on its current head is fully green (every check SUCCESS/SKIPPED/NEUTRAL incl. the aggregate,
none failed, cancelled, pending or deferred by hz-ci-defer); hz-diff-guard PASS or --reviewed; the PR title is
fix|test|ci (no feat, no "!"); every failing job of the red main run is mapped by --for (JOB = case-insensitive
substring; a bare BEAD covers every job) to a flaky/bug/broken-test bead addressed by this PR or by @PR, an earlier
merged PR (the PR or the bead must name the other); at most one fix-forward merge per red main run; no merge freeze
and no release/* run or unfinished hz-release. The head is pinned (a new push needs requeue). Every use goes to
hz-note. It does not clear the pinned failure: the next full main pass on a descendant lifts the hold, as before.
NEVER ACQUIRED (unacquired.py): each tick also reruns the failed jobs of a red main run, or of a queued PR's CI run, whose
every non-passing job beside the aggregate was never given a hosted runner and executed no step; at most twice per run.
A run with a job queued without a runner past queue_infra_queued_minutes (45) is cancelled once first. Core and
steuermaschine; never a release/* run; each step in the audit log and in `sm queue why`.
Owner-delegated policy 11-07 MAIN-RERUN (research/main-red-policy-2026-11-07.md (iii)+(ii)), MERGES ONLY: `main-rerun
[--dry-run]` (each tick runs it too) reruns the failed jobs of main's latest run once (`gh run rerun --failed`) when that
run is attempt 1, completed red, and EVERY failing job except the aggregate matches by job name an entry of
research/known-failures.toml within its `until` (default `added` + 7 days; past it the entry is not KNOWN); never with
a release/* run, merge freeze or unfinished hz-release; never twice per run; logged with hz-note. A separately reviewed
research/known-main-infra.toml can classify one exact main attempt of a pinned-tool HTTP 504 incident. Manual reruns
require the idle queue lock. If a runner owns it, let the automatic tick act; --dry-run remains read-only. Unknown
failures: no rerun, fix forward. When attempt 2 of that same run is fully green and all attempt-1 failures were KNOWN, the queue
treats main as restored for merges (state `main_restored`, hz-note `restored-by-rerun(KNOWN: bead)`); the pinned
failure stays, and hz-release/hz-train still require a first-attempt full green main run."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from steuermaschine.github.logs import job_log

from . import wire  # moved: siblings are imported relatively, no sys.path entry
from . import combine_notes as hz_combine_notes  # noqa: E402
from . import gh_budget  # noqa: E402
from . import hzlib  # noqa: E402
from . import known_main_infra  # noqa: E402
from . import main_batch  # noqa: E402
from . import main_checkpoint  # noqa: E402
from . import main_lanes  # noqa: E402
from . import release_candidate as rc  # noqa: E402
from . import core_facts  # noqa: E402
from . import core_policy  # noqa: E402
from . import main_plan  # noqa: E402
from . import release_flow  # noqa: E402
from . import unacquired  # noqa: E402
from . import settled  # noqa: E402
from . import beside_lane  # noqa: E402
from ..why_lib import threads as review_threads  # noqa: E402
from . import standstill  # noqa: E402
from . import sonar_main  # noqa: E402
from . import red_alarm  # noqa: E402
from . import closed_rows  # noqa: E402
from . import direct, merge_author  # noqa: E402
from . import held_main  # noqa: E402
from . import main_red, overrides  # noqa: E402
from . import branch_update, main_tip  # noqa: E402
from ... import state as statedir  # the plugin's state paths

BATCH_SECONDS = 300
MAX_CORE_BATCH = 5  # explicit public proof may delegate intermediate runs; a red final run names the batch to bisect
SITE_PATH = re.compile(r"docs/.*|[^/]*\.md|mkdocs\.yml|scripts/(site_[a-z_]+|check_docs)\.py")
SITE_EXCEPT = re.compile(r"(CHANGELOG|README)\.md|docs/.*\.sh")
FIRST = wire.records_dir() / "research" / "queue-first.txt"
DONE = ("merged", "needs work")


def state_path() -> Path:
    return Path(wire.setting("queue_state_file") or statedir.path("queue.json"))


class StateUnreadable(RuntimeError):
    """The queue's state file exists but cannot be read or parsed: never an empty queue."""


_STATE_LOCK = threading.local()  # depth per thread: reentrant in one thread, exclusive between threads and processes


def state_lock_path() -> Path:
    return state_path().with_suffix(".state.lock")


@contextlib.contextmanager
def state_lock():
    """Hold an exclusive flock around one load-change-save of the state file. Every writer (`add`, `drop`, the tick's
    updates) takes it, so two writers never lose an update. Reentrant within this process."""
    if getattr(_STATE_LOCK, "depth", 0):
        _STATE_LOCK.depth += 1
        try:
            yield
        finally:
            _STATE_LOCK.depth -= 1
        return
    state_lock_path().parent.mkdir(parents=True, exist_ok=True)
    with state_lock_path().open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _STATE_LOCK.depth = 1
        try:
            yield
        finally:
            _STATE_LOCK.depth = 0
            fcntl.flock(handle, fcntl.LOCK_UN)


def unreadable(why: str) -> StateUnreadable:
    """Raise the alarm (best effort) and return the error to raise: a broken state file is never read as empty."""
    text = f"queue state {state_path()} is unreadable ({why}); nothing is merged or changed until it is repaired"
    try:
        wire.raise_alarm("queue-state", "ALERT", text)
    except Exception:  # noqa: BLE001 - the refusal below is the loud part; a failed alarm write must not hide it
        pass
    return StateUnreadable(text)


def _read_state() -> dict:
    """The state file as written: empty when there is none, StateUnreadable when it cannot be read as a queue."""
    try:
        text = state_path().read_text()
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise unreadable(f"{type(error).__name__}: {error.strerror or error}") from None
    try:
        data = json.loads(text)
    except ValueError as error:
        raise unreadable(f"not JSON: {error}") from None
    if not isinstance(data, dict) or not isinstance(data.get("items", []), list):
        raise unreadable("not a queue state object")
    return data


def load() -> dict:
    data = _read_state()
    return {"items": data.get("items", []), "last_batch": data.get("last_batch", 0), "blocked": data.get("blocked", ""),
            "batch": data.get("batch", {}), "red_batch": data.get("red_batch", {}), "main_failure": data.get("main_failure", {}), "progress_history": data.get("progress_history", []), "batch_proof": data.get("batch_proof", {}),
            "fix_forward_runs": data.get("fix_forward_runs", {}), "main_reruns": data.get("main_reruns", {}),
            "main_restored": data.get("main_restored", {}), "main_rerun_last": data.get("main_rerun_last", ""),
            **({"pin_hold": data["pin_hold"]} if data.get("pin_hold") else {}),
            **({"main_proof": data["main_proof"]} if data.get("main_proof") else {}),
            **({"main_flaky_alarm": data["main_flaky_alarm"]} if data.get("main_flaky_alarm") else {}),
            # main_tip's record of a main run green on a later attempt (rule 12-02): dropped here before, so every
            # tick and every `sm why` recorded it again (state file rewritten, a queue.log line, the loop woken)
            **({"main_rerun_green": data["main_rerun_green"]} if isinstance(data.get("main_rerun_green"), dict) and data["main_rerun_green"] else {}),
            **({"batch_stop": data["batch_stop"]} if data.get("batch_stop") else {}),  # batch_queue.STOP_STATE: red batches in a row
            # auto_revert's record of the runs it handled: dropped here before, so every tick handled the run again
            **({"auto_reverts": data["auto_reverts"]} if isinstance(data.get("auto_reverts"), dict) and data["auto_reverts"] else {}),  # the tick's main-proof attempt
            **({unacquired.STATE: data[unacquired.STATE]} if data.get(unacquired.STATE) else {}),
            **({held_main.STATE: data[held_main.STATE]} if data.get(held_main.STATE) else {}),
            **({standstill.STATE: data[standstill.STATE]} if data.get(standstill.STATE) else {}),
            **({sonar_main.STATE: data[sonar_main.STATE]} if data.get(sonar_main.STATE) else {}),
            **({branch_update.KEY: data[branch_update.KEY]} if data.get(branch_update.KEY) else {}),  # the one update in flight
            **({branch_update.HISTORY: data[branch_update.HISTORY]} if data.get(branch_update.HISTORY) else {}),
            **({beside_lane.EARLY: data[beside_lane.EARLY]} if data.get(beside_lane.EARLY) else {}),  # who took in main's tip before it was proven
            **({branch_update.LANES_KEY: data[branch_update.LANES_KEY]} if data.get(branch_update.LANES_KEY) else {})}  # the lanes' updates in flight


def save(data: dict) -> None:
    state_path().parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path().with_name(f"{state_path().name}.{os.getpid()}.tmp")  # per process: two writers never share one
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(state_path())


def update(key: str | None = None, **fields) -> None:
    """Change one entry (or the top level when key is None) against the freshest file, so `add` during a tick isn't lost."""
    moved: list[Any] = []
    with state_lock():
        data = load()
        if key is None:
            data.update(fields)
        else:
            for item in data["items"]:
                if item["key"] == key:
                    moved.append((dict(item), item))
                    item.update(fields)
        save(data)
    note_flow(moved)


def note_flow(moved: list[Any]) -> None:
    """The steps of the entries, each (before, after), in the flow record (`flow_lib/queue_steps.py`); a failure is logged, never stops the queue."""
    try:
        import importlib

        # by name, as the ask alarm: what only notes a step is no part of the review digest of every queue writer
        steps = importlib.import_module("steuermaschine_heinzel.native.flow_lib.queue_steps")
        for before, after in moved:
            steps.moved(before, after)
    except Exception as error:  # noqa: BLE001 - a note about a step never stops the step
        log(f"flow record failed: {error!r}")


def log(text: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}"
    with (statedir.path("queue.log")).open("a") as handle:
        handle.write(line + "\n")
    print(line, flush=True)


def lock_path() -> Path:
    return statedir.path("queue.lock")


def acquire_lock(block: bool = True):
    """Hold ~/.cache/hz-queue.lock for the life of the process, so two `run` never overlap. A second runner (launchd while a
    session one lives) waits here until the first exits. Returns the open handle, or None when `block` is false and it is taken."""
    lock_path().parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path().open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
    except OSError:
        handle.close()
        return None
    return handle


TICK_LOCK = "tick-lock"  # second word of the lock file: the loop that holds it takes the tick lock around every tick


def tick_lock_path() -> Path:
    return statedir.path("queue.tick.lock")


def announce_loop(handle: Any) -> None:
    """Write this loop's pid into the lock file it holds. The loop keeps that lock for its whole life, so a command that
    must not overlap a tick (`checkpoint`) could never run beside it; such a command takes the tick lock instead, and
    only when the pid named here is alive: a loop of an older release wrote nothing and takes no tick lock."""
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()} {TICK_LOCK}\n")
    handle.flush()


def loop_takes_tick_lock() -> bool:
    try:
        words = lock_path().read_text().split()
        if len(words) != 2 or words[1] != TICK_LOCK or int(words[0]) <= 1:
            return False
        os.kill(int(words[0]), 0)  # signal 0: only asks whether the process exists
    except (OSError, ValueError):
        return False
    return True


@contextlib.contextmanager
def tick_lock() -> Any:
    """Held by the loop around one tick, and by a command that needs the loop idle for as long as it works."""
    tick_lock_path().parent.mkdir(parents=True, exist_ok=True)
    with tick_lock_path().open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def locked_tick() -> None:
    """One tick of the loop, under the tick lock: it waits while a command holds the loop idle."""
    with tick_lock():
        tick()


def acquire_idle(wait: float) -> tuple[Any, str]:
    """(handle, "") of a lock under which no tick runs, or (None, why). No loop: the loop lock itself, as ever. A running
    loop that announced the tick lock: that lock, taken in the loop's next idle window, at most WAIT seconds from now."""
    if (held := acquire_lock(block=False)) is not None:
        return held, ""
    if not loop_takes_tick_lock():
        return None, ("the running loop takes no tick lock (an sm release before this command could wait, or a hand-run tick): "
                      "let it finish, or run this again once the loop runs the installed release (sm mini loops)")
    tick_lock_path().parent.mkdir(parents=True, exist_ok=True)
    handle = tick_lock_path().open("a+")
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle, ""
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                return None, f"a tick of the loop ran for the whole {int(wait)} seconds; run it again, or raise --wait"
            hzlib.sleep(1.0)


def stuck_or_merged(item: dict, status: str, detail: str) -> None:
    update(item["key"], status=status, detail=detail)
    try:  # the item left the queue: its stall alarm no longer holds
        from . import stall as hz_alarm
        hz_alarm.clear(f"stall:{item['key']}", "queue")
    except Exception:  # noqa: BLE001, S110 - never stop the queue for an alarm file
        pass
    log(f"{item['key']}: {status} {detail}".strip())
    if item.get("noted") != status:
        hzlib.note(f"sm queue: {item['key'] if item['repo'] != hzlib.CORE else '#' + item['key']} {status}" + (f": {detail}" if detail and status != "merged" else ""))
        update(item["key"], noted=status)


def deps_met(item: dict, items: list[dict]) -> bool:
    for dep in item.get("after", []):
        try:
            repo, number, key = hzlib.split_key(dep)
        except ValueError:
            return False
        mine = next((i for i in items if i["key"] == key), None)
        if mine and mine["status"] == "merged":
            continue
        view = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "state", default={}) or {}
        if view.get("state") != "MERGED":
            return False
    return True


def assess(item: dict, merge) -> str:
    """One look at a queued PR: `ready`, `wait`, `behind` (branch_update.BEHIND: another repository's PR with green checks, only behind main),
    or it has been marked merged / needs work. Acts on BEHIND and failures."""
    repo, number = item["repo"], item["pr"]
    info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "state,isDraft,headRefOid,mergeStateStatus,statusCheckRollup", default={}) or {}
    if not info:
        return "wait"
    if info["state"] == "MERGED" and item.get("merge_unknown"):
        return "ready"  # the tick records it as this batch's merge (attribution, bead stamp, merge sha) and clears the alarm
    if info["state"] == "MERGED":
        stuck_or_merged(item, "merged", "")
        return "done"
    if info["state"] == "CLOSED":
        stuck_or_merged(item, "needs work", "closed")
        return "done"
    reviewed_head = item.get("reviewed_head")
    kind = reviewed_exception(item) or ("fix-forward" if item.get("fix_forward") else "")
    if (reviewed_head or kind) and (not reviewed_head or info.get("headRefOid") != reviewed_head):
        stuck_or_merged(item, "needs work", f"{kind or 'reviewed'} head changed; independent review and requeue required")
        return "done"
    if info.get("isDraft"):
        stuck_or_merged(item, "needs work", "draft")
        return "done"
    advisory = hzlib.advisory_checks(repo)
    rollup = [c for c in hzlib.latest_checks(info.get("statusCheckRollup", [])) if not hzlib.non_blocking(c.get("name"), advisory)]
    if not merge.settled(rollup) or hzlib.missing_required(advisory, info.get("statusCheckRollup", [])):
        record_wait(item, "wait", info, rollup, advisory)
        return "wait"
    bad = [c for c in rollup if c.get("conclusion") in merge.FAILED]
    if bad and unacquired.holds(SimpleNamespace(**globals()), item, bad):
        record_wait(item, "wait", info, rollup, advisory)
        return "wait"
    if bad:
        runs = hzlib.failed_runs(rollup)
        tests = list(dict.fromkeys(t for r in runs for t in hzlib.failing_tests(repo, r)))
        detail = "checks " + ", ".join(c.get("name") or "?" for c in bad) + (f"; tests {', '.join(tests)}" if tests else "; no failing test found in the log")
        stuck_or_merged(item, "needs work", detail)
        return "done"
    if item.get("reviewed_progress_main") and not any(c.get("name") == aggregate() and c.get("conclusion") == "SUCCESS" and c.get("status") == "COMPLETED" for c in rollup):
        return "wait"
    status = info.get("mergeStateStatus")
    if status == "BEHIND" and repo != hzlib.CORE:  # never GitHub's update-branch: its merge commit subject is not ours (L3, 0.9.59)
        word = next((w for w, r in hzlib.queue_repos().items() if w and r.lower() == repo.lower()), repo)
        reason = f"behind main with green checks: the queue runs `sm pr update {number}" + (f" --repo {word}" if word else "") + "`; it queues the new head again"
        if item.get("wait_reason") != reason:
            log(f"{item['key']}: {reason}")
            update(item["key"], wait_reason=reason, waiting_since=item.get("waiting_since") or int(time.time()))
        return branch_update.BEHIND
    if status == "DIRTY":
        stuck_or_merged(item, "needs work", "merge conflicts")
        return "done"
    verdict = "ready" if status in ("CLEAN", "UNSTABLE") or (repo == hzlib.CORE and status == "BEHIND") else "wait"
    record_wait(item, verdict, info, rollup, advisory)
    return verdict


def recheck_needs_work(items: list[dict], merge, rerun: bool = False) -> None:
    """A needs-work row whose pinned head is unchanged goes back to queued once its checks are green: a gate judged again
    at the same head (`sm ci merge-gate rejudge` after a reviewed Sonar closure; RCA 2026-11-13, #803) needs no new review.
    With RERUN (the live tick) also while the failed checks run again at that head and none is red: a rerun keeps the
    entry with its flags (#1149, 2026-12-09, `--fixes-main`, had to be queued again after its CI was rerun). The train
    reads only reviewed pins. Only rows marked for failing checks; a closed, draft, moved or still red PR stays as it is."""
    for item in items:
        pin = item.get("reviewed_head") or (item.get("guarded_head") if rerun else "")
        if item.get("status") != "needs work" or not pin or not str(item.get("detail") or "").startswith("checks "):
            continue
        info = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "state,isDraft,headRefOid,statusCheckRollup", default={}) or {}
        if info.get("state") != "OPEN" or info.get("isDraft") or info.get("headRefOid") != pin:
            continue
        advisory = hzlib.advisory_checks(item["repo"])
        rollup = [c for c in hzlib.latest_checks(info.get("statusCheckRollup", [])) if not hzlib.non_blocking(c.get("name"), advisory)]
        if not rollup or any(c.get("conclusion") in merge.FAILED for c in rollup):
            continue
        green = merge.settled(rollup)
        if not green and not rerun:
            continue
        fields = {"status": "queued", "detail": "", "noted": None}
        update(item["key"], **fields)
        item.update(fields)
        log(f"{item['key']}: requeued: checks " + ("green again" if green else "run again") + f" at the pinned head {pin[:8]}")


def open_threads(item: dict[str, Any], state: str | None, rollup: list[dict[str, Any]], required: Any, everything: list[dict[str, Any]]) -> list[review_threads.Thread]:
    """The unresolved review threads of a PR that GitHub holds although every check is there and green; [] otherwise. #1484
    stood for hours as "checks not settled" while one CodeQL thread held it (23 December 2026)."""
    from . import stall

    if (state != "BLOCKED" or not stall.green(rollup) or any(stall.check_result(c) == "PENDING" for c in everything)
            or stall.required_missing(required, everything) or stall.required_not_green(required, everything)):
        return []
    owner, _, name = str(item["repo"]).partition("/")
    return review_threads.parse(hzlib.ghj("api", "graphql", "-f", f"query={review_threads.QUERY}", "-F", f"owner={owner}", "-F", f"repo={name}",
                                          "-F", f"number={item['pr']}", default=None))


def record_wait(item: dict, verdict: str, info: dict, rollup: list, advisory: object, now: float | None = None) -> None:
    """Keep `ready_since` / `waiting_since` and the real reason on the item, name it in the log, and raise the stall
    alarm when GitHub holds a PR whose checks are all green (RCA 2026-11-12: #790 sat BLOCKED for three hours).
    Bookkeeping only: a failure here never changes what the tick does."""
    try:
        from . import stall as hz_alarm
        now = time.time() if now is None else now
        key, state = item["key"], info.get("mergeStateStatus")
        if verdict == "ready":
            reason, fields = "", {"ready_since": item.get("ready_since") or int(now), "waiting_since": None, "wait_reason": ""}
            since = fields["ready_since"]
        else:
            since = item.get("waiting_since") or int(now)
            required = hzlib.required_names(advisory)  # the ruleset's, at this tick
            everything = hzlib.latest_checks(info.get("statusCheckRollup", []))
            green_at = hz_alarm.green_since(rollup) or since
            if threads := open_threads(item, state, rollup, required, everything):  # nothing else is left, and nobody else says so: at once
                reason = review_threads.held(threads)
                stalled = hz_alarm.alarm("ALERT", f"stall:{key}", f"STALL {key if not key.isdigit() else f'#{key}'} {reason}")
            else:
                reason = hz_alarm.wait_reason(state, rollup, required, green_at, now, everything)
                stalled = hz_alarm.stall_alarm(key, state, rollup, required, green_at, now, everything=everything) if reason else None
            unsaid = state == "UNKNOWN"  # after each merge GitHub computes this anew for a while: what was said before still stands
            if unsaid and review_threads.HOLD in str(item.get("wait_reason") or ""):
                reason = str(item["wait_reason"])
            reason = reason or hz_alarm.pending_reason(state, rollup)
            fields = {"waiting_since": since, "ready_since": None, "wait_reason": reason}
            if stalled:
                hz_alarm.process([stalled], "queue", now, complete=False)
            elif not unsaid:
                hz_alarm.clear(f"stall:{key}", "queue")
            if reason != item.get("wait_reason") or reason.startswith("BLOCKED"):
                log(f"{key}: not ready: {reason}")
        if verdict == "ready":
            hz_alarm.clear(f"stall:{key}", "queue")
        if any(item.get(name) != value for name, value in fields.items()):
            update(key, **fields)
            item.update(fields)
    except Exception as error:  # noqa: BLE001 - diagnosis must not stop a merge
        log(f"{item.get('key')}: wait bookkeeping failed: {error!r}")


def valid_main_run(row) -> bool:
    statuses = {"completed", "queued", "in_progress", "waiting", "requested", "pending"}
    conclusions = {"success", "failure", "timed_out", "cancelled", "action_required", "stale", "neutral", "skipped", "startup_failure"}
    return (isinstance(row, dict) and isinstance(row.get("status"), str) and row["status"] in statuses
            and type(row.get("databaseId")) is int and row["databaseId"] > 0
            and isinstance(row.get("headSha"), str) and bool(re.fullmatch(r"[0-9a-f]{40}", row["headSha"]))
            and (row["status"] != "completed" or (isinstance(row.get("conclusion"), str) and row["conclusion"] in conclusions)))


def superseded_by_pending(runs, found, done) -> bool:
    """A cancelled main run is superseded when a newer run is still pending and an older completed run exists to judge.

    Pending runs never clear a red pin (see main_state); this only stops a cancelled run from making evidence unknown.
    """
    newer = runs[: runs.index(found)] if found in runs else []
    return any(r.get("status") != "completed" for r in newer) and len(done) > 1


def full_dispatch_template_timeout(policy: core_policy.Policy, jobs: list[dict[str, Any]], aggregate_job: dict[str, Any],
                                   run: int, sha: str) -> bool:
    """Prove the full dispatch inventory and its aggregate's exact template cancellation verdict."""
    from . import main_capacity, main_checkpoint

    template = "Plugin template"
    source = "Release candidate source"
    try:
        expected = policy.expected_jobs("workflow_dispatch")
        if any(expected.get(name) != "success" for name in (template, policy.aggregate, source)):
            return False
        ordinary = rc.quarantine_lane(jobs, run, sha, policy)
        if len(ordinary) == len(jobs):
            return False
        # The inventory is shared with release dispatches, where the source artifact job is required.
        expected.update({template: "cancelled", policy.aggregate: "failure", source: "skipped"})
        if {job["name"]: job["conclusion"] for job in ordinary} != expected:
            return False
        workflow = rc.source_bytes(main_checkpoint.get, policy.workflow, sha, (policy.workflow,)).decode()
        body = main_capacity.workflow_jobs(workflow).get("template", "")
        lines = body.splitlines()
        for line in ("    name: Plugin template", "    runs-on: ubuntu-24.04", "    timeout-minutes: 10"):
            if line not in lines:
                return False
        _, separator, steps_text = body.partition("\n    steps:\n")
        steps = re.split(r"^      - ", steps_text, flags=re.MULTILINE)[1:]
        if not separator or sum(step.strip() == "run: make template-test AUDIT=1" for step in steps) != 1:
            return False
        dependency = main_capacity.dependency_check(main_checkpoint.get, policy, sha, workflow=workflow)
        label = dependency.names.get("template")
        if label is None or not label.fullmatch(template):
            return False
        main_capacity.check_aggregate(aggregate_job, dependency, {template}, main_capacity.read_aggregate_log)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return False
    return True


def latest_required_timeout(runs: list[dict]) -> dict:
    """Read exact first-attempt evidence for a started required job's provider timeout.

    Cancellation alone is inconclusive. This narrow required-job shape is red evidence,
    never a green result, a rerun authorization or a replacement for the historical pin.
    A push or scheduled run's job other than the secret scan counts only with the provider's exact timeout annotations, a run time of
    at least the stated limit, and an aggregate log naming exactly one required job ended cancelled (bead vzuep). The
    macOS-lane run the push run dispatches is no evidence for it either way.
    """
    if not runs or not valid_main_run(runs[0]):
        return {}
    found = runs[0]
    run_id, sha = found["databaseId"], found["headSha"]
    if (found["status"], found.get("conclusion")) != ("completed", "cancelled") or str(run_id) in deferred_runs():
        return {}
    prefix = f"repos/{hzlib.CORE}"
    tip = hzlib.ghj("api", f"{prefix}/git/ref/heads/main", default=None)
    run = hzlib.ghj("api", f"{prefix}/actions/runs/{run_id}", default=None)
    if (not isinstance(tip, dict) or tip.get("ref") != "refs/heads/main"
            or tip.get("object") != {"sha": sha, "type": "commit", "url": f"https://api.github.com/{prefix}/git/commits/{sha}"}
            or not isinstance(run, dict)
            or type(run.get("id")) is not int or type(run.get("run_attempt")) is not int
            or (run.get("id"), run.get("head_sha"), run.get("head_branch"),
                run.get("run_attempt"), run.get("status"), run.get("conclusion"))
            != (run_id, sha, "main", 1, "completed", "cancelled")
            or not isinstance(run.get("repository"), dict) or run["repository"].get("full_name") != hzlib.CORE
            or not isinstance(run.get("head_repository"), dict) or run["head_repository"].get("full_name") != hzlib.CORE
            or type(run.get("check_suite_id")) is not int or run["check_suite_id"] <= 0):
        return {}
    event = run.get("event")
    dispatch = event == "workflow_dispatch"
    # a scheduled run of main's tip is judged like its push run (bead vzuep: 49842211973 at 4584dfd3 timed out the same job)
    if event not in ("push", "schedule") and not (dispatch and run.get("display_title") == f"CI {sha}"):
        return {}
    policy = core_facts.safe(sha)
    if policy is None or run.get("path") != policy.workflow:
        return {}
    jobs = attempt_jobs(run_id, 1)
    if (not jobs or any(type(j.get("id")) is not int or j["id"] <= 0
                   or type(j.get("run_id")) is not int or type(j.get("run_attempt")) is not int
                   or not isinstance(j.get("conclusion"), str)
                   or (j.get("run_id"), j.get("run_attempt"), j.get("head_sha"), j.get("status"))
                   != (run_id, 1, sha, "completed") for j in jobs)
            or len({j["id"] for j in jobs}) != len(jobs) or len({j["name"] for j in jobs}) != len(jobs)):
        return {}
    bad = {j["name"]: j for j in jobs if j.get("conclusion") not in {"success", "skipped", "neutral"}}
    name, minutes = ("Plugin template", 10) if dispatch else ("Secret scan", 3)
    others = sorted(set(bad) - {policy.aggregate})
    if not dispatch and len(others) == 1 and others[0] != name:
        # bead vzuep (4584dfd3, 2026-12-16): another job of the push run hit its own job timeout (GitHub reports it
        # "cancelled"). Read the proposed limit from the provider, then verify it and the exact aggregate dependency
        # against the workflow at the commit. Zero here marks this general push proof.
        name, minutes = others[0], 0
    if set(bad) != {name, policy.aggregate} or bad[policy.aggregate].get("conclusion") != "failure":
        return {}
    job = bad[name]
    aggregate_job = bad[policy.aggregate]
    if (job.get("conclusion") != "cancelled" or type(job.get("runner_id")) is not int or job["runner_id"] <= 0
            or not isinstance(job.get("runner_name"), str) or not job["runner_name"].startswith("GitHub Actions ")
            or job.get("runner_group_name") != "GitHub Actions"
            or job.get("check_run_url") != f"https://api.github.com/{prefix}/check-runs/{job['id']}"
            or (dispatch and job.get("labels") != ["ubuntu-24.04"])):
        return {}
    try:
        started = datetime.fromisoformat(job["started_at"])
        completed = datetime.fromisoformat(job["completed_at"])
        steps = job["steps"]
        if (not isinstance(steps, list) or not steps or not started.tzinfo or not completed.tzinfo
                or (completed - started).total_seconds() < minutes * 60
                or not all(isinstance(s, dict) and s.get("status") == "completed"
                           and s.get("conclusion") in ("success", "skipped", "cancelled") for s in steps)
                or not any(s.get("conclusion") == "cancelled"
                           and (not dispatch or s.get("name") == "Run make template-test AUDIT=1")
                           and started <= datetime.fromisoformat(s["started_at"])
                           < datetime.fromisoformat(s["completed_at"]) <= completed for s in steps)):
            return {}
        if dispatch and [step.get("name") for step in steps if step.get("conclusion") == "cancelled"] != ["Run make template-test AUDIT=1"]:
            return {}
        elapsed = (completed - started).total_seconds()
    except (KeyError, TypeError, ValueError):
        return {}
    check = hzlib.ghj("api", f"{prefix}/check-runs/{job['id']}", default=None)
    if (not isinstance(check, dict)
            or (check.get("id"), check.get("name"), check.get("head_sha"), check.get("status"), check.get("conclusion"))
            != (job["id"], name, sha, "completed", "cancelled")
            or not isinstance(check.get("app"), dict) or check["app"].get("id") != 15368
            or check["app"].get("slug") != "github-actions"
            or not isinstance(check.get("check_suite"), dict) or check["check_suite"].get("id") != run["check_suite_id"]
            or not isinstance(check.get("output"), dict) or check["output"].get("annotations_count") != 2):
        return {}
    annotations = hzlib.ghj("api", f"{prefix}/check-runs/{job['id']}/annotations?per_page=100", default=None)
    if (not isinstance(annotations, list) or len(annotations) != 2
            or not all(isinstance(a, dict) and a.get("annotation_level") == "failure" and a.get("path") == ".github"
                       and a.get("blob_href") == f"https://github.com/{hzlib.CORE}/blob/{sha}/.github"
                       and a.get("title") == "" and isinstance(a.get("message"), str) for a in annotations)
            or not (limit := provider_timeout(annotations, minutes)) or elapsed < limit * 60):
        return {}
    if dispatch:
        if (not full_dispatch_template_timeout(policy, jobs, aggregate_job, run_id, sha)
                or hzlib.ghj("api", f"{prefix}/git/ref/heads/main", default=None) != tip):
            return {}
    elif minutes == 0:
        if (not reviewed_push_timeout(policy, sha, name, limit, aggregate_job)
                or hzlib.ghj("api", f"{prefix}/git/ref/heads/main", default=None) != tip):
            return {}
    else:
        steps = aggregate_job.get("steps")
        if (not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps)
                or not any(s.get("name") == "Fail if any required job failed" and s.get("conclusion") == "failure" for s in steps)):
            return {}
    proof = {"run": run_id, "sha": sha, "jobs": [name]}
    if minutes == 0:
        proof["timeout"] = {"job_id": job["id"], "limit_minutes": limit, "elapsed_seconds": int(elapsed)}
    return proof


REQUIRED_CANCELLED = re.compile(r"##\[error\]Required job ([a-z][a-z0-9_-]*) ended with cancelled")


def cancelled_dependency(job: dict[str, Any]) -> str:
    """The aggregate failed by its one required-jobs step only, and its log names exactly one required job, ended with
    cancelled, then the exit: the timed-out job was required, and nothing else failed. Unreadable: empty."""
    from . import main_capacity

    steps = job.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        return ""
    failed = [s for s in steps if s.get("conclusion") not in ("success", "skipped")]
    if (len(failed) != 1 or not str(failed[0].get("name") or "").startswith("Fail if any required job failed")
            or failed[0].get("conclusion") != "failure" or type(job.get("id")) is not int):
        return ""
    try:
        raw = main_capacity.read_aggregate_log(job["id"])
        text = raw.decode() if isinstance(raw, bytes) and 0 < len(raw) <= main_capacity.MAX_LOG_BYTES else ""
    except (ValueError, OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return ""
    lines = [main_capacity.TIMESTAMP.sub("", line, count=1) for line in text.splitlines() if main_capacity.TIMESTAMP.match(line)]
    errors = [line for line in lines if line.startswith("##[error]")]
    if len(errors) == 2 and errors[1] == main_capacity.EXIT and (match := REQUIRED_CANCELLED.fullmatch(errors[0])):
        return match[1]
    return ""


def reviewed_push_timeout(policy: core_policy.Policy, sha: str, name: str, limit: int, aggregate: dict[str, Any]) -> bool:
    """Bind the log's required job key, its displayed matrix cell and its timeout to the workflow at SHA."""
    from . import main_capacity, main_checkpoint

    key = cancelled_dependency(aggregate)
    if not key:
        return False
    try:
        workflow = rc.source_bytes(main_checkpoint.get, policy.workflow, sha, (policy.workflow,)).decode()
        blocks = main_capacity.workflow_jobs(workflow)
        _, names = main_capacity.dependency_layout(blocks, policy.aggregate)
        if [k for k, label in names.items() if label.fullmatch(name)] != [key]:
            return False
        return workflow_minutes(blocks[key], name) == limit
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return False


def workflow_minutes(body: str, name: str) -> int:
    """Read one literal job timeout, or the two limits selected by contains(matrix.os, ...)."""
    values = re.findall(r"^    timeout-minutes: ([^#\n]+)", body, re.MULTILINE)
    if len(values) != 1:
        return 0
    value = values[0].strip()
    if re.fullmatch(r"[1-9][0-9]{0,3}", value):
        return int(value)
    condition = re.fullmatch(r"\$\{\{ contains\(matrix\.os, '([a-zA-Z0-9_-]+)'\) && ([1-9][0-9]{0,3}) \|\| ([1-9][0-9]{0,3}) \}\}", value)
    labels = re.findall(r"^    name: ([^#\n]+)", body, re.MULTILINE)
    if not condition or len(labels) != 1:
        return 0
    # Match the label's matrix fields to GitHub's displayed cell, retaining the OS for the conditional.
    parts = re.split(r"(\$\{\{ matrix\.[a-z_]+ \}\})", labels[0].strip())
    if parts.count("${{ matrix.os }}") != 1:
        return 0
    pattern = "".join(r"(?P<os>[\w.-]+)" if part == "${{ matrix.os }}" else
                      r"[\w.-]+" if part.startswith("${{ matrix.") else re.escape(part) for part in parts)
    cell = re.fullmatch(pattern, name)
    if not cell:
        return 0
    return int(condition[2] if condition[1].lower() in cell["os"].lower() else condition[3])


TIMEOUT_TEXT = re.compile(r"The job has exceeded the maximum execution time of ([1-9][0-9]{0,3})m0s")


def provider_timeout(annotations: list[dict], minutes: int) -> int:
    """The job limit in minutes the two provider annotations of a timed-out job state, exactly: MINUTES when it is known
    (> 0), else read from the message; 0 when the annotations are not exactly that pair."""
    messages = {a.get("message") for a in annotations}
    found = [int(m.group(1)) for text in messages if isinstance(text, str) and (m := TIMEOUT_TEXT.fullmatch(text))]
    if len(found) != 1 or messages != {f"The job has exceeded the maximum execution time of {found[0]}m0s", "The operation was canceled."}:
        return 0
    return found[0] if minutes in (0, found[0]) else 0


class MergeTier:
    """hzlib.merge_tier(), read at most once and only when a rule needs it."""

    def __init__(self) -> None:
        self.found: bool | None = None

    def __call__(self) -> bool:
        if self.found is None:
            self.found = hzlib.merge_tier()
        return self.found


def main_state() -> str:
    """Main's state from main's current tip first (main_tip, owner 2026-12-13): the newest completed run on the tip that
    ran the required cells decides; green there clears an older pinned failure, a failure there is the pin. Without
    evidence on the tip the history below is read, and it can only hold: never green (fail closed)."""
    return main_tip.state(SimpleNamespace(**globals()))


def history_state() -> str:
    """Green, proven red, or unknown from completed main runs; unavailable evidence never authorizes an exception.

    Keep the latest completed run and the prior batch's completed runs in scope: a newer green diagnostic run
    must not hide that batch's failure. Persist proven failure evidence beyond the ten-run window; only a
    successfully merged --fixes-main PR followed by its successful main CI can supersede it. Pending runs,
    diagnostic, safety-fix or mitigation merges and reruns of the failed commit do not clear the pin.
    """
    runs = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "10", "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event")
    runs = hzlib.resolve_main_runs(runs)
    if not isinstance(runs, list) or not runs:
        return "unknown"
    runs, lane_runs = main_lanes.split_runs(runs)  # push runs judge main as ever; the macOS lane is read beside them
    if any(row.get("batch_unknown") for row in runs) or not all(valid_main_run(row) for row in [*runs, *lane_runs]):
        return "unknown"
    done = [r for r in runs if r.get("status") == "completed"]
    lane_done = [r for r in lane_runs if r.get("status") == "completed"]
    if not done:
        return "unknown"
    shas = load().get("batch", {}).get("shas", [])
    mine = [r for r in done if shas and any((r.get("headSha") or "").startswith(s)
            or any(member[1].startswith(s) for member in r.get("batch", {}).get("prs", [])) for s in shas)]
    result, failure = "green", None
    tier = MergeTier()  # Core ADR 0149: a replaced main run is not red, and a green rerun repairs a red one
    for run in dict.fromkeys([done[0]["databaseId"]] + [r["databaseId"] for r in mine] + [r["databaseId"] for r in lane_done[:1]]):
        found = next(r for r in [*done, *lane_done] if r["databaseId"] == run)
        if found.get("conclusion") == "success":
            continue
        if found.get("conclusion") == "failure" and hzlib.only_never_started_macos_jobs_failed(hzlib.CORE, run):
            continue
        if found.get("conclusion") in {"failure", "timed_out", "startup_failure"}:
            result, failure = "red", failure or found
        elif found.get("conclusion") == "cancelled" and found in runs and runs.index(found) > 0 and tier():
            continue  # merge tier: one concurrency group for main pushes; a newer push replaced this run, which covers it
        elif found.get("conclusion") == "cancelled" and (any(
            r.get("conclusion") == "success" for r in done[: done.index(found)]
        ) or superseded_by_pending(runs, found, done)):
            continue  # cancelled by a newer push (cancel-in-progress); a newer green or still-pending run covers its commits
        elif found is runs[0] and (timeout := latest_required_timeout(runs)):
            main_tip.describe_timeout(timeout)
            result = "red"  # retain the literal cancelled run and the existing pin unchanged
        elif found is runs[0] and (push := cancelled_schedule_red_push(runs)):
            result, failure = "red", push
        else:
            return "unknown"  # cancelled, skipped or undecided is not proof that tests failed
    pinned = load().get("main_failure", {})
    if load().get("red_batch") and not pinned and result != "red":
        return "unknown"  # legacy red attribution without retained evidence cannot be erased by newer green runs
    fixes = pinned.get("fixed_by", []) if isinstance(pinned, dict) else []
    if pinned:
        if (not valid_main_run(pinned) or pinned["status"] != "completed"
                or pinned["conclusion"] not in {"failure", "timed_out", "startup_failure"}
                or not isinstance(fixes, list) or not all(isinstance(s, str) and re.fullmatch(r"[0-9a-f]{8,40}", s) for s in fixes)):
            return "unknown"
        repaired = not pinned.get("cancelled_schedule") and any(r["databaseId"] == pinned["databaseId"] and r["conclusion"] == "success" for r in done) and tier()
        if pinned.get("cancelled_schedule"):
            if not any(r["conclusion"] == "success" and r.get("event") == "push" and r.get("attempt") == 1
                       and not r.get("batch") and r["headSha"] in fixes for r in done):
                result = "red"
        elif main_lanes.is_macos_lane(pinned):  # a macOS-lane failure is cleared only by a newer green lane run
            if not (lane_done and lane_done[0]["conclusion"] == "success" and lane_done[0]["databaseId"] > pinned["databaseId"]):
                result = "red"
        elif not repaired and not any(r["conclusion"] == "success" and any(r["headSha"].startswith(s) or any(member[1].startswith(s) for member in r.get("batch", {}).get("prs", [])) for s in fixes) for r in done):
            result = "red"
    if failure:
        replace_pin = not pinned or (fixes and (failure["databaseId"], failure["headSha"]) != (pinned["databaseId"], pinned["headSha"]))
        pin = failure if replace_pin else pinned
        evidence = failure.get("cancelled_schedule")
        recovery = evidence or pinned.get("cancelled_schedule")
        if recovery:
            pin = {**pin, "cancelled_schedule": recovery}
        if pin != pinned:
            update(main_failure=pin)  # source evidence, never a receipt written by hand
    elif result == "green" and pinned:
        update(main_failure={}, red_batch={})  # successful main CI at the actual fix's squash commit
    return result


def main_is_green() -> bool:
    return main_state() == "green"


def attempt_jobs(run_id: int, attempt: int) -> list[dict] | None:
    """Every job of one attempt of a core main run, or None when the listing is incomplete or malformed."""
    payload = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", default=None)
    if not isinstance(payload, dict) or type(payload.get("total_count")) is not int:
        return None
    jobs = payload.get("jobs")
    if not isinstance(jobs, list) or not jobs or payload["total_count"] != len(jobs):
        return None
    if any(not isinstance(j, dict) or not isinstance(j.get("name"), str) or not j["name"] for j in jobs):
        return None
    return jobs


def direct_main_attempt(row: dict, workflow: str) -> list[dict] | None:
    """Read the current attempt and bind every listed job to the exact main workflow run."""
    run_id, attempt, sha = row["databaseId"], row.get("attempt"), row["headSha"]
    if type(attempt) is not int or attempt < 1:
        return None
    run = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{run_id}", default=None)
    if (not isinstance(run, dict) or type(run.get("id")) is not int or type(run.get("run_attempt")) is not int
            or (run.get("id"), run.get("run_attempt"), run.get("head_sha"), run.get("head_branch"), run.get("path"),
                run.get("event"), run.get("status"), run.get("conclusion"))
            != (run_id, attempt, sha, "main", workflow, row["event"], "completed", row["conclusion"])
            or any(not isinstance(run.get(key), dict) or run[key].get("full_name") != hzlib.CORE
                   for key in ("repository", "head_repository"))):
        return None
    jobs = attempt_jobs(run_id, attempt)
    if (not jobs or any(type(job.get("id")) is not int or job["id"] < 1
                        or type(job.get("run_id")) is not int or type(job.get("run_attempt")) is not int
                        or (job.get("run_id"), job.get("run_attempt"), job.get("head_sha"), job.get("status"))
                        != (run_id, attempt, sha, "completed")
                        or not isinstance(job.get("conclusion"), str)
                        or job["conclusion"] not in {"success", "skipped", "neutral", "failure", "cancelled"}
                        for job in jobs)
            or len({job["id"] for job in jobs}) != len(jobs)):
        return None
    return jobs


def cancelled_schedule_red_push(runs: list[dict]) -> dict:
    """Exact failed main push evidence hidden by a later, inconclusive scheduled run."""
    if len(runs) < 2:
        return {}
    schedule, push = runs[:2]
    if (schedule.get("event"), schedule["status"], schedule["conclusion"]) != ("schedule", "completed", "cancelled"):
        return {}
    if (push.get("event"), push["status"], push["conclusion"]) != ("push", "completed", "failure"):
        return {}
    sha = push["headSha"]
    if schedule["databaseId"] <= push["databaseId"] or schedule["headSha"] != sha:
        return {}
    prefix = f"repos/{hzlib.CORE}"
    tip = hzlib.ghj("api", f"{prefix}/git/ref/heads/main", default=None)
    if (not isinstance(tip, dict) or tip.get("ref") != "refs/heads/main"
            or tip.get("object") != {"sha": sha, "type": "commit", "url": f"https://api.github.com/{prefix}/git/commits/{sha}"}):
        return {}
    policy = core_facts.at_main()
    push_jobs = direct_main_attempt(push, policy.workflow)
    schedule_jobs = direct_main_attempt(schedule, policy.workflow) if push_jobs else None
    if not push_jobs or not schedule_jobs:
        return {}
    failed = {job["name"] for job in push_jobs if job["conclusion"] == "failure"}
    scheduled_failures = {job["name"] for job in schedule_jobs if job["conclusion"] == "failure"}
    if (policy.aggregate not in failed or len(failed) < 2 or scheduled_failures - {policy.aggregate}
            or not any(job["conclusion"] == "cancelled" for job in schedule_jobs)):
        return {}
    return {**push, "cancelled_schedule": {"push_run": push["databaseId"], "push_attempt": push["attempt"],
             "head": sha, "schedule_run": schedule["databaseId"], "schedule_attempt": schedule["attempt"]}}


def aggregate() -> str:
    """The aggregate job of Core's CI, from Core's release policy at main (CandidateError when unreadable)."""
    return core_facts.at_main().aggregate


def ci_workflow() -> str:
    """The file name of Core's CI workflow, from its release policy at main, for `gh run list --workflow`."""
    return core_facts.at_main().workflow_file


def reviewed_policy(sha: str):
    """Core's reviewed release policy at main commit `sha` (core_policy), or None when it is absent or garbled."""
    from . import core_policy

    def read(path: str):
        value = hzlib.ghj("api", f"repos/{hzlib.CORE}/{path}", default=None)
        rc.require(value is not None, f"{path} unreadable")
        return value

    try:
        return core_policy.at_commit_api(read, sha)
    except rc.CandidateError:
        return None


def full_pass(jobs: list[dict] | None, sha: str) -> bool:
    """Every job completed green and the full matrix succeeded: the aggregate and every Test cell Core's reviewed
    release policy at `sha` names. No policy at that commit: not a full pass (fail closed)."""
    if not jobs or any(j.get("status") != "completed" or j.get("conclusion") not in ("success", "skipped", "neutral") for j in jobs):
        return False
    policy = reviewed_policy(sha)
    if policy is None:
        return False
    names = {j["name"] for j in jobs if j.get("conclusion") == "success"}
    # a split main's push run dispatches the macOS lane: its macOS cells run there (main_lanes), never here
    return main_lanes.required_names(jobs, {policy.aggregate, *policy.test_jobs}).issubset(names)


def later_main_passes() -> bool:
    """Permit progress after a full CI pass on a descendant commit, on any attempt of a push run or of a dispatched full
    run (a rerun counts); retain incident evidence. The latest completed run must be green, so a red main stays held."""
    return not later_main_gap()


def later_main_gap() -> str:
    """'' when `later_main_passes` holds, else what is missing for the pinned failure to stop holding merges."""
    pinned = load().get("main_failure", {})
    if not pinned:
        return "no main failure is pinned"
    runs = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "10", "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event")
    runs = hzlib.resolve_main_runs(runs, restoration_read=True)
    if not isinstance(runs, list) or not runs:
        return "main's CI runs cannot be read"
    observations = runs
    runs, lane_runs = main_lanes.split_runs(runs)
    if any(r.get("batch_unknown") for r in runs) or not all(valid_main_run(r) for r in [*runs, *lane_runs]):
        return "a main CI run is malformed or its batch is unknown"
    if main_lanes.is_macos_lane(pinned):  # a macOS-lane incident: only a first-attempt full lane pass at a descendant repairs it
        return "" if lane_repairs(pinned, [r for r in lane_runs if r["status"] == "completed"]) else (
            "the pinned failure is a macOS-lane run: its newest completed lane run is not a first-attempt, all-green pass on a descendant")
    done = [r for r in runs if r["status"] == "completed"]
    if not done or not runs:
        return "no completed main CI run"
    latest = f"main's latest completed CI run {done[0]['databaseId']} at {done[0]['headSha'][:8]}"
    if done[0]["conclusion"] != "success":
        return f"{latest} is {done[0]['conclusion']}, not success"
    if done[0]["headSha"] == pinned.get("headSha"):
        return f"{latest} is on the pinned commit, not a descendant"
    if done[0].get("event") == "schedule" and done[0].get("attempt") != 1:
        from . import main_restoration

        return "" if main_restoration.after_capacity_rerun(pinned, done[0], observations, attempt_jobs, compare_status) else (
            f"{latest} is a rerun scheduled run without the capacity-rerun proof")
    missing = full_recovery_gap(pinned, done[0], lane_runs)
    if not missing:
        return ""
    # CI intentionally skips the product matrix on documentation-only main pushes. The immediately
    # preceding commit still has to prove recovery; a different or unreadable history cannot cover it.
    for child, parent in zip(done, done[1:]):
        if not docs_recovery_wire(child, parent):
            break
        if first_full_recovery(pinned, parent, lane_runs):
            tip = done[0]["headSha"]
            ref = hzlib.ghj("api", f"repos/{hzlib.CORE}/git/ref/heads/main", default=None)
            if not isinstance(ref, dict) or ref.get("ref") != "refs/heads/main" or not isinstance(ref.get("object"), dict):
                break
            if ref["object"].get("type") != "commit" or ref["object"].get("sha") != tip:
                break
            if docs_lane_proof(parent, done[0], lane_runs):
                return ""
            break
    return f"{latest} {missing}"


FULL_EVENTS = ("push", "workflow_dispatch")  # a rerun counts for these: the run list names the attempt that is judged


def first_full_recovery(pinned: dict, row: dict, lane_runs: list[dict]) -> bool:
    """ROW is a full green main run strictly ahead of the pin: its first attempt, or the latest attempt of a push run
    or of a dispatched full run (never the macOS lane, which `split_runs` keeps apart)."""
    return not full_recovery_gap(pinned, row, lane_runs)


def full_recovery_gap(pinned: dict[str, Any], row: dict[str, Any], lane_runs: list[dict[str, Any]]) -> str:
    """'' when `first_full_recovery` holds for ROW, else the one thing that is missing (it continues "run N at SHA ...")."""
    if row["conclusion"] != "success" or row["headSha"] == pinned.get("headSha"):
        return "is not a green run on another commit than the pin"
    run = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{row['databaseId']}", default={}) or {}
    if not isinstance(run, dict) or type(run.get("run_attempt")) is not int or run.get("status") != "completed" or run.get("head_sha") != row["headSha"] or run.get("conclusion") != "success":
        return "cannot be read as a completed green run of that commit"
    attempt = run["run_attempt"]
    if attempt != 1 and not (attempt > 1 and row.get("event") in FULL_EVENTS and row.get("attempt") == attempt):
        # a rerun counts only as the latest attempt of a push or dispatched run, the one the run list names
        return f"passed on attempt {attempt} of a {row.get('event') or 'run of unknown event'}: only the latest attempt of a push or dispatched full run counts"
    jobs = attempt_jobs(row["databaseId"], attempt)
    if not full_pass(jobs, row["headSha"]):
        return "is not a full pass: a job is not green, or the aggregate or a Test cell of Core's release policy at that commit is missing"
    if main_lanes.is_split_push(jobs):
        if not main_lanes.macos_proof(row["headSha"], lane_runs, compare_status):
            return "proves Linux only: no green macOS-lane run at that commit or a descendant"
    elif any(r["status"] == "completed" and r["databaseId"] > row["databaseId"] and r.get("conclusion") != "success" for r in lane_runs):
        return "is followed by a newer macOS-lane run that is not green"
    if compare_status(pinned.get("headSha"), row["headSha"]) != "ahead":
        return f"is not a descendant of the pinned commit {str(pinned.get('headSha'))[:8]}"
    return ""


def docs_recovery_wire(child: dict, parent: dict) -> bool:
    from . import docs_recovery

    if not docs_recovery.green_push(child) or not docs_recovery.green_push(parent) or child["databaseId"] <= parent["databaseId"]:
        return False
    sha = child["headSha"]
    policy = reviewed_policy(sha)
    if not policy:
        return False
    jobs = direct_main_attempt(child, policy.workflow)
    if not docs_recovery.green_docs_jobs(jobs, policy):
        return False
    commit = hzlib.ghj("api", f"repos/{hzlib.CORE}/commits/{sha}?per_page=100", default=None)
    return docs_recovery.docs_child(commit, parent["headSha"], sha)


def docs_lane_proof(parent: dict, tip: dict, lane_runs: list[dict]) -> bool:
    """Verify the full repair's original macOS run, and refuse a later unresolved or failed lane."""
    needed = {parent["headSha"], tip["headSha"]}
    for row in lane_runs:
        if row["databaseId"] <= parent["databaseId"]:
            continue
        if row["status"] != "completed" or row["conclusion"] != "success" or row.get("attempt") != 1 or row.get("event") != "workflow_dispatch":
            return False
        policy = reviewed_policy(row["headSha"])
        if not policy:
            return False
        jobs = direct_main_attempt(row, policy.workflow)
        required = {name for name in policy.test_jobs if main_lanes.is_macos_cell(name)}
        if not jobs or not required or not main_lanes.lane_pass(jobs, policy.aggregate):
            return False
        if not required.issubset({j["name"] for j in jobs if j["conclusion"] == "success"}):
            return False
        needed.discard(row["headSha"])
    return not needed


def compare_status(base: str, head: str) -> str:
    """GitHub's compare status of base...head ("ahead", "identical", "diverged", "behind"); "" when unreadable."""
    comparison = hzlib.ghj("api", f"repos/{hzlib.CORE}/compare/{base}...{head}", default={}) or {}
    status = comparison.get("status") if isinstance(comparison, dict) else ""
    return status if isinstance(status, str) else ""


def lane_repairs(pinned: dict, lane_done: list[dict]) -> bool:
    """The newest completed macOS-lane run is a first-attempt, all-green lane pass strictly ahead of the pinned lane failure."""
    if not lane_done or lane_done[0]["conclusion"] != "success" or lane_done[0]["headSha"] == pinned.get("headSha"):
        return False
    rid = lane_done[0]["databaseId"]
    run = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{rid}", default={}) or {}
    if (not isinstance(run, dict) or run.get("run_attempt") != 1 or run.get("status") != "completed"
            or run.get("head_sha") != lane_done[0]["headSha"] or run.get("conclusion") != "success"):
        return False
    return main_lanes.lane_pass(attempt_jobs(rid, 1), aggregate()) and compare_status(pinned.get("headSha"), lane_done[0]["headSha"]) == "ahead"


# --- main-rerun and restored-by-rerun (policy 2026-11-07, options (iii)+(ii); MERGES ONLY, never releases) -----------
KNOWN_FILE = wire.records_dir() / "research" / "known-failures.toml"
KNOWN_MAIN_INFRA = KNOWN_FILE.with_name("known-main-infra.toml")
GREEN_JOB = ("success", "skipped", "neutral")


def known_registry() -> list:
    """Entries of research/known-failures.toml still within their `until` deadline (the setting queue_known_failures_file overrides)."""
    from . import known_failures as hz_digest
    return hz_digest.load_known(str(wire.setting("queue_known_failures_file") or KNOWN_FILE))


FAILED_TEST = re.compile(r"^(?:\S+Z )?[ \t]*FAILED (tests/\S+?)(?: - |$)", re.MULTILINE)


def failed_tests(job: dict) -> list[str]:
    """Pytest ids a failed job's log reports as FAILED; [] when the log cannot be read or names none."""
    if type(job.get("id")) is not int:
        return []
    code, log = hzlib.gh(*job_log(hzlib.CORE, job["id"]))
    return sorted(set(FAILED_TEST.findall(log))) if code == 0 else []


def known_failures(jobs: list[dict]) -> tuple[list[str], dict]:
    """(failing jobs without the aggregate, {job: bead or None}) against in-date entries only.

    A job is KNOWN when an entry matches its NAME, or (bead 4mgv) when its log names at least one FAILED pytest id and
    every one of them matches an entry: a test-id entry never covers a job that also failed for any other test, and a
    job that failed without naming a test (setup, lint, a hung step) stays UNKNOWN.
    """
    from . import known_failures as hz_digest
    known = known_registry()
    failed = [j for j in jobs if j["name"] != aggregate() and j.get("conclusion") not in GREEN_JOB]
    beads = {}
    for job in failed:
        bead = hz_digest.known_bead([job["name"]], known)
        if not bead and (tests := failed_tests(job)):
            per_test = [hz_digest.known_bead([test], known) for test in tests]
            bead = per_test[0] if all(per_test) and len(set(per_test)) == 1 else None
        beads[job["name"]] = bead
    return [j["name"] for j in failed], beads


def main_attempt_failures(run: int, sha: str, jobs: list[dict], *, restoring: bool = False) -> tuple[list[str], dict, str]:
    """Classify one main attempt, keeping scoped infrastructure evidence out of all release readers."""
    receipt = known_main_infra.reviewed_incident(KNOWN_MAIN_INFRA, run, sha, jobs)
    recorded = load().get("main_reruns", {}).get(str(run), {}) if restoring else {}
    if restoring and "infra_receipt_sha256" in recorded:
        if (not receipt or recorded.get("sha") != sha
                or recorded["infra_receipt_sha256"] != receipt["receipt_sha256"]
                or recorded.get("infra_rerun_requested") is not True):
            return [], {}, ""  # a scoped rerun cannot be restored by a generic registry entry
    if receipt and (not restoring or "infra_receipt_sha256" in recorded):
        names = [job["name"] for job in jobs if job["name"] != aggregate() and job["conclusion"] == "failure"]
        return names, dict.fromkeys(names, receipt["bead"]), receipt["receipt_sha256"]
    failed, beads = known_failures(jobs)
    return failed, beads, ""


def tagged(beads: dict) -> str:
    return ", ".join(f"{job}=KNOWN({bead})" if bead else f"{job}=UNKNOWN" for job, bead in beads.items())


def main_rerun_plan() -> tuple[str, str, dict]:
    """Read-only: ('rerun', what, facts), ('none', why) when there is nothing to rerun, or ('refuse', why).
    Reruns only main's latest run, only attempt 1, only when every failing job is KNOWN in date and no release runs."""
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha,attempt,displayTitle", default=None)
    if not isinstance(rows, list) or not rows or not all(valid_main_run(r) for r in rows):
        return "refuse", "main CI evidence is unknown", {}
    rows, _ = main_lanes.split_runs(rows)  # reruns repair push runs only; a macOS-lane run is never rerun here
    if not rows:
        return "none", "main has no push run in view", {}
    newer = [r for r in rows if r["status"] != "completed"]
    done = next((r for r in rows if r["status"] == "completed"), None)
    if done is None:
        return "none", f"main's latest run {rows[0]['databaseId']} is {rows[0]['status']}", {}
    if rows[0]["status"] != "completed" and rows.index(done) != len(newer):  # a completed run sits behind an unfinished one only at the head
        return "none", f"main's latest run {rows[0]['databaseId']} is {rows[0]['status']}", {}
    latest = done  # bead qnd: newer runs queued/in progress do not hide the newest COMPLETED run; KNOWN failures only, once per run
    rid = latest["databaseId"]
    if latest["conclusion"] not in ("failure", "timed_out"):
        return "none", f"main's latest run {rid} is {latest['conclusion']}", {}
    if str(rid) in load().get("main_reruns", {}):
        return "refuse", f"run {rid} was already rerun by main-rerun (never more than once per run)", {}
    run = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{rid}", default={}) or {}
    if (not isinstance(run, dict) or run.get("id") != rid or run.get("status") != "completed"
            or run.get("conclusion") != latest["conclusion"] or run.get("head_sha") != latest["headSha"]
            or type(run.get("run_attempt")) is not int):
        return "refuse", f"run {rid} cannot be read", {}
    if run["run_attempt"] != 1 or latest.get("attempt") != 1:
        return "refuse", f"run {rid} is attempt {run['run_attempt']}: already rerun (never more than once per run); fix forward (6.2a)", {}
    jobs = attempt_jobs(rid, 1)
    if jobs is None or any(j.get("status") != "completed" for j in jobs):
        return "refuse", f"run {rid} job list is incomplete", {}
    failed, beads, infra_digest = main_attempt_failures(rid, latest["headSha"], jobs)
    if not failed:
        return "refuse", f"run {rid} has no failing job besides {aggregate()}: not a KNOWN job flake", {}
    if refusing := rerun_refusing_jobs(jobs, beads):
        return "refuse", (f"run {rid}: {', '.join(refusing)} would run again on attempt 2, and Core's focused jobs refuse any run "
                          f"attempt but 1, so a rerun can never make main green; a repair ends in a fresh attempt-1 push run: "
                          f"fix forward with `sm queue add --fix-forward --for \"JOB=BEAD\" PR`"), {}
    if unknown := [job for job, bead in beads.items() if not bead]:
        return "refuse", f"run {rid} has UNKNOWN failing job(s) {', '.join(unknown)}: no rerun; name it and fix forward (6.2a)", {}
    if reason := release_active():
        return "refuse", f"release guard: {reason}", {}
    facts = {"run": rid, "sha": latest["headSha"], "jobs": failed, "beads": sorted(set(beads.values()))}
    if infra_digest:
        # The release guard can take time. Refuse a removed, changed or newly expired receipt.
        receipt = known_main_infra.reviewed_incident(KNOWN_MAIN_INFRA, rid, latest["headSha"], jobs)
        if not receipt or receipt["receipt_sha256"] != infra_digest:
            return "refuse", f"run {rid} reviewed infrastructure receipt changed or expired during validation", {}
        facts["infra_receipt_sha256"] = infra_digest
    if hzlib.merge_frozen():
        return "refuse", "release guard: merge freeze is on", {}
    return "rerun", f"run {rid} at {latest['headSha'][:8]}: {tagged(beads)}", facts


FOCUSED_JOB = "Focused tests"  # Core's focused jobs (`Focused tests (python)`, ...) accept run attempt 1 only (CandidateError)
FOCUSED_NEEDS = "Changed paths"  # the job Core's focused jobs need; the release policy does not name it


FLAKY_ROUTE = ("rule 12-02: a rerun of the failed jobs whose latest attempt is green makes main green (the queue loop "
               "reruns a KNOWN flake once); the fix PR for the flake (ship it, then `sm queue add N --fixes-main`) removes it")


def flaky_red_main() -> dict:
    """L13 (0.9.59): {run, sha, attempt, jobs: {job: bead}} when main's newest completed push run is red ONLY by jobs the
    KNOWN registry names with a bead that is open; {} otherwise (green, unknown jobs, a closed or unreadable bead)."""
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha,attempt,displayTitle", default=None)
    if not isinstance(rows, list) or not rows or not all(valid_main_run(r) for r in rows):
        return {}
    rows, _ = main_lanes.split_runs(rows)
    done = next((r for r in rows if r["status"] == "completed"), None)
    if done is None or done["conclusion"] not in ("failure", "timed_out"):
        return {}
    attempt = int(done.get("attempt") or 1)
    jobs = attempt_jobs(done["databaseId"], attempt)
    if jobs is None or any(j.get("status") != "completed" for j in jobs):
        return {}
    failed, beads, _ = main_attempt_failures(done["databaseId"], done["headSha"], jobs)
    if not failed or any(not beads.get(job) for job in failed):
        return {}
    for bead in set(beads.values()):
        info = bead_info(str(bead))
        if not info or str(info.get("status", "")).lower() in ("closed", "done", "tombstone"):
            return {}
    return {"run": done["databaseId"], "sha": done["headSha"], "attempt": attempt, "jobs": {job: beads[job] for job in failed}}


def flaky_text(found: dict) -> str:
    named = ", ".join(f"{job} (bead {str(bead).removeprefix('heinzel-management-')}, open)" for job, bead in found["jobs"].items())
    return f"main run {found['run']} at {found['sha'][:8]} attempt {found['attempt']} is red only by known-flaky job(s) {named}; {FLAKY_ROUTE}"


def record_flaky_main(now: float) -> None:
    """The ALERT `main-flaky:RUN` for bare `sm` while main is red only by known flakes; the previous one is cleared."""
    try:
        found = flaky_red_main()
        key = f"main-flaky:{found['run']}" if found else ""
        before = load().get("main_flaky_alarm", "")
        if before and before != key:
            wire.clear_alarm(before)
        if found:
            wire.raise_alarm(key, "ALERT", flaky_text(found))
        if before != key:
            update(main_flaky_alarm=key)
    except Exception as error:  # noqa: BLE001 - an alarm read must not stop merges
        log(f"flaky-main alarm failed: {error!r}")


def rerun_refusing_jobs(jobs: list[dict], beads: dict) -> list[str]:
    """The focused jobs a `rerun --failed` of this attempt would start again: every focused job that did not pass, and every
    skipped one whose needed job did not succeed (GitHub reruns the dependents too). Core refuses them on attempt 2, so
    the rerun cannot pass (bead 4yen)."""
    blocked = any(j.get("name") == FOCUSED_NEEDS and j.get("conclusion") != "success" for j in jobs)
    return [j["name"] for j in jobs if str(j.get("name", "")).startswith(FOCUSED_JOB)
            and (j.get("conclusion") not in GREEN_JOB or (blocked and j.get("conclusion") == "skipped"))]


def main_rerun(dry_run: bool = False) -> int:
    """Manual entry point. A live queue owns the lock and performs the same check on its next tick."""
    if dry_run:
        return _main_rerun(dry_run=True)
    lock = acquire_lock(block=False)
    if lock is None:
        print("main-rerun: queue lock unavailable; let the automatic tick act", file=sys.stderr)
        return 1
    with lock:
        return _main_rerun()


def _main_rerun(dry_run: bool = False, auto: bool = False) -> int:
    """Rerun main's failed KNOWN jobs once. Mutating callers must already hold the queue lock."""
    kind, text, facts = main_rerun_plan()
    if kind != "rerun":
        line = f"main-rerun: {'nothing to rerun' if kind == 'none' else 'refused'}: {text}"
        if not auto:
            print(line, file=sys.stderr if kind == "refuse" else sys.stdout)
        elif text != load().get("main_rerun_last"):
            update(main_rerun_last=text)
            log(line)
        return 1 if kind == "refuse" else 0
    if dry_run:
        print(f"main-rerun: would rerun the failed jobs of {text} (dry run, nothing started)")
        return 0
    runs = load().get("main_reruns", {})
    key = str(facts["run"])
    request = {**facts, "at": int(time.time())}
    update(main_reruns={**runs, key: request}, main_rerun_last=text)
    code, _ = hzlib.gh("run", "rerun", key, "--failed", "-R", hzlib.CORE)
    if code != 0:
        if "infra_receipt_sha256" not in facts:
            update(main_reruns={k: v for k, v in load().get("main_reruns", {}).items() if k != key})
        # A scoped request with an uncertain outcome must not be sent twice or authorize restoration.
        log(f"main-rerun: gh run rerun {key} --failed failed (exit {code})")
        return 1
    if "infra_receipt_sha256" in facts:
        update(main_reruns={**load().get("main_reruns", {}), key: {**request, "infra_rerun_requested": True}})
    log(f"main-rerun: reran the failed jobs of {text}")
    hzlib.note(f"sm queue main-rerun: reran the failed jobs of main {text} once; attempt 2 fully green => merges may proceed "
               "(restored-by-rerun), releases still need a first-attempt full green main run")
    print(f"main-rerun: reran the failed jobs of {text}; attempt 2 fully green lets merges proceed, never releases")
    return 0


def rerun_restoration() -> dict:
    """Read-only: {run, sha, beads, jobs} when main's latest completed run is attempt 2 of the same run, fully green, and
    every failing job of attempt 1 was KNOWN (in date). Lifts the red-main hold for MERGES only; {} otherwise."""
    runs = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "10", "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt")
    runs = hzlib.resolve_main_runs(runs)
    if not isinstance(runs, list) or not runs:
        return {}
    runs, _lane = main_lanes.split_runs(runs)  # the restored run is a push run; lane runs neither restore nor hide it
    if any(r.get("batch_unknown") for r in runs) or not all(valid_main_run(r) for r in runs):
        return {}
    done = [r for r in runs if r["status"] == "completed"]
    if not done or done[0]["conclusion"] != "success" or done[0].get("attempt") != 2:
        return {}
    rid, sha = done[0]["databaseId"], done[0]["headSha"]
    run = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{rid}", default={}) or {}
    if (not isinstance(run, dict) or run.get("run_attempt") != 2 or run.get("status") != "completed"
            or run.get("conclusion") != "success" or run.get("head_sha") != sha):
        return {}
    second = attempt_jobs(rid, 2)
    first = attempt_jobs(rid, 1)
    if first is None or any(j.get("status") != "completed" for j in first):
        return {}
    failed, beads, _ = main_attempt_failures(rid, sha, first, restoring=True)
    if not failed or not all(beads.values()):
        return {}  # an UNKNOWN attempt-1 failure keeps the old rule: only a first-attempt full pass restores
    if not full_pass(second, sha):
        return {}
    return {"run": rid, "sha": sha, "jobs": failed, "beads": sorted(set(beads.values()))}




def restored_by_rerun() -> bool:
    """Gate hook: record each restoration once in the queue state and hz-note, so every waiver is auditable."""
    found = rerun_restoration()
    if not found:
        return False
    if load().get("main_restored", {}).get("run") != found["run"]:
        label = f"restored-by-rerun(KNOWN: {', '.join(found['beads'])})"
        update(main_restored={**found, "label": label, "at": int(time.time())})
        pinned = load().get("main_failure", {})
        if found.get("repaired") and pinned.get("databaseId") == found["run"] and pinned.get("headSha") == found["sha"]:
            # The pinned failure was the missing plan itself; its repaired rerun is main's first real test of that tree.
            update(main_failure={**pinned, "fixed_by": sorted({*pinned.get("fixed_by", []), found["sha"]})})
        log(f"main {label}: run {found['run']} at {found['sha'][:8]} green on attempt 2; merges may proceed")
        hzlib.note(f"sm queue: main {label} run {found['run']} at {found['sha'][:8]} (attempt-1 failures {', '.join(found['jobs'])}); "
                   "merges proceed, releases still need a first-attempt full green, the pinned failure stays")
    return True


def freeze_holder() -> str:
    """Read-only: who holds the core merge freeze, from the files hz-release and incident holds write."""
    parts = []
    legacy = statedir.path("merge-freeze")
    if legacy.exists():
        parts.append(f"{legacy} since {time.strftime('%m-%d %H:%M', time.localtime(legacy.stat().st_mtime))}")
    try:
        holds = sorted(p.name for p in hzlib.release_holds().iterdir())
    except OSError:
        holds = []
    if holds:
        parts.append("release holds " + ", ".join(holds))
    try:
        rel = json.loads((statedir.path("release.json")).read_text())
    except (OSError, ValueError):
        rel = {}
    if rel.get("version") and not rel.get("finished"):
        stage = ("acceptance run " + str(rel["acceptance_run_id"]) if rel.get("acceptance_run_id")
                 else "compose done" if rel.get("compose") else "PyPI done" if rel.get("pypi") else "before PyPI")
        parts.append(f"sm release resume {rel['version']} unfinished ({stage}); it lifts the freeze itself when acceptance completes"
                     + (f" (stopped before its release PR? sm release resume {rel['version']} --pause lifts it)" if stage == "before PyPI" else ""))
    return "; ".join(parts) or "no freeze file found (fails closed on unreadable state)"


def pin_text() -> str:
    """Which pinned failure holds main, for hold messages; '' without a pin."""
    pinned = load().get("main_failure") or {}
    if not pinned.get("databaseId"):
        return ""
    return f" [pinned failure: run {pinned['databaseId']} at {str(pinned.get('headSha'))[:8]}]"


def block_detail(blocked: str) -> str:
    if blocked == "main's latest run is not green":
        return pin_text()
    if blocked == "merge freeze is on":
        return f" [{freeze_holder()}]" if hzlib.merge_frozen() else " [stale: the freeze is lifted now; the next tick re-gates]"
    return ""


def gate(ready: list[dict], now: float, data: dict) -> str:
    """Why the batch can't go now, or an empty string."""
    if hzlib.merge_frozen() and any(i["repo"] == hzlib.CORE for i in ready):
        return "merge freeze is on"
    if now - data["last_batch"] < BATCH_SECONDS:
        return f"last batch {int((now - data['last_batch']) / 60)} min ago, one per 5 minutes"
    if any(i["repo"] == hzlib.CORE for i in ready):
        state = main_state()
        if state == "red" and strict_red_recovery():
            return "main CI evidence is unknown"  # the retired serial train never dispatches this recovery
        if state == "red" and (main_tip.unproven() or not main_checkpoint.permits(state_path(), data.get("main_failure", {}))
                               and not later_main_passes() and not restored_by_rerun()):
            return "main's latest run is not green"
        if state not in ("green", "red"):
            return "main CI evidence is unknown"
    return ""


def red_main_fixes(ready: list[dict]) -> list[dict]:
    """Core PRs queued with --fixes-main: they are the way out of a red main, so they go alone while main is red."""
    return [i for i in ready if i["repo"] == hzlib.CORE and i.get("fixes_main")]


# --- fix-forward lane (bead ox6) ---------------------------------------------------------------------------------
FIX_TITLE = re.compile(r"(fix|test|ci)(\([^)]*\))?: \S")
FEATURE_COMMIT = re.compile(r"(feat|[a-z]+(\([^)]*\))?!)(\([^)]*\))?:", re.IGNORECASE)
FIX_OK = {"SUCCESS", "SKIPPED", "NEUTRAL"}
BEAD_KINDS = {"flaky", "bug", "broken-test"}
RUN_ID = re.compile(r"/actions/runs/(\d+)")


def parse_mapping(values: list[str]) -> list[dict]:
    """`--for "web-2=bph,web-1=k2@602"` or a bare `--for bph` (covers every failing job). Raises ValueError.
    A job name may contain commas ("Lint, contracts and types=dbd0"): with JOB=, a comma splits only after a bead."""
    rows = []
    for value in values or []:
        parts = []
        for chunk in value.split(";"):
            if "=" not in chunk:
                parts += chunk.split(",")
                continue
            entries = re.findall(r"[^=]*=[^,=]*", chunk)
            if "".join(entries) != chunk or any(not e.strip(" ,").partition("=")[0].strip() for e in entries):
                raise ValueError(f"bad --for entry {chunk.strip()!r}: use JOB=BEAD or JOB=BEAD@PR")
            parts += entries
        for part in (p.strip().strip(",").strip() for p in parts):
            if not part:
                continue
            job, _, rest = part.partition("=") if "=" in part else ("", "", part)
            bead, _, pr = rest.partition("@")
            bead, pr = bead.strip(), pr.strip().lstrip("#")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", bead) or (pr and not re.fullmatch(r"[1-9][0-9]*", pr)):
                raise ValueError(f"bad --for entry {part!r}: use JOB=BEAD or JOB=BEAD@PR")
            rows.append({"job": job.strip(), "bead": bead if "-" in bead else f"heinzel-management-{bead}", "pr": pr})
    return rows


def pr_facts(number: str) -> dict:
    return hzlib.ghj("pr", "view", number, "-R", hzlib.CORE, "--json",
                     "state,isDraft,headRefOid,title,body,labels,commits,statusCheckRollup", default={}) or {}


def bead_info(bead: str) -> dict:
    """The bead from the export of the tracker, else from Beads (`bd show --json`); {} when unknown."""
    import subprocess
    if known := next((row for row in wire.beads() or [] if row.get("id") == bead), None):
        return known
    try:
        out = wire.run(["bd", "show", bead, "--json"], capture_output=True, text=True, timeout=30,
                             cwd=wire.records_dir()).stdout
        data = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    data = data[0] if isinstance(data, list) and data else data
    return data if isinstance(data, dict) and data.get("id") == bead else {}


def pr_state(number: str) -> dict:
    return hzlib.ghj("pr", "view", number, "-R", hzlib.CORE, "--json", "state,title,body", default={}) or {}


def deferred_runs() -> set[str]:
    try:
        return {line.split()[0] for line in (statedir.path("ci-deferred.txt")).read_text().splitlines() if line.split()}
    except OSError:
        return set()


def release_active() -> str:
    """Why a release forbids fix-forward now, or ''. Unreadable run lists count as active (fail closed)."""
    if hzlib.merge_frozen():
        return f"merge freeze is on [{freeze_holder()}]"
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "-L", "60", "--json", "headBranch,status,databaseId", default=None)
    if not isinstance(rows, list):
        return "cannot read CI runs to rule out a release/* run"
    live = [r for r in rows if isinstance(r, dict) and str(r.get("headBranch", "")).startswith("release/") and r.get("status") != "completed"]
    if live:
        return "release/* run active: " + ", ".join(f"{r.get('headBranch')} {r.get('databaseId')}" for r in live[:3])
    try:
        rel = json.loads((statedir.path("release.json")).read_text())
    except (OSError, ValueError):
        rel = {}
    events = rel.get("hold_events") if isinstance(rel.get("hold_events"), list) else []
    paused = bool(events) and isinstance(events[-1], dict) and events[-1].get("action") == "pause"
    # Tag-on-green-main (release_flow, core ADR 0144) holds no merge window: its red bump commit needs a fix forward.
    if rel.get("version") and not rel.get("finished") and not paused and not release_flow.is_tag_on_main(rel["version"]):
        return f"sm release resume {rel['version']} unfinished"
    return ""  # a paused release (`hz-release X --pause`: PR draft, its own hold removed) holds no merge or rerun


def main_red_jobs() -> dict:
    """The red main run that holds the queue and its failed jobs: the latest completed main run when it failed, else the
    pinned failure run. {"run": id, "sha": ..., "jobs": [names]} or {} when it cannot be proven."""
    runs = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event", default=None)
    if not isinstance(runs, list) or not all(valid_main_run(r) for r in runs):
        return {}
    runs, lane_runs = main_lanes.split_runs(runs)
    done = [r for r in runs if r["status"] == "completed"]
    lane_done = [r for r in lane_runs if r["status"] == "completed"]
    if timeout := latest_required_timeout(runs):
        return timeout
    if done and done[0]["conclusion"] in {"failure", "timed_out", "startup_failure"}:
        run = done[0]
    elif lane_done and lane_done[0]["conclusion"] in {"failure", "timed_out", "startup_failure"}:
        run = lane_done[0]
    elif (pinned := load().get("main_failure")) and valid_main_run(pinned):
        run = pinned
    else:
        return rerun_pass_failure(done[0]) if done else {}
    payload = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{run['databaseId']}/jobs?per_page=100", default={}) or {}
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list) or not jobs:
        return {}
    failed = [j["name"] for j in jobs if isinstance(j, dict) and isinstance(j.get("name"), str) and j["name"] != aggregate()
              and j.get("conclusion") in ("failure", "timed_out", "cancelled", "startup_failure")]
    return {"run": run["databaseId"], "sha": run["headSha"], "jobs": failed} if failed else {}


def main_red_facts(red: dict[str, Any]) -> dict[str, Any]:
    """The audit identities of a main-red override: the red run, its commit, its failed jobs and, for a run green only on
    a rerun, the earlier attempts that failed them."""
    return {"main_run": red["run"], "main_sha": red["sha"], "main_failed_jobs": list(red["jobs"]),
            **({"main_timeout": red["timeout"]} if red.get("timeout") else {}),
            **({"main_attempts": red["attempts"]} if red.get("attempts") else {})}


def rerun_pass_failure(row: dict[str, Any]) -> dict[str, Any]:
    """Bead vzuep: main's newest completed full run ROW is main's tip and passed only on a rerun (attempt > 1) that does
    not count (a dispatched run off the merge tier, or a scheduled run: main_tip judges it red; a push run's latest
    attempt counts, owner rule 12-02, bead jg9x3). Its failed jobs of every earlier attempt
    hold the queue: {"run", "sha", "attempts": {"1": [names], ...}, "jobs": [union]} so the main-red override and its
    advice can read them. {} when ROW is no such run, the rerun counts (main is green), or the tip, the run or any earlier
    attempt cannot be read and bound to the run (fails closed: no override then). It never makes main green."""
    run_id, attempt, sha = row.get("databaseId"), row.get("attempt"), row.get("headSha")
    if row.get("conclusion") != "success" or type(attempt) is not int or attempt < 2 or type(run_id) is not int:
        return {}
    if main_tip.rerun_counts(row, MergeTier()):
        return {}  # the merge tier counts this rerun: main is green, nothing is red to name
    ref = hzlib.ghj("api", f"repos/{hzlib.CORE}/git/ref/heads/main", default=None)
    obj = ref.get("object") if isinstance(ref, dict) else None
    if not isinstance(obj, dict) or obj.get("sha") != sha:
        return {}  # only the run main_tip judges on the tip; an older commit's rerun pass names nothing
    run = hzlib.ghj("api", f"repos/{hzlib.CORE}/actions/runs/{run_id}", default=None)
    if (not isinstance(run, dict) or (run.get("id"), run.get("run_attempt"), run.get("head_sha"), run.get("status"), run.get("conclusion"))
            != (run_id, attempt, sha, "completed", "success")):
        return {}
    attempts: dict[str, list[str]] = {}
    for number in range(1, attempt):
        jobs = attempt_jobs(run_id, number)
        if jobs is None or any((j.get("run_id"), j.get("run_attempt"), j.get("head_sha"), j.get("status")) != (run_id, number, sha, "completed")
                               or not isinstance(j.get("conclusion"), str) for j in jobs):
            return {}
        if failed := [j["name"] for j in jobs if j["name"] != aggregate() and j["conclusion"] in ("failure", "timed_out", "cancelled", "startup_failure")]:
            attempts[str(number)] = failed
    if not attempts:
        return {}
    union = list(dict.fromkeys(name for names in attempts.values() for name in names))
    return {"run": run_id, "sha": sha, "attempts": attempts, "jobs": union}


def names_bead(text: str, bead: str) -> bool:
    short = bead.removeprefix("heinzel-management-")
    return bool(re.search(rf"\b{re.escape(bead)}\b", text) or re.search(rf"\bbeads?\s+[`'\"]?{re.escape(short)}\b", text, re.IGNORECASE))


def fix_forward_check(number: str, mapping: list[dict], reviewed: bool, guard_pass: bool) -> tuple[list[tuple[str, str]], dict]:
    """Every reason the PR may not fix-forward now, as (kind, text) with kind `hold` (wait, e.g. release, one per run)
    or `refuse`; and the facts recorded on the queue entry. Empty reasons mean admitted."""
    problems: list[tuple[str, str]] = []
    facts: dict = {}
    info = pr_facts(number)
    if not info:
        return [("refuse", f"cannot read PR #{number}")], facts
    facts["head"] = info.get("headRefOid", "")
    if info.get("state") != "OPEN" or info.get("isDraft"):
        problems.append(("refuse", "PR is not open and ready"))
    title = info.get("title") or ""
    if not FIX_TITLE.match(title):
        problems.append(("refuse", f"title {title!r} is not a fix|test|ci conventional commit (no features, no '!')"))
    for commit in info.get("commits") or []:
        head = (commit or {}).get("messageHeadline", "")
        if FEATURE_COMMIT.match(head):
            problems.append(("refuse", f"commit {head!r} is a feature or breaking change"))
    if any((label or {}).get("name", "").lower() in ("feature", "enhancement") for label in info.get("labels") or []):
        problems.append(("refuse", "PR carries a feature label"))
    checks = [c for c in hzlib.latest_checks(info.get("statusCheckRollup") or []) if (c.get("name") or c.get("context")) != "review"]
    deferred = deferred_runs()
    bad = []
    for c in checks:
        name = c.get("name") or c.get("context") or "?"
        if "conclusion" in c or "status" in c:  # a check run
            verdict = c.get("conclusion") if c.get("status") == "COMPLETED" else (c.get("status") or "PENDING")
        else:  # a commit status
            verdict = c.get("state")
        if verdict not in FIX_OK:
            bad.append(f"{name} {verdict}")
        elif (m := RUN_ID.search(c.get("detailsUrl") or "")) and m.group(1) in deferred:
            bad.append(f"{name} deferred by sm ci defer")
    if bad:
        problems.append(("refuse", "PR CI not fully green on the current head: " + "; ".join(bad[:6])))
    if not any(c.get("name") == aggregate() and c.get("conclusion") == "SUCCESS" for c in checks):
        problems.append(("refuse", f"{aggregate()} is not SUCCESS on the current head"))
    if not (guard_pass or reviewed):
        problems.append(("refuse", "sm head guard did not PASS and no --reviewed independent review"))
    red = main_red_jobs()
    facts["main_run"] = red.get("run")
    facts["map"] = []
    if not red:
        problems.append(("hold", "no proven red main run with failed jobs (nothing to fix forward, or evidence unknown)"))
    else:
        used = set()
        for job in red["jobs"]:
            hits = [i for i, row in enumerate(mapping) if row["job"].lower() in job.lower()]
            if not hits:
                problems.append(("refuse", f"failing main job {job!r} (run {red['run']}) is not attributed: add --for \"<job>=<bead>\""))
            for i in hits:
                used.add(i)
                facts["map"].append({"job": job, "bead": mapping[i]["bead"], "pr": mapping[i]["pr"] or number})
        for i, row in enumerate(mapping):
            if i not in used:
                problems.append(("refuse", f"--for {row['job']}={row['bead']} matches no failing job of main run {red['run']}"))
        if str(red["run"]) in load().get("fix_forward_runs", {}):
            problems.append(("hold", f"a fix-forward already merged for main run {red['run']} (at most one per main run)"))
    text = title + "\n" + (info.get("body") or "")
    for row in {(r["bead"], r["pr"] or number) for r in mapping}:
        bead, pr = row
        found = bead_info(bead)
        if not found:
            problems.append(("refuse", f"bead {bead} not found"))
            continue
        labels = {str(x).lower() for x in found.get("labels") or []}
        if not (labels & BEAD_KINDS or found.get("issue_type") == "bug"):
            problems.append(("refuse", f"bead {bead} is not a flake or known bug (label flaky|bug|broken-test or type bug)"))
        bead_text = str(found.get("notes") or "")  # only the `hz-tasks pr ID N` link counts, not a mention in prose
        other = text if pr == number else ""
        if pr != number:
            view = pr_state(pr)
            if view.get("state") != "MERGED":
                problems.append(("refuse", f"#{pr} (addresses {bead}) is not merged"))
                continue
            other = (view.get("title") or "") + "\n" + (view.get("body") or "")
        if not (names_bead(other, bead) or re.search(rf"\bPR #{pr}\b", bead_text)):
            problems.append(("refuse", f"#{pr} does not address {bead}: name the bead in the PR body or `sm work tasks pr {bead.removeprefix('heinzel-management-')} {pr}`"))
    if reason := release_active():
        problems.append(("hold", reason))
    return problems, facts


def fix_forward_ready(ready: list[dict]) -> list[dict]:
    """Queued fix-forward PRs re-checked now; the first admitted one goes alone. Refusals mark needs work, holds wait."""
    for item in ready:
        if item["repo"] != hzlib.CORE or not item.get("fix_forward"):
            continue
        problems, facts = fix_forward_check(item["pr"], item.get("fix_forward_for", []), bool(item.get("fix_forward_reviewed")), True)
        if facts.get("head") and facts["head"] != item.get("reviewed_head"):
            problems.append(("refuse", "head changed since it was queued"))
        refusals = [text for kind, text in problems if kind == "refuse"]
        if refusals:
            stuck_or_merged(item, "needs work", "fix-forward refused: " + "; ".join(refusals))
            continue
        if problems:
            log(f"{item['key']}: fix-forward held: " + "; ".join(text for _, text in problems))
            continue
        update(item["key"], fix_forward_map=facts["map"], fix_forward_run=facts["main_run"])
        return [{**item, "fix_forward_map": facts["map"], "fix_forward_run": facts["main_run"]}]
    return []


def reviewed_exception(item: dict) -> str:
    """Reviewed, head-pinned exceptions do not claim to fix main or replace its failure evidence."""
    return "safety fix" if item.get("safety_fix_main") else "mitigation" if item.get("mitigation_main") else "diagnostic" if item.get("diagnostics_main") else "reviewed progress" if item.get("reviewed_progress_main") else ""



def main_observations() -> list[dict] | None:
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha", default=None)
    return rows if isinstance(rows, list) and rows and all(valid_main_run(row) for row in rows) else None


def completed_main_anchor() -> dict:
    """Bind all bounded completed results AND pending runs, not only the newest-created completion."""
    rows = main_observations()
    if rows is None or not any(row["status"] == "completed" for row in rows):
        return {}
    return {"completed": [row for row in rows if row["status"] == "completed"],
            "pending": [row for row in rows if row["status"] != "completed"]}


def progress_anchor_unchanged(anchor: dict) -> bool:
    """Any newly completed run stops admission, including an older pending run behind a newer result."""
    if not isinstance(anchor, dict) or not isinstance(anchor.get("completed"), list) or not anchor["completed"] or not isinstance(anchor.get("pending"), list):
        return False
    watched = anchor["completed"] + anchor["pending"]
    if not all(valid_main_run(row) for row in watched) or len(watched) > 10:
        return False
    if any(row["status"] != "completed" for row in anchor["completed"]) or any(row["status"] == "completed" for row in anchor["pending"]):
        return False
    rows = main_observations()
    if rows is None:
        return False
    if not {row["databaseId"] for row in rows}.intersection(row["databaseId"] for row in watched):
        return False  # The bounded observations no longer cover the interval that was approved.
    done = {row["databaseId"]: row for row in anchor["completed"]}
    if any(row["status"] == "completed" and row != done.get(row["databaseId"]) for row in rows):
        return False
    current = {row["databaseId"]: row for row in rows}
    for old in anchor["pending"]:
        row = current.get(old["databaseId"])
        if row is None:  # Newer pending runs may push the watched old run outside the bounded listing.
            row = hzlib.ghj("run", "view", str(old["databaseId"]), "-R", hzlib.CORE,
                            "--json", "status,conclusion,databaseId,headSha", default=None)
        if not valid_main_run(row) or row["databaseId"] != old["databaseId"] or row["headSha"] != old["headSha"] or row["status"] == "completed":
            return False
    return True


def strict_red_recovery() -> bool:
    """This pin does not grant checkpoint, descendant, or rerun waivers."""
    return bool(load().get("main_failure", {}).get("cancelled_schedule"))


def reviewed_red_recovery(item: dict) -> bool:
    """Use the existing red admission predicates for a reviewed pin, fix or measured mitigation."""
    if not re.fullmatch(r"[0-9a-f]{40}", item.get("reviewed_head") or ""):
        return False
    if red_main_fixes([item]):
        return not reviewed_exception(item)
    evidence = item.get("mitigation_evidence")
    return (reviewed_exception(item) == "mitigation" and isinstance(evidence, str) and bool(evidence.strip())
            and bool(red_main_exceptions([item])))


def red_main_exceptions(ready: list[dict]) -> list[dict]:
    """New completed evidence needs fresh assessment before owner-approved progress continues."""
    candidates = [item for item in ready if item["repo"] == hzlib.CORE and reviewed_exception(item) and item.get("reviewed_head")]
    return [item for item in candidates if not item.get("reviewed_progress_main")
            or progress_anchor_unchanged(item.get("progress_anchor"))]


def main_commit(item: dict) -> str:
    """The commit a squash merge made on main (the PR's head sha is not on main), as 8 characters; empty when unknown."""
    info = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "mergeCommit", default={}) or {}
    return str((info.get("mergeCommit") or {}).get("oid") or "")[:8]


def record_reviewed_main_fix(item: dict, info: dict) -> bool:
    """Retain an observed reviewed fix's exact squash SHA before marking its queue entry merged."""
    if not red_main_fixes([item]) or not strict_red_recovery():
        return True
    if (not reviewed_red_recovery(item) or info.get("state") != "MERGED" or info.get("baseRefName") != "main"
            or item["reviewed_head"] != info.get("headRefOid")):
        return False
    commit = info.get("mergeCommit")
    sha = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return False
    with state_lock():
        data = load()
        pin = data.get("main_failure", {})
        if pin.get("cancelled_schedule") and sha not in (fixes := pin.get("fixed_by", [])):
            data["main_failure"] = {**pin, "fixed_by": [*fixes, sha]}
            save(data)
    return True


def record_merge(item: dict) -> None:
    """Bead 4p8.4: keep pr + merge_sha on the queue row and stamp its bead (best effort; a stamp failure never blocks the queue)."""
    sha = main_commit(item)
    update(item["key"], merge_sha=sha)
    if item.get("bead") and item["repo"] == hzlib.CORE and sha:
        wire.stamp_merged(item["bead"], item["pr"])  # moved: the stamp is written here, no script is started


UPDATED = "behind main: the branch was updated"  # merge_train.train's detail after its own update-branch of a Core head


def record_queue_update(item: dict[str, Any], pinned: str, detail: str) -> None:
    """The train ran update-branch on the pinned head: keep that record, the only one repin_after_update accepts (bead 9b1c8)."""
    if item["repo"] == hzlib.CORE and detail.startswith(UPDATED):
        record = {"from": pinned, "at": int(time.time())}
        update(item["key"], queue_update=record)
        item["queue_update"] = record


def repin_after_update(item: dict, pinned: str) -> str:
    """The head the diff guard read, or the head the queue's own update-branch made of it: a merge commit whose two parents are
    the pinned head and a commit already on main adds main's content and nothing of the PR's own diff, so the guard's verdict
    still holds. Only the queue's own update counts: its record (`queue_update`, written before the update-branch call) must
    start at the pinned head (bead 9b1c8). Anything else (a hand-made merge, a push by hand, a different parent) keeps the old
    pin and the train refuses the moved head."""
    info = hzlib.ghj("pr", "view", item["pr"], "-R", hzlib.CORE, "--json", "headRefOid", default={}) or {}
    current = info.get("headRefOid", "") if isinstance(info, dict) else ""
    if len(current) != 40 or current == pinned:
        return pinned
    record = item.get("queue_update")
    if not isinstance(record, dict) or record.get("from") != pinned:
        return pinned  # no update-branch of the queue started at this pin: a merge with the right parents may be made by hand
    commit = hzlib.ghj("api", f"repos/{hzlib.CORE}/commits/{current}", default={}) or {}
    parents = [p.get("sha", "") for p in commit.get("parents", [])] if isinstance(commit, dict) else []
    if len(parents) != 2 or pinned not in parents:
        return pinned
    other = parents[1] if parents[0] == pinned else parents[0]
    onto_main = hzlib.ghj("api", f"repos/{hzlib.CORE}/compare/{other}...main", default={}) or {}
    if not isinstance(onto_main, dict) or onto_main.get("status") not in ("ahead", "identical"):
        return pinned  # the second parent is not on main: this is not main merged into the branch
    update(item["key"], guarded_head=current, queue_update=None)
    item["guarded_head"], item["queue_update"] = current, None
    log(f"{item['key']}: re-pinned {pinned[:8]} -> {current[:8]} (main merged into the branch by the queue's update)")
    return current


def pr_side(repo: str, head: str) -> dict[str, tuple[str, str]]:
    """The PR-side diff of `head` against current main, per file: (status, blob sha); empty when it cannot be read whole."""
    diff = hzlib.ghj("api", f"repos/{repo}/compare/main...{head}", default={}) or {}
    files = diff.get("files") if isinstance(diff, dict) else None
    if not isinstance(files, list) or not files or len(files) >= 300 or not all(isinstance(f, dict) for f in files):
        return {}
    return {str(f.get("filename")): (str(f.get("status")), str(f.get("sha"))) for f in files}


def repin_base_merges(item: dict[str, Any], pinned: str) -> str:
    """The pin, carried to a new head that only merged the base branch into it (a repository's update-prs workflow, or a
    hand-made "merge main"). The pin moves only when every commit after the pinned head is a two-parent merge whose other
    parent is on main, the PR's diff against main is byte-identical at both heads (the same files, each with the same
    status and blob), and the diff guard, run again on the new head, reads it: PASS, or for a reviewed PR exactly the
    findings recorded when it was queued (their digest). Anything else keeps the pin, and the train refuses the moved head as before. An operator guard authorization
    never moves here: `sm pr update` carries it to its own merge of main only while the PR's own diff is unchanged."""
    repo, number = item["repo"], item["pr"]
    if item.get("guard_authorization") or item.get("expected_head"):
        return pinned
    current = pr_head(repo, number)
    if not current or current == pinned:
        return pinned
    after = hzlib.ghj("api", f"repos/{repo}/compare/{pinned}...{current}", default={}) or {}
    commits = after.get("commits") if isinstance(after, dict) else None
    if not isinstance(commits, list) or after.get("status") != "ahead" or not commits or len(commits) != after.get("total_commits"):
        return pinned  # the new head does not descend from the pin, or the list is truncated
    for commit in commits:
        parents = [p.get("sha", "") for p in commit.get("parents", [])] if isinstance(commit, dict) else []
        if len(parents) != 2:
            return pinned  # a commit of its own after the pin: a new diff to read
        onto_main = hzlib.ghj("api", f"repos/{repo}/compare/{parents[1]}...main", default={}) or {}
        if not isinstance(onto_main, dict) or onto_main.get("status") not in ("ahead", "identical"):
            return pinned  # the merged parent is not on main
    before, now_diff = pr_side(repo, pinned), pr_side(repo, current)
    if not before or before != now_diff:
        return pinned  # the PR's diff against main is not byte-identical (an evil merge, a new file): read it again by hand
    found, _shown = guard_findings(repo, number)
    if found is None or pr_head(repo, number) != current:
        return pinned
    recorded = item.get("guard_digest") or ""
    if item.get("reviewed_head") and (not recorded or findings_digest(found) != recorded):
        return pinned  # a reviewed pin carries only the findings the review read
    if not item.get("reviewed_head") and found:
        return pinned
    fields = {"guarded_head": current, **({"reviewed_head": current} if item.get("reviewed_head") else {})}
    update(item["key"], **fields)
    item.update(fields)
    text = f"{item['key']}: pin {pinned[:8]} -> {current[:8]}: only main merged in, the PR's files unchanged, diff guard read again"
    log(text)
    hzlib.note(f"sm queue: {text}")
    return current


def plan_guard(item: dict, earlier, refusal: list[str]):
    """The last check before a core merge: an earlier guard, then the main plan check of exactly this head on current
    the merge rule (main_plan.gap). A refusal leaves its reason in `refusal`; train sees only False."""
    def guard() -> bool:
        if earlier is not None and not earlier():
            return False
        head = item.get("reviewed_head") or item.get("guarded_head") or ""
        authorization = item.get("guard_authorization") or {}
        if earlier is not None and authorization.get("head") == head:
            reason = main_plan.gap(item["pr"], head, authorized_base=authorization.get("base", ""))
        else:
            reason = main_plan.gap(item["pr"], head)
        if reason:
            refusal[:] = [reason]
        return not reason
    return guard


def merge_rule_now(item: dict) -> str:
    """The merge rule as the tick applies it to ITEM (`plan_guard`): its pinned head, and the operator authorization
    when it still holds for that head and base, so `sm why` never asks for an authorization that is already given."""
    head = item.get("reviewed_head") or item.get("guarded_head") or ""
    authorization = item.get("guard_authorization") or {}
    if head and authorization.get("head") == head:
        if authorization_current(item):
            return main_plan.gap(item["pr"], head, authorized_base=authorization.get("base", ""))
        return main_plan.gap(item["pr"], head, bumps=False)
    if covered := item.get("batch_authorized"):  # a batch with guard-authorized members (batch_queue)
        return main_plan.gap(item["pr"], head, authorized_blobs=covered)
    return main_plan.gap(item["pr"], head)


ASKS_EVERY = 300  # seconds between two reads of the tracker for the ask alarm
_asks_read = 0.0


def record_asks(now: float) -> None:
    """The combined ask alarm (`sm alarm asks`), at most every ASKS_EVERY seconds; a failure is logged, never stops merges."""
    global _asks_read
    if now - _asks_read < ASKS_EVERY:
        return
    _asks_read = now
    try:
        import importlib

        from steuermaschine.native import runtime

        # by name: an import statement would put the alarm code into the review digest of every queue writer
        asks = importlib.import_module("steuermaschine_heinzel.native.alarm_lib.asks")
        rt = runtime()
        labels = list(rt.settings.get("alarm_ask_labels") or asks.AskAlarmSettings.model_fields["alarm_ask_labels"].default)
        asks.record(rt, labels, now)
    except Exception as error:  # noqa: BLE001 - an alarm read must not stop merges
        log(f"ask alarm failed: {error!r}")


def renew_beads() -> None:
    """A new export of the tracker when the last is older than two minutes (`tasks_lib/export.py`), before the alarms that
    read it, and the alarm of a tracker that does not reach GitHub (`alarm_lib/trackersync.py`). A held tracker costs this
    tick at most the limit; a failure is logged, never stops merges."""
    try:
        import importlib

        from steuermaschine.native import runtime

        # by name, as the ask alarm: an import statement would put the tracker code into the review digest of every queue writer
        export = importlib.import_module("steuermaschine_heinzel.native.tasks_lib.export")
        sync = importlib.import_module("steuermaschine_heinzel.native.tasks_lib.sync")
        if why := export.refresh(sync.TrackerSync.of(runtime())):
            log(f"tracker export not renewed: {why}")
        importlib.import_module("steuermaschine_heinzel.native.alarm_lib.trackersync").record(runtime(), time.time())
    except Exception as error:  # noqa: BLE001 - the alarms read the last export; it must not stop merges
        log(f"tracker export failed: {error!r}")


def catch_up_flow(waits: Callable[[], bool] = lambda: False) -> None:
    """Every two minutes: what git and the answers kept of GitHub say and the flow record does not (`flow_lib/catch_up.py`).
    The loop calls it after a tick, not in it, and it ends when WAITS says that the queue has work: it never delays a merge."""
    try:
        import importlib

        from steuermaschine.native import runtime

        importlib.import_module("steuermaschine_heinzel.native.flow_lib.catch_up").tick(runtime(), waits)  # by name, as the ask alarm
    except Exception as error:  # noqa: BLE001 - a picture for people; it must not stop merges
        log(f"flow record failed: {error!r}")


def record_beadlint(now: float) -> None:
    """The net under the bead schema (`alarm_lib/beadlint.py`): lint and repair the beads created since the setting
    alarm_lint_since, one WARN for those still failing. Lints only when the beads changed; a failure is logged, never
    stops merges."""
    try:
        import importlib

        from steuermaschine.native import runtime

        # by name, as the ask alarm: an import statement would put the lint code into the review digest of every queue writer
        beadlint = importlib.import_module("steuermaschine_heinzel.native.alarm_lib.beadlint")
        rt = runtime()
        done = beadlint.record(rt, now, str(rt.settings.get("alarm_lint_since") or beadlint.SINCE))
        for line in (done or {}).get("fixed", []):
            log(f"bead lint fixed {line}")
        if waiting := (done or {}).get("waiting"):
            log(f"bead lint: a repair waits for the next tick: {waiting}")
    except Exception as error:  # noqa: BLE001 - an alarm read must not stop merges
        log(f"bead lint alarm failed: {error!r}")


def record_rc_timer(now: float) -> None:
    """The RC timer (`native/rc_timer.py`): once per 15-minute slot in rc_timer_hours it logs whether it would cut a release
    candidate; with rc_timer = live it starts that one `sm release drive` (locked). A failure is logged, never stops merges."""
    try:
        import importlib

        from steuermaschine.native import runtime

        # by name, as the ask alarm: an import statement would put the timer code into the review digest of every queue writer
        timer = importlib.import_module("steuermaschine_heinzel.native.rc_timer")
        ratings = sonar_main.red(SimpleNamespace(load=load))
        timer.slot(runtime(), now, {**(load().get("main_failure") or {}), **({"sonar": ratings} if ratings else {})}, core_facts.at_main().workflow_file, log, hzlib.note)
    except Exception as error:  # noqa: BLE001 - the timer must never stop merges
        log(f"rc timer failed: {error!r}")
    try:  # a changed rc_timer setting the running daemon does not see: ALERT rc-timer-mode-mismatch until it restarts
        import importlib

        from steuermaschine.native import runtime

        importlib.import_module("steuermaschine_heinzel.native.rc_timer").check_mode(runtime())
    except Exception as error:  # noqa: BLE001 - the check must never stop merges
        log(f"rc timer mode check failed: {error!r}")


def rebind_reviewed(now: float) -> None:
    """A row held only by its moved reviewed head, whose new head only merged main (clean merges, the same byte-exact
    own change: `rebind.py`), is queued at the new head; a failure is logged, never stops merges."""
    try:
        import importlib

        # by name, as the ask alarm: an import statement would put the re-bind code into the review digest of every queue writer
        importlib.import_module("steuermaschine_heinzel.native.queue_lib.rebind").tick(SimpleNamespace(**globals()), now)
    except Exception as error:  # noqa: BLE001 - a re-bind is a shortcut; the held row stays as it was
        log(f"reviewed-head re-bind failed: {error!r}")


def record_release_workflows() -> None:
    """Core's release workflows on main (`release_watch.py`): one conditional list read per tick, the ALERT
    release-workflow:FILE when the newest run of one ended failure or startup_failure; a failure is logged, never stops merges."""
    try:
        import importlib

        # by name, as the ask alarm: an import statement would put the watch code into the review digest of every queue writer
        importlib.import_module("steuermaschine_heinzel.native.queue_lib.release_watch").tick(log)
    except Exception as error:  # noqa: BLE001 - an alarm read must not stop merges
        log(f"release workflow watch failed: {error!r}")


def record_sm_main() -> None:
    """steuermaschine's own main (`release_watch.sm_tick`): one conditional list read per tick, the ALERT sm-main-red:FILE
    with the failed jobs while its newest CI run is red; a failure is logged, never stops merges."""
    try:
        import importlib

        # by name, as the ask alarm: an import statement would put the watch code into the review digest of every queue writer
        importlib.import_module("steuermaschine_heinzel.native.queue_lib.release_watch").sm_tick(log)
    except Exception as error:  # noqa: BLE001 - an alarm read must not stop merges
        log(f"watch of steuermaschine's main failed: {error!r}")


def record_stall_wake(now: float) -> None:
    """The stall predicates rc-due and coordinator-idle and the rationed coordinator wake (`stall_wake.py`, setting
    stall_wake: off, shadow by default, live); a failure is logged, never stops merges."""
    try:
        import importlib

        # by name, as the ask alarm: an import statement would put the wake code into the review digest of every queue writer
        importlib.import_module("steuermaschine_heinzel.native.queue_lib.stall_wake").tick(log, hzlib.note, now)
    except Exception as error:  # noqa: BLE001 - a stall read must not stop merges
        log(f"stall wake failed: {error!r}")


STALE_EVERY = 1800  # seconds between two reads of the open pull requests for the STALE alarm
STALE_TIMEOUT = 10.0  # seconds one GitHub read of the STALE alarm may take
_stale_read = 0.0


def record_stale(now: float) -> None:
    """The combined STALE alarm for old pull requests without green CI, at most every STALE_EVERY seconds; a failure is
    logged, never stops merges."""
    global _stale_read
    if now - _stale_read < STALE_EVERY:
        return
    _stale_read = now
    try:
        import importlib

        from steuermaschine.github import Gh
        from steuermaschine.native import runtime

        # by name, as the ask alarm: an import statement would put the alarm code into the review digest of every queue writer
        stale = importlib.import_module("steuermaschine_heinzel.native.alarm_lib.stale")
        prtable = importlib.import_module("steuermaschine_heinzel.native.status_lib.prtable")
        rt = runtime()
        repo = str(rt.settings.get("repo") or "")
        gh = Gh(rt.providers.commands, repo=repo, timeout=STALE_TIMEOUT, clock=rt.providers.clock)
        stale.record(gh, rt.providers.store, repo.split("/")[0], list(rt.settings.get("status_pr_repos") or prtable.DEFAULT_REPOS), now)
    except Exception as error:  # noqa: BLE001 - an alarm read must not stop merges
        log(f"stale alarm failed: {error!r}")


def merge_direct() -> None:
    """The shipped PRs of repositories without a merge queue (queue_lib/direct.py); a failure never stops merges."""
    try:
        import importlib

        from steuermaschine.native import runtime

        importlib.import_module("steuermaschine_heinzel.native.queue_lib.direct").tick(runtime(), log)
    except Exception as error:  # noqa: BLE001 - one repository's merge must not stop the Core queue
        log(f"direct merge failed: {error!r}")


PIN_HOLD_SECONDS = 600
"""How long the tick's answer whether a pinned failure holds merges is kept before it reads main's runs again."""


def record_pin_hold(now: float) -> None:
    """Keep for `queue list` (local files only) whether the pinned failure holds merges now: a later green pass on a
    descendant lets them through while the pin stays as evidence."""
    data = load()
    run = (data.get("main_failure") or {}).get("databaseId")
    if not run:
        if data.get("pin_hold"):
            update(pin_hold={})
        return
    known = data.get("pin_hold") or {}
    if known.get("run") == run and now - known.get("at", 0) < PIN_HOLD_SECONDS:
        return
    # a cancelled scheduled run's pin grants no checkpoint, descendant or rerun waiver: arming stays held, so say so
    holds = strict_red_recovery() or not (main_checkpoint.permits(state_path(), data["main_failure"]) or later_main_passes() or restored_by_rerun())
    update(pin_hold={"run": run, "holds": holds, "at": int(now)})


def tick(now: float | None = None) -> None:
    """Run one tick under the runner's queue lock: main's known-flake rerun, the owner asks, then GitHub auto-merge on
    every queued PR and the auto-revert of a red main (auto_arm.py; owner decision 2026-11-22), then the failed-check alarms."""
    from . import auto_arm

    now = time.time() if now is None else now
    try:
        log(gh_budget.summary())  # the calls of the previous tick by caller: which loop spends the GitHub budget
        gh_budget.CALLS.clear()
    except Exception as error:  # noqa: BLE001 - a log line never stops a tick
        log(f"gh budget line failed: {error!r}")
    try:  # one rerun of main's failed KNOWN jobs (policy 2026-11-07); a failure here never stops merges
        _main_rerun(auto=True)
    except Exception as error:
        log(f"main-rerun failed: {error!r}")
    unacquired.tick(SimpleNamespace(**globals()))  # before the arms: a run no runner ever took is not a failure of the code
    try:  # a needs-work row whose checks run again (or are green) at its unchanged pinned head is queued again, flags kept
        recheck_needs_work(load()["items"], hzlib.load("merge_train"), rerun=True)
    except Exception as error:  # noqa: BLE001 - a re-check must not stop merges
        log(f"needs-work re-check failed: {error!r}")
    try:  # settle the open batch, form the next (off by default); an import or tick failure never stops the arms
        from . import batch_queue

        batch_queue.batch_tick(SimpleNamespace(**globals()))
    except Exception as error:  # noqa: BLE001 - the batch queue is a shortcut; the single path stays
        log(f"batch queue failed: {error!r}")
    rebind_reviewed(now)  # before the arms: a reviewed row whose new head only merged main is queued at it
    auto_arm.tick(SimpleNamespace(**globals()))  # this module, also when loaded under another name
    try:  # after the arms: main_state may just have pinned or cleared a failure
        record_pin_hold(now)
    except Exception as error:  # noqa: BLE001 - a note for readers; it never stops merges
        log(f"pin-hold check failed: {error!r}")
    try:  # after the arms: they recorded which queued PRs a red main holds
        held_main.tick(SimpleNamespace(**globals()))
    except Exception as error:  # noqa: BLE001 - a rerun is extra; it never stops merges
        log(f"held-main-rerun failed: {error!r}")
    try:  # after the reruns: what still holds every PR and no running job will change
        standstill.tick(SimpleNamespace(**globals()), now)
    except Exception as error:  # noqa: BLE001 - an alarm never stops merges
        log(f"standstill alarm failed: {error!r}")
    try:
        closed_rows.tick(SimpleNamespace(**globals()))
    except Exception as error:  # noqa: BLE001 - housekeeping must not stop merges
        log(f"dropping closed rows failed: {error!r}")
    red_alarm.tick(SimpleNamespace(**globals()))  # after the arms: what they marked needs work is named in this tick
    merge_direct()
    record_flaky_main(now)
    record_stale(now)  # after the merges: a slow GitHub read never delays them
    record_release_workflows()  # one conditional read: a broken Release tag, Publish, tail, chain, candidate or Dev build run
    record_sm_main()  # one conditional read: a red main of steuermaschine itself blocks every sm release
    try:  # before the timer: it cuts nothing while main's ratings are red
        sonar_main.tick(SimpleNamespace(**globals()))
    except Exception as error:  # noqa: BLE001 - an alarm never stops merges
        log(f"main-sonar alarm failed: {error!r}")
    record_rc_timer(now)  # shadow logs what it would cut; live starts one locked `sm release drive` of the RC
    renew_beads()  # after the timer: a held tracker cost it a decision (23 Dec 2026)
    record_asks(now)
    record_beadlint(now)
    record_stall_wake(now)  # after the timer and every alarm of this tick: rc-due, coordinator-idle, the rationed wake


def train_tick(now: float | None = None) -> None:
    """RETIRED 2026-11-22 (auto-merge replaced it; no loop calls it): the serial train that updated, waited for and merged
    each queued PR itself. Kept with its tests only until the follow-up that deletes it and merge_train.py."""
    now = time.time() if now is None else now
    merge = hzlib.load("merge_train")
    try:  # one rerun of main's failed KNOWN jobs (policy 2026-11-07); a failure here never stops merges
        _main_rerun(auto=True)
    except Exception as error:
        log(f"main-rerun failed: {error!r}")
    record_asks(now)
    data = load()
    try:  # a needs-work row at its unchanged pinned head whose checks turned green is queued again
        recheck_needs_work(data["items"], merge)
    except Exception as error:  # noqa: BLE001 - a re-check must not stop merges
        log(f"needs-work re-check failed: {error!r}")
    ready = []
    for item in data["items"]:
        if item["status"] == "queued" and deps_met(item, data["items"]) and assess(item, merge) == "ready":
            ready.append(item)
    if not ready:
        queued = [i["key"] for i in data["items"] if i["status"] == "queued"]
        log("waiting: " + (f"none of {len(queued)} queued PRs is ready ({', '.join(queued)})" if queued else "queue has nothing queued"))
        return
    blocked = gate(ready, now, load())
    if blocked == "main's latest run is not green":
        batch = load().get("batch", {})
        if batch.get("prs") and load().get("red_batch") != batch and not (load().get("main_failure") and load().get("red_batch")):
            update(red_batch=batch)  # main went red after this batch: the fixer starts from these PRs
            log("main is red after batch: " + " ".join(batch["prs"]))
    elif not blocked and any(i["repo"] == hzlib.CORE for i in ready) and load().get("red_batch") and not load().get("main_failure"):
        update(red_batch={})
    others = [i for i in ready if i["repo"] != hzlib.CORE]
    if blocked == "main's latest run is not green" and red_main_fixes(ready):
        log(f"main is red; the fix goes alone: {', '.join(i['key'] for i in red_main_fixes(ready))}")
        ready, blocked = red_main_fixes(ready) + others, ""
    elif blocked == "main's latest run is not green" and (forward := fix_forward_ready(ready)):
        log(f"main is red; fix-forward goes alone: {forward[0]['key']} for main run {forward[0]['fix_forward_run']}")
        ready, blocked = forward + others, ""
    elif blocked == "main's latest run is not green" and (exceptions := red_main_exceptions(ready)):
        # A safety fix, measured mitigation or diagnostic never claims to repair red CI.
        rank = {"safety fix": 0, "mitigation": 1, "diagnostic": 2, "reviewed progress": 3}
        selected = min(exceptions, key=lambda i: rank[reviewed_exception(i)])
        log(f"main is red; {reviewed_exception(selected)} admitted (not a main fix): {selected['key']}")
        chosen = [item for item in exceptions if item.get("reviewed_progress_main")] if selected.get("reviewed_progress_main") else [selected]
        ready, blocked = chosen + others, ""
    elif blocked in ("merge freeze is on", "main's latest run is not green", "main CI evidence is unknown") and others:
        # core's main says nothing about another repo's merge: those go, core's wait
        log(f"core held, {blocked}; batch goes without it")
        ready, blocked = others, gate(others, now, load())
    if blocked:
        log(f"waiting: {blocked}{block_detail(blocked)}; {len(ready)} ready ({', '.join(i['key'] for i in ready)})")
        if blocked != load().get("blocked"):
            update(blocked=blocked)
        return
    ready = core_batch(ready)
    update(last_batch=now, blocked="")
    log("batch: " + ", ".join(i["key"] for i in ready))
    core = [item for item in ready if item["repo"] == hzlib.CORE]
    want_intent = (bool(wire.setting("queue_main_batch_publish")) and len(core) > 1
                   and all(not reviewed_exception(item) or item.get("reviewed_progress_main") for item in core))
    base = (hzlib.ghj("api", f"repos/{hzlib.CORE}/commits/main", default={}) or {}) if want_intent else {}
    base = base.get("sha", "") if isinstance(base, dict) else ""
    intent_commits = []
    published = False
    went, shas, fix_shas, merged_core = [], [], [], []
    for item in ready:
        if item.get("reviewed_progress_main") and not progress_anchor_unchanged(item.get("progress_anchor")):
            stuck_or_merged(item, "needs work", "completed main observation changed or unavailable; reassessment and requeue required")
            continue
        pinned = item.get("reviewed_head") or item.get("guarded_head") or ""
        if not pinned:  # queued before the guard's verdict was bound to a head: nothing proves which diff it read
            stuck_or_merged(item, "needs work", "no guarded head recorded; ship it again so the diff guard reads the head that merges")
            continue
        if item["repo"] == hzlib.CORE and not item.get("reviewed_head") and not item.get("expected_head"):
            pinned = repin_after_update(item, pinned)
        head_guard = {"expected_head": pinned}
        if item.get("guard_authorization"):
            head_guard["immediate_merge"] = True
            head_guard["pre_merge_guard"] = lambda item=item: authorization_current(item)
        if item.get("reviewed_progress_main"):
            authorized = head_guard.get("pre_merge_guard")  # an operator guard authorization on the lane's head holds too
            head_guard["pre_merge_guard"] = lambda item=item, authorized=authorized: (
                progress_anchor_unchanged(item.get("progress_anchor")) and (authorized is None or authorized()))
        plan_refusal: list[str] = []
        if item["repo"] == hzlib.CORE:  # the merge rule: checks green on the pinned head, main an ancestor of it, a verdict for protected paths
            head_guard["pre_merge_guard"] = plan_guard(item, head_guard.get("pre_merge_guard"), plan_refusal)
        merged, detail = merge.train(item["repo"], item["pr"], queue_core=item["repo"] == hzlib.CORE, **head_guard)
        record_queue_update(item, pinned, str(detail))
        if not merged and plan_refusal:
            detail = plan_refusal[0]
            log(f"{item['key']}: {detail}")
        if not merged and not plan_refusal and item["repo"] == hzlib.CORE and detail == merge.FREEZE_TIMEOUT:
            # Only the bounded freeze wait expired. Keep the existing pin and reassess from scratch next tick.
            update(item["key"], detail=detail)
            continue
        if not merged and merge_author.SETTING in str(detail):  # nothing is wrong with the PR: it waits for the account's setting
            update(item["key"], detail=detail)
            continue
        if not merged and item.get("merge_unknown") and str(detail).startswith("skip: MERGED"):
            merged, detail = True, pinned[:8]  # the earlier merge whose reply was lost did land: record it now
        if not merged and str(detail).startswith(merge.MERGE_UNKNOWN):
            update(item["key"], detail=detail, merge_unknown=True)  # stays queued: neither merged nor needs work
            text = f"#{item['key']} {detail}; the queue reads it again next tick and stops this batch"
            log(text)
            hzlib.note(f"sm queue: {text}")
            try:
                wire.raise_alarm(f"merge-unknown:{item['key']}", "ALERT", text)
            except Exception as error:  # noqa: BLE001 - the log and the note above already say it
                log(f"alarm failed: {error!r}")
            break  # main's state is uncertain: merge nothing more on top of it in this tick
        if merged and item.get("merge_unknown"):
            update(item["key"], merge_unknown=False)
            try:
                wire.clear_alarm(f"merge-unknown:{item['key']}")
            except Exception as error:  # noqa: BLE001 - a stale alarm is visible, not harmful
                log(f"alarm clear failed: {error!r}")
        if not merged and not item.get("reviewed_head") and str(detail).startswith("reviewed head changed"):
            detail = "head moved after the diff guard read it; ship it again" + str(detail)[len("reviewed head changed; independent review and requeue required"):]
        if merged:
            if item["repo"] == hzlib.CORE:
                merged_core.append(item["pr"])
            if want_intent and item["repo"] == hzlib.CORE:
                if commit := publish_intent(base, item):
                    intent_commits.append(commit)
            stuck_or_merged(item, "merged", detail)
            record_merge(item)
            if item.get("fix_forward_run"):  # only set when the lane admitted it past a red main
                runs = load().get("fix_forward_runs", {})
                update(fix_forward_runs={**runs, str(item["fix_forward_run"]): item["key"]})
                hzlib.note(f"sm queue: fix-forward #{item['key']} merged at {item['reviewed_head'][:8]} while main run {item['fix_forward_run']} is red; "
                           + "mapping " + ", ".join(f"{m['job']}={m['bead']}@#{m['pr']}" for m in item.get("fix_forward_map", []))
                           + "; pin clears only at this fix's green main run; a full main pass on a descendant lifts the hold")
            if item["repo"] == hzlib.CORE:
                if kind := reviewed_exception(item):
                    hzlib.note(f"sm queue: {kind} #{item['key']} merged (not a main fix); failed batch and release holds retained")
                    if item.get("reviewed_progress_main"):
                        history = load().get("progress_history", [])
                        update(progress_history=[*history, {"pr": item["key"], "head": item["reviewed_head"],
                            "main": main_commit(item), "at": int(now), "anchor": item["progress_anchor"]}])
                else:
                    went.append(item["key"])
                    commit = main_commit(item)
                    shas.append(commit or str(detail)[:8])
                    if commit and item.get("fixes_main"):
                        fix_shas.append(commit)
        elif (str(detail).startswith(("reviewed head changed", "head moved after the diff guard"))
              and (moved := repin_base_merges(item, pinned)) != pinned):  # update-prs.yml merged main in, and that is all
            update(item["key"], detail=f"pin moved to {moved[:8]}: only main merged in; the train merges it on a later tick")
        else:
            stuck_or_merged(item, "needs work", detail)
    if went:  # keep every member for attribution; intermediate admissions never claim full CI
        fields = {"batch": {"prs": went, "shas": shas, "at": int(now)}}
        if fix_shas and (pinned := load().get("main_failure")):
            fields["main_failure"] = {**pinned, "fixed_by": fix_shas}
        update(**fields)
        hzlib.note("sm queue: batch: " + " ".join(went))
    if want_intent and len(merged_core) > 1:
        published = publish_batch(base, merged_core)
    if intent_commits and not published:
        close_intents(base, intent_commits)



def publish_intent(base: str, item: dict) -> str:
    """Give only a planned multi-PR batch a bounded assembly grace after its actual squash merge."""
    try:
        return _publish_intent(base, item)
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        return ""  # Unknown publication never delays recording the actual merge or claims CI success.


def _publish_intent(base: str, item: dict) -> str:
    if not isinstance(base, str) or not main_batch.SHA.fullmatch(base):
        return ""
    identity = hzlib.ghj("api", "user", default={}) or {}
    if not isinstance(identity, dict) or type(identity.get("id")) is not int or identity["id"] != main_batch.PUBLISHER_ID:
        return ""
    info = hzlib.ghj("pr", "view", item["pr"], "-R", hzlib.CORE, "--json", "mergeCommit", default={}) or {}
    merged = info.get("mergeCommit") if isinstance(info, dict) else None
    commit = merged.get("oid") if isinstance(merged, dict) else None
    if not isinstance(commit, str) or not main_batch.SHA.fullmatch(commit) or commit == base:
        return ""
    code, _ = hzlib.gh("api", "--method", "POST", f"repos/{hzlib.CORE}/statuses/{commit}",
                     "-f", "state=pending", "-f", f"context={main_batch.CONTEXT}",
                     "-f", "description=Batch assembly only; full CI remains required until final proof",
                     "-f", f"target_url={main_batch.intent_url(base, commit)}")
    return commit if code == 0 else ""


def close_intents(base: str, commits: list[str]) -> None:
    """Best-effort close surviving pending intent; a crash instead expires within its fixed lifetime."""
    identity = hzlib.ghj("api", "user", default={}) or {}
    if not isinstance(identity, dict) or type(identity.get("id")) is not int or identity["id"] != main_batch.PUBLISHER_ID:
        return
    for commit in commits:
        rows = hzlib.ghj("api", f"repos/{hzlib.CORE}/commits/{commit}/statuses?per_page=100", default=[]) or []
        if not isinstance(rows, list):
            continue
        status = next((r for r in rows if isinstance(r, dict) and str(r.get("context", "")).casefold() == main_batch.CONTEXT), {})
        creator = status.get("creator")
        if (status.get("state") != "pending" or not isinstance(creator, dict)
                or type(creator.get("id")) is not int or creator["id"] != main_batch.PUBLISHER_ID
                or status.get("target_url") != main_batch.intent_url(base, commit)):
            continue  # never overwrite a published proof or another publisher's newer status
        hzlib.gh("api", "--method", "POST", f"repos/{hzlib.CORE}/statuses/{commit}",
                 "-f", "state=success", "-f", f"context={main_batch.CONTEXT}",
                 "-f", "description=Batch assembly closed without delegation; full CI is required",
                 "-f", f"target_url={main_batch.intent_url(base, commit)}")


def publish_batch(base: str, prs: list[str]) -> bool:
    """Publish only a verified contiguous merged prefix; unknown evidence leaves ordinary full CI."""
    try:
        return _publish_batch(base, prs)
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        log("batch proof malformed or unavailable; every unproven push keeps full CI")
        return False


def _publish_batch(base: str, prs: list[str]) -> bool:
    if (not isinstance(base, str) or not main_batch.SHA.fullmatch(base)
            or not isinstance(prs, list) or not 2 <= len(prs) <= MAX_CORE_BATCH
            or not all(isinstance(number, str) and re.fullmatch(r"[1-9][0-9]*", number) for number in prs)):
        return False
    identity = hzlib.ghj("api", "user", default={}) or {}
    if not isinstance(identity, dict) or type(identity.get("id")) is not int or identity["id"] != main_batch.PUBLISHER_ID:
        return False
    members = []
    for number in prs:
        info = hzlib.ghj("pr", "view", number, "-R", hzlib.CORE, "--json", "mergeCommit", default={}) or {}
        commit = (info.get("mergeCommit") or {}).get("oid", "")
        if not isinstance(commit, str) or not main_batch.SHA.fullmatch(commit):
            return False
        members.append([int(number), commit])
    if not main_batch._valid_members(members) or base in {member[1] for member in members}:
        return False

    def get(endpoint):
        return hzlib.ghj("api", f"repos/{hzlib.CORE}/{endpoint}", default={}) or {}

    if not main_batch._valid_history({"base": base, "prs": members}, get):
        log("batch ancestry is not the actual contiguous merged prefix; full CI retained")
        return False
    final = members[-1][1]
    found = None
    for attempt in range(7):
        payload = hzlib.ghj("api", f"repos/{hzlib.CORE}/{core_facts.at_main().workflow_runs}?event=push&branch=main&head_sha={final}&per_page=100", default={}) or {}
        runs = payload.get("workflow_runs", [])
        matches = [r for r in runs if isinstance(r, dict) and str(r.get("display_title", "")).startswith(main_batch.PREFIX) and main_batch.valid_run(r, {"run": r.get("id"), "prs": members})]
        if len(matches) == 1:
            found = matches[0]
            break
        if attempt < 6:
            hzlib.sleep(5)
    if not found:
        log("batch proof unavailable; every push keeps full CI")
        return False
    url = main_batch.proof_url(base, members, found["id"])
    # The final attestation must exist first; consumers also require its aggregate-base marker.
    for _, commit in [members[-1], *members[:-1]]:
        code, _ = hzlib.gh("api", "--method", "POST", f"repos/{hzlib.CORE}/statuses/{commit}",
                         "-f", "state=success", "-f", f"context={main_batch.CONTEXT}",
                         "-f", "description=Batch identity only; full CI is recorded by the linked run",
                         "-f", f"target_url={url}")
        if code:
            log("batch proof incomplete; unproven pushes keep full CI")
            return False
    # Proof identity is independent of ordinary/failed batch attribution and reviewed progress history.
    update(batch_proof={"base": base, "final_run": found["id"], "members": members})
    return True


def site_only(item: dict) -> bool:
    """Same test as the CI workflow's site_only: such a PR runs the site's tests alone and cannot break the app's, so it isn't capped."""
    info = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "files", default={}) or {}
    paths = [f["path"] for f in info.get("files", []) if isinstance(f, dict)]
    return bool(paths) and all(SITE_PATH.fullmatch(p) and not SITE_EXCEPT.fullmatch(p) for p in paths)


def core_batch(ready: list[dict]) -> list[dict]:
    """Keep at most MAX_CORE_BATCH core PRs; site-only PRs go first, then queue-first.txt order."""
    first = FIRST.read_text().split() if FIRST.exists() else []
    rank = {key: place for place, key in enumerate(first)}
    core = [i for i in ready if i["repo"] == hzlib.CORE]
    site = [i for i in core if site_only(i)]
    app = sorted((i for i in core if i not in site), key=lambda i: rank.get(i["key"], len(first)))
    return (site + app)[:MAX_CORE_BATCH] + [i for i in ready if i["repo"] != hzlib.CORE]


def tools_changed_at() -> float:
    return wire.code_changed_at(__file__)  # moved: the loop restarts itself when any file next to this module changed


def queue_stamp() -> tuple | None:
    """Cheap identity for the queue's atomic file replacement, without reading GitHub or queue contents."""
    try:
        info = state_path().stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except FileNotFoundError:
        return None
    except OSError:
        return ("unreadable",)


LOOK = settled.Look()


def awaited() -> list[settled.Head]:
    """What the loop looks at while it waits; nothing when that cannot be told."""
    try:
        timer = json.loads(statedir.path("rc-timer.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        timer = None
    try:
        return LOOK.choose(settled.waiting(load()["items"], timer, hzlib.CORE, core_facts.aggregate_or_empty))
    except Exception as error:  # noqa: BLE001 - a look is a convenience: the normal beat goes on
        log(f"no looks before the next tick: {error!r}")
        return []


def wait_for_tick(interval: float, started: float) -> str:
    """Wake an idle runner on local events, and when the one thing a queued PR or the build timer waits for has happened
    (settled.py); unchanged state keeps the normal remote polling interval.

    Events during an active tick are still handled by the normal next tick. This wait never changes remote checks,
    holds, the queue file or lock ownership, and every awakened tick runs all existing gates.
    """
    deadline = time.monotonic() + interval
    stamp, frozen = queue_stamp(), hzlib.merge_frozen()
    begun, heads, look_at = time.monotonic(), awaited(), time.monotonic() + settled.LOOK_SECONDS
    while (remaining := deadline - time.monotonic()) > 0:
        hzlib.sleep(min(1.0, remaining))
        if tools_changed_at() != started:
            return "tools changed"
        if queue_stamp() != stamp:
            return "queue changed"
        now_frozen = hzlib.merge_frozen()
        if frozen and not now_frozen:
            return "merge hold released"
        if now_frozen and not frozen:
            return "merge freeze started"
        frozen = now_frozen
        if heads and time.monotonic() >= look_at and deadline - time.monotonic() > settled.ANSWER_SECONDS:
            try:
                happened = LOOK.ended(heads)
            except Exception as error:  # noqa: BLE001 - a look is a convenience: the normal beat goes on
                log(f"no more looks before the next tick: {error}")
                heads, happened = [], ""
            if happened:
                return f"{happened} after {time.monotonic() - begun:.0f} s"
            look_at = time.monotonic() + settled.LOOK_SECONDS
    return ""


def pr_words(tokens: list[str]) -> list[list[str]]:
    """`393 "plugins 38"` and `393 plugins 38` both mean two PRs."""
    out, held = [], []
    for token in tokens:
        parts = token.split()
        if len(parts) == 1 and parts[0] in hzlib.queue_repos() and parts[0]:
            held = parts
            continue
        out.append(held + parts)
        held = []
    return out


def guard_findings(repo: str, number: str):
    """hz-diff-guard's findings for a PR (None when its diff can't be read) and the text to show for them."""
    guard = hzlib.load("diff_guard")
    found = guard.check(repo, number)
    return found, guard.render(f"{repo}#{number}", found)


def guard_base(repo: str, number: str) -> str:
    info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "baseRefOid", default={})
    base = info.get("baseRefOid") if isinstance(info, dict) else None
    return base if isinstance(base, str) and re.fullmatch(r"[0-9a-f]{40}", base) else ""


def findings_digest(found: list) -> str:
    return hashlib.sha256(json.dumps(sorted(found), separators=(",", ":")).encode()).hexdigest()


def own_diff_digest(repo: str, head: str) -> str:
    """The digest of HEAD's own change, read from Git (`own_diff.digest`): what an operator guard authorization is bound
    to. The same call at the authorization and at `sm pr update`'s carry; '' when unreadable (fail closed)."""
    from . import own_diff

    return own_diff.digest(repo, head)


def own_change_carried(repo: str, old: str, new: str) -> str:
    """Why NEW does not carry OLD's own change (`own_diff.carried`: only merges of main after OLD, the same byte-exact
    own diff); '' when it does."""
    from . import own_diff

    return own_diff.carried(repo, old, new)


def authorization_current(item: dict) -> bool:
    repo, pr = item["repo"], item["pr"]
    auth = item["guard_authorization"]
    if not auth.get("base") or guard_base(repo, pr) != auth["base"] or pr_head(repo, pr) != auth["head"]:
        return False
    found, _ = guard_findings(repo, pr)
    return bool(found is not None and findings_digest(found) == auth["digest"]
                and guard_base(repo, pr) == auth["base"] and pr_head(repo, pr) == auth["head"])


def pr_head(repo: str, number: str) -> str:
    """The PR's current head SHA, or empty when it cannot be read."""
    info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "headRefOid", default={}) or {}
    head = info.get("headRefOid", "") if isinstance(info, dict) else ""
    return head if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head) else ""


def expected_head_problem(args: Any, checked_head: str, reviewed: str, normal_head: str | None, other_lane: bool,
                          lane_head: str = "", authorized: bool = False, overridden: bool = False) -> str:
    """Why `--expected-head` cannot be used here, one cause per answer ("" when it can). With --reviewed it needs
    --reviewed-head naming the same SHA: the review and the operator pin then bind one head. With --fixes-main or a
    main-failure lane it is only the pin of an operator decision, and names the lane's own head (LANE_HEAD): a guard
    authorization or, for --fixes-main, an override."""
    if not re.fullmatch(r"[0-9a-f]{40}", checked_head):
        return "needs the head SHA: the full 40 characters, or at least 7 of one PR's head"
    if len(args.pr) != 1:
        return "takes exactly one PR"
    if other_lane or getattr(args, "fixes_main", False):
        if getattr(args, "fix_forward", False) or getattr(args, "fix_for", None) or getattr(args, "dry_run", False):
            return "is for a normal PR, not with --fix-forward"
        if not authorized and (other_lane or not overridden):
            return ("with --fixes-main or a main-failure lane is only the pin of --authorize-guard REASON (or of --override with --fixes-main): add it, or drop "
                    "--expected-head (the lane's own head option pins the PR)")
        if lane_head and lane_head != checked_head:
            return "with a main-failure lane or --reviewed-head must name the same full SHA as the lane's head"
        normal_head = normal_head or lane_head or None
    if (reviewed or normal_head) and normal_head != checked_head:
        return "with --reviewed needs --reviewed-head naming the same full SHA"
    repo = hzlib.split_key(args.pr[0])[0]
    if hzlib.requires_independent_review(repo):
        return f"is not for {repo}, which requires independent review: use --reviewed REASON --reviewed-head SHA"
    return ""


def pr_open_state(repo: str, number: str) -> str:
    """OPEN, MERGED or CLOSED, or empty when it cannot be read."""
    info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "state", default={}) or {}
    state = info.get("state", "") if isinstance(info, dict) else ""
    return state.upper() if isinstance(state, str) else ""



HEAD_SETTLE_STEP = 5
SHORT_SHA = re.compile(r"[0-9a-f]{7,39}")


def resolve_short_head(words: Any, prefix: str) -> tuple[str, str]:
    """(full head, "") when PREFIX is an exact prefix of the PR's current head and of no other commit of the PR, else
    ("", why). Waits up to HEAD_SETTLE_SECONDS while GitHub has not yet shown a just pushed head."""
    repo, number, _ = hzlib.split_key(words)
    deadline = time.time() + hzlib.HEAD_SETTLE_SECONDS
    while True:
        info = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "headRefOid,commits", default={}) or {}
        info = info if isinstance(info, dict) else {}
        head = str(info.get("headRefOid") or "")
        oids = {str(c.get("oid") or "") for c in (info.get("commits") or []) if isinstance(c, dict)}
        matches = {oid for oid in oids | {head} if oid and oid.startswith(prefix)}
        if len(matches) > 1:
            return "", f"{prefix} is ambiguous: it starts {len(matches)} commits of the PR; give more characters or the full SHA"
        if matches == {head} and re.fullmatch(r"[0-9a-f]{40}", head):
            return head, ""
        if time.time() >= deadline:
            shown = f"the PR head is {head[:12]}" if head else "the PR head is unreadable"
            return "", f"{prefix} is not the head of the PR ({shown}); give the head SHA"
        hzlib.sleep(HEAD_SETTLE_STEP)


def settled_guard(repo: str, number: str, checked_head: str | None, authorization: Any) -> tuple[str, str, Any, str]:
    """(head, operator base, findings, shown) of one guard read on a head that did not move during the read and, with
    CHECKED_HEAD, is that head. Right after a push GitHub may report the old head for a while: read again for up to
    HEAD_SETTLE_SECONDS (bounded), then hand the last read to the caller, which refuses it."""
    deadline = time.time() + hzlib.HEAD_SETTLE_SECONDS
    while True:
        head = pr_head(repo, number)
        base = guard_base(repo, number) if authorization else ""
        found, shown = guard_findings(repo, number)
        steady = bool(head) and pr_head(repo, number) == head
        if (steady and (not checked_head or checked_head == head)) or time.time() >= deadline:
            return head if steady else "", base, found, shown
        hzlib.sleep(HEAD_SETTLE_STEP)


def entry_of(data: dict[str, Any], key: str) -> dict[str, Any]:
    """The entry of the PR KEY that did not merge yet, or {}."""
    return next((i for i in data["items"] if i["key"] == key and i.get("status") != "merged"), {})


def main_recorded_red() -> str:
    """The run that makes main red in the queue's state, as its tick wrote it ('' when none does): the failed one, else the one
    with red ratings of Sonar. GitHub is not asked."""
    data = load()
    if run := (data.get("main_failure") or {}).get("databaseId"):
        return f"run {run}"
    ratings = data.get(sonar_main.STATE) or {}
    return f"the Sonar ratings of run {ratings.get('run')}" if ratings.get("alarm") else ""


def audited(record: dict[str, Any]) -> bool:
    """RECORD, an override that goes over to a new head, stands in the audit log."""
    try:
        overrides.audit(record)
    except OSError:
        return False
    return True


def add(args) -> int:
    """Queue the PRs. A PR whose diff weakens a check (hz-diff-guard) is refused unless `--reviewed "reason"` is given, which
    queues it and notes the reason. What the entry of a PR has and the command does not name stays (`marks`). Returns 1 when
    any PR was refused."""
    from . import auto_arm, marks, revert_recovery

    short = getattr(args, "expected_head", None)
    if short and SHORT_SHA.fullmatch(short) and len(args.pr) == 1:
        full, why = resolve_short_head(args.pr[0], short)
        if why:
            print(f"refused: --expected-head {why}", file=sys.stderr)
            return 1
        args.expected_head = full
    after = [hzlib.split_key(a)[2] for a in args.after]
    reviewed = (getattr(args, "reviewed", None) or "").strip()
    diagnostics = (getattr(args, "diagnostics_main", None) or "").strip()
    safety_fix = (getattr(args, "safety_fix_main", None) or "").strip()
    mitigation = (getattr(args, "mitigation_main", None) or "").strip()
    progress = (getattr(args, "reviewed_progress_main", None) or "").strip()
    evidence = (getattr(args, "mitigation_evidence", None) or "").strip()
    if mitigation and not evidence:
        print("refused: --mitigation-main requires --mitigation-evidence of the measured improvement", file=sys.stderr)
        return 1
    if getattr(args, "mitigation_evidence", None) is not None and not mitigation:
        print("refused: --mitigation-evidence requires --mitigation-main", file=sys.stderr)
        return 1
    purposes = (("diagnostics-main", "diagnostic-head", diagnostics), ("safety-fix-main", "safety-head", safety_fix), ("mitigation-main", "mitigation-head", mitigation), ("reviewed-progress-main", "progress-head", progress))
    for option, head_option, purpose in purposes:
        if getattr(args, option.replace("-", "_"), None) is not None and not purpose:
            print(f"refused: --{option} needs a purpose", file=sys.stderr)
            return 1
        head = (getattr(args, head_option.replace("-", "_"), None) or "").strip()
        if head and not purpose:
            print(f"refused: --{head_option} requires --{option}", file=sys.stderr)
            return 1
        if purpose and (not reviewed or not re.fullmatch(r"[0-9a-f]{40}", head) or len(args.pr) != 1 or hzlib.split_key(args.pr[0])[0] != hzlib.CORE or getattr(args, "fixes_main", False)):
            print(f"refused: --{option} requires one core PR, --reviewed independent review, --{head_option} SHA, and no --fixes-main", file=sys.stderr)
            return 1
    normal_head = getattr(args, "reviewed_head", None)
    fix_forward = getattr(args, "fix_forward", False) or getattr(args, "fix_for", None) or getattr(args, "dry_run", False)
    checked_head = getattr(args, "expected_head", None)
    authorization = getattr(args, "authorize_guard", None)
    # A main-failure lane and --fixes-main --reviewed-head pin the PR themselves: an operator guard authorization binds that same head.
    lane_head = next(((getattr(args, head_option.replace("-", "_"), None) or "").strip() for _, head_option, purpose in purposes if purpose), "")
    lane_pin = lane_head or ((normal_head or "") if getattr(args, "fixes_main", False) else "")
    if authorization is not None and not fix_forward and not checked_head and re.fullmatch(r"[0-9a-f]{40}", lane_pin):
        checked_head = lane_pin
    if authorization is not None and (not authorization.strip() or not checked_head or fix_forward):
        print("refused: --authorize-guard requires an operator reason and a pinned head: --expected-head SHA, or the head of a "
              "main-failure lane (--progress-head, --diagnostic-head, --safety-head, --mitigation-head) or of --fixes-main "
              "--reviewed-head; not with --fix-forward", file=sys.stderr)
        return 1
    gate_override = getattr(args, "override", None)
    if gate_override is not None or getattr(args, "reason", None) is not None:
        why = overrides.problem(overrides.QUEUE, gate_override, getattr(args, "reason", None))
        if not why and (len(args.pr) != 1 or fix_forward or not re.fullmatch(r"[0-9a-f]{40}", checked_head or "")):
            why = "--override needs exactly one PR and its exact head: --expected-head SHA; not with --fix-forward"
        if why:
            print(f"refused: {why}", file=sys.stderr)
            return 1
    updated_from = getattr(args, "updated_from", None) or ""  # only `sm pr update` says it: its new head adds main to this one
    by_hand = getattr(args, "by_hand", None) or ""  # and this instead, when the new head may hold more than main
    if updated_from and (by_hand or not (checked_head and re.fullmatch(r"[0-9a-f]{40}", updated_from))):
        print("refused: --updated-from is not for a person: `sm pr update` queues a PR again with it", file=sys.stderr)
        return 1
    if checked_head is not None and (why := expected_head_problem(args, checked_head, reviewed, normal_head, bool(fix_forward) or any(p for _, _, p in purposes),
                                                                  lane_pin, authorization is not None, gate_override is not None)):
        print(f"refused: --expected-head {why}", file=sys.stderr)
        return 1
    if normal_head is not None and (
        not reviewed or not re.fullmatch(r"[0-9a-f]{40}", normal_head)
        or len(args.pr) != 1
        or fix_forward or any(purpose for _, _, purpose in purposes)
    ):
        print("refused: --reviewed-head requires one normal PR, --reviewed reason and a full SHA", file=sys.stderr)
        return 1
    if normal_head is not None and getattr(args, "fixes_main", False) and hzlib.split_key(args.pr[0])[0] != hzlib.CORE:
        print("refused: --fixes-main with --reviewed-head is Core only", file=sys.stderr)
        return 1
    if fix_forward:
        return add_fix_forward(args, reviewed, after)
    purpose = safety_fix or mitigation or diagnostics or progress
    kind = "safety fix" if safety_fix else "mitigation" if mitigation else "diagnostic" if diagnostics else "reviewed progress"
    head_option = "safety-head" if safety_fix else "mitigation-head" if mitigation else "diagnostic-head" if diagnostics else "progress-head"
    if normal_head:
        head_option, kind = "reviewed-head", "reviewed"
    expected_head = normal_head or (getattr(args, head_option.replace("-", "_"), None) or "").strip()
    progress_anchor = completed_main_anchor() if progress else {}
    if progress and not progress_anchor:
        print("refused: reviewed progress requires a known completed main observation", file=sys.stderr)
        return 1
    refused, queued = 0, []
    held_keys: set[str] = set()
    still_held: dict[str, str] = {}
    by_entry: set[str] = set()  # past the diff guard only by the authorization in the entry they have
    done: dict[str, str] = {}  # what to print once the entry is saved
    for words in args.pr:
        repo, number, key = hzlib.split_key(words)
        if (state := pr_open_state(repo, number)) and state != "OPEN":  # a bare number names a Core PR: an old one is never queued again
            others = [i["key"] for i in load()["items"] if str(i.get("pr")) == number and i.get("repo") != repo and i.get("status") != "merged"]
            print(f"refused {key}: the PR is {state.lower()}, nothing queued" + (f"; did you mean {' or '.join(others)}?" if others else ""), file=sys.stderr)
            refused += 1
            continue
        if held := direct.refusal(direct.running_store(), repo, number):
            if not checked_head or held.startswith(direct.UNREADABLE):
                print(f"refused {key}: {held}", file=sys.stderr)
                refused += 1
                continue
            # an update moves what a person released and releases nothing itself: a hold that was set since the entry was made stays
            if not (updated_from or by_hand) or (updated_from and direct.released(direct.running_store(), repo, number) == updated_from):
                held_keys.add(key)
            else:
                still_held[key] = held
        # the guard's verdict is bound to this head (the merge refuses any other); a just pushed head may need a moment to show
        guarded_head, operator_base, found, shown = settled_guard(repo, number, checked_head, authorization)
        if authorization and (not operator_base or guard_base(repo, number) != operator_base or found is None):
            print(f"refused {key}: operator authorization requires a readable diff and an unchanged base", file=sys.stderr)
            refused += 1
            continue
        if not guarded_head or (checked_head and checked_head != guarded_head):  # settled_guard read it twice: unmoved
            print(f"refused {key}: the PR head is unreadable or moved while the diff guard read it (read again for "
                  f"{hzlib.HEAD_SETTLE_SECONDS} s); ship it again", file=sys.stderr)
            refused += 1
            continue
        guard_digest = "" if found is None else findings_digest(found)
        authorized = authorization or marks.authorization(entry_of(load(), key), guarded_head, guard_digest)
        if found is None or found:
            print(shown, file=sys.stderr)
            reviewed_recovery = reviewed and expected_head and (purpose or getattr(args, "fixes_main", False))
            if not hzlib.requires_independent_review(repo) and (found is None or not (authorized or reviewed_recovery)):
                repair = getattr(args, "fixes_main", False) or (updated_from and entry_of(load(), key).get("fixes_main"))
                again = auto_arm.authorize_command({"key": key, "pr": number, "guarded_head": guarded_head, "fixes_main": repair})
                print(f"refused {key}: read and resolve the findings, or the operator authorizes them (a readable diff): {again}", file=sys.stderr)
                refused += 1
                continue
            if not reviewed and not authorized:
                print(f"refused {key}: fix the change, or review it and add --reviewed \"reason\"", file=sys.stderr)
                refused += 1
                continue
            if not (authorization or (reviewed if hzlib.requires_independent_review(repo) else reviewed_recovery)):
                by_entry.add(key)
        if repo == hzlib.CORE and (why := main_plan.queue_gap(number, guarded_head)):
            print(f"refused {key}: {why}; nothing queued", file=sys.stderr)
            refused += 1
            continue
        if repo in (hzlib.CORE, hzlib.PLUGINS):
            meta = hzlib.ghj("pr", "view", number, "-R", repo, "--json", "title,body", default={}) or {}
            notes = hz_combine_notes.problems(meta.get("title", ""), meta.get("body", ""))
            if notes:
                print(f"refused {key}: " + "; ".join(notes) + " (not bypassable by --reviewed; fix the PR body)", file=sys.stderr)
                refused += 1
                continue
        reviewed_head = ""
        if expected_head:
            reviewed_head = guarded_head
            if reviewed_head != expected_head:
                print(f"refused {key}: current {kind} head differs from --{head_option}; independent review required", file=sys.stderr)
                refused += 1
                continue
            if normal_head:
                hzlib.note(f"sm queue: #{key} pinned to {reviewed_head}; independent review: {reviewed}")
            else:
                hzlib.note(f"sm queue: {kind} #{key} at {reviewed_head}, not a main fix; purpose: {purpose}; independent review: {reviewed}")
            if mitigation:
                hzlib.note(f"sm queue: mitigation #{key} measured evidence: {evidence}; underlying main failure remains unresolved")
        if (found is None or found) and reviewed:
            what = "unreadable diff" if found is None else ", ".join(sorted({f[2] for f in found}))
            hzlib.note(f"sm queue: {key if repo != hzlib.CORE else '#' + key} queued past the diff guard ({what}), reviewed: {reviewed}")
        queued = [i for i in queued if i["key"] != key]
        queued.append({"key": key, "repo": repo, "pr": number, "after": after, "status": "queued", "detail": "", "reruns": 0, "noted": "", "added": int(time.time()), "fixes_main": bool(getattr(args, "fixes_main", False)), "diagnostics_main": diagnostics, "safety_fix_main": safety_fix, "mitigation_main": mitigation, "mitigation_evidence": evidence, "reviewed_progress_main": progress, "progress_anchor": progress_anchor, "reviewed_head": reviewed_head, "guarded_head": guarded_head, "bead": (getattr(args, "bead", "") or "").strip(),
                       "guard_digest": guard_digest})
        if checked_head and (authorization or gate_override or found is None or found):
            # the operator's head pin stays only where a decision is bound to that head (a guard authorization, an
            # override, findings or an unreadable diff); a clean plain PR is pinned by its guarded head alone, as a
            # plain row (the batch queue reads such rows; the check above still refused a moved head)
            queued[-1]["expected_head"] = checked_head
        if authorization and found is not None:  # clean too: the merge rule's protected paths need this pin
            findings = sorted({f[2] for f in found})
            # own_diff: the PR's own change the operator read; the queue may merge main into the branch and carry the
            # authorization only while it is unchanged ('' when unreadable: the authorization then stays bound to the head)
            queued[-1]["guard_authorization"] = {"head": checked_head, "base": operator_base, "digest": findings_digest(found), "reason": authorization.strip(), "findings": findings,
                                                 "own_diff": own_diff_digest(repo, guarded_head)}
            hzlib.note(f"sm queue: {key} at {checked_head}; operator authorized (diff guard findings: {', '.join(findings) or 'none'}): {authorization.strip()}")
        main_facts: dict[str, Any] = {}
        advice = None
        if gate_override == main_red.GATE:
            if why := main_red.publication_problem(repo, number):
                print(f"refused {key}: --override {gate_override}: {why}; nothing queued", file=sys.stderr)
                queued.pop()
                refused += 1
                continue
            red = main_red_jobs()
            if not red or not red.get("jobs"):
                print(f"refused {key}: --override {gate_override}: main has no proven red run with failed jobs to override; nothing queued", file=sys.stderr)
                queued.pop()
                refused += 1
                continue
            main_facts = main_red_facts(red)
            try:
                advice = main_red.advise(SimpleNamespace(**globals()), queued[-1])
            except Exception as error:  # noqa: BLE001 - the advice is evidence; an unreadable one is recorded as such
                advice = main_red.Advice(False, [f"advice unreadable: {error!r}"])
        if gate_override:
            record = overrides.entry(overrides.QUEUE, gate_override, args.reason, repo=repo, pr=int(number), head=checked_head, **main_facts)
            if advice is not None:
                record["advice"] = {"fits": advice.fits, "line": advice.line(), **advice.evidence}
            try:
                overrides.audit(record)
            except OSError:
                print(f"refused {key}: --override {gate_override}: the audit log cannot be written; nothing queued", file=sys.stderr)
                queued.pop()
                refused += 1
                continue
            queued[-1]["override"] = record
            hzlib.note(f"sm queue: {key} at {checked_head}; operator override of {gate_override}: {args.reason.strip()}")
            if advice is not None and not advice.fits:
                print(f"warning {key}: --override {gate_override} against the advice: {advice.line()}", file=sys.stderr)
        done[key] = (f"queued {key}" + (f" after {', '.join(after)}" if after else "")
                     + (f"; OVERRIDE {gate_override} by the operator at {checked_head}" if gate_override else ""))
    if queued:
        with state_lock():
            data = load()  # a remote diff/head read may overlap a tick that pins a main failure
            red_by = main_recorded_red()
            # an update by `sm pr update` moves an entry and makes none: one that was dropped meanwhile stays dropped
            left = [i for i in queued if (updated_from or by_hand) and not entry_of(data, i["key"])]
            queued = [i for i in queued if i not in left]
            marked = [(i, *marks.keep(i, entry_of(data, i["key"]), red_by, updated_from, by_hand)) for i in queued]
            # the entry was read before the lock: when it went away since (`sm queue drop` takes an authorization back) or changed,
            # nothing lets the findings pass any more
            gone = [i for i in queued if i["key"] in by_entry and not i.get("guard_authorization")]
            queued = [i for i in queued if i not in gone]
            unwritten = [i for i in queued if updated_from and (i.get("override") or {}).get("carried_from") == updated_from and not audited(i["override"])]
            queued = [i for i in queued if i not in unwritten]
            for item in queued:
                revert_recovery.follow(data, item, updated_from)
            if queued:
                keys = {i["key"] for i in queued}
                known = {i["key"]: i for i in data["items"] if i["key"] in keys}
                data["items"] = [i for i in data["items"] if i["key"] not in keys] + queued
                save(data)
                note_flow([(known.get(i["key"]), i) for i in queued])
        for item in left:
            print(f"refused {item['key']}: it left the queue while its new head was read; nothing queued. To queue it: {auto_arm.queue_command({'key': item['key']})}", file=sys.stderr)
            refused += 1
        for item in gone:
            print(f"refused {item['key']}: the authorization in its queue entry went away while the diff was read; nothing queued. The operator authorizes the findings again: "
                  f"{auto_arm.authorize_command(item)}", file=sys.stderr)
            refused += 1
        for item in unwritten:
            print(f"refused {item['key']}: the audit log cannot be written, so its override is not carried to {item['guarded_head'][:12]}; nothing queued", file=sys.stderr)
            refused += 1
        for item, kept, lost in marked:
            if item not in queued:
                continue
            key = item["key"]
            print(done[key] + (f"; not merged: {still_held[key]}" if key in still_held else ""))
            if kept:
                print(f"{key} keeps what it was queued with: {', '.join(kept)}")
            for line in lost:
                print(f"{key}: {line}", file=sys.stderr)
        for item in queued:  # after the entry: one that is not released is refused at the merge
            if item["key"] not in held_keys:
                continue
            try:
                store, clock = direct.running()
                direct.release(store, clock, item["repo"], item["pr"], item["guarded_head"])
                print(f"released {item['key']} at {item['guarded_head'][:12]}, no other head: it was held by sm ship --hold")
            except direct.HoldFailed as error:
                print(f"refused {item['key']}: {error}", file=sys.stderr)
                refused += 1
    return 1 if refused else 0


def proposed_mapping() -> str:
    """4sl: a --for line from main's failing jobs and the KNOWN registry, to check and pass by hand (never applied).
    Any failing job the registry does not know means no proposal at all."""
    from . import known_failures as hz_digest

    red = main_red_jobs()
    if not red:
        return "  no proposal: no proven red main run with failed jobs"
    known = known_registry()
    bead_of: Any = hz_digest.known_bead  # the moved registry reader is untyped (debt)
    beads = {job: bead_of([job], known) for job in red["jobs"]}
    if unknown := [job for job, bead in beads.items() if not bead]:
        return f"  no proposal: failing main job(s) of run {red['run']} not in the KNOWN registry: {', '.join(unknown)}"
    line = ";".join(f"{job}={str(bead).removeprefix('heinzel-management-')}" for job, bead in beads.items())
    return f"  proposed from the KNOWN registry: --for \"{line}\"  (check each bead; pass it yourself)"


def add_fix_forward(args, reviewed: str, after: list[str]) -> int:
    """`add --fix-forward --for MAP [--reviewed R] [--dry-run] N`: check the lane's rules now, print each, queue on pass."""
    if not getattr(args, "fix_forward", False):
        print("refused: --for and --dry-run belong to --fix-forward", file=sys.stderr)
        return 1
    if len(args.pr) != 1 or hzlib.split_key(args.pr[0])[0] != hzlib.CORE or after:
        print("refused: --fix-forward takes exactly one core PR and no --after", file=sys.stderr)
        return 1
    try:
        mapping = parse_mapping(getattr(args, "fix_for", None) or [])
    except ValueError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    if not mapping:
        print("refused: --fix-forward needs --for \"JOB=BEAD[@PR]\" for every failing main job", file=sys.stderr)
        print(proposed_mapping(), file=sys.stderr)
        return 1
    repo, number, key = hzlib.split_key(args.pr[0])
    found, shown = guard_findings(repo, number)
    guard_pass = found == []
    print(f"sm head guard: {'PASS' if guard_pass else 'FLAG or unreadable'}" + ("" if guard_pass else f"; reviewed: {reviewed or 'NO'}"))
    if not guard_pass:
        print(shown, file=sys.stderr)
    problems, facts = fix_forward_check(number, mapping, bool(reviewed), guard_pass)
    for row in facts.get("map", []):
        print(f"attributed: main run {facts['main_run']} job {row['job']!r} -> bead {row['bead']} addressed by #{row['pr']}")
    # One-per-run waits in the queue for the next red run; everything else refuses now (incl. freeze and release).
    blocking = [text for kind, text in problems if not text.startswith("a fix-forward already merged")]
    for kind, text in problems:
        print(f"{'REFUSE' if text in blocking else 'HOLD'}: {text}", file=sys.stderr)
    verdict = "refused" if blocking else "admissible"
    print(f"fix-forward #{number} at {facts.get('head', '?')[:8]}: {verdict}" + (" (dry run, nothing queued)" if args.dry_run else ""))
    if blocking or args.dry_run:
        return 1 if blocking else 0
    if found and reviewed:
        hzlib.note(f"sm queue: #{key} queued past the diff guard ({', '.join(sorted({f[2] for f in found})) if found else 'unreadable diff'}), reviewed: {reviewed}")
    hzlib.note(f"sm queue: fix-forward #{key} queued at {facts['head'][:8]} for red main run {facts['main_run']}; mapping "
               + ", ".join(f"{m['job']}={m['bead']}@#{m['pr']}" for m in facts["map"]) + (f"; review: {reviewed}" if reviewed else "; guard PASS"))
    entry = {"key": key, "repo": repo, "pr": number, "after": [], "status": "queued", "detail": "", "reruns": 0, "noted": "",
             "added": int(time.time()), "fixes_main": False, "diagnostics_main": "", "safety_fix_main": "", "mitigation_main": "",
             "mitigation_evidence": "", "reviewed_progress_main": "", "progress_anchor": {}, "reviewed_head": facts["head"],
             "fix_forward": True, "fix_forward_for": mapping, "fix_forward_reviewed": reviewed, "fix_forward_map": facts["map"]}
    with state_lock():
        data = load()
        data["items"] = [i for i in data["items"] if i["key"] != key] + [entry]
        save(data)
    print(f"queued {key} (fix-forward)")
    return 0


def listing(active: bool = False) -> None:
    data = load()
    if not data["items"]:
        print("queue empty")
    hidden = [i["key"] for i in data["items"] if active and i["status"] in DONE]
    for i in data["items"]:
        if active and i["status"] in DONE:  # --active: merged and needs-work rows are history, not work
            continue
        label = reviewed_exception(i)
        purpose = i.get("safety_fix_main") or i.get("mitigation_main") or i.get("diagnostics_main")
        kind = f"{label} (not a main fix) at {i.get('reviewed_head', '?')[:8]}: {purpose}  " if label else ""
        if i.get("mitigation_main"):
            kind += f"cause unresolved; measured evidence: {i.get('mitigation_evidence', '?')}  "
        if i.get("reviewed_head") and not label and not i.get("fix_forward"):
            kind = f"reviewed at {i['reviewed_head'][:8]}  "
        if i.get("fix_forward"):
            kind += f"fix-forward at {i.get('reviewed_head', '?')[:8]} for " + ", ".join(f"{m['job']}={m['bead']}@#{m['pr']}" for m in i.get("fix_forward_map", [])) + "  "
        print(f"{i['key']:<12} {i['status']:<11} " + (f"after {','.join(i['after'])}  " if i["after"] else "") + kind + i.get("detail", ""))
    if hidden:
        print(f"({len(hidden)} merged/needs-work rows hidden; `sm queue list` shows all)")
    if data.get("red_batch", {}).get("prs"):
        print("main is RED after batch: " + " ".join(data["red_batch"]["prs"]) + f" (bisect: gh api repos/{hzlib.CORE}/compare/<last-green-sha>...<red-sha>)")
    if pinned := data.get("main_failure"):
        print(f"main failure pinned: run {pinned['databaseId']} at {pinned['headSha'][:8]}" + (f"; awaiting green main at fix {', '.join(pinned['fixed_by'])}" if pinned.get("fixed_by") else "; a diagnostic, safety fix, mitigation or rerun does not clear it"))
        if recovery := pinned.get("cancelled_schedule"):
            print(f"main recovery evidence: failed push run {recovery.get('push_run')} attempt {recovery.get('push_attempt')} "
                  f"at {recovery.get('head')}; later scheduled run {recovery.get('schedule_run')} "
                  f"attempt {recovery.get('schedule_attempt')} cancelled")
    if restored := data.get("main_restored"):
        print(f"main {restored.get('label')}: run {restored.get('run')} at {str(restored.get('sha'))[:8]} (merges only, never releases)")
    if data["last_batch"]:
        print(f"last batch {time.strftime('%m-%d %H:%M', time.localtime(data['last_batch']))}" + (f"; waiting: {data['blocked']}{block_detail(data['blocked'])}" if data.get("blocked") else ""))


def item_waits(items: list[dict], now: float) -> list[str]:
    """`item 790: waiting 277 min: BLOCKED with green checks ...` for every queued PR, from what the last tick recorded."""
    out = []
    for item in items:
        if item.get("status") != "queued":
            continue
        if item.get("green_waiting_since") and (age := int((now - item["green_waiting_since"]) / 60)) > 15:
            out.append(f"item {item['key']}: green checks and unmerged for {age} min: {item.get('detail') or 'no reason recorded'}")
        elif item.get("waiting_since"):
            out.append(f"item {item['key']}: waiting {int((now - item['waiting_since']) / 60)} min: {item.get('wait_reason') or 'reason not recorded'}")
        elif item.get("ready_since"):
            age = int((now - item["ready_since"]) / 60)
            if age > 15:
                out.append(f"item {item['key']}: ready and unmerged for {age} min; a gate above holds it, or the runner is not ticking (sm mini loops)")
    return out


def why() -> int:
    """One-call, read-only diagnosis of why nothing merges. Changes no state (unlike tick, never calls main_state)."""
    data = load()
    queued = [i["key"] for i in data["items"] if i["status"] == "queued"]
    print(f"queued: {', '.join(queued) or 'none'}")
    frozen = hzlib.merge_frozen()
    print(f"merge freeze: {'ON [' + freeze_holder() + ']' if frozen else 'off'}")
    if data["last_batch"]:
        age = int((time.time() - data["last_batch"]) / 60)
        # the retired serial train's batch: the loop arms auto-merge per PR and records no batch (L1, 0.9.59: read as a stall)
        print(f"last batch of the retired serial train {age} min ago (not a stall: the loop arms each queued PR every tick)")
    runs = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", ci_workflow(), "--branch", "main", "-L", "5",
                     "--json", "status,conclusion,databaseId,headSha,attempt,createdAt") or []
    for r in runs[:5]:
        print(f"main run {r.get('databaseId')} {str(r.get('headSha'))[:8]} attempt {r.get('attempt')} {r.get('status')} {r.get('conclusion') or ''}")
    try:  # what the arms act on: the tip's own evidence (a read; nothing is recorded)
        print(main_tip.read(SimpleNamespace(**globals())).line())
    except Exception as error:  # noqa: BLE001 - the diagnosis goes on without it
        print(f"main's tip: cannot be judged ({error!r}): the arms read it as unknown")
    if pinned := data.get("main_failure"):
        print(f"pinned failure: run {pinned.get('databaseId')} at {str(pinned.get('headSha'))[:8]}; "
              f"later full main pass on a descendant restores progress: {'no: ' + missing if (missing := later_main_gap()) else 'yes'}")
    restored = rerun_restoration()
    print("restored-by-rerun (merges only): " + (f"yes, run {restored['run']} attempt 2 green, KNOWN: {', '.join(restored['beads'])}" if restored else "no"))
    kind, text, _ = main_rerun_plan()
    print(f"main-rerun: {'would rerun ' + text if kind == 'rerun' else ('nothing to rerun: ' if kind == 'none' else 'refused: ') + text}")
    flaky = flaky_red_main()
    if flaky:
        print(flaky_text(flaky))
    for line in unacquired.why_lines(SimpleNamespace(**globals())):
        print(line)
    if data.get("blocked"):
        print(f"last tick waiting: {data['blocked']}")
    stalls = item_waits(data["items"], time.time())
    for line in stalls:
        print(line)
    for item in data["items"]:  # the operator's recorded overrides, and the main-red advice of a PR only a red main holds
        if item.get("status") == "queued":
            try:
                lines = main_red.why_lines(SimpleNamespace(**globals()), item)
            except Exception as error:  # noqa: BLE001 - the diagnosis goes on without the advice
                lines = [f"item {item['key']}: advice: no override: evidence unreadable ({error!r})"]
            for line in lines:
                print(line)
    stale = [(i["key"], i["detail"]) for i in data["items"]
             if i.get("status") == "needs work" and str(i.get("detail", "")).startswith(main_plan.PREFIX)]
    for item in data["items"]:  # bead q9kh: a queued core PR whose merge would land a tree without a plan
        if item.get("status") == "queued" and item.get("repo") == hzlib.CORE:
            if reason := merge_rule_now(item):
                stale.append((item["key"], reason))
            elif bumped := main_plan.BUMPED.get(str(item["pr"])):
                print(f"item {item['key']}: its checks still count: {bumped}")
    for key, reason in stale:
        print(f"item {key}: {reason}")
    if stale:
        print(f"verdict: #{stale[0][0]} {stale[0][1]}")
        return 0
    if not queued:
        reason = "nothing queued" + (f"; main is red only by known flakes ({', '.join(flaky['jobs'])}): a green rerun or the fix PR clears it" if flaky else "")
    elif frozen:
        reason = "merge freeze holds all core PRs"
    elif data.get("blocked") == "merge freeze is on":
        reason = "the freeze was lifted after the last tick; the next tick (within 5 minutes) gates again"
    elif data.get("blocked"):
        reason = f"last tick: {data['blocked']}"
    elif stalls:
        reason = "no queue-level block recorded, but " + "; ".join(line.removeprefix("item ") for line in stalls)
    else:
        reason = "no block recorded; the next tick should merge"
    print(f"verdict: {reason}")
    return 0


def main(argv: list[str]) -> int:
    """Every command; an unreadable state file refuses with exit 1 (and its alarm), never as an empty queue. Core's
    release policy at main unreadable (no manifest yet): one line and exit 1, nothing merges."""
    try:
        return _main(argv)
    except StateUnreadable as error:
        print(f"sm queue: REFUSED: {error}", file=sys.stderr)
        return 1
    except core_facts.CoreUnreadable as error:
        if argv[:1] == ["checkpoint"]:
            raise
        print(f"sm queue: WAIT: {error}", file=sys.stderr)
        return 75  # transient: run the same command again
    except rc.CandidateError as error:
        if argv[:1] == ["checkpoint"]:
            raise  # the checkpoint command reports its own refusal (sm queue checkpoint)
        print(f"sm queue: REFUSED: {error}", file=sys.stderr)
        return 1


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="sm queue", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    p.add_argument("--after", action="append", default=[])
    p.add_argument("--bead", default="", help="the bead this PR closes; on merge the queue records pr + merge_sha and runs sm work stamp")
    p.add_argument("--reviewed", metavar="REASON", help="queue a PR the diff guard flagged; the reason goes to sm note")
    p.add_argument("--authorize-guard", metavar="REASON", help="operator disposition for findings on the pinned head (--expected-head or a lane's head); does not waive CI")
    p.add_argument("--expected-head", metavar="SHA", help="pin one PR at its checked head (full SHA, or 7+ leading characters of its head)")
    p.add_argument("--override", metavar="GATE", help="operator: this one PR skips the named gate (merge-freeze, main-red) at --expected-head; needs --reason; "
                   "recorded in the queue entry and the audit log; CI and the merge rule still hold")
    p.add_argument("--reason", metavar="TEXT", help="the written reason of --override")
    p.add_argument("--reviewed-head", metavar="SHA", help="pin one normal PR (any repository) to its reviewed full SHA; requires --reviewed")
    p.add_argument("--updated-from", metavar="SHA", help=argparse.SUPPRESS)  # `sm pr update` alone; `sm queue add` does not know it
    p.add_argument("--by-hand", metavar="WHY", help=argparse.SUPPRESS)  # neither this
    kind = p.add_mutually_exclusive_group()
    kind.add_argument("--fixes-main", action="store_true", help="the PR that makes a red main green: it may merge while main is red, alone")
    kind.add_argument("--diagnostics-main", metavar="REASON", help="one reviewed core diagnostic, not a fix; requires --reviewed and pins its head")
    kind.add_argument("--safety-fix-main", metavar="REASON", help="one reviewed core safety fix, not a main CI fix; requires --reviewed and pins its head")
    kind.add_argument("--mitigation-main", metavar="REASON", help="one reviewed measured core mitigation; main cause remains unresolved; requires --reviewed, --mitigation-head and --mitigation-evidence")
    kind.add_argument("--reviewed-progress-main", metavar="REASON", help="owner-approved reviewed progress past a known main failure; real PR checks stay required")
    kind.add_argument("--fix-forward", action="store_true", help="one fix|test|ci core PR with fully green PR CI may merge while main is red; needs --for (see top of --help)")
    p.add_argument("--for", dest="fix_for", action="append", metavar="JOB=BEAD[@PR]", help="fix-forward: attribute each failing main job to a flaky/bug bead this PR (or merged @PR) addresses; comma- or semicolon-separated, or repeated")
    p.add_argument("--dry-run", action="store_true", help="fix-forward: print every check and the verdict, queue nothing")
    p.add_argument("--progress-head", metavar="SHA", help="exact independently reviewed progress head; must match current PR head")
    p.add_argument("--mitigation-head", metavar="SHA", help="the full mitigation commit independently reviewed; must match the current PR head")
    p.add_argument("--mitigation-evidence", metavar="EVIDENCE", help="observed improvement supporting this mitigation, independently reviewed at --mitigation-head")
    p.add_argument("--safety-head", metavar="SHA", help="the full safety-fix commit independently reviewed; must match the current PR head")
    p.add_argument("--diagnostic-head", metavar="SHA", help="the full diagnostic commit independently reviewed; must match the current PR head")
    p.add_argument("pr", nargs="+")
    p = sub.add_parser("main-rerun", help="rerun main's failed jobs once when every failing job is KNOWN (merges only)")
    p.add_argument("--dry-run", action="store_true", help="print what would be rerun, start nothing")
    p = sub.add_parser("checkpoint", help="verify merged-release and focused-main continuity; merges only, pins unchanged")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--run", type=int, required=True)
    p.add_argument("--core-repo", type=Path, required=True)
    p.add_argument("--apply", action="store_true", help="record evidence identities after verification; each gate revalidates them")
    p.add_argument("--wait", type=float, default=480.0, help="seconds to wait for the loop's next idle window")
    p = sub.add_parser("list")
    p.add_argument("--active", action="store_true", help="hide merged and needs-work rows (stale history); prints how many were hidden")
    sub.add_parser("why", help="read-only one-call diagnosis of why the queue is not merging")
    p = sub.add_parser("drop")
    p.add_argument("pr", nargs="+")
    p = sub.add_parser("run")
    p.add_argument("--once", action="store_true")
    p.add_argument("--interval", type=int, default=300)
    args = parser.parse_args(argv)
    if args.cmd == "run" and args.interval < 0:
        parser.error("--interval must be non-negative")
    if args.cmd == "add":
        args.pr = pr_words(args.pr)
        return add(args)
    elif args.cmd == "main-rerun":
        return main_rerun(dry_run=args.dry_run)
    elif args.cmd == "checkpoint":
        held, busy = acquire_idle(args.wait)
        if held is None:
            print(f"sm queue: checkpoint requires the idle queue lock: {busy}", file=sys.stderr)
            return 1
        try:
            proof = main_checkpoint.establish(state_path(), load().get("main_failure", {}),
                                              args.pr, args.run, args.core_repo, apply=args.apply)
            print(json.dumps(proof, sort_keys=True))
            return 0
        finally:
            held.close()
    elif args.cmd == "list":
        listing(args.active)
    elif args.cmd == "why":
        return why()
    elif args.cmd == "drop":
        keys = [hzlib.split_key(p)[2] for p in pr_words(args.pr)]
        with state_lock():
            data = load()
            data["items"] = [i for i in data["items"] if i["key"] not in keys]
            save(data)
        from . import stall as hz_alarm
        for key in keys:  # nobody waits for them any more, so no alarm speaks of them
            hz_alarm.clear(f"stall:{key}", "queue")
            hz_alarm.clear(f"queue-green:{key}", "queue")
    else:
        if (held := acquire_lock(block=False)) is None:
            log(f"another sm daemon queue holds {lock_path()}; waiting for it to exit")
            held = acquire_lock()
        if held is None:
            print("sm queue: cannot acquire queue lock", file=sys.stderr)
            return 1
        announce_loop(held)
        log(f"sm daemon queue started, pid {os.getpid()}")
        started = tools_changed_at()
        while True:
            if tools_changed_at() != started:  # the train is reloaded each tick; a stale hzlib here broke a batch on 11-01
                os.execv(sys.executable, [sys.executable, *sys.argv])  # noqa: S606 - this same program, its own argv
            tick_started = time.monotonic()
            log("tick started")
            try:
                locked_tick()
            except Exception as error:  # a bad tick must not end the loop
                log(f"tick failed: {error!r}")
            finally:
                log(f"tick finished in {time.monotonic() - tick_started:.1f}s")
            if args.once:
                return 0
            if reason := wait_for_tick(args.interval, started):
                log(f"woke: {reason}")
    return 0

