"""A release PR merges only once main's Linux and macOS lanes are green on its base (Core otze step 1)."""

from __future__ import annotations

import pytest

from steuermaschine_heinzel.native.release_lib import base_lanes

BASE, HEAD = "b" * 40, "a" * 40


def push(**changes):
    return {"databaseId": 7, "event": "push", "displayTitle": "CI", "headSha": BASE, "status": "completed", "conclusion": "success", "attempt": 1} | changes


def lane(**changes):
    return push(databaseId=9, event="workflow_dispatch", displayTitle=f"CI macOS main {BASE}") | changes


def test_both_green_lanes_on_the_base_let_the_release_merge():
    assert base_lanes.verdict(BASE, [push(), lane()]) is None


@pytest.mark.parametrize("cancel_id", [10, None, "10", 0])
def test_cancelled_lane_supersedes_an_older_green_even_after_a_rerun(cancel_id):
    rows = [push(), lane(attempt=2), lane(databaseId=cancel_id, conclusion="cancelled")]
    assert base_lanes.verdict(BASE, rows) is not None


def test_a_newer_cancelled_lane_with_an_unreadable_commit_cannot_leave_green_proof():
    rows = [push(), lane(), lane(databaseId=10, headSha=None, conclusion="cancelled")]
    assert base_lanes.verdict(BASE, rows) is not None


def test_a_new_green_lane_after_concurrent_cancellations_restores_the_proof():
    rows = [push(), lane(), lane(databaseId=10, conclusion="cancelled"),
            lane(databaseId=11, conclusion="cancelled"), lane(databaseId=12, attempt=2)]
    assert base_lanes.verdict(BASE, rows) is None


def test_a_rerun_up_to_the_third_attempt_counts_as_it_does_for_the_candidate():
    assert base_lanes.verdict(BASE, [push(attempt=2), lane(attempt=3)]) is None


@pytest.mark.parametrize(
    ("rows", "words"),
    [
        ([push()], "macOS lane on the release base bbbbbbbbb has not started"),
        ([lane()], "Linux push on the release base bbbbbbbbb has not started"),
        ([push(), lane(status="in_progress", conclusion=None)], "macOS lane 9 on the release base bbbbbbbbb is in_progress"),
        ([push(), lane(headSha="c" * 40)], "macOS lane on the release base bbbbbbbbb has not started"),  # another commit
        ([push(), lane(conclusion="cancelled")], "macOS lane on the release base bbbbbbbbb has not started"),  # superseded
    ],
)
def test_a_missing_or_running_lane_waits(rows, words):
    assert base_lanes.verdict(BASE, rows) == f"main's {words}"


@pytest.mark.parametrize(
    ("rows", "words"),
    [
        ([push(), lane(conclusion="failure")], "ended failure; rerun its failed jobs: gh run rerun 9 --failed"),
        ([push(), lane(conclusion="failure", attempt=3)], "ended failure"),
        ([push(), lane(attempt=4)], "attempt 4, over 3"),
        ([push(conclusion="timed_out"), lane()], "Linux push 7 on the release base bbbbbbbbb ended timed_out"),
        ([push(), lane(), lane(databaseId=10)], "macOS lane on the release base bbbbbbbbb is ambiguous (2 runs)"),
        (None, "cannot read main's CI runs"),
    ],
)
def test_a_red_ambiguous_or_unreadable_lane_stops_the_release(rows, words):
    with pytest.raises(base_lanes.Red, match=words.replace("(", r"\(").replace(")", r"\)")):
        base_lanes.verdict(BASE, rows)


def test_the_base_is_the_one_parent_of_the_release_commit():
    assert base_lanes.base_of(HEAD, {f"commits/{HEAD}": {"parents": [{"sha": BASE}]}}.get) == BASE
    for parents in ([], [{"sha": BASE}, {"sha": HEAD}], [{"sha": "x"}]):
        with pytest.raises(base_lanes.Red, match="not exactly one parent"):
            base_lanes.base_of(HEAD, {f"commits/{HEAD}": {"parents": parents}}.get)
    with pytest.raises(base_lanes.Red):
        base_lanes.base_of("", lambda _: pytest.fail("read an invalid head"))


def test_the_runner_waits_for_the_base_lanes_right_before_the_release_merge():
    from pathlib import Path

    source = Path(base_lanes.__file__).with_name("runner.py").read_text()
    gate = source.index('step("base lanes green"')
    assert source.index('step("previous release accepted"') < gate < source.index('step("release PR merged"', gate)


def rest(*rows):
    runs = [{"id": r["databaseId"], "event": r["event"], "display_title": r["displayTitle"], "head_sha": r["headSha"],
             "head_branch": "main", "status": r["status"], "conclusion": r["conclusion"], "run_attempt": r["attempt"]} for r in rows]
    return {f"actions/workflows/ci.yml/runs?head_sha={BASE}&per_page=100": {"total_count": len(runs), "workflow_runs": runs}}


def test_check_reads_main_runs_of_the_base_from_the_rest_listing():
    assert base_lanes.check(BASE, rest(push(), lane()).get) is None
    assert "has not started" in base_lanes.check(BASE, rest(push()).get)
    with pytest.raises(base_lanes.Red, match="ended failure"):
        base_lanes.check(BASE, rest(push(), lane(conclusion="failure")).get)
    truncated = rest(push(), lane())
    next(iter(truncated.values()))["total_count"] = 3
    with pytest.raises(base_lanes.Red, match="cannot read"):
        base_lanes.check(BASE, truncated.get)
    with pytest.raises(base_lanes.Red, match="cannot read"):
        base_lanes.check(BASE, {}.get)


@pytest.mark.parametrize("lanes", ["main's macOS lane 9 on the release base bbbbbbbbb is in_progress", base_lanes.Red("red")])
def test_the_merge_guard_refuses_while_the_base_lanes_run_or_after_they_failed(monkeypatch, lanes):
    from types import SimpleNamespace

    from steuermaschine_heinzel.native.queue_lib import hzlib
    from steuermaschine_heinzel.native.release_lib import runner

    def waiting(number):
        if isinstance(lanes, Exception):
            raise lanes
        return lanes

    guarded = []
    monkeypatch.setattr(runner, "release_pr", lambda tag: {"number": 5, "state": "OPEN"})
    monkeypatch.setattr(runner, "disarm_core_auto_merge", lambda: None)
    monkeypatch.setattr(runner, "pending_waiver", lambda version: None)
    monkeypatch.setattr(runner, "main_moved_refusal", lambda number, tag: None)
    monkeypatch.setattr(runner, "base_lanes_waiting", waiting)
    monkeypatch.setattr(runner, "remember", lambda **kw: pytest.fail("recorded evidence the guard refused"))
    monkeypatch.setattr(runner.release_candidate_policy, "verify_pr", lambda number, waiver=None, **kw: {"run_id": 7, "head": HEAD})
    monkeypatch.setattr(hzlib, "load", lambda name: SimpleNamespace(train=lambda *a, pre_merge_guard, **k: (guarded.append(pre_merge_guard()) or True, "")))
    runner.merge_release_pr("v1.2.3")
    assert guarded == [False]
