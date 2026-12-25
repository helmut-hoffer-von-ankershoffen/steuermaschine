"""Main's run that GitHub cut off by a job's own time limit: one rerun by the queue itself, then an ALERT; and the ALERT of a
queue that stands still. The recorded run is 51186032485 of 22 December 2026: one job of 69 reached its limit of 15 minutes, no
test had failed, and every PR waited from 23:41 to 01:17 until a person reran it (bead 6pbmb)."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import core_facts, cut_off, hzlib, stall, stall_wake, standstill, unacquired
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

LOG = (Path(__file__).parent / "fixtures" / "queue" / "main-run-51186032485.log").read_text()  # the last 45 lines before the end, as GitHub gave them
RECORDED = json.loads((Path(__file__).parent / "fixtures" / "queue" / "main-run-51186032485.json").read_text())
RUN, SHA, JOB, CELL = 51186032485, "c1dec4b1da22e170473d5545e037386f6363a3a3", 158093183692, "Test (ubuntu-24.04, Python 3.15, integration)"
RERUN = ("run", "rerun", str(RUN), "--failed", "-R", hzlib.CORE)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(qd, "release_active", lambda: "sm release resume 0.9.99rc34 unfinished")  # as that night: main waits for nobody's release
    monkeypatch.setattr(core_facts, "aggregate", lambda: "CI OK")
    w = SimpleNamespace(**copy.deepcopy(RECORDED), sent=[], notes=[], log=LOG, code=0, newer=[], unfinished=[], others=[])

    def ghj(*args, default=None):
        if args[:2] == ("run", "list"):
            if "headBranch,status" in args:
                return w.unfinished if "--workflow" in args else w.others
            row = {"status": w.run["status"], "conclusion": w.run["conclusion"], "databaseId": RUN, "headSha": SHA, "attempt": w.run["run_attempt"],
                   "displayTitle": w.run["display_title"], "event": "push", "workflowName": "CI"}
            return [*w.newer, row]
        path = args[1]
        if "/annotations" in path:
            return w.annotations.get(path.split("/")[-2], default)
        return {"total_count": len(w.jobs), "jobs": w.jobs} if "/jobs" in path else w.run

    def gh(*args):
        if args[0] == "api" and args[-1].endswith("/logs"):
            return (0, w.log) if w.log else (1, "")
        w.sent.append(args)
        return w.code, ""

    monkeypatch.setattr(hzlib, "ghj", ghj)
    monkeypatch.setattr(hzlib, "gh", gh)
    monkeypatch.setattr(hzlib, "note", w.notes.append)
    monkeypatch.setattr(unacquired, "_audit", lambda *a: None)
    monkeypatch.setattr(stall, "push", lambda *a, **k: True)
    w.job = next(job for job in w.jobs if job["id"] == JOB)
    return w


def q():
    return SimpleNamespace(**vars(qd))


def alarms():
    return {key: row for key, row in stall.load().items() if key.startswith(("main-cut-off", "queue-standstill"))}


def test_the_recorded_run_is_rerun_once_by_itself_at_once_also_during_a_release(world):
    unacquired.main_runs(q())
    unacquired.main_runs(q())  # GitHub still shows the old attempt
    assert world.sent == [RERUN] and not alarms()
    assert f"cut off (its limit of 15 min at 2026-12-22T22:41:50Z): {CELL}; requested" in world.notes[0]
    assert "reran attempt 1" in unacquired.why_lines(q())[0] and CELL in unacquired.why_lines(q())[0]


def test_cut_off_again_is_an_alert_with_the_job_its_time_and_the_command_until_main_goes_on(world):
    unacquired.main_runs(q())
    world.run["run_attempt"] = 2
    for _ in range(3):
        unacquired.main_runs(q())
    (key, alarm), = alarms().items()
    assert key == f"main-cut-off:{RUN}" and alarm["cls"] == "ALERT" and world.sent == [RERUN] and len(world.notes) == 2
    for part in (CELL, "its limit of 15 min at 2026-12-22T22:41:50Z", "attempt 2", f"gh run rerun {RUN} --failed -R {hzlib.CORE}"):
        assert part in alarm["text"], part
    assert "cut off again at attempt 2, not rerun" in unacquired.why_lines(q())[0]
    assert stall_wake.stall_keys({key: alarm}, alarm["last"]) == [key]  # it wakes the coordinator, as a red pull request does
    world.run.update(run_attempt=3, status="in_progress", conclusion=None)  # a person reran it
    unacquired.main_runs(q())
    assert not alarms()


def by_a_person(world):
    world.annotations[str(JOB)][0]["message"] = "The run was canceled by @someone."


def for_a_newer_commit(world):
    world.annotations[str(JOB)][0]["message"] = "Canceling since a higher priority waiting request for ci-main exists"


def only_cancelled(world):
    del world.annotations[str(JOB)][0]


def another_job_failed(world):
    next(job for job in world.jobs if job["conclusion"] == "success").update(conclusion="failure", steps=[{"name": "x", "conclusion": "failure"}])


def another_job_cancelled_by_a_person(world):
    other = next(job for job in world.jobs if job["conclusion"] == "success")
    other.update(conclusion="cancelled")
    world.annotations[str(other["id"])] = [{"annotation_level": "failure", "path": ".github", "title": "", "message": "The operation was canceled."}]


def it_did_not_run_that_long(world):
    world.job["started_at"] = "2026-12-22T22:40:00Z"


def a_row_the_workflow_printed(world):
    world.annotations[str(JOB)][0]["path"] = "scripts/x.py"


def unreadable_annotations(world):
    del world.annotations[str(JOB)]


def a_failed_step(world):
    world.job["steps"].append({"name": "x", "conclusion": "failure"})


def of_a_fork(world):
    world.run["head_repository"] = {"full_name": "fork/heinzel"}


def behind_a_newer_run(world):
    world.newer = [{"status": "in_progress", "conclusion": "", "databaseId": RUN + 1, "headSha": "d" * 40, "attempt": 1, "displayTitle": f"CI batch admission {'d' * 40}",
                    "event": "push", "workflowName": "CI"}]


@pytest.mark.parametrize("change", [by_a_person, for_a_newer_commit, only_cancelled, another_job_failed, another_job_cancelled_by_a_person,
                                    it_did_not_run_that_long, a_row_the_workflow_printed, unreadable_annotations, a_failed_step, of_a_fork, behind_a_newer_run])
def test_every_other_end_of_a_run_stays_as_it_is(world, change):
    change(world)
    unacquired.main_runs(q())
    assert world.sent == [] and not alarms() and not world.notes


def progress(old, new):
    assert old in LOG
    return LOG.replace(old, new)


THIRD = "22:40:50.9561154Z ........................................................................ [ 41%]"
SILENCE = "\n".join(line.replace("T22:39:", "T22:36:") for line in LOG.splitlines() if line[11:16] == "22:39" or "##[" in line)  # a test that never returns: five quiet minutes


@pytest.mark.parametrize(("log", "why"), [
    (progress(THIRD, THIRD.replace("....... [", "...F... [")), "shows a failure at 22:40:50"),  # Core runs `-q`: the name comes in a summary that is never printed
    (progress(THIRD, THIRD.replace("....... [", "...E... [")), "shows a failure at 22:40:50"),
    (progress(THIRD, "22:40:50.9561154Z ERROR tests/integration/a_test.py::test_a - fixture"), "ERROR tests/integration/a_test.py"),
    (progress(THIRD, "22:40:50.9561154Z \x1b[31m FAIL \x1b[39m src/web/a.test.ts > b"), "FAIL  src/web/a.test.ts"),
    (progress(THIRD, "22:40:50.9561154Z FAILED tests/unit/a_test.py::test_a - assert 1 == 2"), "FAILED tests/unit/a_test.py"),
    (SILENCE, "it printed nothing in its last 5 min, as when something hangs"), ("", "its log cannot be read"), (LOG[:LOG.index("##[error]")], "does not show the end")])
def test_a_failure_a_hang_or_no_log_is_never_repeated_away_but_an_alert_at_once(world, log, why):
    """Review of fd035b2, B1: green on the second attempt would make main green, and nobody would hear of the race or the hang."""
    world.log = log
    for _ in range(2):
        unacquired.main_runs(q())
    (alarm,) = alarms().values()
    assert world.sent == [] and len(world.notes) == 1 and alarm["cls"] == "ALERT" and why in alarm["text"] and f"not rerun: {CELL}" in alarm["text"], alarm
    assert "cut off at attempt 1" in world.notes[0] and "cut off at attempt 1, not rerun" in unacquired.why_lines(q())[0]


def test_a_rerun_that_cores_focused_jobs_would_refuse_is_an_alert_at_once(world):
    world.jobs.append({**world.job, "id": 7, "name": "Focused tests (python)", "conclusion": "skipped", "steps": []})
    next(job for job in world.jobs if job["name"] == "Changed paths").update(conclusion="cancelled")
    world.annotations[str(next(job["id"] for job in world.jobs if job["name"] == "Changed paths"))] = world.annotations[str(JOB)]
    next(job for job in world.jobs if job["name"] == "Changed paths").update(started_at="2026-12-22T22:00:00Z")
    unacquired.main_runs(q())
    (alarm,) = alarms().values()
    assert world.sent == [] and "Focused tests (python) would refuse a second attempt" in alarm["text"]


@pytest.mark.parametrize(("message", "labels", "found"), [
    ("GitHub Actions has encountered an internal error when running your job.", ["ubuntu-24.04"], True),
    ("The hosted runner lost communication with the server. Anything in your workflow that terminates the runner process", ["ubuntu-24.04"], True),
    ("Process completed with exit code 1.", ["ubuntu-24.04"], False)])
def test_a_fault_of_githubs_machines_counts_too(world, message, labels, found):
    row = {"annotation_level": "failure", "path": ".github", "title": "", "message": message}
    job = {**world.job, "conclusion": "failure", "labels": labels}
    assert bool(cut_off.cut_off(job, [row])) is found and not cut_off.cut_off(job, [row, row]) and not cut_off.cut_off(job, None)


# ----------------------------------------------------------------------------- a Mac that has to stop (bead wrls5)
SIGNAL = "2026-12-22T22:41:50.1000000Z ##[error]The runner has received a shutdown signal. This can happen when the runner service is stopped, or a manually started runner is canceled."


@pytest.fixture
def stopped(world):
    """The recorded run, as GitHub shows one whose runner was told to stop: `failure`, the running step `cancelled`, one row."""
    world.run["conclusion"] = "failure"
    world.job.update(conclusion="failure", labels=["self-hosted", "heinzel-mac-ci"], runner_name="ghr-air-1-20261222-233000")
    del world.annotations[str(JOB)][0]
    assert [row["message"] for row in world.annotations[str(JOB)]] == ["The operation was canceled."]
    assert "cancelled" in [step["conclusion"] for step in world.job["steps"]]
    world.log = progress("\n" + next(line for line in LOG.splitlines() if "##[error]" in line), "\n" + SIGNAL + "\n" + next(line for line in LOG.splitlines() if "##[error]" in line))
    return world


def test_a_job_whose_mac_had_to_stop_is_rerun_once_by_itself(stopped):
    for _ in range(2):
        unacquired.main_runs(q())
    assert stopped.sent == [RERUN] and not alarms()
    assert f"cut off (its machine stopped at 2026-12-22T22:41:50Z): {CELL}; requested" in stopped.notes[0]


def cancelled_by_a_person(world):
    world.job["conclusion"] = "cancelled"


def on_githubs_machine(world):
    world.job["labels"] = ["ubuntu-24.04"]


def with_a_second_row(world):
    world.annotations[str(JOB)].append({**world.annotations[str(JOB)][0], "message": "Process completed with exit code 1."})


def no_step_was_running(world):
    for step in world.job["steps"]:
        step["conclusion"] = "success"


@pytest.mark.parametrize("change", [cancelled_by_a_person, on_githubs_machine, with_a_second_row, no_step_was_running, a_row_the_workflow_printed,
                                    unreadable_annotations, a_failed_step, of_a_fork, another_job_failed])
def test_only_exactly_that_shape_is_a_stopped_mac(stopped, change):
    change(stopped)
    unacquired.main_runs(q())
    assert stopped.sent == [] and not alarms() and not stopped.notes


@pytest.mark.parametrize(("log", "why"), [
    (LOG, "its log does not say that its runner was told to stop"),
    (LOG.replace(THIRD, THIRD.replace("....... [", "...F... [")) + "\n" + SIGNAL, "shows a failure at 22:40:50"), ("", "its log cannot be read")])
def test_a_stopped_mac_never_hides_a_failure(stopped, log, why):
    stopped.log = log
    unacquired.main_runs(q())
    (alarm,) = alarms().values()
    assert stopped.sent == [] and why in alarm["text"] and "look at the machine (sm self runners)" in alarm["text"], alarm


@pytest.mark.parametrize(("text", "minutes"), [("15m0s", 15), ("1h30m0s", 90), ("0h10m30s", 10.5)])
def test_the_limit_is_read_as_github_writes_it(world, text, minutes):
    world.annotations[str(JOB)][0]["message"] = f"The job has exceeded the maximum execution time of {text}"
    world.job["started_at"] = "2026-12-22T20:00:00Z"
    assert cut_off.cut_off(world.job, world.annotations[str(JOB)]).startswith(f"its limit of {minutes:g} min")


# ----------------------------------------------------------------------------- nothing can merge
UNKNOWN = "not armed: main CI evidence is unknown"


def pr(number, detail=UNKNOWN, **fields):
    return {"key": number, "pr": number, "repo": hzlib.CORE, "status": "queued", "detail": detail, **fields}


def look(at, *items):
    qd.save({**qd.load(), "items": list(items)})
    standstill.tick(q(), at)
    return alarms().get("queue-standstill", {}).get("text", "")


def test_a_queue_that_nothing_will_free_is_an_alert_after_15_minutes(world):
    assert not look(1000, pr("1469"), pr("1476")) and not look(1900, pr("1469"), pr("1476"))
    text = look(1960, pr("1469"), pr("1476"))
    assert "nothing merges into Core for 16 min, and no running job will change it: main CI evidence is unknown; waiting: #1469, #1476; look: sm why main" in text
    row = stall.load()["queue-standstill"]
    assert row["cls"] == "ALERT" and stall_wake.stall_keys({"queue-standstill": row}, row["last"]) == ["queue-standstill"]
    assert look(2500, pr("1476", "not armed: main's latest run is not green; only a PR that fixes it is armed"))  # another reason, the same standstill
    world.unfinished = [{"headBranch": "main", "status": "in_progress"}]
    assert not look(2600, pr("1476"))  # a run of main goes: that may change it
    world.unfinished = [{"headBranch": "main", "status": "completed"}]
    world.others = [{"headBranch": "main", "status": "in_progress"}, {"headBranch": "fix/x", "status": "queued"}]  # Docs or the release tail on main: they change nothing here
    assert not look(2700, pr("1476")) and not look(3600, pr("1476")) and look(3601, pr("1476"))  # and the time begins again after it


@pytest.mark.parametrize("items", [[], [pr("1", "auto-merge armed"), pr("2")], [pr("1", "not armed: checks not settled")], [pr("1", status="merged")],
                                   [pr("1", repo=hzlib.SM)], [pr("1", "not armed: main's CI run 5 on main's tip c1dec4b1 has not completed; arming waits for it")]])
def test_a_queue_where_something_goes_on_is_none(world, items):
    assert not look(1000, *items) and not look(9000, *items)


def test_a_freeze_without_a_running_release_counts_and_an_unread_list_decides_nothing(world):
    freeze = pr("5", standstill.FREEZE)
    look(1000, freeze)
    assert "look: sm queue why" in look(2000, freeze)
    world.unfinished = None
    assert look(2100, freeze)  # unread: the alarm stays
    world.unfinished, world.others = [], [{"headBranch": "release/v0.9.99", "status": "queued"}]
    assert not look(2200, freeze)


def test_the_tick_asks_and_a_fault_of_the_alarm_stops_no_merge(world, monkeypatch):
    import inspect

    body = inspect.getsource(qd.tick)
    assert body.index("held_main.tick") < body.index("standstill.tick") < body.index("merge_direct()") and 'log(f"standstill alarm failed' in body
