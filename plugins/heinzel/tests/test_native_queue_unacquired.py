"""Rerun of runs that are red only because jobs were never given a hosted runner: GitHub is scripted at hzlib."""

import json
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
                "check_run_url": f"https://api.github.com/repos/{hzlib.CORE}/check-runs/{number}"}

    def ghj(self, *args, default=None):
        if args[:2] == ("run", "list"):
            return self.rows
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
        assert args[:2] == ("run", "rerun")
        recorded = json.loads(qd.state_path().read_text())[unacquired.STATE][args[2]]["attempts"]
        assert self.run["run_attempt"] in recorded  # recorded before the request is sent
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


def test_a_failed_check_of_a_still_running_run_waits_for_its_logs(hub):
    hub.rows[0].update(status="in_progress", conclusion="")
    own = {"name": "e2e", "detailsUrl": f"https://github.com/{hzlib.CORE}/actions/runs/9/job/1"}
    assert unacquired.holds(q(), item(), [own])
    assert not unacquired.holds(q(), item(), [own | {"detailsUrl": "/runs/11/job/1"}]) and hub.sent == []
