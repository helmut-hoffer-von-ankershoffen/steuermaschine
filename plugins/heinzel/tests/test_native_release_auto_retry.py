"""Failures of the forge or a runner are retried by sm itself (learnings from the 0.9.62 release)."""

import json
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.release_lib import runner


def answers(monkeypatch, *replies):
    calls, queue = [], list(replies)
    pauses = []
    monkeypatch.setattr(hzlib, "sleep", pauses.append)

    def process(*args, timeout=None):
        calls.append(args)
        code, out, err = queue.pop(0) if len(queue) > 1 else queue[0]
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    monkeypatch.setattr(hzlib, "_gh_process", process)
    return calls, pauses


def test_a_read_answered_with_a_server_error_is_tried_again(monkeypatch):
    calls, pauses = answers(monkeypatch, (1, "", "gh: Server Error (HTTP 502)"), (0, "{}", ""))
    assert hzlib.gh("api", "repos/o/r") == (0, "{}")
    assert len(calls) == 2 and pauses == [hzlib.GH_RETRY_PAUSES[0]]


def test_retries_are_bounded(monkeypatch):
    calls, _ = answers(monkeypatch, (1, "", "gh: Server Error (HTTP 502)"))
    assert hzlib.gh("run", "view", "1")[0] == 1
    assert len(calls) == len(hzlib.GH_RETRY_PAUSES) + 1


@pytest.mark.parametrize(("args", "error"), [
    (("api", "--method", "POST", "repos/o/r/x"), "gh: Server Error (HTTP 502)"),
    (("pr", "merge", "1"), "gh: Server Error (HTTP 502)"),
    (("api", "repos/o/r"), "gh: Not Found (HTTP 404)"),
])
def test_writes_and_other_errors_are_not_repeated(monkeypatch, args, error):
    calls, _ = answers(monkeypatch, (1, "", error))
    assert hzlib.gh(*args)[0] == 1
    assert len(calls) == 1


def candidate(monkeypatch, *, attempt=1, jobs=("End-to-end web-2 (macos-latest)",), runs=1, conclusion="failure"):
    run = {"id": 7, "run_attempt": attempt, "status": "completed", "conclusion": conclusion}
    posted = []

    def ghj(*args, default=None):
        path = args[1] if args[0] == "api" else ""
        if args[:2] == ("pr", "view"):
            return {"headRefOid": "a" * 40}
        if "/workflows/" in path:
            return {"workflow_runs": [run] * runs}
        if path.endswith("/jobs?per_page=100"):
            return {"jobs": [{"name": name, "conclusion": "failure"} for name in jobs]}
        return {**run, "status": "queued", "run_attempt": attempt + 1} if posted else run

    monkeypatch.setattr(hzlib, "ghj", ghj)
    monkeypatch.setattr(hzlib, "gh", lambda *args: posted.append(args) or (0, ""))
    monkeypatch.setattr(runner.core_facts, "ci_file", lambda: "workflow.yml")
    monkeypatch.setattr(runner.core_facts, "aggregate", lambda: "Aggregate")
    return posted


@pytest.mark.parametrize("attempt", [1, 2])
def test_a_failed_candidate_is_rerun_while_an_attempt_is_left(monkeypatch, attempt):
    posted = candidate(monkeypatch, attempt=attempt)
    assert runner.rerun_failed_candidate("v1.2.3", 5)
    assert posted == [("api", "--method", "POST", f"repos/{runner.CORE}/actions/runs/7/rerun-failed-jobs")]


@pytest.mark.parametrize("change", [
    {"attempt": 3}, {"runs": 2}, {"conclusion": "success"}, {"jobs": ("Aggregate", "Browser journey (Xvfb)")},
])
def test_no_rerun_without_an_attempt_or_a_blocking_failure(monkeypatch, change):
    posted = candidate(monkeypatch, **change)
    assert not runner.rerun_failed_candidate("v1.2.3", 5)
    assert posted == []


@pytest.mark.parametrize(("until", "stops"), [("2020, 1, 1, 0, 0", True), ("2999, 1, 1, 0, 0", False)])
def test_an_expired_price_window_stops_before_the_freeze(monkeypatch, until, stops):
    source = f"CHECKED = 1\nFRESH_UNTIL = datetime({until}, tzinfo=UTC)\n"
    monkeypatch.setattr(hzlib, "gh", lambda *args: (0, source))
    if stops:
        with pytest.raises(runner.Stop, match="price review window"):
            runner.require_fresh_prices()
    else:
        runner.require_fresh_prices()


def test_an_unreadable_price_table_is_left_to_the_release_script(monkeypatch):
    monkeypatch.setattr(hzlib, "gh", lambda *args: (1, json.dumps({"message": "Not Found"})))
    runner.require_fresh_prices()
