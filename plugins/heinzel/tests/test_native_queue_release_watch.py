"""Core's release workflows on main, read every queue tick (RCA 2026-12-21 fix 3).

On 21 Dec 2026 Release tag ended startup_failure six times in a row (11:54 to 15:59 UTC) and no one saw it for five
hours. The replay below is the real list of Core's newest 100 runs on main at 17:20 UTC that day."""

import json
from pathlib import Path

import pytest

from steuermaschine_heinzel.native.queue_lib import release_watch as rw

FIXTURE = Path(__file__).parent / "fixtures" / "release_runs_2026-12-21.json"
DAY = json.loads(FIXTURE.read_text())["workflow_runs"]
BROKEN = "https://github.com/helmut-hoffer-von-ankershoffen/heinzel/actions/runs/50840431791"


def run(rid, workflow, conclusion, status="completed", branch="main"):
    return {"id": rid, "name": workflow, "path": f".github/workflows/{workflow}", "status": status, "conclusion": conclusion,
            "head_branch": branch, "head_sha": "ab" * 20, "created_at": "2026-12-21T12:00:00Z",
            "html_url": f"https://example.invalid/runs/{rid}"}


def answer(rows, status=200, etag='W/"e1"'):
    return f"HTTP/2.0 {status} OK\r\nEtag: {etag}\r\n\r\n" + (json.dumps({"workflow_runs": rows}) if status == 200 else "")


@pytest.fixture
def world(tmp_path, monkeypatch):
    raised: dict[str, str] = {}
    cleared: list[str] = []
    calls: list[tuple] = []
    answers: list[tuple[int, str]] = []
    settings: dict = {}

    tag_answers: list[tuple[int, str]] = []

    def gh(*args):
        calls.append(args)
        if "event=push" in args[1]:  # the RC tag list: no tag runs unless a test queues some
            return tag_answers.pop(0) if tag_answers else (0, answer([], etag='W/"tags"'))
        return answers.pop(0)

    monkeypatch.setattr(rw.statedir, "path", lambda name, under=None: tmp_path / name)
    monkeypatch.setattr(rw.hzlib, "gh", gh)
    monkeypatch.setattr(rw.edge, "setting", settings.get)
    monkeypatch.setattr(rw.edge, "raise_alarm", lambda key, level, text, source="queue": raised.__setitem__(key, f"{level} {text}") or {})
    monkeypatch.setattr(rw.edge, "clear_alarm", lambda key, source="queue": cleared.append(key) or bool(raised.pop(key, None)))
    logs: list[str] = []
    return type("World", (), {"raised": raised, "cleared": cleared, "calls": calls, "answers": answers, "tag_answers": tag_answers, "logs": logs,
                              "settings": settings, "tick": staticmethod(lambda: rw.tick(logs.append))})


def test_replay_of_21_december_raises_release_tag_within_one_tick(world):
    world.answers.append((0, answer(DAY)))
    raised = world.tick()
    assert list(raised) == ["release-workflow:release-tag.yml"]  # edge.yml's newest real run was a success: no alarm
    text = world.raised["release-workflow:release-tag.yml"]
    assert text.startswith("ALERT RELEASE WORKFLOW BROKEN: Release tag (release-tag.yml)")
    assert "ended startup_failure (6 runs in a row)" in text and BROKEN in text and "sm why 50840431791" in text
    assert len(world.calls) == 2 and "branch=main" in world.calls[0][1] and "-i" in world.calls[0]
    assert any("ALERT" in line for line in world.logs)


def test_an_unchanged_list_is_one_conditional_read_answered_304(world):
    world.answers.append((0, answer(DAY, etag='W/"day"')))
    world.tick()
    world.answers.append((1, "HTTP/2.0 304 Not Modified\r\nEtag: W/\"day\"\r\n\r\n"))
    assert list(world.tick()) == ["release-workflow:release-tag.yml"]  # the kept rows decide again
    assert world.calls[2][-2:] == ("-H", 'If-None-Match: W/"day"')
    assert sum("ALERT" in line for line in world.logs) == 1  # logged once per failing run, raised every tick


@pytest.mark.parametrize("workflow", rw.WORKFLOWS)
@pytest.mark.parametrize("conclusion", ["failure", "startup_failure", "timed_out"])
def test_each_release_workflow_alerts_on_a_failing_newest_run(world, workflow, conclusion):
    world.answers.append((0, answer([run(9, workflow, conclusion), run(8, workflow, "success"), run(10, "ci.yml", "failure")])))
    assert list(world.tick()) == [f"release-workflow:{workflow}"]
    assert f"ended {conclusion}:" in world.raised[f"release-workflow:{workflow}"]
    assert "https://example.invalid/runs/9" in world.raised[f"release-workflow:{workflow}"]


@pytest.mark.parametrize(("case", "rows", "expected"), [
    ("success after failure", [run(3, "publish.yml", "success"), run(2, "publish.yml", "failure")], None),
    ("cancelled passed over", [run(3, "publish.yml", "cancelled"), run(2, "publish.yml", "failure")], 2),
    ("skipped proves startup", [run(3, "release-tag.yml", "skipped"), run(2, "release-tag.yml", "startup_failure")], None),
    ("skipped says nothing of a failed tag", [run(3, "release-tag.yml", "skipped"), run(2, "release-tag.yml", "failure")], 2),
    ("in progress is not a verdict", [run(3, "publish.yml", None, status="in_progress"), run(2, "publish.yml", "failure")], 2),
    ("another branch", [run(3, "publish.yml", "failure", branch="topic")], {}),
    ("an RC tag", [run(3, "publish.yml", "failure", branch="v1.0.0-rc1")], 3),
    ("no run", [run(3, "ci.yml", "failure"), run(2, "publish.yml", "cancelled")], {}),
    ("only skipped", [run(3, "release-tag.yml", "skipped")], None),
])
def test_verdict(case, rows, expected):
    workflow = rows[-1]["path"].rsplit("/", 1)[1]
    found = rw.verdict(rows, workflow)
    assert (found if not isinstance(found, dict) or not found else found["id"]) == expected, case


def test_a_fix_clears_and_a_window_without_runs_keeps_the_alarm(world):
    world.answers.append((0, answer([run(2, "release-tag.yml", "startup_failure")])))
    world.tick()
    world.answers.append((0, answer([run(5, "ci.yml", "success")], etag='W/"e2"')))
    world.tick()
    assert "release-workflow:release-tag.yml" in world.raised  # nothing new about it: the alarm stands
    world.answers.append((0, answer([run(6, "release-tag.yml", "skipped"), run(2, "release-tag.yml", "startup_failure")], etag='W/"e3"')))
    world.tick()
    assert world.raised == {} and world.cleared == ["release-workflow:release-tag.yml"]


def test_a_newer_failing_run_raises_again_after_an_ack(world):
    world.answers.append((0, answer([run(2, "candidate.yml", "failure")])))
    world.tick()
    world.answers.append((0, answer([run(2, "candidate.yml", "failure")], etag='W/"e2"')))
    world.tick()
    assert world.cleared == []  # the same run: an ack of it stands
    world.answers.append((0, answer([run(4, "candidate.yml", "failure"), run(2, "candidate.yml", "failure")], etag='W/"e3"')))
    world.tick()
    assert world.cleared == ["release-workflow:candidate.yml"] and "(2 runs in a row)" in world.raised["release-workflow:candidate.yml"]


def test_an_unreadable_list_changes_nothing(world):
    world.answers.append((0, answer([run(2, "edge.yml", "failure")])))
    world.tick()
    world.answers.append((1, ""))
    assert world.tick() == {} and "release-workflow:edge.yml" in world.raised
    assert "unreadable" in world.logs[-1]
    world.answers.append((1, "HTTP/2.0 502 Bad Gateway\r\n\r\nnot json"))
    assert world.tick() == {} and "HTTP 502" in world.logs[-1]


def test_the_setting_narrows_the_watch_and_an_empty_list_clears_and_stops_reading(world):
    world.answers.append((0, answer([run(2, "edge.yml", "failure")])))
    world.tick()
    world.settings["release_watch_workflows"] = ["release-tag.yml"]
    world.answers.append((0, answer([run(2, "edge.yml", "failure")], etag='W/"e2"')))
    world.tick()
    assert world.raised == {} and world.cleared == ["release-workflow:edge.yml"]
    world.settings["release_watch_workflows"] = []
    world.tick()
    assert len(world.calls) == 4  # off: no read at all


def test_parse_and_workflow_of():
    assert rw.parse(0, "no header") == (0, "", None)
    assert rw.parse(0, "HTTP/2.0 200 OK\nEtag: x\n\n{bad") == (200, "x", None)
    assert rw.workflow_of({"path": ".github/workflows/edge.yml@refs/heads/main"}) == "edge.yml"
    assert rw.workflow_of({"path": "dynamic/dependabot/update-graph"}) == ""


def test_failed_publish_on_an_rc_tag_raises_within_one_tick(world):
    tag = "v0.9.54-rc1"
    world.answers.append((0, answer([run(5, "ci.yml", "success")])))
    world.tag_answers.append((0, answer([run(9, "publish.yml", "failure", branch=tag), run(8, "ci.yml", "failure", branch="topic"),
                                         run(7, "publish.yml", "failure", branch="topic")])))
    raised = world.tick()
    assert list(raised) == ["release-workflow:publish.yml"]
    assert "on Core tag v0.9.54-rc1 ended failure" in world.raised["release-workflow:publish.yml"]
    assert "event=push" in world.calls[1][1]


def test_rc_tag_run_that_passes_clears_and_an_unreadable_tag_list_changes_nothing(world):
    world.answers.append((0, answer([])))
    world.tag_answers.append((0, answer([run(9, "publish.yml", "failure", branch="v1.0.0-rc2")], etag='W/"t1"')))
    world.tick()
    assert "release-workflow:publish.yml" in world.raised
    world.answers.append((0, answer([], etag='W/"e2"')))
    world.tag_answers.append((1, ""))
    world.tick()
    assert "release-workflow:publish.yml" in world.raised and any("RC tag runs unreadable" in line for line in world.logs)
    world.answers.append((0, answer([], etag='W/"e3"')))
    world.tag_answers.append((0, answer([run(10, "publish.yml", "success", branch="v1.0.0-rc2")], etag='W/"t3"')))
    world.tick()
    assert "release-workflow:publish.yml" not in world.raised and world.cleared == ["release-workflow:publish.yml"]


def test_only_rc_tags_count_not_final_tags_or_branches(world):
    world.answers.append((0, answer([])))
    world.tag_answers.append((0, answer([run(9, "publish.yml", "failure", branch="v1.0.0"), run(8, "publish.yml", "failure", branch="rc-fix")])))
    assert world.tick() == {}
