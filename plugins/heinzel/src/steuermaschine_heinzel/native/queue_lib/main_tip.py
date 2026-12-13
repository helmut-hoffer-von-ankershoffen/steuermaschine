"""Main's state from main's current tip (owner 2026-12-13, bead ilql7).

Core's queue sat stuck 1h20: a failure pinned three weeks earlier on an older commit kept main "red", and main's newest
completed CI run (a docs-only push run that skipped every product cell) was "not a full pass", so the descendant waiver
did not apply either, although main's tip had full green evidence one docs-only commit below.

The rule here: main's state is the verdict of the newest COMPLETED CI run on main's CURRENT tip that actually ran the
required cells (the Test cells of Core's release policy and its aggregate):

    all required cells and the aggregate green        -> green (an older pinned failure no longer holds)
    a required cell or the aggregate failed           -> red (the failing run is the pin)
    the run ran no cell (a delegated or docs-only run,
    every cell skipped) or was cancelled               -> no evidence: the next older run on the tip is read
    the tip is a docs-only commit whose own run is
    green with every cell skipped                      -> the tip's one parent is judged the same way (DOCS_HOPS)
    nothing on the tip ran the cells                   -> NONE: the caller reads it as red (fail closed)
    the tip, a run's jobs or the policy unreadable     -> UNKNOWN

A split push run proves the Linux side only: a failed macOS-lane run on the same commit makes it red. A failed run on
an older commit (scheduled or not) never decides: the tip's own evidence does. There is no override.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import main_lanes

GREEN, RED, NONE, UNKNOWN = "green", "red", "none", "unknown"
DOCS_HOPS = 3  # docs-only commits on top of the last commit whose run ran the cells
HARD = ("failure", "timed_out", "startup_failure")
OK = ("success", "skipped", "neutral")


@dataclass(frozen=True)
class TipVerdict:
    """What main's tip proves. STATE is GREEN, RED, NONE (no evidence: red for the caller) or UNKNOWN."""

    state: str
    reason: str
    tip: str = ""
    run: dict[str, Any] | None = None  # the deciding run (the failure, for RED)

    def line(self) -> str:
        return f"main's tip {self.tip[:8] or '?'}: {self.state if self.state != NONE else 'red (no evidence)'}: {self.reason}"


def classify(jobs: list[dict[str, Any]], test_jobs: frozenset[str] | set[str], aggregate: str) -> str:
    """One run's jobs: "pass" (every required cell and the aggregate green), "fail" (a required cell or the aggregate
    failed), "skip" (the aggregate green and no required cell ran: a delegated or docs-only run) or "none"."""
    required = main_lanes.required_names(jobs, set(test_jobs))
    by_name = {j.get("name"): str(j.get("conclusion") or "") for j in jobs}
    if any(by_name.get(name) in HARD for name in (*required, aggregate)):
        return "fail"
    if not required:
        return "none"  # a policy that names no cell proves nothing
    passed = {name for name, conclusion in by_name.items() if conclusion == "success"}
    if by_name.get(aggregate) == "success" and required <= passed and all(c in OK for c in by_name.values()):
        return "pass"
    ran = [name for name in required if by_name.get(name) not in (None, "skipped")]
    if by_name.get(aggregate) == "success" and not ran:
        return "skip"
    return "none"


def judge(tip: str, runs: list[dict[str, Any]], lane_runs: list[dict[str, Any]],
          jobs_of: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
          policy_of: Callable[[str], Any], docs_parent: Callable[[str], str]) -> TipVerdict:
    """The verdict for TIP from main's runs (resolved, valid, newest first; RUNS without, LANE_RUNS only the macOS lane).
    JOBS_OF reads a run's jobs (None: unreadable), POLICY_OF Core's release policy at a commit (None: unreadable),
    DOCS_PARENT the one parent of a docs-only commit ('' when it is not one or cannot be read)."""
    if not isinstance(tip, str) or len(tip) != 40:
        return TipVerdict(UNKNOWN, "main's tip cannot be read")
    sha, hops = tip, list[str]()
    for _ in range(DOCS_HOPS + 1):
        skipped = False
        here = sorted((r for r in runs if r.get("headSha") == sha and r.get("status") == "completed"),
                      key=lambda r: int(r.get("databaseId") or 0), reverse=True)
        for row in here:
            if row.get("conclusion") == "cancelled":
                continue  # replaced or stopped: no proof either way
            policy = policy_of(sha)
            jobs = jobs_of(row)
            if policy is None or not jobs:
                return TipVerdict(UNKNOWN, f"run {row.get('databaseId')} at {sha[:8]}: its jobs or Core's release policy cannot be read", tip)
            kind = classify(jobs, policy.test_jobs, policy.aggregate)
            via = f" (below the docs-only {', '.join(h[:8] for h in hops)})" if hops else ""
            if kind == "fail":
                return TipVerdict(RED, f"run {row['databaseId']} at {sha[:8]}{via} failed a required cell", tip, row)
            if kind == "pass":
                if main_lanes.is_split_push(jobs) and (lane := lane_failure(sha, lane_runs)):
                    return TipVerdict(RED, f"the macOS-lane run {lane['databaseId']} at {sha[:8]} failed", tip, lane)
                return TipVerdict(GREEN, f"run {row['databaseId']} at {sha[:8]}{via} ran every required cell green", tip, row)
            skipped = skipped or kind == "skip"
        if not skipped:
            break
        parent = docs_parent(sha)
        if not parent:
            break
        hops.append(sha)
        sha = parent
    return TipVerdict(NONE, "no completed main CI run on main's tip ran the required cells", tip)


def lane_failure(sha: str, lane_runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest completed macOS-lane run at SHA when it failed; None when it passed or none completed yet."""
    done = sorted((r for r in lane_runs if r.get("headSha") == sha and r.get("status") == "completed"
                   and r.get("conclusion") != "cancelled"), key=lambda r: int(r.get("databaseId") or 0), reverse=True)
    return done[0] if done and done[0].get("conclusion") in HARD else None


LAST: list[TipVerdict] = []
"""The verdict of the last `read`, for `sm queue why` and the waivers of a red main (main_hold)."""


def unproven() -> bool:
    """The last read found no evidence on main's tip (or could not read it): no waiver of a pinned failure applies."""
    return bool(LAST) and LAST[-1].state in (NONE, UNKNOWN)


def read(q: Any) -> TipVerdict:
    """The verdict from GitHub, through the queue module Q (its run list, jobs, policy and commit readers)."""
    from . import docs_recovery, hzlib

    verdict = _read(q, hzlib, docs_recovery)
    LAST[:] = [verdict]
    return verdict


def _read(q: Any, hzlib: Any, docs_recovery: Any) -> TipVerdict:
    ref = hzlib.ghj("api", f"repos/{hzlib.CORE}/git/ref/heads/main", default=None)
    obj = ref.get("object") if isinstance(ref, dict) else None
    tip = obj.get("sha") if isinstance(obj, dict) else None
    if not isinstance(tip, str) or len(tip) != 40:
        return TipVerdict(UNKNOWN, "main's tip cannot be read")
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", q.ci_workflow(), "--branch", "main", "-L", "20",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event")
    rows = hzlib.resolve_main_runs(rows)
    if not isinstance(rows, list):
        return TipVerdict(UNKNOWN, "main's CI runs cannot be read", tip)
    runs, lane_runs = main_lanes.split_runs(rows)
    at_tip = [r for r in [*runs, *lane_runs] if r.get("headSha") == tip]
    if any(r.get("batch_unknown") or not q.valid_main_run(r) for r in at_tip):
        return TipVerdict(UNKNOWN, "a CI run on main's tip is malformed or its batch is unknown", tip)

    def jobs_of(row: dict[str, Any]) -> list[dict[str, Any]] | None:
        attempt = row.get("attempt")
        jobs: list[dict[str, Any]] | None = q.attempt_jobs(row["databaseId"], attempt if type(attempt) is int and attempt > 0 else 1)
        return jobs

    def policy_of(sha: str) -> Any:
        return q.core_facts.safe(sha)

    def docs_parent(sha: str) -> str:
        commit = hzlib.ghj("api", f"repos/{hzlib.CORE}/commits/{sha}?per_page=100", default=None)
        parents = commit.get("parents") if isinstance(commit, dict) else None
        parent = parents[0].get("sha") if isinstance(parents, list) and len(parents) == 1 and isinstance(parents[0], dict) else ""
        return parent if isinstance(parent, str) and len(parent) == 40 and docs_recovery.docs_child(commit, parent, sha) else ""

    valid = [r for r in runs if q.valid_main_run(r) and not r.get("batch_unknown")]
    lanes = [r for r in lane_runs if q.valid_main_run(r)]
    return judge(tip, valid, lanes, jobs_of, policy_of, docs_parent)


def state(q: Any) -> str:
    """`queue_daemon.main_state`: "green", "red" or "unknown" from main's tip (module doc), through the queue module Q.
    Green on the tip clears an older pinned failure; a failure on the tip becomes the pin. Without evidence on the tip
    Q's run history (`history_state`) is read, and it can only hold: never green (fail closed)."""
    tip = read(q)
    if tip.state == UNKNOWN:
        return "unknown"
    data = q.load()
    if tip.state == GREEN:
        if data.get("main_failure") or data.get("red_batch"):
            q.update(main_failure={}, red_batch={})  # the tip's own full pass: an older failure no longer holds
        return "green"
    if tip.state == RED and tip.run is not None:
        pinned = data.get("main_failure") or {}
        if (pinned.get("databaseId"), pinned.get("headSha")) != (tip.run.get("databaseId"), tip.run.get("headSha")):
            q.update(main_failure={k: tip.run[k] for k in PIN_KEYS if k in tip.run})
        return "red"
    found = q.history_state()
    return "red" if found == "green" else found  # no evidence on the tip: red at best


PIN_KEYS = ("status", "conclusion", "databaseId", "headSha", "attempt", "event", "displayTitle")
