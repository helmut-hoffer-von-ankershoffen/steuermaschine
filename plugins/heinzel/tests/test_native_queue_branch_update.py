"""A queued PR that diverged from main is updated and stays queued with its flags (owner 2026-12-13, bead ilql7), and a
green PR the queue does not arm raises an ALERT after 10 minutes with the reason and the command (bead giiuw).

The shape is the incident's: "merge rule: #1235 (1becec3d) is diverged against main 811d61bb: update the branch and let
CI test it again" took #1231, #1234 and #1235 (a --fixes-main PR) out of the queue."""

import json
import time

import pytest
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import HEAD, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine_heinzel.native.queue_lib import branch_update, edge, main_plan


def diverged(pr="801", head=HEAD, status="diverged"):
    return f"merge rule: #{pr} ({head[:8]}) is {status} against main 811d61bb: update the branch and let CI test it again"


@pytest.fixture
def spawned(monkeypatch):
    started = []
    monkeypatch.setattr(branch_update, "spawn", lambda argv, log: started.append(argv[-3:]) or 4242)
    monkeypatch.setattr(branch_update, "alive", lambda pid: pid == 4242)
    return started


@pytest.fixture
def alarms(monkeypatch):
    raised = []
    monkeypatch.setattr(edge, "raise_alarm", lambda key, level, text, source="queue": raised.append((key, level, text)) or {})
    monkeypatch.setattr(edge, "clear_alarm", lambda key, source="queue": True)
    return raised


def state(rt):  # noqa: F811
    return json.loads(rt.state_file.read_text())


def test_a_diverged_fix_stays_queued_with_its_flags_and_is_updated(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt, fixes_main=True, bead="ilql7")
    gh.on("pr list", []).on("pr merge", "")
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert row["status"] == "queued" and row["fixes_main"] and row["bead"] == "ilql7" and row["guarded_head"] == HEAD
    assert "sm pr update 801" in row["detail"] and not merges(gh)
    assert spawned == [["pr", "update", "801"]] and state(rt)["branch_update"]["from"] == HEAD
    assert tick(rt).exit_code == 0  # in flight: never a second update
    assert spawned == [["pr", "update", "801"]] and items(rt)[-1]["status"] == "queued"


def test_a_behind_pr_is_updated_the_same_way(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head, "behind"))
    assert tick(rt).exit_code == 0
    assert spawned == [["pr", "update", "801"]] and items(rt)[-1]["status"] == "queued"


def test_one_update_at_a_time_the_next_diverged_pr_waits_queued(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt)
    queue_one(rt, key="802", pr="802")
    gh.on("pr list", []).on("pr view 802", PR)
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    rows = {i["key"]: i for i in items(rt)}
    assert spawned == [["pr", "update", "801"]]
    assert rows["802"]["status"] == "queued" and "waits for the update of #801" in rows["802"]["detail"]


def test_the_moved_head_of_its_own_update_does_not_take_it_out(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt, fixes_main=True)
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    gh.on("pr list", [])
    assert tick(rt).exit_code == 0
    gh.on("pr view 801", {**PR, "headRefOid": "f" * 40})  # the update pushed; its requeue has not run yet
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert row["status"] == "queued" and row["fixes_main"] and "pushed a new head" in row["detail"]


def test_an_update_that_ended_without_a_new_head_frees_the_slot(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    monkeypatch.setattr(branch_update, "alive", lambda pid: False)  # it ended (a conflict); the row is at the old head
    assert tick(rt).exit_code == 0
    assert len(spawned) == 2 and items(rt)[-1]["status"] == "queued"


def test_a_reviewed_head_stays_queued_and_is_not_updated_by_the_queue(rt, gh, monkeypatch, spawned):  # noqa: F811
    queue_one(rt, reviewed_head=HEAD, fixes_main=True)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert not spawned and row["status"] == "queued" and "review the updated head" in row["detail"]


def test_a_green_unarmed_pr_alerts_after_10_minutes_with_reason_and_command(rt, gh, monkeypatch, spawned, alarms):  # noqa: F811
    queue_one(rt, fixes_main=True)
    gh.on("pr list", [])
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": diverged(pr, head))
    assert tick(rt).exit_code == 0
    assert not [a for a in alarms if a[0] == "queue-green:801"]
    data = state(rt)
    data["items"][-1]["green_waiting_since"] = int(time.time()) - 11 * 60
    rt.state_file.write_text(json.dumps(data))
    assert tick(rt).exit_code == 0
    _key, level, text = next(a for a in alarms if a[0] == "queue-green:801")
    assert level == "ALERT" and "after 11 min (not armed)" in text and "diverged from main" in text and "clear it: sm pr update 801" in text


def test_an_armed_green_pr_gets_the_longer_wait(rt, gh, alarms):  # noqa: F811
    queue_one(rt, green_waiting_since=int(time.time()) - 11 * 60, detail="auto-merge armed")
    gh.on("pr list", [{"number": 801, "autoMergeRequest": {"x": 1}}]).on("pr view 801", {**PR, "autoMergeRequest": {"x": 1}})
    assert tick(rt).exit_code == 0
    assert not [a for a in alarms if a[0] == "queue-green:801"]
