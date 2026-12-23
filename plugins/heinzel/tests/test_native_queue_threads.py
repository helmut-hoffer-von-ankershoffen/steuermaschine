"""An unresolved review thread is named by the queue, at once. #1484 was "not armed: checks not settled" for hours on 23 December
2026 while one CodeQL thread held its merge; every check was green in between."""

import json

import pytest
from test_native_pr_views import thread
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import ARM, GREEN, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine_heinzel.native.queue_lib import settled, wire

RUNNING = {"name": "Build the site", "status": "IN_PROGRESS", "conclusion": ""}


def threads(*nodes):
    return {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": list(nodes)}}}}}


@pytest.fixture
def alarms(monkeypatch):
    raised = []
    from steuermaschine_heinzel.native.queue_lib import stall

    monkeypatch.setattr(stall, "process", lambda found, *a, **k: raised.extend((a["key"], a["cls"], a["text"]) for a in found))
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": True)
    return raised


def held(gh, *nodes, **more):  # noqa: F811
    gh.on("pr view 801", {**PR, "mergeStateStatus": "BLOCKED", **more}).on("pr list", []).on("pr merge", "").on("reviewThreads", threads(*nodes))


def test_a_pr_that_only_a_thread_holds_says_so_and_raises_an_alert_in_the_same_tick(rt, gh, alarms):  # noqa: F811
    held(gh, thread(), thread(resolved=True))
    queue_one(rt)
    assert tick(rt).exit_code == 0
    said = "1 unresolved review thread holds the merge, every check is green: CodeQL src/a.py:12: Incomplete URL substring sanitization; fix or dismiss, then resolve"
    assert items(rt)[-1]["detail"] == f"not armed: {said}" and items(rt)[-1]["wait_reason"] == said and not merges(gh)
    assert [a for a in alarms if a[0] == "stall:801"] == [("stall:801", "ALERT", f"STALL #801 {said}")]


@pytest.mark.parametrize(("nodes", "more", "asked"), [
    ([thread(resolved=True)], {}, True),  # nothing open: something else holds it
    ([thread()], {"statusCheckRollup": [*GREEN, RUNNING]}, False), ([thread()], {"statusCheckRollup": GREEN[1:]}, False), ([thread()], {"mergeStateStatus": "UNKNOWN"}, False)])
def test_nothing_is_said_of_threads_while_anything_else_is_open(rt, gh, alarms, nodes, more, asked):  # noqa: F811
    held(gh, *nodes, **more)
    queue_one(rt)
    assert tick(rt).exit_code == 0
    assert items(rt)[-1]["detail"] == settled.WAITING and not [a for a in alarms if "thread" in a[2]]
    assert any("reviewThreads" in line for line in gh.lines() if "number=801" in line) is asked


def test_a_resolved_thread_lets_the_pr_go_in_the_next_tick_and_more_threads_are_counted(rt, gh, alarms):  # noqa: F811
    held(gh, thread(), thread("someone"))
    queue_one(rt)
    assert tick(rt).exit_code == 0 and "2 unresolved review threads hold the merge" in items(rt)[-1]["detail"] and "and 1 more" in items(rt)[-1]["detail"]
    gh.on("pr view 801", PR)
    assert tick(rt).exit_code == 0 and merges(gh) == [ARM] and json.loads(rt.state_file.read_text())["items"][-1]["wait_reason"] == ""


def test_the_moment_after_a_merge_neither_ends_the_alert_nor_begins_it_anew(rt, gh, monkeypatch):  # noqa: F811
    """GitHub says UNKNOWN for a while after each merge: one thread sent three pushes (review of 3519e1f5, S2)."""
    from steuermaschine_heinzel.native.queue_lib import stall

    heard = []
    monkeypatch.setattr(stall, "process", lambda found, *a, **k: heard.extend(("raised", a["key"]) for a in found))
    monkeypatch.setattr(stall, "clear", lambda key, source=None: heard.append(("cleared", key)))
    queue_one(rt)
    for state in ("BLOCKED", "UNKNOWN", "BLOCKED", "UNKNOWN"):
        held(gh, thread(), mergeStateStatus=state)
        assert tick(rt).exit_code == 0 and "1 unresolved review thread holds" in items(rt)[-1]["detail"], state
    assert [row for row in heard if row[1] == "stall:801"] == [("raised", "stall:801")] * 2  # the same one, still open: `process` says it once
    held(gh)
    gh.on("pr view 801", PR)
    assert tick(rt).exit_code == 0 and ("cleared", "stall:801") in heard


def test_a_row_that_is_dropped_takes_its_alarms_with_it(rt, gh):  # noqa: F811
    from steuermaschine.testing import invoke
    from steuermaschine_heinzel.native.queue_lib import stall

    held(gh, thread())
    queue_one(rt)
    assert tick(rt).exit_code == 0 and "stall:801" in stall.load()
    stall.process([stall.alarm("ALERT", "queue-green:801", "x"), stall.alarm("ALERT", "stall:802", "y")], "queue", 1000.0, complete=False)
    assert invoke(rt, ["queue", "drop", "801"]).exit_code == 0
    assert not {"stall:801", "queue-green:801"} & set(stall.load()) and "stall:802" in stall.load()
