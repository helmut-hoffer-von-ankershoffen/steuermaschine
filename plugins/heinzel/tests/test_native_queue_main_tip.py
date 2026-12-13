"""Main's state from main's current tip (owner 2026-12-13, bead ilql7), on the shapes of the incident of that day.

Core's queue sat stuck 1h20: run 44997407130 at 791bc5ea (2026-11-22) was pinned, and main's newest completed CI run
49129098266 at 811d61bb, a docs-only push run that skipped every product cell, was "not a full pass". Its parent
26ba3fa2 had run every cell green (run 49123245946)."""

from types import SimpleNamespace

import policy_kit as kit
import pytest

from steuermaschine_heinzel.native.queue_lib import auto_arm, core_facts, hzlib, main_tip, queue_daemon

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


def lane(run, sha, conclusion="success"):
    return row(run, sha, conclusion, "workflow_dispatch", f"CI macOS main {sha}")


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
        self.history = history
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
            found = self.jobs.get(run)
            return {"total_count": len(found), "jobs": found} if found is not None else default
        if f"commits/{TIP}" in path:
            return self.commit
        return default

    def q(self):
        def update(key=None, **fields):
            self.data.update(fields)

        return SimpleNamespace(ci_workflow=lambda: "ci.yml", valid_main_run=queue_daemon.valid_main_run,
                               attempt_jobs=queue_daemon.attempt_jobs, core_facts=core_facts, load=lambda: self.data,
                               update=update, history_state=lambda: self.history)


OLD_PIN = row(44997407130, PINNED, "failure")


def test_the_incident_a_docs_only_tip_over_a_full_green_parent_is_green_and_the_old_pin_goes(monkeypatch, real_main_tip):
    runs = [lane(49129214943, TIP), row(49129098266, TIP), lane(49123389752, PARENT), row(49123245946, PARENT)]
    world = World(monkeypatch, runs, {49129098266: skipped_run_jobs(49129098266), 49123245946: full_run_jobs(49123245946, PARENT)},
                  pin=OLD_PIN, history="red")
    assert main_tip.state(world.q()) == "green"
    assert world.data["main_failure"] == {} and not main_tip.unproven()
    assert "run 49123245946 at 26ba3fa2 (below the docs-only 811d61bb)" in main_tip.LAST[-1].line()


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
    runs = [row(49200000000, TIP), row(44997407130, PINNED, "failure", "schedule")]
    world = World(monkeypatch, runs, {49200000000: full_run_jobs(49200000000, TIP)}, pin=OLD_PIN, history="red")
    assert main_tip.state(world.q()) == "green" and world.data["main_failure"] == {}


def test_a_failed_cell_on_the_tip_is_red_and_becomes_the_pin(monkeypatch, real_main_tip):
    runs = [row(49200000000, TIP, "failure")]
    world = World(monkeypatch, runs, {49200000000: full_run_jobs(49200000000, TIP, failed=LINUX[0])}, pin=OLD_PIN)
    assert main_tip.state(world.q()) == "red"
    assert (world.data["main_failure"]["databaseId"], world.data["main_failure"]["headSha"]) == (49200000000, TIP)


@pytest.mark.parametrize(("newer", "older", "expected"), [("pass", "fail", "green"), ("fail", "pass", "red")])
def test_the_newest_run_on_the_tip_that_ran_the_cells_decides(monkeypatch, real_main_tip, newer, older, expected):
    shapes = {"pass": lambda r: full_run_jobs(r, TIP), "fail": lambda r: full_run_jobs(r, TIP, failed=LINUX[-1])}
    runs = [row(49200000002, TIP, "success" if newer == "pass" else "failure", "workflow_dispatch", f"CI {TIP}"),
            row(49200000001, TIP, "success" if older == "pass" else "failure")]
    world = World(monkeypatch, runs, {49200000002: shapes[newer](49200000002), 49200000001: shapes[older](49200000001)})
    assert main_tip.state(world.q()) == expected


def test_a_failed_macos_lane_on_the_tip_makes_a_green_split_push_red(monkeypatch, real_main_tip):
    runs = [lane(49200000001, TIP, "failure"), row(49200000000, TIP)]
    world = World(monkeypatch, runs, {49200000000: full_run_jobs(49200000000, TIP)})
    assert main_tip.state(world.q()) == "red"


@pytest.mark.parametrize("broken", ["tip", "jobs"])
def test_an_unreadable_tip_or_unreadable_jobs_are_unknown(monkeypatch, real_main_tip, broken):
    runs = [row(49200000000, TIP)]
    world = World(monkeypatch, runs, {} if broken == "jobs" else {49200000000: full_run_jobs(49200000000, TIP)},
                  tip="" if broken == "tip" else TIP)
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
