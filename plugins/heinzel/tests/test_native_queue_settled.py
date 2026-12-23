"""Between two ticks the loop looks at the one thing somebody waits for, and wakes when it has happened (#1480: four minutes)."""

import json
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native import rc_timer
from steuermaschine_heinzel.native.queue_lib import core_facts, hzlib, settled
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

HEAD, CORE = "89dd70970fa44d1ae9c5fe8f9c3e42199372eec2", hzlib.CORE
# #1480 as GitHub gave it on 23 December 2026
TAG = 'W/"47a0cf0f386e773010aa8aaba73c8d7ef866cec5aa44864611a6f83f815bd3a6"'
GREEN = {"id": 158251196650, "name": "CI OK", "head_sha": HEAD, "status": "completed", "conclusion": "success", "started_at": "2026-12-23T02:58:33Z", "completed_at": "2026-12-23T02:58:39Z"}
ROW = {"key": "1480", "repo": CORE, "pr": "1480", "status": "queued", "detail": settled.WAITING, "expected_head": HEAD}


def answer(*runs, tag=TAG, status=200, total=None):
    body = json.dumps({"total_count": len(runs) if total is None else total, "check_runs": list(runs)})
    return (0, f"HTTP/2.0 {status} OK\r\nEtag: {tag}\r\nX-Ratelimit-Used: 913\r\n\r\n{body}") if status == 200 else (1, f"HTTP/2.0 {status} x\r\nX-Ratelimit-Used: 913\r\n\r\n")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A clock that only `sleep` moves, and GitHub as a list of (from second, check runs): a tag per state, 304 while it stands."""
    w = SimpleNamespace(now=0.0, rows=[dict(ROW)], runs=[], every=[], main=[], asked=[], logged=[], broken=None)
    monkeypatch.setattr(qd.time, "monotonic", lambda: w.now)
    monkeypatch.setattr(hzlib, "sleep", lambda seconds: setattr(w, "now", w.now + seconds))
    monkeypatch.setattr(hzlib, "merge_frozen", lambda: False)
    monkeypatch.setattr(qd, "tools_changed_at", lambda: 1.0)
    monkeypatch.setattr(qd, "queue_stamp", lambda: None)
    monkeypatch.setattr(qd, "load", lambda: {"items": w.rows})
    monkeypatch.setattr(qd, "log", w.logged.append)
    monkeypatch.setattr(qd, "LOOK", settled.Look())
    monkeypatch.setattr(qd.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setattr(core_facts, "aggregate", lambda: "CI OK")
    w.timer = lambda **row: (tmp_path / rc_timer.STATE_FILE).write_text(json.dumps(row))

    def gh(*args):
        assert args[:1] == ("api",) and "-i" in args
        if w.broken:
            return w.broken
        states = w.main if "/commits/main/" in args[1] else w.runs if "check_name=CI%20OK" in args[1] else w.every
        since, runs = max(((since, runs) for since, runs in states if since <= w.now), key=lambda state: state[0], default=(0, []))
        if "&status=" in args[1]:
            runs = [run for run in runs if run["status"] == args[1].rpartition("=")[2]]
        tag, known = f'"{args[1]}@{since}"', next((word.partition(": ")[2] for word in args if word.startswith("If-None-Match")), "")
        w.asked.append((w.now, args[1].partition("/commits/")[2].partition("/")[0][:8], 304 if known == tag else 200))
        return answer(status=304) if known == tag else answer(*runs[:100 if "per_page=100" in args[1] else 1], tag=tag, total=len(runs))

    monkeypatch.setattr(hzlib, "gh", gh)
    return w


def test_the_tick_starts_within_a_look_of_ci_ok_and_not_at_the_end_of_the_interval(world):
    """The last tick ended at 03:57:54, CI OK at 03:58:39, and the next tick began at 04:02:54, 300 seconds later."""
    world.runs = [(0, []), (39, [{**GREEN, "status": "in_progress", "conclusion": None}]), (45, [GREEN])]
    woke = qd.wait_for_tick(300, 1.0)
    assert world.now <= 45 + settled.LOOK_SECONDS, "the wake came too late, or never"
    assert woke == "CI OK of #1480 is green after 60 s" and world.asked == [(20.0, HEAD[:8], 200), (40.0, HEAD[:8], 200), (60.0, HEAD[:8], 200)]


def test_an_unchanged_answer_is_asked_for_with_its_tag_and_costs_nothing(world):
    world.runs = [(0, [])]
    assert qd.wait_for_tick(300, 1.0) == "" and world.now == 300
    assert [status for _, _, status in world.asked] == [200] + [304] * 14


def test_a_red_one_wakes_too_and_the_loop_never_runs_on_one_that_the_tick_did_not_accept(world):
    red = {**GREEN, "conclusion": "failure"}
    world.runs, world.every = [(0, [red])], [(0, [red])]
    assert qd.wait_for_tick(300, 1.0) == "CI OK of #1480 is red (failure) after 20 s"
    assert qd.wait_for_tick(300, 1.0) == "every check of #1480 has ended after 20 s"
    assert qd.wait_for_tick(300, 1.0) == "" and world.now == 340
    again = {**GREEN, "id": GREEN["id"] + 1}  # somebody runs it again
    world.every = [(0, [red]), (400, [{**again, "status": "queued", "conclusion": None}]), (430, [again])]
    assert qd.wait_for_tick(300, 1.0).startswith("every check of #1480 has ended after ") and world.now <= 430 + settled.LOOK_SECONDS


def test_after_ci_ok_the_loop_looks_at_every_check_because_the_queue_waits_for_all(world):
    """1476: the documents' job ended 36 seconds after CI OK, and the tick between them saw a check that was not settled."""
    docs = {**GREEN, "id": 7, "name": "Build the site"}
    page = [{**GREEN, "id": n} for n in range(101)]  # a head of Core has 102 checks: more than a page
    world.runs, world.every = [(0, [GREEN])], [(0, [*page, {**docs, "status": "in_progress", "conclusion": None}]), (70, [*page, docs])]
    assert qd.wait_for_tick(300, 1.0) == "CI OK of #1480 is green after 20 s"
    assert qd.wait_for_tick(300, 1.0) == "every check of #1480 has ended after 60 s" and world.now == 80


def test_the_build_timer_that_waits_for_main_alone_is_woken_when_main_turns_green(world):
    world.rows = []
    world.timer(waits_main=True, reason="main is red: run 5")
    world.main = [(0, [{**GREEN, "head_sha": "a" * 40, "conclusion": "failure"}]), (130, [{**GREEN, "head_sha": "b" * 40, "id": 9}])]
    assert "CI OK of main is red" in qd.wait_for_tick(300, 1.0)
    assert qd.wait_for_tick(300, 1.0) == "CI OK of main is green after 120 s" and world.now == 140
    world.timer(waits_main=False)
    world.asked.clear()
    assert qd.wait_for_tick(60, 1.0) == "" and world.asked == []


@pytest.mark.parametrize("broken", [(1, "HTTP/2.0 502 Bad Gateway\r\n\r\n"), (1, ""), (0, "HTTP/2.0 200 OK\r\n\r\nno json"), answer(GREEN, total="250"), answer({**GREEN}, status=404)])
def test_any_error_brings_the_normal_beat_back_until_the_next_tick(world, broken):
    world.broken = broken
    assert qd.wait_for_tick(300, 1.0) == "" and world.now == 300 and len(world.logged) == 1 and "no more looks before the next tick" in world.logged[0]
    world.broken, world.runs = None, [(0, [GREEN])]
    assert qd.wait_for_tick(300, 1.0)


@pytest.mark.parametrize("change", [{"detail": "main is red"}, {"status": "merged"}, {"repo": "core"}, {"detail": ""}, {"expected_head": ""}, {"expected_head": "HEAD"}])
def test_nothing_is_asked_while_nobody_waits_for_checks_alone(world, change):
    world.rows = [{**ROW, **change}, "broken"]
    assert qd.wait_for_tick(60, 1.0) == "" and world.asked == []


def test_never_more_than_three_heads_main_first_and_other_repositories_by_all_their_checks(world):
    rows = [{**ROW, "pr": str(n), "expected_head": str(n) * 40} for n in range(1, 6)]
    rows[0].update(repo="o/plugins", expected_head=None, reviewed_head="1" * 40)
    heads = settled.waiting(rows, {"waits_main": True}, CORE, "CI OK")
    assert [(head.label, head.ref[:4], head.aggregate) for head in heads] == [("main", "main", "CI OK"), ("#1", "1111", ""), ("#2", "2222", "CI OK")]
    assert [head.label for head in settled.waiting(rows, None, CORE, "CI OK")] == ["#1", "#2", "#3"] and settled.waiting(None, None, CORE, "") == []


def test_without_cores_policy_only_all_checks_can_be_looked_at(world, monkeypatch):
    monkeypatch.setattr(core_facts, "aggregate", lambda: (_ for _ in ()).throw(core_facts.CandidateError("unreadable")))
    assert [head.aggregate for head in qd.awaited()] == [""]


# ---- the timer decides again within its slot ----------------------------------------------------------------------------

@pytest.mark.parametrize(("facts", "waits"), [
    ({"red": "run 5"}, True), ({"sha": ""}, True), ({}, False), ({"red": "run 5", "previous": "a build failed"}, False), ({"red": "x", "frozen": "y"}, False),
    ({"red": "x", "drive": "y"}, False), ({"red": "x", "unreadable": "y"}, False), ({"red": "x", "load": 30.0, "bar": 12.0}, False)])
def test_the_timer_waits_for_main_only_when_nothing_else_holds_it(facts, waits):
    assert rc_timer.Facts(**{"sha": "a" * 40, **facts}).waits_main() is waits
