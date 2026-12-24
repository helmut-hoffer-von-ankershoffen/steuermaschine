"""A queued PR that diverged from main is updated and stays queued with its flags (owner 2026-12-13, bead ilql7), and a
green PR the queue does not arm raises an ALERT after 10 minutes with the reason and the command (bead giiuw).

The shape is the incident's: "merge rule: #1235 (1becec3d) is diverged against main 811d61bb: update the branch and let
CI test it again" took #1231, #1234 and #1235 (a --fixes-main PR) out of the queue."""

import json
import time

import pytest
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import HEAD, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine_heinzel.native.queue_lib import branch_update, main_plan, main_tip, wire


def diverged(pr="801", head=HEAD, status="diverged"):
    return f"merge rule: #{pr} ({head[:8]}) is {status} against main 811d61bb: update the branch and let CI test it again"


@pytest.fixture
def green_main():
    """Main's tip proven green (the queue starts updates of plain PRs only then)."""
    main_tip.LAST[:] = [main_tip.TipVerdict(main_tip.GREEN, "run 1 ran every required cell green", "1" * 40)]


@pytest.fixture
def spawned(monkeypatch, alarms):
    started = []
    def spawn(argv, log):
        at = argv.index("update")
        assert argv[at + 2:] == ["--expected-head", HEAD]  # the queue's pin: a commit pushed since is refused (S1)
        started.append(argv[at - 1:at + 2])
        return 4242

    monkeypatch.setattr(branch_update, "spawn", spawn)
    monkeypatch.setattr(branch_update, "alive", lambda pid: pid == 4242)
    return started


@pytest.fixture
def alarms(monkeypatch):
    raised = []
    monkeypatch.setattr(wire, "raise_alarm", lambda key, level, text, source="queue": raised.append((key, level, text)) or {})
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": True)
    return raised


def state(rt):  # noqa: F811
    return json.loads(rt.state_file.read_text())


def test_a_diverged_fix_stays_queued_with_its_flags_and_is_updated_even_on_a_red_main(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt, fixes_main=True, bead="ilql7")
    gh.on("pr list", []).on("pr merge", "")
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert row["status"] == "queued" and row["fixes_main"] and row["bead"] == "ilql7" and row["guarded_head"] == HEAD
    assert "the queue's update runs (log: " in row["detail"] and not merges(gh)
    assert spawned == [["pr", "update", "801"]] and state(rt)["branch_update"]["from"] == HEAD
    assert tick(rt).exit_code == 0  # in flight: never a second update
    assert spawned == [["pr", "update", "801"]] and items(rt)[-1]["status"] == "queued"


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_a_plain_pr_is_updated_only_on_a_green_tip(rt, gh, monkeypatch, spawned, status):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head, status))
    assert tick(rt).exit_code == 0
    assert not spawned and "the queue updates it once main's tip is proven green" in items(rt)[-1]["detail"]
    main_tip.LAST[:] = [main_tip.TipVerdict(main_tip.GREEN, "green", "1" * 40)]
    assert tick(rt).exit_code == 0
    assert spawned == [["pr", "update", "801"]] and items(rt)[-1]["status"] == "queued"


def test_no_update_while_another_core_pr_is_armed(rt, gh, monkeypatch, spawned, green_main):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", [{"number": 900, "autoMergeRequest": {"x": 1}}])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    assert not spawned and "once #900 (armed) merged" in items(rt)[-1]["detail"]


def test_one_update_at_a_time_the_next_diverged_pr_waits_queued(rt, gh, monkeypatch, spawned, green_main):  # noqa: F811
    queue_one(rt)
    queue_one(rt, key="802", pr="802")
    gh.on("pr list", []).on("pr view 802", PR)
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    rows = {i["key"]: i for i in items(rt)}
    assert spawned == [["pr", "update", "801"]]
    assert rows["802"]["status"] == "queued" and "waits for the queue's update of #801" in rows["802"]["detail"]


def test_the_moved_head_of_its_own_update_does_not_take_it_out(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt, fixes_main=True)
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    gh.on("pr list", [])
    assert tick(rt).exit_code == 0
    gh.on("pr view 801", {**PR, "headRefOid": "f" * 40})  # the update pushed; its requeue has not run yet
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert row["status"] == "queued" and row["fixes_main"] and "pushed a new head" in row["detail"]


def test_a_conflict_is_never_retried_at_that_head_and_alerts_and_the_next_pr_gets_the_slot(rt, gh, monkeypatch, spawned, alarms, green_main):  # noqa: F811
    queue_one(rt)
    queue_one(rt, key="802", pr="802")
    gh.on("pr list", []).on("pr view 802", PR)
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    log = state(rt)["branch_update"]["log"]
    with open(log, "w") as out:
        out.write("sm: origin/main does not merge cleanly into fix/x: conflicts in src/x.py\n  resolve it locally\n")
    monkeypatch.setattr(branch_update, "alive", lambda pid: False)  # it ended; the row is still at the old head
    for _ in range(3):
        assert tick(rt).exit_code == 0
    assert [s[-1] for s in spawned] == ["801", "802"]  # 801 never again at this head; 802 got the slot
    rows = {i["key"]: i for i in items(rt)}
    assert rows["801"]["status"] == "queued" and "failed: origin/main does not merge cleanly" in rows["801"]["detail"]
    _key, level, text = next(a for a in alarms if a[0] == "queue-update:801")
    assert level == "ALERT" and "conflicts in src/x.py" in text and "sm pr update 801" in text


def test_the_update_cap_per_pr_stops_with_an_alert(rt, gh, monkeypatch, spawned, alarms, green_main):  # noqa: F811
    now = int(time.time())
    queue_one(rt)
    data = state(rt)
    data["branch_update_history"] = {"801": {"starts": [now - 900, now - 600, now - 300]}}  # passed twice and once more: no fault, it goes on
    rt.state_file.write_text(json.dumps(data))
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0 and spawned == [["pr", "update", "801"]] and not alarms
    spawned.clear()
    data["branch_update_history"]["801"]["starts"].append(now - 200)
    data.pop("branch_update", None)
    rt.state_file.write_text(json.dumps(data))
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    assert not spawned and "updated it 4 times in 60 min" in items(rt)[-1]["detail"]
    assert any(a[0] == "queue-update:801" and a[1] == "ALERT" for a in alarms)


@pytest.mark.parametrize("fields", [
    {"reviewed_head": HEAD, "fixes_main": True},
    {"override": {"gate": "main-red", "reason": "an unrelated flaky e2e test"}},
])
def test_a_head_bound_decision_stays_queued_and_is_not_updated_by_the_queue(rt, gh, monkeypatch, spawned, green_main, fields):  # noqa: F811
    queue_one(rt, **fields)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert not spawned and row["status"] == "queued" and "the queue does not update it" in row["detail"]


def test_an_operator_guard_authorization_binds_the_head_too():
    """A queued guard authorization goes through plan_guard, not main_plan.gap; the update rule still refuses to move it."""
    assert "guard authorization" in branch_update.bound({"guard_authorization": {"reason": "read the diff"}, "guarded_head": HEAD})
    assert branch_update.bound({"guarded_head": HEAD, "expected_head": HEAD}) == ""  # the diff guard reads the new head again


@pytest.mark.parametrize("pr", [{"isDraft": True}, {"isCrossRepository": True}])
def test_a_draft_or_a_fork_is_not_updated_by_the_queue(rt, gh, monkeypatch, spawned, green_main, pr):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", []).on("pr view 801", {**PR, **pr})
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    assert not spawned


def test_a_green_unarmed_pr_alerts_after_10_minutes_with_reason_and_command(rt, gh, monkeypatch, alarms):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": "merge rule: #801 (e9c94381): no verdict is recorded: changed protected paths x")
    data = state(rt)
    monkeypatch.setattr(time, "time", lambda now=time.time(): now)  # it stands still: the minutes are exact
    data["items"][-1]["green_waiting_since"] = int(time.time()) - 11 * 60
    rt.state_file.write_text(json.dumps(data))
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    _key, level, text = next(a for a in alarms if a[0] == "queue-green:801")
    assert level == "ALERT" and "after 11 min (not armed)" in text and "diverged from main" in text and "clear it: sm queue why" in text


def test_no_green_alert_while_the_queues_own_update_runs(rt, gh, monkeypatch, spawned, alarms):  # noqa: F811
    queue_one(rt, fixes_main=True, green_waiting_since=int(time.time()) - 30 * 60)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    assert spawned and not [a for a in alarms if a[0] == "queue-green:801"]


def test_an_armed_green_pr_gets_the_longer_wait(rt, gh, alarms):  # noqa: F811
    queue_one(rt, green_waiting_since=int(time.time()) - 11 * 60, detail="auto-merge armed")
    gh.on("pr list", [{"number": 801, "autoMergeRequest": {"x": 1}}]).on("pr view 801", {**PR, "autoMergeRequest": {"x": 1}})
    assert tick(rt).exit_code == 0
    assert not [a for a in alarms if a[0] == "queue-green:801"]


def test_an_update_still_running_after_its_window_keeps_the_slot_and_alerts(rt, gh, monkeypatch, spawned, alarms, green_main):  # noqa: F811
    """Re-review S2: never a second `sm pr update` beside a live one."""
    queue_one(rt)
    queue_one(rt, key="802", pr="802")
    gh.on("pr list", []).on("pr view 802", PR)
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    data = state(rt)
    data["branch_update"]["at"] -= branch_update.UPDATE_SECONDS + 60
    rt.state_file.write_text(json.dumps(data))
    assert tick(rt).exit_code == 0
    assert spawned == [["pr", "update", "801"]] and state(rt)["branch_update"]["key"] == "801"
    assert any(a[0] == "queue-update:801" and "still runs" in a[2] for a in alarms)


NOT_BEGUN = ["a promote (pid 23) is switching the live sm: `sm gate run` writes and waits until it is done",
             "cannot fetch origin: GitHub did not answer, asked 3 times (timed out after 300s: git); nothing was merged or pushed"]


@pytest.mark.parametrize("why", NOT_BEGUN, ids=["promote", "fetch"])
def test_an_update_that_did_not_begin_allows_a_bounded_retry_but_not_for_stale_log_output(rt, gh, monkeypatch, spawned, green_main, why):  # noqa: F811
    from pathlib import Path

    queue_one(rt)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    log = Path(state(rt)["branch_update"]["log"])
    log.write_text(f"sm: {why}\n  try again\n")
    monkeypatch.setattr(branch_update, "alive", lambda pid: False)
    assert tick(rt).exit_code == 0
    assert len(spawned) == 2 and state(rt)["branch_update"]["log_offset"] == log.stat().st_size
    # The second attempt dies silently. Its log contains only the previous attempt's refusal.
    assert tick(rt).exit_code == 0
    assert "failed: no output" in items(rt)[-1]["detail"]
    assert len(spawned) == 2
