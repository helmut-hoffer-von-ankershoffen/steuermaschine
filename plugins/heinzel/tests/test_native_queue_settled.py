"""The loop looks when the last check of a waiting PR ends, instead of sleeping on (1476: 54 seconds)."""

import json

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, settled
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

ROW = {"key": "1476", "repo": "o/core", "pr": "1476", "status": "queued", "detail": settled.WAITING}


@pytest.fixture
def world(monkeypatch):
    """A clock that only `sleep` moves, a queue in memory, and GitHub's answer for each look."""
    class World:
        now, rows, answers, asked = 0.0, [dict(ROW)], [], []

    w = World()
    w.asked = []
    monkeypatch.setattr(qd.time, "monotonic", lambda: w.now)
    monkeypatch.setattr(hzlib, "sleep", lambda seconds: setattr(w, "now", w.now + seconds))
    monkeypatch.setattr(hzlib, "merge_frozen", lambda: False)
    monkeypatch.setattr(qd, "tools_changed_at", lambda: 1.0)
    monkeypatch.setattr(qd, "queue_stamp", lambda: None)
    monkeypatch.setattr(qd, "load", lambda: {"items": w.rows})
    monkeypatch.setattr(qd, "LOOK", settled.Look())

    def ghj(*args, default=None):
        w.asked.append((w.now, args[-1]))
        state = w.answers.pop(0) if len(w.answers) > 1 else w.answers[0]
        if state is None:
            return default
        head, _, state = state.rpartition(" ")
        return {"data": {"p0": {"pullRequest": {"headRefOid": head or "a" * 40, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]}}}}}

    monkeypatch.setattr(hzlib, "ghj", ghj)
    return w


def test_the_tick_starts_within_seconds_of_the_last_check(world):
    world.answers = ["PENDING", "PENDING", "SUCCESS"]
    assert qd.wait_for_tick(300, 1.0) == "the checks of o/core#1476 ended" and world.now == 45
    assert len(world.asked) == 3 and 'owner: "o", name: "core"' in world.asked[0][1] and "pullRequest(number: 1476)" in world.asked[0][1]


def test_a_state_wakes_the_loop_once_per_head_and_a_new_one_again(world):
    world.answers = ["FAILURE"]
    assert qd.wait_for_tick(60, 1.0) and world.now == 15
    assert qd.wait_for_tick(60, 1.0) == "" and world.now == 75  # the tick has judged it: the loop does not spin on a red PR
    world.answers = ["SUCCESS"]
    assert qd.wait_for_tick(60, 1.0)
    world.answers = [f"{'b' * 40} SUCCESS"]
    assert qd.wait_for_tick(60, 1.0)


@pytest.mark.parametrize("answer", [None, "EXPECTED", "PENDING"])
def test_no_answer_and_pending_checks_leave_the_interval_as_it_is(world, answer):
    world.answers = [answer]
    assert qd.wait_for_tick(60, 1.0) == "" and world.now == 60 and len(world.asked) == 4


@pytest.mark.parametrize("change", [{"detail": "main is red"}, {"status": "merged"}, {"pr": "x"}, {"repo": "core"}, {"detail": ""}])
def test_nothing_is_asked_while_no_pr_waits_for_its_checks_alone(world, change):
    world.rows = [{**ROW, **change}, "broken"]
    assert qd.wait_for_tick(60, 1.0) == "" and world.asked == []


def test_twenty_heads_go_in_one_question(world):
    rows = [{**ROW, "pr": str(n)} for n in range(1, 31)]
    assert len(settled.waiting(rows)) == 20 and settled.waiting(None) == []
    world.answers = ["PENDING"]
    settled.states(settled.waiting(rows))
    assert len(world.asked) == 1 and world.asked[0][1].count("pullRequest(") == 20 and json.dumps(world.asked[0][1])
