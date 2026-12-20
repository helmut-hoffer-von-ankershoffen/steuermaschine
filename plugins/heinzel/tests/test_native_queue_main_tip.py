"""Main's state from main's current tip (owner 2026-12-13, bead ilql7), on the shapes of the incident of that day.

Core's queue sat stuck 1h20: run 44997407130 at 791bc5ea (2026-11-22) was pinned, and main's newest completed CI run
49129098266 at 811d61bb, a docs-only push run that skipped every product cell, was "not a full pass". Its parent
26ba3fa2 had run every cell green (run 49123245946)."""

import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import policy_kit as kit
import pytest

from steuermaschine_heinzel.native.queue_lib import auto_arm, core_facts, hzlib, main_lanes, main_tip, queue_daemon

CORE = hzlib.CORE
TIP = "811d61bb82d9ed68727d224af5e8cca66b1df7a0"
PARENT = "26ba3fa2fdf1685c8d180a2e99da3eff1ddb6963"
PINNED = "791bc5ea92a0e43fd0e6258587884fcda5746fbf"
CELLS = sorted(kit.policy(commit=TIP).test_jobs)
LINUX = [c for c in CELLS if "macos" not in c]
ADMIN = ["Main batch admission", "Changed paths", "Secret scan", "Quarantine registry", "Dispatch the coalesced macOS main run"]


def job(name, conclusion, run=1, sha=TIP):
    return {"id": abs(hash(name)) % 10**9 + 1, "name": name, "conclusion": conclusion, "status": "completed",
            "run_id": run, "run_attempt": 1, "head_sha": sha}


def skipped_run_jobs(run, sha=TIP):
    """49129098266's shape: the admission jobs and the aggregate green, the delegation and every product cell skipped,
    the cells listed under their unexpanded matrix names."""
    return [*(job(n, "success", run, sha) for n in ADMIN), job("Main batch delegated to ${{ needs.admission.outputs.run }}", "skipped", run, sha),
            job("Test (${{ matrix.os }}, Python ${{ matrix.python }})", "skipped", run, sha), job("Coverage", "skipped", run, sha),
            job("CI OK", "success", run, sha)]


def full_run_jobs(run, sha, failed=""):
    """49123245946's shape: a split push run, every Linux cell and the aggregate ran."""
    rows = [*(job(n, "success", run, sha) for n in ADMIN), *(job(c, "failure" if c == failed else "success", run, sha) for c in LINUX)]
    return [*rows, job("CI OK", "failure" if failed else "success", run, sha)]


def row(run, sha, conclusion="success", event="push", title=None):
    return {"status": "completed", "conclusion": conclusion, "databaseId": run, "headSha": sha, "attempt": 1, "event": event,
            "displayTitle": title or f"CI batch admission {sha}"}


def lane(run, sha, conclusion="success", status="completed", attempt=1):
    return {**row(run, sha, conclusion if status == "completed" else None, "workflow_dispatch", f"CI macOS main {sha}"),
            "status": status, "attempt": attempt}


MACOS = [c for c in CELLS if "macos" in c]


def lane_jobs(run, sha, failed=""):
    """49129214943's shape: the macOS cells and the aggregate of the dispatched lane."""
    return [*(job(c, "failure" if c == failed else "success", run, sha) for c in MACOS), job("CI OK", "failure" if failed else "success", run, sha)]


def green_tip(run=49200000000, lane_run=49200000009):
    """A code tip with its Linux push run and its macOS lane run green."""
    return [lane(lane_run, TIP), row(run, TIP)], {run: full_run_jobs(run, TIP), lane_run: lane_jobs(lane_run, TIP)}


DOCS_COMMIT = {"sha": TIP, "parents": [{"sha": PARENT}], "files": [
    {"filename": "AGENTS.md", "status": "modified"},
    {"filename": "docs/adr/0114-green-main-releases-to-edge-and-acceptance-promotes-to-stable.md", "status": "modified"},
    {"filename": "docs/adr/README.md", "status": "modified"}]}
CODE_COMMIT = {**DOCS_COMMIT, "files": [{"filename": "src/heinzel/x.py", "status": "modified"}]}


class World:
    """GitHub as `gh api` / `gh run list` answer it, and the queue state the tick keeps."""

    def __init__(self, monkeypatch, runs, jobs, *, tip=TIP, commit=DOCS_COMMIT, pin=None, history="green"):
        self.runs, self.jobs, self.tip, self.commit = runs, jobs, tip, commit
        self.data = {"items": [], "main_failure": pin or {}, "red_batch": {}}
        self.history, self.logged = history, []
        monkeypatch.setattr(hzlib, "ghj", self.ghj)
        monkeypatch.setattr(hzlib, "prefetch", lambda *a, **k: None)

    def ghj(self, *args, default=None):
        if args[:2] == ("run", "list"):
            return self.runs
        path = args[1] if len(args) > 1 else ""
        if path.endswith("git/ref/heads/main"):
            return {"ref": "refs/heads/main", "object": {"sha": self.tip, "type": "commit"}} if self.tip else default
        if "/jobs" in path:
            run = int(path.split("/actions/runs/")[1].split("/")[0])
            attempt = int(path.split("/attempts/")[1].split("/")[0]) if "/attempts/" in path else 0
            found = self.jobs.get((run, attempt), self.jobs.get(run))
            return {"total_count": len(found), "jobs": found} if found is not None else default
        if f"commits/{TIP}" in path:
            return self.commit
        return default

    def q(self, tier=False):
        def update(key=None, **fields):
            self.data.update(fields)

        return SimpleNamespace(ci_workflow=lambda: "ci.yml", valid_main_run=queue_daemon.valid_main_run,
                               attempt_jobs=queue_daemon.attempt_jobs, core_facts=core_facts, load=lambda: self.data,
                               update=update, history_state=lambda: self.history, MergeTier=lambda: lambda: tier,
                               log=self.logged.append)


OLD_PIN = row(44997407130, PINNED, "failure")


def test_the_incident_a_docs_only_tip_over_a_full_green_parent_is_green_and_the_old_pin_goes(monkeypatch, real_main_tip):
    runs = [lane(49129214943, TIP), row(49129098266, TIP), lane(49123389752, PARENT), row(49123245946, PARENT)]
    jobs = {49129098266: skipped_run_jobs(49129098266), 49123245946: full_run_jobs(49123245946, PARENT),
            49129214943: lane_jobs(49129214943, TIP), 49123389752: lane_jobs(49123389752, PARENT)}
    world = World(monkeypatch, runs, jobs, pin=OLD_PIN, history="red")
    assert main_tip.state(world.q()) == "green"
    assert world.data["main_failure"] == {} and not main_tip.unproven()
    line = main_tip.LAST[-1].line()
    assert "run 49123245946 at 26ba3fa2 (below the docs-only 811d61bb)" in line and "macOS-lane run 49129214943" in line


def test_the_incident_with_a_failed_lane_on_the_docs_only_tip_is_red(monkeypatch, real_main_tip):
    """F2: the docs hop never hides a failed macOS lane on the tip."""
    runs = [lane(49129214943, TIP, "failure"), row(49129098266, TIP), lane(49123389752, PARENT), row(49123245946, PARENT)]
    jobs = {49129098266: skipped_run_jobs(49129098266), 49123245946: full_run_jobs(49123245946, PARENT),
            49129214943: lane_jobs(49129214943, TIP, failed=MACOS[0]), 49123389752: lane_jobs(49123389752, PARENT)}
    world = World(monkeypatch, runs, jobs, pin=OLD_PIN)
    assert main_tip.state(world.q()) == "red" and world.data["main_failure"]["databaseId"] == 49129214943


@pytest.mark.parametrize("shape", ["pending", "cancelled", "absent"])
def test_a_green_split_push_without_a_completed_macos_lane_is_not_green(monkeypatch, real_main_tip, shape):
    """F1, live 2026-12-13: run 49137417099 at 4844d42b 'proves Linux only' while CI macOS main 49137514342 runs."""
    lanes = {"pending": [lane(49200000009, TIP, status="in_progress")], "cancelled": [lane(49200000009, TIP, "cancelled")], "absent": []}[shape]
    world = World(monkeypatch, [*lanes, row(49200000000, TIP)], {49200000000: full_run_jobs(49200000000, TIP)}, history="green")
    assert main_tip.state(world.q()) == "red" and main_tip.unproven()
    assert "proves Linux only" in main_tip.LAST[-1].reason
    assert (main_tip.LAST[-1].pending or {}).get("databaseId") == (49200000009 if shape == "pending" else None)


def test_newer_cancelled_lane_blocks_a_previously_green_queue_tip(monkeypatch, real_main_tip):
    runs, jobs = green_tip()
    runs.insert(0, lane(49200000010, TIP, "cancelled"))
    world = World(monkeypatch, runs, jobs, history="green")
    assert main_tip.state(world.q()) == "red" and main_tip.unproven()


def test_a_pinned_macos_lane_failure_stays_until_a_newer_lane_proof(monkeypatch, real_main_tip):
    pin = lane(49100000005, PARENT, "failure")
    runs = [lane(49200000009, TIP, status="in_progress"), row(49200000000, TIP), pin]
    world = World(monkeypatch, runs, {49200000000: full_run_jobs(49200000000, TIP)}, pin=pin, history="red")
    assert main_tip.state(world.q()) == "red" and world.data["main_failure"] == pin


def test_a_lane_that_skipped_a_macos_cell_is_no_proof(monkeypatch, real_main_tip):
    runs, jobs = green_tip()
    jobs[49200000009] = [j for j in jobs[49200000009] if j["name"] != MACOS[0]]
    world = World(monkeypatch, runs, jobs)
    assert main_tip.state(world.q()) == "red" and main_tip.unproven()


def test_a_skipped_only_run_on_a_code_tip_is_no_evidence_and_red(monkeypatch, real_main_tip):
    runs = [row(49129098266, TIP), row(49123245946, PARENT)]
    world = World(monkeypatch, runs, {49129098266: skipped_run_jobs(49129098266), 49123245946: full_run_jobs(49123245946, PARENT)},
                  commit=CODE_COMMIT, history="green")
    assert main_tip.state(world.q()) == "red"  # the older commit's green history never makes the tip green
    assert main_tip.unproven() and main_tip.LAST[-1].state == main_tip.NONE


def test_a_pending_tip_is_red_even_when_the_previous_tip_was_green(monkeypatch, real_main_tip):
    runs = [{**row(49129098266, TIP), "status": "in_progress", "conclusion": None}, row(49123245946, PARENT)]
    world = World(monkeypatch, runs, {49123245946: full_run_jobs(49123245946, PARENT)}, history="green")
    assert main_tip.state(world.q()) == "red" and main_tip.unproven()


def test_a_failed_scheduled_run_on_an_older_commit_does_not_decide(monkeypatch, real_main_tip):
    runs, jobs = green_tip()
    world = World(monkeypatch, [*runs, row(44997407130, PINNED, "failure", "schedule")], jobs, pin=OLD_PIN, history="red")
    assert main_tip.state(world.q()) == "green" and world.data["main_failure"] == {}


def test_a_failed_cell_on_the_tip_is_red_and_becomes_the_pin(monkeypatch, real_main_tip):
    runs = [row(49200000000, TIP, "failure")]
    world = World(monkeypatch, runs, {49200000000: full_run_jobs(49200000000, TIP, failed=LINUX[0])}, pin=OLD_PIN)
    assert main_tip.state(world.q()) == "red"
    assert (world.data["main_failure"]["databaseId"], world.data["main_failure"]["headSha"]) == (49200000000, TIP)


@pytest.mark.parametrize(("newer", "older", "expected"), [("pass", "fail", "green"), ("fail", "pass", "red")])
def test_the_newest_run_on_the_tip_that_ran_the_cells_decides(monkeypatch, real_main_tip, newer, older, expected):
    shapes = {"pass": lambda r: full_run_jobs(r, TIP), "fail": lambda r: full_run_jobs(r, TIP, failed=LINUX[-1])}
    runs = [lane(49200000009, TIP), row(49200000002, TIP, "success" if newer == "pass" else "failure", "workflow_dispatch", f"CI {TIP}"),
            row(49200000001, TIP, "success" if older == "pass" else "failure")]
    world = World(monkeypatch, runs, {49200000002: shapes[newer](49200000002), 49200000001: shapes[older](49200000001),
                                      49200000009: lane_jobs(49200000009, TIP)})
    assert main_tip.state(world.q()) == expected


def test_a_failed_run_that_is_not_a_pass_is_red_even_with_no_failed_cell(monkeypatch, real_main_tip):
    """F4: a non-required job failed and the aggregate was cancelled; an older pass on the tip does not decide."""
    runs, jobs = green_tip(49200000001)
    bad = [*(job(n, "success", 49200000002) for n in ADMIN), job("Sonar ratings", "failure", 49200000002), job("CI OK", "cancelled", 49200000002)]
    world = World(monkeypatch, [row(49200000002, TIP, "failure"), *runs], {**jobs, 49200000002: bad})
    assert main_tip.state(world.q()) == "red"


@pytest.mark.parametrize(("cell", "expected"), [("timed_out", main_tip.RED), ("cancelled", main_tip.NONE)])
def test_a_cancelled_newest_run_is_red_after_a_timeout_and_otherwise_no_evidence(monkeypatch, real_main_tip, cell, expected):
    runs, jobs = green_tip(49200000001)
    cancelled = [job(LINUX[0], cell, 49200000002), *(job(c, "success", 49200000002) for c in LINUX[1:]), job("CI OK", "cancelled", 49200000002)]
    world = World(monkeypatch, [row(49200000002, TIP, "cancelled"), *runs], {**jobs, 49200000002: cancelled}, history="green")
    assert main_tip.state(world.q()) == "red" and main_tip.LAST[-1].state == expected


@pytest.mark.parametrize(("event", "tier", "expected"), [
    ("push", True, "green"), ("push", False, "green"),  # owner rule 12-02: a push run's latest attempt decides
    ("workflow_dispatch", True, "green"), ("workflow_dispatch", False, "red"),  # unchanged: a dispatched rerun on the tier only
    ("schedule", True, "red"), ("schedule", False, "red"),  # unchanged (sm PR 214): a scheduled rerun never counts
])
def test_a_pass_on_a_rerun_counts_for_a_push_run_and_for_a_dispatch_only_on_the_merge_tier(monkeypatch, real_main_tip, event, tier, expected):
    """F5: attempt 2 of the failed run on the tip."""
    runs, jobs = green_tip()
    runs[1] = {**runs[1], "attempt": 2, "event": event}
    world = World(monkeypatch, runs, jobs, pin=row(49200000000, TIP, "failure"), history="red")
    assert main_tip.state(world.q(tier=tier)) == expected
    assert (world.data["main_failure"] == {}) is (expected == "green")


RUN, LANE_RUN = 49886498431, 49886704954
WEB = "End-to-end web-1 (ubuntu-24.04)"


def rerun_pass_tip():
    """Bead jg9x3 (2026-12-16, c7da0e64): the split push run 49886498431 failed web-1 on attempt 1 and passed on attempt 2,
    beside a NEWER macOS-lane run 49886704954 green on attempt 1."""
    runs, jobs = green_tip(RUN, LANE_RUN)
    runs[1] = {**runs[1], "attempt": 2}
    first = [*full_run_jobs(RUN, TIP), job(WEB, "failure", RUN)]
    jobs[(RUN, 1)] = [{**j, "conclusion": "failure"} if j["name"] == "CI OK" else j for j in first]
    return runs, jobs


def judge_of(runs, jobs, tier=False):
    def earlier(r):
        return "; ".join(f"attempt {n} failed {', '.join(j['name'] for j in jobs[(r['databaseId'], n)] if j['conclusion'] == 'failure' and j['name'] != 'CI OK')}"
                         for n in range(1, r["attempt"]))
    return main_tip.judge(TIP, *main_lanes.split_runs(runs), lambda r: jobs.get(r["databaseId"]), lambda sha: kit.policy(commit=sha),
                          lambda sha: "", rerun_ok=lambda: tier, earlier=earlier)


def cancelled_jobs(run, cell):
    return [job(LINUX[0], cell, run), *(job(c, "success", run) for c in LINUX[1:]), job("CI OK", "cancelled", run)]


@pytest.mark.parametrize(("case", "expected"), [
    ("red", main_tip.RED),  # a failed first-attempt run on the tip
    ("rerun-pass", main_tip.GREEN),  # the incident: green on attempt 2 is green (rule 12-02), attempt 1 is evidence
    ("latest-attempt-failed", main_tip.RED),  # attempt 2 failed too
    ("rerun-in-progress", main_tip.NONE),  # attempt 2 still running: no evidence (red for the caller)
    ("rerun-cancelled-timeout", main_tip.RED),  # attempt 2 cancelled after a required cell timed out
    ("rerun-cancelled", main_tip.NONE),  # attempt 2 cancelled without a timeout proof: no evidence
    ("newer-first-attempt-push", main_tip.GREEN),  # a newer push run green on attempt 1 decides, without evidence
    ("newer-push-failed", main_tip.RED),
    ("lane-failed", main_tip.RED),
    ("newer-in-progress", main_tip.GREEN),  # a newer run still running proves nothing: the completed rerun pass decides
    ("in-progress-only", main_tip.NONE),
    ("macos-lane-only", main_tip.NONE),  # the dispatched macOS-lane run never stands in for the Linux push run
    ("dispatch-rerun-off-tier", main_tip.RED),  # unchanged: a dispatched full run's rerun counts on the merge tier only
    ("none", main_tip.NONE),
])
def test_a_push_run_is_judged_by_its_latest_attempt_and_the_first_attempt_failure_is_evidence(case, expected):
    runs, jobs = rerun_pass_tip()
    if case == "red":
        runs[1] = {**runs[1], "attempt": 1, "conclusion": "failure"}
        jobs[RUN] = full_run_jobs(RUN, TIP, failed=LINUX[0])
    elif case == "latest-attempt-failed":
        runs[1] = {**runs[1], "conclusion": "failure"}
        jobs[RUN] = full_run_jobs(RUN, TIP, failed=LINUX[0])
    elif case == "rerun-in-progress":
        runs[1] = {**runs[1], "status": "in_progress", "conclusion": None}
    elif case.startswith("rerun-cancelled"):
        runs[1] = {**runs[1], "conclusion": "cancelled"}
        jobs[RUN] = cancelled_jobs(RUN, "timed_out" if case.endswith("timeout") else "cancelled")
    elif case.startswith("newer-") and case != "newer-in-progress":
        failed = LINUX[0] if case == "newer-push-failed" else ""
        runs.insert(0, row(49900000000, TIP, "failure" if failed else "success"))
        jobs[49900000000] = full_run_jobs(49900000000, TIP, failed=failed)
    elif case == "lane-failed":
        runs.insert(0, lane(49900000009, TIP, "failure"))
    elif case in ("newer-in-progress", "in-progress-only"):
        runs.insert(0, {**row(49900000000, TIP), "status": "in_progress", "conclusion": None})
        if case == "in-progress-only":
            runs = runs[:1]
    elif case == "macos-lane-only":
        runs = runs[:1]
    elif case == "dispatch-rerun-off-tier":
        runs[1] = {**runs[1], "event": "workflow_dispatch"}
    elif case == "none":
        runs = []
    found = judge_of(runs, jobs)
    assert found.state == expected, found.line()
    if case in ("rerun-pass", "newer-in-progress"):
        assert found.run is not None and found.run["databaseId"] == RUN and found.evidence == f"attempt 1 failed {WEB}"
        assert (f"ran every required cell green on attempt 2 (rule 12-02: the latest attempt counts; evidence, not a block: run {RUN} "
                f"attempt 1 failed {WEB}; a flake gets a flaky bead) and macOS-lane run {LANE_RUN}") in found.line()
        assert "passed only on a rerun" not in found.line()
    elif case == "newer-first-attempt-push":
        assert found.run["databaseId"] == 49900000000 and found.evidence == "" and "on attempt" not in found.reason
    if case == "dispatch-rerun-off-tier":
        assert "passed only on a rerun (attempt 2)" in found.reason and "--override main-red" in found.reason and found.run is None
        assert judge_of(runs, jobs, tier=True).state == main_tip.GREEN
    if case == "in-progress-only":
        assert found.pending and found.pending["databaseId"] == 49900000000
    if case == "rerun-in-progress":
        assert found.pending and found.pending["databaseId"] == RUN


def test_the_incident_rerun_pass_arms_through_main_state_and_records_its_evidence_once(monkeypatch, real_main_tip):
    """End to end through `read`: the earlier attempt's jobs come from GitHub's attempts/1 listing (job 49886498431)."""
    runs, jobs = rerun_pass_tip()
    world = World(monkeypatch, runs, {**jobs, (RUN, 2): jobs[RUN]}, history="red")
    assert main_tip.state(world.q()) == "green"
    assert main_tip.LAST[-1].evidence == f"attempt 1 failed {WEB}"
    assert world.data["main_rerun_green"] == {"run": RUN, "sha": TIP, "attempt": 2, "evidence": f"attempt 1 failed {WEB}"}
    assert world.logged == [f"main green on attempt 2 of run {RUN} at {TIP[:8]} (rule 12-02); evidence: attempt 1 failed {WEB}"]
    assert main_tip.state(world.q()) == "green" and len(world.logged) == 1  # recorded once per run
    del world.jobs[(RUN, 1)], world.jobs[RUN]  # attempt 1 unreadable: still green (evidence only), and it says so
    world.data["main_rerun_green"] = {}
    assert main_tip.state(world.q()) == "green"
    assert "attempt 1: its jobs cannot be read" in main_tip.LAST[-1].line()


def test_a_failed_and_a_green_job_of_the_same_name_is_a_failure(monkeypatch, real_main_tip):
    """N3: jobs are not keyed by name."""
    runs, jobs = green_tip()
    jobs[49200000000] = [*jobs[49200000000], job(LINUX[0], "failure", 49200000000)]
    world = World(monkeypatch, runs, jobs)
    assert main_tip.state(world.q()) == "red"


def test_more_docs_only_commits_than_the_hop_limit_are_no_evidence():
    shas = [f"{i:040x}" for i in range(1, main_tip.DOCS_HOPS + 3)]
    runs = [row(100 + i, sha) for i, sha in enumerate(shas)]
    jobs = {100 + i: skipped_run_jobs(100 + i, sha) for i, sha in enumerate(shas)}
    last = shas[-1]
    jobs[100 + len(shas) - 1] = full_run_jobs(100 + len(shas) - 1, last)
    parents = dict(itertools.pairwise(shas))
    split = [{**j, "conclusion": "skipped"} if j["name"] == "Dispatch the coalesced macOS main run" else j for j in jobs[100 + len(shas) - 1]]
    jobs[100 + len(shas) - 1] = [*split, *(job(c, "success", 100 + len(shas) - 1, last) for c in MACOS)]  # a full run with its own macOS cells
    found = main_tip.judge(shas[0], runs, [], lambda r: jobs.get(r["databaseId"]), lambda sha: kit.policy(commit=sha),
                           lambda sha: parents.get(sha, ""))
    assert found.state == main_tip.NONE
    within = main_tip.judge(shas[1], runs, [], lambda r: jobs.get(r["databaseId"]), lambda sha: kit.policy(commit=sha),
                            lambda sha: parents.get(sha, ""))
    assert within.state == main_tip.GREEN


def test_a_failed_macos_lane_on_the_tip_makes_a_green_split_push_red(monkeypatch, real_main_tip):
    runs, jobs = green_tip()
    runs[0] = lane(49200000009, TIP, "failure")
    world = World(monkeypatch, runs, jobs)
    assert main_tip.state(world.q()) == "red" and world.data["main_failure"]["databaseId"] == 49200000009


@pytest.mark.parametrize("broken", ["tip", "jobs"])
def test_an_unreadable_tip_or_unreadable_jobs_are_unknown(monkeypatch, real_main_tip, broken):
    runs, jobs = green_tip()
    world = World(monkeypatch, runs, {} if broken == "jobs" else jobs, tip="" if broken == "tip" else TIP)
    assert main_tip.state(world.q()) == "unknown"


def test_no_evidence_on_the_tip_takes_no_waiver_of_an_old_pin(monkeypatch):
    """main_hold: with nothing on the tip, a later pass, a checkpoint or a rerun restoration never arms a plain PR."""
    main_tip.LAST[:] = [main_tip.TipVerdict(main_tip.NONE, "no completed main CI run on main's tip ran the required cells", TIP)]
    q = SimpleNamespace(main_state=lambda: "red", strict_red_recovery=lambda: False, main_tip=main_tip,
                        red_main_fixes=lambda items: [i for i in items if i.get("fixes_main")], fix_forward_ready=lambda items: [],
                        red_main_exceptions=lambda items: [], pin_text=lambda: "", load=lambda: {"items": []},
                        later_main_passes=lambda: pytest.fail("a waiver was read"))
    plain = {"key": "801", "repo": CORE, "pr": "801", "guarded_head": "e" * 40}
    assert auto_arm.main_hold(q, plain).startswith("main's latest run is not green") and "811d61bb" in auto_arm.main_hold(q, plain)
    assert auto_arm.main_hold(q, {**plain, "fixes_main": True}) == ""


# --- the real shapes: Core's last 10 main tips as GitHub showed them on 2026-12-13 (read-only `gh run list` and the jobs
# of every completed run on those commits, Core's release policy at each, and whether each is a docs-only child)

REPLAY = json.loads((Path(__file__).parent / "fixtures" / "queue" / "main-tips-2026-12-13.json").read_text())
EXPECTED = {
    "4844d42b": "red: the macOS-lane run 49137514342 at 4844d42b failed",
    "811d61bb": "green: run 49123245946 at 26ba3fa2 (below the docs-only 811d61bb) ran every required cell green and macOS-lane run 49129214943",
}


def replay(tip, data=REPLAY, tier=False):
    runs, lanes = main_lanes.split_runs(data["runs"])

    def jobs_of(row):
        found = data["jobs"].get(str(row["databaseId"]))
        return None if found is None else [{"name": n, "conclusion": c, "status": "completed"} for n, c in found]

    def policy_of(sha):
        real = data["policies"].get(sha) or data["policies"][data["tips"][0]]
        return kit.policy(commit=sha, test_jobs=frozenset(real["test_jobs"]), aggregate=real["aggregate"])

    return main_tip.judge(tip, runs, lanes, jobs_of, policy_of, lambda sha: data["docs_parents"].get(sha, ""), {}, lambda: tier)


def test_the_real_policy_names_no_macos_cell_and_the_lane_still_proves_it():
    """Re-review R1: Core's policy names only the two ubuntu cells; the lane run's own macOS jobs are the macOS cells."""
    assert not [c for c in REPLAY["policies"][REPLAY["tips"][0]]["test_jobs"] if "macos" in c.lower()]


@pytest.mark.parametrize("tip", REPLAY["tips"])
def test_the_last_10_real_main_tips_are_judged_as_their_ci_says(tip):
    found = replay(tip)
    expected = EXPECTED.get(tip[:8], "green: ")
    assert found.line().removeprefix(f"main's tip {tip[:8]}: ").startswith(expected), found.line()


def test_a_lane_green_only_on_its_second_attempt_is_green_with_the_merge_tier_off():
    """Re-review R2: 26ba3fa2's lane run 49123389752 passed on attempt 2 (attempt 1 failed in Build)."""
    lane_row = next(r for r in REPLAY["runs"] if r["databaseId"] == 49123389752)
    assert lane_row["attempt"] == 2 and replay("26ba3fa2fdf1685c8d180a2e99da3eff1ddb6963", tier=False).state == main_tip.GREEN


def test_a_lane_that_ran_no_macos_job_is_no_proof():
    data = json.loads(json.dumps(REPLAY))
    data["jobs"]["49123389752"] = [[n, "skipped" if "macos" in n.lower() else c] for n, c in data["jobs"]["49123389752"]]
    assert replay("26ba3fa2fdf1685c8d180a2e99da3eff1ddb6963", data).state == main_tip.NONE
