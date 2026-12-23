"""The ALERT `main-sonar`: what fell when main's Sonar ratings are red, and what helps. The finding is the one that refused the
signing of v0.9.99rc35 on 23 December 2026, as SonarCloud gave it."""

import json
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native import rc_timer
from steuermaschine_heinzel.native.queue_lib import core_facts, hzlib, sonar_main, stall, stall_wake
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

RUN, SHA, OLD = 51209160909, "d813900eb27bd95d" + "0" * 24, "f6ce440a" + "0" * 32
FILE = "src/heinzel/modules/system/updater/_adapter_tags.py"
FINDING = {"rule": "pythonsecurity:S8705", "severity": "MAJOR", "component": f"helmut-hoffer-von-ankershoffen_heinzel:{FILE}", "line": 72, "type": "VULNERABILITY",
           "message": "Command Argument Injection via faulty LLM-supplied CLI arguments in _adapter_tags.ls_remote()"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(core_facts, "ci_file", lambda: "ci.yml")
    monkeypatch.setattr(stall, "push", lambda *a, **k: True)
    w = SimpleNamespace(rows=[row()], ratings="failure", ratings_status="completed", issues=[dict(FINDING)], sonar=200, blamed=OLD, jobs_read=0, asked=[])

    def ghj(*args, default=None):
        if args[:2] == ("run", "list"):
            return w.rows
        if "graphql" in args:
            ranges = [{"startingLine": 1, "endingLine": 71, "commit": {"oid": SHA, "committedDate": "2026-12-23T00:32:00Z"}},
                      {"startingLine": 72, "endingLine": 80, "commit": {"oid": w.blamed, "committedDate": "2026-12-18T13:28:42Z"}}]
            return {"data": {"repository": {"object": {"blame": {"ranges": ranges}}}}} if w.blamed else default
        w.jobs_read += 1
        jobs = [{"id": 1, "name": "Sonar scan", "status": "completed", "conclusion": "success"}, {"id": 2, "name": "Test", "status": "in_progress", "conclusion": None},
                {"id": 3, "name": "Sonar ratings", "status": w.ratings_status, "conclusion": w.ratings if w.ratings_status == "completed" else None}]
        return {"total_count": len(jobs), "jobs": jobs}

    def fetch(url, headers, timeout):
        w.asked.append(url)
        return w.sonar, json.dumps({"issues": w.issues} if w.sonar == 200 else {})

    monkeypatch.setattr(hzlib, "ghj", ghj)
    monkeypatch.setattr(sonar_main, "FETCH", fetch)
    return w


def row(run=RUN, sha=SHA, attempt=1, status="in_progress", event="push", title="CI batch admission"):
    return {"status": status, "conclusion": "failure" if status == "completed" else "", "databaseId": run, "headSha": sha, "attempt": attempt, "displayTitle": f"{title} {sha}", "event": event}


def look():
    sonar_main.tick(SimpleNamespace(**vars(qd)))
    return stall.load().get("main-sonar", {}).get("text", "")


def red():
    return sonar_main.red(SimpleNamespace(load=qd.load))


def test_the_finding_is_named_at_once_with_its_line_and_the_two_ways_out(world):
    said = look()  # the run itself still goes
    for part in ("red at d813900e (run 51209160909, attempt 1)", f"pythonsecurity:S8705 (MAJOR) in {FILE}:72", "an old line (f6ce440a of 2026-12-18), so only a new way to it",
                 "Command Argument Injection", "sm queue add N --fixes-main", "sm review sonar --apply", f"gh run rerun {RUN} -R {hzlib.CORE} --job 1 "):
        assert part in said, part
    alarm = stall.load()["main-sonar"]
    assert alarm["cls"] == "ALERT" and stall_wake.stall_keys({"main-sonar": alarm}, alarm["last"]) == ["main-sonar"]
    assert look() == said and (world.jobs_read, len(world.asked)) == (1, 1)  # one attempt is judged once


@pytest.mark.parametrize(("blamed", "said"), [(SHA, "a new line of this commit"), ("", "how old the line is cannot be read")])
def test_a_new_line_is_told_from_an_old_one(world, blamed, said):
    world.blamed = blamed
    assert said in look()


def test_the_alarm_ends_with_a_good_analysis_and_not_with_a_run_that_is_not_judged_yet(world):
    look()
    world.rows = [row(attempt=2), row(RUN - 9, "c" * 40, status="completed") | {"conclusion": "success"}]
    world.ratings_status = "in_progress"
    assert look() and red()  # the scan runs again: still red until it is judged
    world.ratings_status, world.ratings = "completed", "success"
    assert not look() and not red()
    world.rows, world.ratings = [row(RUN + 1, "b" * 40), row(attempt=2, status="completed")], "failure"
    assert "red at bbbbbbbb" in look() and str(RUN + 1) in red()


def test_the_worst_three_are_named_and_an_empty_or_silent_sonarcloud_is_said(world):
    world.issues = [{**FINDING, "severity": s, "line": n} for n, s in enumerate(["MINOR", "BLOCKER", "MAJOR", "CRITICAL", "odd"], 1)]
    said = look()
    assert said.index("(BLOCKER)") < said.index("(CRITICAL)") < said.index("(MAJOR)") and "and 2 more" in said and "(MINOR)" not in said
    world.rows, world.issues = [row(attempt=2)], []
    assert "lists no open bug or vulnerability; look at the maintainability" in look()
    world.rows, world.sonar = [row(attempt=3)], 503
    assert "SonarCloud does not name the finding (HTTP 503)" in look() and red()
    world.sonar, world.issues = 200, [dict(FINDING)]
    assert "S8705" in look()  # asked again at the next tick


def test_the_timer_cuts_nothing_while_the_ratings_are_red(world):
    assert red() == ""
    look()
    facts = rc_timer.Facts(sha=SHA, since="v0.9.99rc34", subjects=["fix: a"], tags=["v0.9.99rc34"])
    gh = SimpleNamespace(try_json=lambda *a, **k: ([row(status="completed") | {"conclusion": "success"}], ""), run=lambda *a, **k: SimpleNamespace(rc=1, out="", err=""), why=lambda d: "x")
    found = rc_timer.gather(gh, None, hzlib.CORE, "ci.yml", {"sonar": red()}, 1.0)
    action, reason, _version, _sha = rc_timer.decide("live", found)
    assert action == "skipped" and "main is red: the Sonar ratings of main at d813900e are red" in reason and rc_timer.decide("live", facts)[0] == "would-cut"


@pytest.mark.parametrize("rows", [None, [], [row(event="schedule", title="CI")], [{"broken": True}]])
def test_without_a_judged_push_run_nothing_is_said(world, rows):
    world.rows = rows
    assert not look() and not red()


def test_the_queue_looks_before_the_timer_and_hands_it_the_verdict():
    import inspect

    body = inspect.getsource(qd.tick)
    assert body.index("sonar_main.tick") < body.index("record_rc_timer(now)") and "sonar_main.red" in inspect.getsource(qd.record_rc_timer)
