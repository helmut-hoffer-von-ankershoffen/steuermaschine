"""The tag run's deadline after the release PR merges (RCA 2026-12-21 fix 3).

21 Dec 2026: release PR #1430 (0.9.99rc19) merged at 15:59:29 UTC; its Release tag run 50840431791 ended startup_failure
at 15:59:32 and the drive waited for the tag for hours."""

import json
from pathlib import Path

import pytest

from steuermaschine_heinzel.native.release_lib import runner
from steuermaschine_heinzel.native.release_lib import tag_deadline as td

FIXTURE = Path(__file__).parent / "fixtures" / "release_runs_2026-12-21.json"
DAY = json.loads(FIXTURE.read_text())["workflow_runs"]
MERGE = "26317ba1130b4f6c7153057ef0b48c5b12e900c9"
MERGED = td.epoch("2026-12-21T15:59:29Z")


def tag_runs(sha=MERGE):
    return [r for r in DAY if r["path"].endswith("/release-tag.yml") and r["head_sha"] == sha]


def run(rid, status="completed", conclusion="success", sha=MERGE):
    return {"id": rid, "status": status, "conclusion": conclusion, "head_sha": sha, "html_url": f"https://example.invalid/{rid}"}


def test_replay_of_21_december_stops_at_once_on_the_startup_failure():
    why = td.judge(MERGE, MERGED, tag_runs(), MERGED + 5)
    assert "Release tag run 50840431791 of the release merge 26317ba1130b ended startup_failure" in why
    assert "https://github.com/helmut-hoffer-von-ankershoffen/heinzel/actions/runs/50840431791" in why
    assert "Next: sm why 50840431791" in why


def test_the_advice_names_replace_tag_and_never_a_dispatch_for_the_past_merge():
    ended = td.judge(MERGE, MERGED, tag_runs(), MERGED + 5, "0.9.99rc19")
    silent = td.judge(MERGE, MERGED, [], MERGED + 200, "0.9.99rc19")
    for why in (ended, silent):
        assert "sm release resume 0.9.99rc19 --replace-tag --reason REASON" in why and "dispatch" not in why
    assert "VERSION --replace-tag" in td.judge(MERGE, MERGED, tag_runs(), MERGED + 5)
    assert "If no run ever appears for the merge, sm has no route" in silent and "no route" not in ended


@pytest.mark.parametrize(("case", "runs", "after", "stops"), [
    ("no run yet, inside 3 min", [], 179, False),
    ("no run after 3 min", [], 180, True),
    ("a run of another commit only", [run(1, sha="f" * 40)], 400, True),
    ("queued", [run(1, "queued", None)], 400, False),
    ("in progress", [run(1, "in_progress", None)], 4000, False),
    ("passed", [run(1)], 4000, False),
    ("failed, but a re-dispatch runs", [run(1, conclusion="failure"), run(2, "in_progress", None)], 400, False),
    ("failed", [run(1, conclusion="failure")], 10, True),
])
def test_judge(case, runs, after, stops):
    assert bool(td.judge(MERGE, MERGED, runs, MERGED + after)) is stops, case


def test_the_no_run_text_names_the_deadline_and_the_next_command():
    why = td.judge(MERGE, MERGED, [], MERGED + 200)
    assert "no Release tag run started for the release merge 26317ba1130b within 3 min" in why and "Next: sm why main" in why


@pytest.fixture
def gh(monkeypatch):
    answers: dict[str, object] = {}
    calls: list[tuple] = []

    def ghj(*args, default=None):
        calls.append(args)
        return answers.get(args[0], default)

    monkeypatch.setattr(td.hzlib, "ghj", ghj)
    return type("Gh", (), {"answers": answers, "calls": calls})


def test_the_watch_reads_the_merge_once_rations_reads_and_raises(gh):
    clock = [MERGED + 10]
    gh.answers["pr"] = {"state": "MERGED", "mergedAt": "2026-12-21T15:59:29Z", "mergeCommit": {"oid": MERGE}}
    gh.answers["api"] = {"workflow_runs": []}
    watch = td.Watch("o/r", lambda: 1430, clock=lambda: clock[0])
    watch()
    watch()  # inside READ_EVERY: no read
    assert [c[0] for c in gh.calls] == ["pr", "api"] and f"head_sha={MERGE}" in gh.calls[1][1]
    clock[0] = MERGED + 200
    with pytest.raises(td.TagRunFailed, match="within 3 min"):
        watch()
    assert [c[0] for c in gh.calls] == ["pr", "api", "api"]


@pytest.mark.parametrize("pr", [{"state": "OPEN"}, None, {"state": "MERGED", "mergedAt": "bad", "mergeCommit": {"oid": MERGE}}])
def test_the_watch_waits_while_the_merge_is_not_readable(gh, pr):
    gh.answers["pr"] = pr
    td.Watch("o/r", 1430, clock=lambda: MERGED + 9999)()
    assert [c[0] for c in gh.calls] == ["pr"]


def test_the_watch_waits_on_an_unreadable_run_list(gh):
    gh.answers["pr"] = {"state": "MERGED", "mergedAt": "2026-12-21T15:59:29Z", "mergeCommit": {"oid": MERGE}}
    td.Watch("o/r", 1430, clock=lambda: MERGED + 9999)()  # no answer for api: nothing is concluded


def test_the_drive_stops_non_zero_with_the_conclusion(gh, monkeypatch):
    gh.answers["pr"] = {"state": "MERGED", "mergedAt": "2026-12-21T15:59:29Z", "mergeCommit": {"oid": MERGE}}
    gh.answers["api"] = {"workflow_runs": tag_runs()}
    monkeypatch.setattr(runner, "release_pr", lambda tag: {"number": 1430, "state": "MERGED"})
    monkeypatch.setattr(runner, "has_tag", lambda repo, tag: False)
    monkeypatch.setattr(runner.hzlib, "say", lambda text: None)
    with pytest.raises(runner.Stop, match=r"v0\.9\.99rc19: Release tag run 50840431791 .* ended startup_failure.*"
                                          r"sm release resume 0\.9\.99rc19 --replace-tag"):
        runner.step("tag", lambda: runner.has_tag(runner.CORE, "v0.9.99rc19"), None, 3600, runner.tag_watch("v0.9.99rc19"))
