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


def run(rid, workflow, conclusion, status="completed", branch="main", event="push"):
    return {"id": rid, "event": event, "name": workflow, "path": f".github/workflows/{workflow}", "status": status, "conclusion": conclusion,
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
    monkeypatch.setattr(rw.wire, "setting", settings.get)
    monkeypatch.setattr(rw.wire, "raise_alarm", lambda key, level, text, source="queue": raised.__setitem__(key, f"{level} {text}") or {})
    monkeypatch.setattr(rw.wire, "clear_alarm", lambda key, source="queue": cleared.append(key) or bool(raised.pop(key, None)))
    logs: list[str] = []
    return type("World", (), {"raised": raised, "cleared": cleared, "calls": calls, "answers": answers, "tag_answers": tag_answers, "logs": logs,
                              "settings": settings, "tick": staticmethod(lambda: rw.tick(logs.append))})


def test_replay_of_21_december_raises_release_tag_within_one_tick(world):
    world.answers.append((0, answer(DAY)))
    raised = world.tick()
    assert list(raised) == ["release-workflow:release-tag.yml"]  # dev-build.yml's newest real run was a success: no alarm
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
    world.answers.append(failed("Make v0.9.101 Stable"))  # read for promote.yml alone: which job failed
    assert list(world.tick()) == [f"release-workflow:{workflow}"]
    assert f"ended {conclusion}:" in world.raised[f"release-workflow:{workflow}"]
    assert "https://example.invalid/runs/9" in world.raised[f"release-workflow:{workflow}"]
    waits = workflow not in ("release-page.yml", "moved-clock.yml")
    assert ("no release can pass it: fix it on main" in world.raised[f"release-workflow:{workflow}"]) is waits
    assert ("releases go on, but" in world.raised[f"release-workflow:{workflow}"]) is not waits


def test_the_daily_look_at_a_later_day_alerts_only_when_it_could_not_look(world):
    """scripts/moved_clock.py of Core ends with 0 when it finds a test: a warning in a green run, and an issue. 1 means that it broke."""
    daily = {"event": "schedule"}
    world.answers.append((0, answer([run(9, "moved-clock.yml", "success", **daily)])))
    assert world.tick() == {}
    world.answers.append((0, answer([run(11, "moved-clock.yml", "failure", **daily), run(9, "moved-clock.yml", "success", **daily)], etag='W/"e2"')))
    assert list(world.tick()) == ["release-workflow:moved-clock.yml"]
    world.answers.append((0, answer([run(13, "moved-clock.yml", "success", **daily)], etag='W/"e3"')))
    assert world.tick() == {} and world.cleared == ["release-workflow:moved-clock.yml"]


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
    world.answers.append((0, answer([run(2, "dev-build.yml", "failure")])))
    world.tick()
    world.answers.append((1, ""))
    assert world.tick() == {} and "release-workflow:dev-build.yml" in world.raised
    assert "unreadable" in world.logs[-1]
    world.answers.append((1, "HTTP/2.0 502 Bad Gateway\r\n\r\nnot json"))
    assert world.tick() == {} and "HTTP 502" in world.logs[-1]


def test_the_setting_narrows_the_watch_and_an_empty_list_clears_and_stops_reading(world):
    world.answers.append((0, answer([run(2, "dev-build.yml", "failure")])))
    world.tick()
    world.settings["release_watch_workflows"] = ["release-tag.yml"]
    world.answers.append((0, answer([run(2, "dev-build.yml", "failure")], etag='W/"e2"')))
    world.tick()
    assert world.raised == {} and world.cleared == ["release-workflow:dev-build.yml"]
    world.settings["release_watch_workflows"] = []
    world.tick()
    assert len(world.calls) == 4  # off: no read at all


def test_parse_and_workflow_of():
    assert rw.parse(0, "no header") == (0, "", None)
    assert rw.parse(0, "HTTP/2.0 200 OK\nEtag: x\n\n{bad") == (200, "x", None)
    assert rw.workflow_of({"path": ".github/workflows/dev-build.yml@refs/heads/main"}) == "dev-build.yml"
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


def test_only_the_tags_of_candidates_count_not_builds_or_branches(world):
    world.answers.append((0, answer([])))
    world.tag_answers.append((0, answer([run(9, "publish.yml", "failure", branch="v1.0.0.dev3"), run(8, "publish.yml", "failure", branch="rc-fix")])))
    assert world.tick() == {}
    world.answers.append((0, answer([], etag='W/"n"')))
    world.tag_answers.append((0, answer([run(10, "publish.yml", "failure", branch="v1.0.0")], etag='W/"t2"')))  # a candidate with a plain number
    assert "tag v1.0.0 ended failure" in world.tick()["release-workflow:publish.yml"]


# ----------------------------------------------------------------------------- steuermaschine's own main
KEY = "sm-main-red:ci.yml"


def jobs(*failed, passed=("lint",)):
    return 0, json.dumps({"jobs": [*({"name": n, "conclusion": "failure"} for n in failed), *({"name": n, "conclusion": "success"} for n in passed)]})


def sm_tick(world, rows, *more, etag='W/"s"'):
    world.answers.extend([(0, answer(rows, etag=etag)), *more])
    return rw.sm_tick(world.logs.append)


def test_a_red_sm_main_alerts_within_one_tick_naming_run_and_failed_jobs(world):
    raised = sm_tick(world, [run(9, "ci.yml", "failure"), run(8, "ci.yml", "failure"), run(7, "ci.yml", "success"), run(10, "release.yml", "failure", event="workflow_run")],
                     jobs("Integration checks", "check"))
    assert list(raised) == [KEY]
    text = world.raised[KEY]
    assert text.startswith("ALERT SM MAIN RED") and "failed: Integration checks, check;" in text and "(2 runs in a row)" in text
    assert "https://example.invalid/runs/9" in text and "lint" not in text
    assert f"repos/{rw.hzlib.SM}/actions/runs?branch=main" in world.calls[0][1] and f"repos/{rw.hzlib.SM}/actions/runs/9/jobs" in world.calls[1][1]


def test_the_jobs_of_a_red_sm_main_are_read_once_and_a_green_run_clears_it(world):
    red = [run(9, "ci.yml", "failure")]
    sm_tick(world, red, jobs("check"))
    world.answers.append((1, "HTTP/2.0 304 Not Modified\r\nEtag: x\r\n\r\n"))
    assert list(rw.sm_tick(world.logs.append)) == [KEY] and len(world.calls) == 3  # raised again from the kept rows, no second jobs read
    assert sum("ALERT" in line for line in world.logs) == 1
    assert sm_tick(world, [run(11, "ci.yml", "success"), *red]) == {} and world.raised == {} and world.cleared == [KEY]


def test_unreadable_jobs_never_hide_a_red_sm_main_and_are_read_again(world):
    red = [run(9, "ci.yml", "timed_out")]
    sm_tick(world, red, (1, ""))
    assert "failed jobs unreadable" in world.raised[KEY]
    sm_tick(world, red, jobs("Tests"))
    assert "failed: Tests;" in world.raised[KEY] and world.cleared == []
    many = sm_tick(world, [run(12, "ci.yml", "startup_failure")], (0, '{"jobs": []}'))
    assert "no job started" in many[KEY] and world.cleared == [KEY]  # another failing run is raised anew, past an ack


def test_a_rerun_of_the_red_run_keeps_the_alarm_until_it_ends(world):
    older = run(7, "ci.yml", "success")
    sm_tick(world, [run(9, "ci.yml", "failure"), older], jobs("check"))
    sm_tick(world, [run(9, "ci.yml", None, status="in_progress"), older])
    assert KEY in world.raised and world.cleared == []  # the older green run says nothing about this commit
    sm_tick(world, [run(10, "ci.yml", "success"), run(9, "ci.yml", None, status="in_progress"), older])
    assert world.raised == {}


def test_a_failed_rerun_is_a_new_alarm_and_an_unreadable_list_changes_nothing(world):
    sm_tick(world, [run(9, "ci.yml", "failure") | {"run_attempt": 1}], jobs("a"))
    world.answers.append((1, ""))
    assert rw.sm_tick(world.logs.append) == {} and KEY in world.raised and "unreadable" in world.logs[-1]
    sm_tick(world, [run(9, "ci.yml", "failure") | {"run_attempt": 2}], jobs(*"abcdefgh"))
    assert world.cleared == [KEY] and "a, b, c, d, e, f +2 more" in world.raised[KEY]


def test_an_alarmed_workflow_out_of_the_window_keeps_its_alarm_and_a_setting_names_the_files(world):
    sm_tick(world, [run(9, "ci.yml", "failure")], jobs("check"))
    sm_tick(world, [run(20, "codeql.yml", "success")])
    assert KEY in world.raised and KEY not in world.cleared
    world.settings["release_watch_sm_workflows"] = ["codeql.yml"]
    assert list(sm_tick(world, [run(21, "codeql.yml", "failure")], jobs("analyze"))) == ["sm-main-red:codeql.yml"]
    assert list(world.raised) == ["sm-main-red:codeql.yml"]  # no longer watched: cleared


@pytest.mark.parametrize("ended", ["cancelled", "skipped", "action_required", "stale", None])
def test_a_rerun_that_proves_nothing_keeps_a_red_main_red(world, ended):
    """Review B2.1: red run 9, its rerun cancelled, older run 8 green: the alarm was cleared."""
    older = run(8, "ci.yml", "success")
    sm_tick(world, [run(9, "ci.yml", "failure"), older], jobs("check"))
    rerun = run(9, "ci.yml", ended, status="completed" if ended else "queued") | {"run_attempt": 2}
    assert list(sm_tick(world, [rerun, older])) == [KEY] and world.cleared == []
    sm_tick(world, [run(10, "ci.yml", "cancelled"), rerun, older])
    assert KEY in world.raised and world.cleared == []
    sm_tick(world, [run(9, "ci.yml", "success") | {"run_attempt": 3}, older])
    assert world.raised == {}  # the rerun itself ended green


def test_pull_requests_and_forks_never_speak_for_main(world):
    """Review B2.2: `branch=main` also lists the pull request of a fork's own `main`."""
    sm_tick(world, [run(9, "ci.yml", "failure")], jobs("check"))
    foreign = [run(20, "ci.yml", "success", event="pull_request"), run(21, "ci.yml", "action_required", event="pull_request_target"),
               run(22, "ci.yml", "success") | {"head_repository": {"full_name": "someone/steuermaschine"}}, run(23, "ci.yml", "success", event="workflow_run")]
    sm_tick(world, [*foreign, run(9, "ci.yml", "failure")])
    assert KEY in world.raised and world.cleared == []
    world.answers.append((0, answer([run(30, "publish.yml", "failure", event="pull_request")])))
    assert world.tick() == {}  # Core's watch: no false alarm either


def test_a_green_main_clears_an_alarm_whose_record_was_lost(world):
    world.raised[KEY] = "ALERT from before"
    sm_tick(world, [run(9, "ci.yml", None, status="in_progress") | {"run_attempt": 2}, run(8, "ci.yml", "success")])
    assert KEY in world.raised  # a rerun is under way: main is not proven green
    sm_tick(world, [run(10, "ci.yml", None, status="in_progress"), run(9, "ci.yml", "success")])
    assert world.raised == {}


def test_an_unreadable_tag_list_does_not_hide_a_red_core_main(world):
    world.answers.append((0, answer([run(9, "dev-build.yml", "failure")])))
    world.tag_answers.append((1, ""))
    assert list(world.tick()) == ["release-workflow:dev-build.yml"]


def test_an_empty_setting_turns_the_sm_watch_off_and_clears_its_alarm(world):
    sm_tick(world, [run(9, "ci.yml", "failure")], jobs("check"))
    world.settings["release_watch_sm_workflows"] = []
    assert rw.sm_tick(world.logs.append) == {} and world.raised == {} and len(world.calls) == 2
    assert rw.sm_tick(world.logs.append) == {} and len(world.calls) == 2


def test_the_queue_tick_runs_the_sm_watch_and_survives_its_failure(monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import queue_daemon

    lines: list[str] = []
    monkeypatch.setattr(queue_daemon, "log", lines.append)
    monkeypatch.setattr(rw, "sm_tick", lambda log: log("watched"))
    queue_daemon.record_sm_main()
    monkeypatch.setattr(rw, "sm_tick", lambda log: 1 / 0)
    queue_daemon.record_sm_main()
    assert lines[0] == "watched" and "main failed: ZeroDivisionError" in lines[1]


# ------------------------------------------------------------------ promote.yml: refusing a candidate is its normal answer
JUDGE, MAKE, FINISH = "Judge the proofs of v0.9.101", "Make v0.9.101 Stable", "Bring v0.9.101 to PyPI and its standard app to Latest"
PROMOTION = "release-workflow:promote.yml"


def promotion(rid, title="Promote v0.9.101", conclusion="failure"):
    return run(rid, "promote.yml", conclusion, event="workflow_dispatch") | {"display_title": title}


def failed(*names):
    return 0, json.dumps({"jobs": [{"name": name, "conclusion": "failure"} for name in names]})


def test_a_refused_promotion_and_a_dry_run_are_no_alarm_and_are_read_once(world):
    rows = [promotion(9, "Promote v0.9.101 (dry run)"), promotion(8)]
    world.answers += [(0, answer(rows)), failed(JUDGE), (0, answer([], status=304))]
    assert world.tick() == {} and world.raised == {}
    assert world.tick() == {}
    assert len([call for call in world.calls if "/jobs?" in call[1]]) == 1  # the dry run by its title, the refusal once


@pytest.mark.parametrize("job", [MAKE, FINISH])
def test_a_promotion_that_failed_after_its_proofs_alerts_and_no_later_refusal_hides_it(world, job):
    world.answers += [(0, answer([promotion(8)])), failed(job)]
    assert list(world.tick()) == [PROMOTION]
    world.answers += [(0, answer([promotion(9), promotion(8)])), failed(JUDGE)]
    assert list(world.tick()) == [PROMOTION] and "runs/8" in world.raised[PROMOTION]
    world.answers.append((0, answer([promotion(10, conclusion="success"), promotion(9), promotion(8)])))
    assert world.tick() == {} and world.cleared == [PROMOTION]


def test_a_promotion_that_never_started_alerts(world):
    world.answers += [(0, answer([promotion(8, conclusion="startup_failure")])), failed()]
    assert list(world.tick()) == [PROMOTION]


def test_unreadable_jobs_are_no_verdict_and_are_asked_again(world):
    world.answers += [(0, answer([promotion(8)])), (1, "")]
    assert world.tick() == {} and any("are unreadable; asked again" in line for line in world.logs)
    world.answers += [(0, answer([promotion(8)])), failed(MAKE)]
    assert list(world.tick()) == [PROMOTION]


# ------------------------------------------------------------------ a run at its time limit ends as cancelled (review S8)
WITHOUT = ["moved-clock.yml", "release-page.yml"]


def ended(*machines):
    """The jobs of a cancelled run: the number of the machine each had, None or 0 for none (both occur)."""
    return 0, json.dumps({"jobs": [{"name": f"job {i}", "conclusion": "cancelled" if i == 0 else "skipped", "runner_id": number} for i, number in enumerate(machines)]})


def asked(world):
    return len([call for call in world.calls if "/jobs?" in call[1]])


@pytest.mark.parametrize("workflow", WITHOUT)
def test_a_run_at_its_time_limit_alerts(world, workflow):
    """GitHub says cancelled, and the job that writes the report is skipped with it."""
    name = f"release-workflow:{workflow}"
    rows = [run(9, workflow, "cancelled"), run(8, workflow, "success")]
    world.answers += [(0, answer(rows)), ended(1000202417, None), (0, answer(rows))]
    assert list(world.tick()) == [name] == list(world.tick()) and asked(world) == 1  # read once per run
    assert "ended cancelled at its time limit, or somebody stopped it: https://example.invalid/runs/9" in world.raised[name]
    assert "releases go on, but" in world.raised[name]
    world.answers += [(0, answer([run(10, workflow, "cancelled"), *rows])), ended(7)]
    assert list(world.tick()) == [name] and "or somebody stopped it (2 runs in a row): https://example.invalid/runs/10" in world.raised[name]
    assert world.cleared == [name]  # a newer one: the ack of the older does not cover it
    world.answers.append((0, answer([run(11, workflow, None, status="queued"), run(10, workflow, "cancelled"), *rows])))
    world.tick()
    assert name in world.raised and world.cleared == [name]  # the newer one has not said anything yet
    world.answers.append((0, answer([run(11, workflow, "success"), run(10, workflow, "cancelled"), *rows])))
    assert world.tick() == {} == world.raised


@pytest.mark.parametrize("workflow", WITHOUT)
@pytest.mark.parametrize("status", ["queued", "in_progress", "pending"])
def test_a_cancelled_run_with_a_newer_one_under_way_is_silent(world, workflow, status):
    world.answers += [(0, answer([run(9, workflow, None, status=status), run(8, workflow, "cancelled"), run(7, workflow, "success")])), ended(5)]
    assert world.tick() == {} == world.raised


@pytest.mark.parametrize("machines", [(None, None), (0, None), ()])
def test_a_run_that_waited_and_lost_its_place_is_silent(world, machines):
    """release-page.yml waits in one queue with promote.yml and the release: GitHub keeps only the newest that waits."""
    rows = [run(9, "promote.yml", "success"), run(8, "release-page.yml", "cancelled"), run(7, "release-page.yml", "success")]
    world.answers += [(0, answer(rows)), ended(*machines), (0, answer(rows))]
    assert world.tick() == {} == world.tick() and world.raised == {} and asked(world) == 1
    broken = [run(9, "promote.yml", "success"), run(8, "release-page.yml", "cancelled"), run(6, "release-page.yml", "failure")]
    world.answers.append((0, answer(broken)))
    assert list(world.tick()) == ["release-workflow:release-page.yml"] and "runs/6" in world.raised["release-workflow:release-page.yml"]


def test_a_cancelled_run_whose_jobs_are_unreadable_is_asked_again(world):
    rows = [run(9, "moved-clock.yml", "cancelled"), run(8, "moved-clock.yml", "success")]
    world.answers += [(0, answer(rows)), (1, "")]
    assert world.tick() == {} and "release workflows: the jobs of moved-clock.yml run 9 are unreadable; asked again" in world.logs
    world.answers += [(0, answer(rows)), ended(5)]
    assert list(world.tick()) == ["release-workflow:moved-clock.yml"]


@pytest.mark.parametrize("workflow", [w for w in rw.WORKFLOWS if w not in WITHOUT])
def test_a_cancelled_run_of_every_other_workflow_stays_silent_and_unread(world, workflow):
    world.answers.append((0, answer([run(9, workflow, "cancelled"), run(8, workflow, "success")])))
    assert world.tick() == {} and asked(world) == 0


def test_a_workflow_that_nobody_watches_is_not_read(world):
    world.settings["release_watch_workflows"] = ["publish.yml"]
    world.answers.append((0, answer([run(9, "moved-clock.yml", "cancelled"), promotion(8)])))
    assert world.tick() == {} and asked(world) == 0


def test_cancelled_runs_between_two_failures_do_not_count_among_them(world):
    rows = [run(9, "moved-clock.yml", "failure"), run(8, "moved-clock.yml", "cancelled"), run(7, "moved-clock.yml", "failure"), run(6, "moved-clock.yml", "success")]
    world.answers += [(0, answer(rows)), ended(5)]
    world.tick()
    assert "ended failure (2 runs in a row)" in world.raised["release-workflow:moved-clock.yml"]
