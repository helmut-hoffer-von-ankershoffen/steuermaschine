"""The tip rule through `sm daemon queue` (review of PR 197, F8): what the tick arms, disarms and alerts on when main's
state comes from main's tip, as in production (`real_main_tip`)."""

import json
import time

import pytest
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import ARM, MAIN, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures
from test_native_queue_main_tip import ADMIN, LINUX, MACOS, job

from steuermaschine_heinzel.native.queue_lib import wire

LANE = 600


def push_run(conclusion="success"):
    return {"status": "completed", "conclusion": conclusion, "databaseId": 500, "headSha": MAIN, "attempt": 1, "event": "push",
            "displayTitle": "feat: x (#700)", "createdAt": "2026-12-13T16:00:00Z"}


def lane_run(status="completed"):
    return {"status": status, "conclusion": "success" if status == "completed" else None, "databaseId": LANE, "headSha": MAIN,
            "attempt": 1, "event": "workflow_dispatch", "displayTitle": f"CI macOS main {MAIN}", "createdAt": "2026-12-13T16:01:00Z"}


def jobs(run, cells, failed=""):
    found = [*(job(n, "success", run, MAIN) for n in (ADMIN if run == 500 else [])),
             *(job(c, "failure" if c == failed else "success", run, MAIN) for c in cells),
             job("CI OK", "failure" if failed else "success", run, MAIN)]
    return {"total_count": len(found), "jobs": found}


def main_is(gh, *, lane="completed", failed=""):  # noqa: F811
    gh.on("git/ref/heads/main", {"ref": "refs/heads/main", "object": {"sha": MAIN, "type": "commit"}})
    gh.on("run list", [lane_run(lane), push_run("failure" if failed else "success")])
    gh.on("actions/runs/500/attempts/1/jobs", jobs(500, LINUX, failed))
    gh.on(f"actions/runs/{LANE}/attempts/1/jobs", jobs(LANE, MACOS))


@pytest.fixture
def alarms(monkeypatch):
    raised = []
    monkeypatch.setattr(wire, "raise_alarm", lambda key, level, text, source="queue": raised.append((key, level, text)) or {})
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": True)
    return raised


def test_a_green_tip_arms_the_queued_pr(rt, gh, real_main_tip):  # noqa: F811
    main_is(gh)
    gh.on("pr list", []).on("pr merge", "")
    queue_one(rt)
    assert tick(rt).exit_code == 0
    assert merges(gh) == [ARM] and items(rt)[-1]["detail"] == "auto-merge armed"


def test_a_pending_macos_lane_disarms_an_armed_pr_and_raises_no_alert_yet(rt, gh, real_main_tip, alarms):  # noqa: F811
    main_is(gh, lane="in_progress")
    armed = {**PR, "autoMergeRequest": {"enabledAt": "2026-12-13T16:00:00Z"}}
    gh.on("pr list", [{"number": 801, "autoMergeRequest": {"x": 1}}]).on("pr merge", "").on("pr view 801", armed)
    queue_one(rt, detail="auto-merge armed", green_waiting_since=int(time.time()) - 20 * 60)
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert any("--disable-auto" in line for line in merges(gh))
    assert row["status"] == "queued" and f"main's CI run {LANE} on main's tip 11111111 has not completed" in row["detail"]
    assert not [a for a in alarms if a[0] == "queue-green:801"]


def test_a_failed_cell_on_the_tip_holds_a_plain_pr_and_lets_the_main_fix_through(rt, gh, real_main_tip):  # noqa: F811
    main_is(gh, failed=LINUX[0])
    gh.on("pr list", []).on("pr merge", "").on("pr view 802", PR)
    queue_one(rt)
    queue_one(rt, key="802", pr="802", fixes_main=True)
    assert tick(rt).exit_code == 0
    assert merges(gh) == [ARM.replace("801", "802")]
    rows = {i["key"]: i for i in items(rt)}
    assert rows["801"]["detail"].startswith("not armed: main's latest run is not green")
    assert json.loads(rt.state_file.read_text())["main_failure"]["databaseId"] == 500


def test_main_is_judged_once_per_tick_however_many_core_prs_are_queued(rt, gh, real_main_tip):  # noqa: F811
    """Review N1: one verdict per tick (the ref, the run list and the jobs are read once)."""
    main_is(gh)
    gh.on("pr list", []).on("pr merge", "").on("pr view 802", PR).on("pr view 803", PR)
    for key in ("801", "802", "803"):
        queue_one(rt, key=key, pr=key)
    assert tick(rt).exit_code == 0
    assert sum("git/ref/heads/main" in " ".join(c) for c in gh.calls) == 1


def test_a_rerun_green_main_is_recorded_once_in_the_real_state_file(rt, monkeypatch, real_main_tip):  # noqa: F811
    """Bead epebc: `load()` dropped `main_rerun_green`, so the recorded-once guard never held and every tick and every
    `sm why` rewrote the state file and appended a queue.log line. Through the real store, not a fake one."""
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel import state as statedir
    from steuermaschine_heinzel.native import queue as area
    from steuermaschine_heinzel.native.queue_lib import main_tip

    run = {**push_run(), "attempt": 2}
    verdict = main_tip.TipVerdict(main_tip.GREEN, "green on attempt 2", MAIN, run=run, evidence="attempt 1 failed job 9")
    monkeypatch.setattr(main_tip, "read", lambda q: verdict)
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        module = area._queue()
        assert main_tip.judged(module) == "green"
        recorded = rt.state_file.read_text()
        assert json.loads(recorded)["main_rerun_green"] == {"run": 500, "sha": MAIN, "attempt": 2, "evidence": "attempt 1 failed job 9"}
        assert module.load()["main_rerun_green"]["run"] == 500  # load keeps it: the guard can see it
        for _ in range(3):
            assert main_tip.judged(module) == "green"
        log = (statedir.root() / "queue.log").read_text()
    assert rt.state_file.read_text() == recorded  # not rewritten
    assert log.count("main green on attempt 2 of run 500") == 1
