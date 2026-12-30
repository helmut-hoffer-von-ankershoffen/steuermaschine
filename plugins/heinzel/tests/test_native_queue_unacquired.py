"""Rerun of runs that are red only because jobs were never given a hosted runner: GitHub is scripted at hzlib."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import core_facts, hzlib, unacquired
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd
from steuermaschine_heinzel.native.release_lib.candidate_capacity import NOT_ACQUIRED

SHA = "a" * 40


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HZ_QUEUE_STATE", str(tmp_path / "queue.json"))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(qd, "release_active", lambda: "")


class Hub:
    """One Core run with an aggregate, a passed job and a never-acquired job."""

    def __init__(self, monkeypatch):
        self.sent, self.notes, self.code, self.logs = [], [], 0, {}
        self.repo = hzlib.CORE
        self.run = {"id": 9, "head_sha": SHA, "status": "completed", "conclusion": "failure", "run_attempt": 1}
        self.jobs = [self.job(1, "lost", "cancelled", []), self.job(2, core_facts.aggregate(), "failure", [{"name": "x"}]),
                     self.job(3, "fine", "success", [{"name": "x"}])]
        self.annotations = [{"annotation_level": "failure", "message": NOT_ACQUIRED}, {"annotation_level": "notice", "message": "busy"}]
        self.rows = [{"status": "completed", "conclusion": "failure", "databaseId": 9, "headSha": SHA, "attempt": 1,
                      "displayTitle": "CI macOS main " + SHA, "event": "pull_request"}]
        self.view = {"state": "OPEN", "headRefOid": SHA, "headRefName": "fix/x"}
        monkeypatch.setattr(hzlib, "ghj", self.ghj)
        monkeypatch.setattr(hzlib, "gh", self.gh)
        monkeypatch.setattr(hzlib, "note", self.notes.append)

    def job(self, number, name, conclusion, steps):
        return {"id": number, "name": name, "status": "completed", "conclusion": conclusion, "steps": steps, "head_sha": SHA,
                "check_run_url": f"https://api.github.com/repos/{self.repo}/check-runs/{number}"}

    def ghj(self, *args, default=None):
        if args[:2] == ("run", "list"):
            return self.rows if args[args.index("-R") + 1] == self.repo else []
        if args[:2] == ("pr", "view"):
            return self.view
        path = args[1]
        if "/annotations" in path:
            return default if self.annotations is None else self.annotations
        if "/jobs" in path:
            return default if self.jobs is None else {"total_count": len(self.jobs), "jobs": self.jobs}
        return default if self.run is None else self.run

    def gh(self, *args):
        if args[0] == "api":
            number = int(args[2].split("/")[-2])
            return (0, self.logs[number]) if number in self.logs else (1, "")
        assert args[:2] in (("run", "rerun"), ("run", "cancel"))
        recorded = json.loads(qd.state_path().read_text())[unacquired.STATE][args[2]]
        if args[1] == "rerun":
            assert self.run["run_attempt"] in recorded["attempts"]  # recorded before the request is sent
        else:
            assert recorded["stale"]["jobs"]
        self.sent.append(args)
        return self.code, ""


@pytest.fixture
def hub(monkeypatch):
    return Hub(monkeypatch)


def q():
    return SimpleNamespace(**vars(qd))


def item(**kw):
    return {"key": "5", "repo": hzlib.CORE, "pr": "5", "status": "queued", "guarded_head": SHA} | kw


def test_main_run_is_rerun_once_per_attempt_and_twice_per_run(hub):
    unacquired.tick(q())
    assert hub.sent == [("run", "rerun", "9", "--failed", "-R", hzlib.CORE)]
    assert len(hub.notes) == 1 and "1/2" in hub.notes[0] and "never acquired: lost" in hub.notes[0]
    unacquired.tick(q())
    assert len(hub.sent) == 1
    for attempt in (2, 3, 4):
        hub.run["run_attempt"] = attempt
        unacquired.tick(q())
    assert len(hub.sent) == 2 and qd.load()[unacquired.STATE]["9"]["attempts"] == [1, 2]


def test_an_uncertain_outcome_is_not_sent_again(hub):
    hub.code = 124
    unacquired.tick(q())
    unacquired.tick(q())
    assert len(hub.sent) == 1 and "uncertain" in hub.notes[0]


def other_failure(hub):
    hub.jobs.append(hub.job(4, "tests", "failure", [{"name": "pytest"}]))


def executed_step(hub):
    hub.jobs[0]["steps"] = [{"name": "checkout"}]


def no_steps_key(hub):
    del hub.jobs[0]["steps"]


def timed_out(hub):
    hub.jobs[0]["conclusion"] = "timed_out"


def only_aggregate(hub):
    del hub.jobs[0]


def other_annotation(hub):
    hub.annotations.append({"annotation_level": "failure", "message": "Process completed with exit code 1."})


def no_annotation(hub):
    hub.annotations = []


def unreadable_annotations(hub):
    hub.annotations = None


def unreadable_jobs(hub):
    hub.jobs = None


def unreadable_run(hub):
    hub.run = None


def other_head(hub):
    hub.run["head_sha"] = "b" * 40


def running(hub):
    hub.run["status"] = "in_progress"


@pytest.mark.parametrize("change", [other_failure, executed_step, no_steps_key, timed_out, only_aggregate, other_annotation,
                                    no_annotation, unreadable_annotations, unreadable_jobs, unreadable_run, other_head, running])
def test_refusals_send_and_record_nothing(hub, change):
    change(hub)
    qd.save({"items": [item()]})
    unacquired.tick(q())
    assert hub.sent == [] and unacquired.STATE not in qd.load()


def test_main_is_left_alone_during_a_release_behind_a_newer_run_or_with_an_unreadable_list(hub, monkeypatch):
    unacquired.main_runs(SimpleNamespace(**vars(qd) | {"release_active": lambda: "merge freeze is on"}))
    newer = hub.rows[0] | {"status": "in_progress", "conclusion": "", "databaseId": 10}
    hub.rows = [newer, hub.rows[0]]
    unacquired.main_runs(q())
    hub.rows = None
    unacquired.main_runs(q())
    assert hub.sent == []


def test_queued_pr_run_is_rerun_and_the_pr_waits(hub, monkeypatch):
    qd.save({"items": [item(), item(key="6", status="merged")]})
    hub.rows[0]["displayTitle"] = "fix: x"
    monkeypatch.setattr(unacquired, "main_runs", lambda q: None)
    unacquired.tick(q())
    assert len(hub.sent) == 1 and "#5 run 9" in hub.notes[0]
    own = {"name": "ci", "detailsUrl": f"https://github.com/{hzlib.CORE}/actions/runs/9/job/2"}
    assert unacquired.holds(q(), item(), [own, {"name": core_facts.api_checks()[0]}])
    assert not unacquired.holds(q(), item(), [own, {"name": "title", "detailsUrl": "/runs/11/job/1"}])
    hub.run["status"] = hub.rows[0]["status"] = "queued"
    hub.rows[0]["conclusion"] = ""
    assert unacquired.holds(q(), item(), [own]) and len(hub.sent) == 1


@pytest.mark.parametrize("view", [None, {"state": "CLOSED"}, {"state": "OPEN", "headRefOid": "b" * 40, "headRefName": "fix/x"},
                                  {"state": "OPEN", "headRefOid": SHA, "headRefName": "release/v1.0.0"}])
def test_pr_refusals(hub, view):
    hub.view = view
    qd.save({"items": []})
    assert unacquired.pr_run(q(), item()) == 0 and hub.sent == []


def test_other_repositories_missing_runs_and_errors_keep_the_ordinary_verdict(hub, monkeypatch):
    assert unacquired.pr_run(q(), item(repo=hzlib.PLUGINS)) == 0
    hub.rows = []
    assert not unacquired.holds(q(), item(), [])
    hub.rows = None
    assert unacquired.pr_run(q(), item()) == 0
    monkeypatch.setattr(unacquired, "pr_run", lambda *a: 1 / 0)
    monkeypatch.setattr(unacquired, "main_runs", lambda *a: 1 / 0)
    qd.save({"items": [item()]})
    assert not unacquired.holds(q(), item(), [])
    unacquired.tick(q())
    assert hub.sent == []


def test_assess_waits_instead_of_needs_work_while_the_rerun_is_under_way(hub, monkeypatch):
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: {"review"})
    check = {"name": core_facts.aggregate(), "status": "COMPLETED", "conclusion": "FAILURE",
             "detailsUrl": f"https://github.com/{hzlib.CORE}/actions/runs/9/job/2"}
    hub.view |= {"mergeStateStatus": "BLOCKED", "statusCheckRollup": [check]}
    qd.save({"items": [item()]})
    merge = SimpleNamespace(settled=lambda rollup: True, FAILED={"FAILURE"})
    assert qd.assess(item(), merge) == "wait" and len(hub.sent) == 1
    assert qd.load()["items"][0]["status"] == "queued"


def stamped(*lines):
    return "\n".join(f"2026-01-01T00:00:00.0000000Z {line}" for line in lines)


EXIT = "##[error]Process completed with exit code 2."
DOWNLOAD = "✗ pnpm 12.15.0: download failed (HTTP Error 403; last HTTP endpoint=example.org/pnpm.tar.gz; attempts=6)"
FETCH = stamped("##[group]Run make test-browser-deps", DOWNLOAD, "make: *** [deps] Error 1", EXIT)
FLOOR = stamped("##[error]Coverage floor FAILED (not met): the Coverage job ended with failure before it measured a total",
                "##[error]Process completed with exit code 1.")


def setup_run(hub, **logs):
    hub.jobs = [hub.job(1, "e2e", "failure", [{"name": "deps"}]), hub.job(2, core_facts.aggregate(), "failure", [{"name": "x"}]),
                hub.job(3, "floor", "failure", [{"name": "judge"}])]
    hub.annotations = [{"annotation_level": "failure", "message": "Process completed with exit code 2."}]
    hub.logs = {1: FETCH, 3: FLOOR} | {int(key[1:]): value for key, value in logs.items()}
    hub.rows[0]["displayTitle"] = "fix: x"


def test_a_download_failure_in_setup_reruns_a_queued_prs_run_twice_at_most(hub):
    setup_run(hub)
    for attempt in (1, 2, 3):
        hub.run["run_attempt"] = attempt
        unacquired.pr_run(q(), item())
    assert len(hub.sent) == 2 and "download failed in setup: e2e; derived: floor" in hub.notes[0]


@pytest.mark.parametrize("log", [
    stamped("FAILED tests/a_test.py::test_a - AssertionError", EXIT),
    stamped("===== test session starts =====", DOWNLOAD, EXIT),
    stamped(DOWNLOAD.replace("403", "404"), EXIT),
    stamped(DOWNLOAD, "1", "2", "3", "4", "5", EXIT),
    stamped(DOWNLOAD, "##[error]something else", EXIT),
    stamped(DOWNLOAD, "##[error]The operation was canceled."),
    "",
])
def test_anything_but_a_bare_setup_download_failure_is_not_rerun(hub, log):
    setup_run(hub, j1=log)
    assert unacquired.pr_run(q(), item()) == 0 and hub.sent == []


def test_setup_reruns_need_every_job_and_never_touch_main_or_a_release_or_focused_job(hub):
    setup_run(hub, j3=stamped("FAILED tests/a_test.py::test_a", EXIT))  # a real failure beside the download
    assert unacquired.pr_run(q(), item()) == 0
    setup_run(hub, j1=FLOOR)  # only derived verdicts: nothing infrastructural is shown
    assert unacquired.pr_run(q(), item()) == 0
    setup_run(hub)
    hub.jobs[0]["name"] = "Focused tests (python)"
    assert unacquired.pr_run(q(), item()) == 0
    setup_run(hub)
    unacquired.main_runs(q())
    hub.view["headRefName"] = "release/v1.0.0"
    assert unacquired.pr_run(q(), item()) == 0 and hub.sent == []


SLOW = stamped("!!!!!!! xdist.dsession.Interrupted: session-timeout: 660.0 sec exceeded !!!!!!!!", "15967 passed, 1 skipped in 682.16s (0:11:22)",
               "✗ tests 692.6s", "##[warning]tests took 693s, over 85% of its 660s cap", "make: *** [test-parallel] Error 2", EXIT)
SECOND = SLOW.replace("660", "420").replace("✗ tests", "✗ integration-2")
SERIAL = SLOW.replace("xdist.dsession.Interrupted: ", "").replace("660", "570").replace("✗ tests", "✗ macos")  # one test after another
RED_STEP = {"name": "units", "conclusion": "failure"}


def slow_run(hub, log=SLOW, steps=(RED_STEP,), conclusion="failure"):
    setup_run(hub, j1=log)
    hub.jobs = [hub.job(1, "macOS tests", conclusion, [{"name": "setup", "conclusion": "success"}, *steps]), hub.jobs[1]]


def test_a_job_out_of_time_without_a_failing_test_is_repeated_once_and_does_not_alarm(hub, monkeypatch):
    slow_run(hub, SLOW + "\n" + SECOND + "\n" + SERIAL, [RED_STEP, RED_STEP | {"name": "integration"}, RED_STEP | {"name": "macos"}])
    own = {"name": "macOS tests", "detailsUrl": f"https://github.com/{hzlib.CORE}/actions/runs/9/job/1"}
    assert unacquired.holds(q(), item(), [own])  # neither `needs work` nor the alarm `queue-red`
    assert "too slow (its tests ran past 660, 420, 570 s, none had failed): macOS tests" in hub.notes[0]
    monkeypatch.setattr(unacquired.time, "time", lambda: 9e9)  # the second attempt ends the same way
    hub.run["run_attempt"] = 2
    assert not unacquired.holds(q(), item(), [own]) and len(hub.sent) == 1


@pytest.mark.parametrize("log", [
    SLOW.replace("15967 passed", "1 failed, 15967 passed"),
    SLOW.replace("1 skipped", "1 skipped, 2 errors"),
    stamped("TEST failure tests/unit/a_test.py::test_a phase=call seconds=15.0") + "\n" + SLOW,
    stamped("E2E failure tests/e2e/a_test.py::test_a phase=call seconds=15.0") + "\n" + SLOW,
    stamped("  FAILED tests/unit/a_test.py::test_a - AssertionError") + "\n" + SLOW,
    stamped("✗ web-tests 12.0s") + "\n" + SLOW,  # another command of the same step
    SLOW + "\n" + SECOND,  # two sessions, one failed step: something is not understood
    stamped("✗ tests 720.0s (timed out after 720s)", EXIT),  # a step that hung and was ended from outside
])
def test_a_job_out_of_time_beside_any_other_sign_stays_red(hub, log):
    slow_run(hub, log)
    assert unacquired.pr_run(q(), item()) == 0 and hub.sent == []


def test_a_slow_job_needs_its_own_red_steps_and_is_never_a_release_or_main(hub):
    slow_run(hub, steps=[RED_STEP, RED_STEP | {"name": "upload"}])
    assert unacquired.pr_run(q(), item()) == 0
    slow_run(hub, conclusion="timed_out")
    assert unacquired.pr_run(q(), item()) == 0
    slow_run(hub)
    unacquired.main_runs(q())
    hub.view["headRefName"] = "release/v1.0.0"
    assert unacquired.pr_run(q(), item()) == 0 and hub.sent == []


def test_a_failed_check_of_a_still_running_run_waits_for_its_logs(hub):
    hub.rows[0].update(status="in_progress", conclusion="")
    own = {"name": "e2e", "detailsUrl": f"https://github.com/{hzlib.CORE}/actions/runs/9/job/1"}
    assert unacquired.holds(q(), item(), [own])
    assert not unacquired.holds(q(), item(), [own | {"detailsUrl": "/runs/11/job/1"}]) and hub.sent == []


# --- a job queued for hours, steuermaschine's own CI, the audit log and `sm queue why` (owner 2026-12-09) -------------
HOURS_AGO = "2026-12-09T08:00:00Z"
NOW = datetime.fromisoformat("2026-12-09T11:00:00Z").timestamp()


@pytest.fixture
def audit(tmp_path, monkeypatch):
    path = tmp_path / "overrides.jsonl"
    monkeypatch.setattr(unacquired.overrides, "log_path", lambda: path)
    monkeypatch.setattr(unacquired.time, "time", lambda: NOW)
    return path


def stuck(hub, created=HOURS_AGO, other="completed"):
    """Run 9 still running: one job waits for a runner since CREATED, the others are in state OTHER."""
    hub.run.update(status="in_progress", conclusion=None)
    hub.rows[0].update(status="in_progress", conclusion="", createdAt=created)
    hub.jobs = [hub.job(1, "macos", None, []) | {"status": "queued", "created_at": created, "runner_name": ""},
                hub.job(3, "fine", "success", [{"name": "x"}]) | {"status": other}]


def test_a_main_job_queued_past_the_limit_is_cancelled_once_then_its_run_is_rerun(hub, audit):
    stuck(hub)
    unacquired.tick(q())
    unacquired.tick(q())
    assert hub.sent == [("run", "cancel", "9", "-R", hzlib.CORE)]
    assert "infra-cancel: main run 9" in hub.notes[0] and "macos" in hub.notes[0]
    hub.run.update(status="completed", conclusion="cancelled")
    hub.rows[0].update(status="completed", conclusion="cancelled")
    hub.jobs = [hub.job(1, "macos", "cancelled", []), hub.job(2, core_facts.aggregate(), "failure", [{"name": "x"}]),
                hub.job(3, "fine", "success", [{"name": "x"}])]
    hub.annotations = [{"annotation_level": "failure", "message": "The run was canceled by @someone."}]
    unacquired.tick(q())
    assert hub.sent[1] == ("run", "rerun", "9", "--failed", "-R", hzlib.CORE)
    assert "queued past the limit: macos" in hub.notes[1]
    lines = [json.loads(line) for line in audit.read_text().splitlines()]
    assert [row["gate"] for row in lines] == ["infra-rerun", "infra-rerun"] and lines[1]["identities"]["run"] == 9
    shown = unacquired.why_lines(q(), now=NOW)
    assert len(shown) == 1 and "cancelled after a queue wait (macos); reran attempt 1" in shown[0] and "no rerun by hand" in shown[0]
    assert unacquired.why_lines(q(), now=NOW + 2 * 86400) == []


def cancelled_beside_real_failures(hub):
    """Core's run 52708840043: cancelled for want of a runner while the unit tests and the scan had failed by themselves."""
    stuck(hub)
    unacquired.tick(q())
    assert hub.sent.pop() == ("run", "cancel", "9", "-R", hub.repo)
    hub.run.update(status="completed", conclusion="failure")
    hub.rows[0].update(status="completed", conclusion="failure")
    hub.jobs = [hub.job(1, "macos", "cancelled", []), hub.job(4, "unit", "failure", [{"name": "pytest"}]),
                hub.job(5, "scan", "failure", [{"name": "scan"}]), hub.job(3, "fine", "success", [{"name": "x"}])]
    hub.annotations = [{"annotation_level": "failure", "message": "Process completed with exit code 1."}]


def test_a_run_cancelled_here_is_rerun_beside_real_failures_and_only_that_attempt(hub, audit):
    cancelled_beside_real_failures(hub)
    unacquired.tick(q())
    unacquired.tick(q())
    assert hub.sent == [("run", "rerun", "9", "--failed", "-R", hzlib.CORE)]
    assert "queued past the limit: macos; failed by itself: unit, scan; requested" in hub.notes[1]
    hub.run["run_attempt"] = hub.rows[0]["attempt"] = 2
    unacquired.tick(q())  # still red, cancelled again by somebody else or failed again: nobody's queue wait any more
    hub.jobs[0].update(conclusion="failure", steps=[{"name": "pytest"}])
    unacquired.tick(q())
    assert len(hub.sent) == 1 and qd.load()[unacquired.STATE]["9"]["attempts"] == [1]


def test_a_queued_pr_waits_while_its_run_cancelled_here_is_rerun_beside_a_real_failure(hub, audit):
    hub.rows[0]["event"] = "pull_request"
    cancelled_beside_real_failures(hub)
    red = [{"name": "scan", "detailsUrl": f"https://github.com/{hzlib.CORE}/actions/runs/9/job/5"}]
    assert unacquired.holds(q(), item(), red) and hub.sent == [("run", "rerun", "9", "--failed", "-R", hzlib.CORE)]
    hub.run["run_attempt"] = 2
    assert not unacquired.holds(q(), item(), red) and len(hub.sent) == 1


def test_real_failures_without_the_cancelled_job_are_not_rerun(hub, audit):
    cancelled_beside_real_failures(hub)
    hub.jobs[0].update(conclusion="failure", steps=[{"name": "pytest"}])  # a runner took it before the cancel arrived
    unacquired.tick(q())
    assert hub.sent == []


@pytest.mark.parametrize("created, other", [("2026-12-09T10:30:00Z", "completed"), (HOURS_AGO, "in_progress"), ("", "completed")])
def test_a_young_queue_wait_or_a_job_still_running_cancels_nothing(hub, audit, created, other):
    stuck(hub, created, other)
    unacquired.tick(q())
    assert hub.sent == [] and not audit.exists()


def test_no_cancel_on_main_during_a_release_and_none_of_a_release_pr(hub, audit):
    stuck(hub)
    unacquired.main_runs(SimpleNamespace(**vars(qd) | {"release_active": lambda: "merge freeze is on"}))
    hub.view["headRefName"] = "release/v1.0.0"
    hub.rows[0]["event"] = "pull_request"
    assert unacquired.pr_run(q(), item()) == 0 and hub.sent == []


def test_a_queued_prs_stuck_run_is_cancelled(hub, audit, monkeypatch):
    stuck(hub)
    hub.rows[0]["event"] = "pull_request"
    monkeypatch.setattr(unacquired, "main_runs", lambda *a: None)
    qd.save({"items": [item()]})
    unacquired.tick(q())
    assert hub.sent == [("run", "cancel", "9", "-R", hzlib.CORE)] and "#5 run 9" in hub.notes[0]


def sm_run(hub, monkeypatch, check_started="2026-12-09T09:10:00Z"):
    """steuermaschine's main run 9: the macOS test never acquired, `check` (required) red only because of it."""
    hub.repo = hzlib.SM
    monkeypatch.setattr(hzlib, "required_checks", lambda repo: frozenset({"check"}) if repo == hzlib.SM else None)
    hub.rows[0]["event"] = "push"
    hub.jobs = [hub.job(1, "Test (macos-15)", "cancelled", []) | {"completed_at": "2026-12-09T09:07:48Z"},
                hub.job(2, "check", "failure", [{"name": "x"}]) | {"started_at": check_started},
                hub.job(3, "Integration checks", "success", [{"name": "x"}])]


def test_steuermaschine_main_is_rerun_when_its_check_only_repeats_a_never_acquired_job(hub, audit, monkeypatch):
    sm_run(hub, monkeypatch)
    unacquired.tick(q())
    assert hub.sent == [("run", "rerun", "9", "--failed", "-R", hzlib.SM)]
    assert "steuermaschine main run 9" in hub.notes[0] and "never acquired: Test (macos-15)" in hub.notes[0]


def test_steuermaschine_required_job_that_ran_beside_it_is_a_real_failure(hub, audit, monkeypatch):
    sm_run(hub, monkeypatch, check_started="2026-12-09T08:50:00Z")  # started before the lost job ended: not the aggregate
    unacquired.tick(q())
    assert hub.sent == []


def test_steuermaschines_run_cancelled_here_is_rerun_beside_a_real_failure_without_naming_the_aggregate(hub, audit, monkeypatch):
    sm_run(hub, monkeypatch)
    hub.annotations = []
    hub.jobs.append(hub.job(4, "Types", "failure", [{"name": "mypy"}]) | {"started_at": "2026-12-09T08:50:00Z"})
    unacquired.tick(q())
    assert hub.sent == []  # nothing of it was cancelled here
    qd.update(**{unacquired.STATE: {"9": {"attempts": [], "at": 0, "stale": {"at": 1, "jobs": ["Test (macos-15)"], "attempt": 1}}}})
    unacquired.tick(q())
    assert len(hub.sent) == 1 and "queued past the limit: Test (macos-15); failed by itself: Types; requested" in hub.notes[0]
