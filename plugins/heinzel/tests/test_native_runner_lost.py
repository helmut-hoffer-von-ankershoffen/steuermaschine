"""runner-lost (bead iu93k): the classifier, `sm ci why`/`faillog`, the queue's once-per-run rerun of main, `sm ci one
rerun` on main without --force, and the release driver's STOPPED line. Fixture: the real jobs and annotations of Core's
main macOS lane run 49948437394 attempt 1 (fixtures/ci/runner-lost-49948437394.json). No test reads the network."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import ci_read
from steuermaschine_heinzel.native.queue_lib import core_facts, hzlib, runner_lost, unacquired
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "ci" / "runner-lost-49948437394.json").read_text())
CORE = "helmut-hoffer-von-ankershoffen/heinzel"
RUN = 49948437394
SUPERVISED, TESTS, AGGREGATE, GREEN = 153954714924, 153954715165, 153965415873, 153954714903
LOST_AT = "2026-12-17T01:34:58Z"


def jobs() -> list[dict]:
    return copy.deepcopy(FIXTURE["jobs"])


def by_id(rows: list[dict], number: int) -> dict:
    return next(job for job in rows if job["id"] == number)


def annotations() -> list[dict]:
    return copy.deepcopy(FIXTURE["annotations"])


def reader(rows=None, notes=None, fail=False):
    """A REST reader over the fixture: the attempt's jobs, each job, and the annotations (NOTES replaces them)."""
    rows = jobs() if rows is None else rows

    def read(path):
        if fail:
            raise RuntimeError("HTTP 502")
        if path.endswith("/annotations?per_page=100"):
            return annotations() if notes is None else notes
        if "/attempts/" in path:
            return {"total_count": len(rows), "jobs": rows}
        if "/actions/jobs/" in path:
            return by_id(rows, int(path.rsplit("/", 1)[1]))
        return None
    return read


# ------------------------------------------------------------------ the classifier
def test_the_real_run_is_runner_lost_with_runner_and_time():
    found = runner_lost.run_lost(jobs(), CORE, reader(), "CI OK")
    assert found == {"macOS supervised and web end-to-end": f"runner ghr-air-1-20261217-020919 lost at {LOST_AT}",
                     "macOS tests": f"runner ghr-air-2-20261217-021240 lost at {LOST_AT}"}
    assert runner_lost.summary(found).startswith("runner-lost: macOS supervised and web end-to-end (runner ghr-air-1")


def test_the_aggregate_is_not_aside_by_itself():
    assert runner_lost.run_lost(jobs(), CORE, reader()) == {}  # CI OK failed too and is no lost runner


@pytest.mark.parametrize("change", [
    pytest.param(lambda j: j.update(labels=["ubuntu-24.04"]), id="hosted-runner"),
    pytest.param(lambda j: j.update(labels=["self-hosted"], runner_name=""), id="no-runner-name"),
    pytest.param(lambda j: j["steps"][7].update(conclusion="failure"), id="a-failed-step"),
    pytest.param(lambda j: j.update(conclusion="cancelled"), id="cancelled-not-failed"),
    pytest.param(lambda j: j.update(status="in_progress"), id="unfinished"),
    pytest.param(lambda j: j.pop("steps"), id="steps-unreadable"),
    pytest.param(lambda j: j.update(check_run_url="https://api.github.com/repos/other/repo/check-runs/1"), id="annotations-unbound"),
])
def test_a_job_is_never_runner_lost_when_one_fact_is_missing(change):
    job = by_id(jobs(), SUPERVISED)
    assert runner_lost.job_lost(job, CORE, reader())
    change(job)
    assert runner_lost.job_lost(job, CORE, reader()) == ""


@pytest.mark.parametrize("notes", [
    pytest.param(None, id="unreadable"),
    pytest.param([], id="none"),
    pytest.param([{"annotation_level": "warning", "message": runner_lost.MESSAGE}], id="only-a-warning"),
    pytest.param([*FIXTURE["annotations"], {"annotation_level": "failure", "message": "Process completed with exit code 1."}], id="mixed"),
    pytest.param([{"annotation_level": "failure", "message": "The runner has received a shutdown signal."}], id="other-message"),
    pytest.param([{**FIXTURE["annotations"][0], "message": runner_lost.MESSAGE}], id="only-the-first-sentence"),
    pytest.param([{**FIXTURE["annotations"][0], "message": FIXTURE["annotations"][0]["message"] + " echo"}], id="longer-text"),
    pytest.param([{**FIXTURE["annotations"][0], "path": "tests/x.py"}], id="other-path"),
    pytest.param([{**FIXTURE["annotations"][0], "start_line": 7}], id="other-line"),
    pytest.param([{**FIXTURE["annotations"][0], "title": "echo"}], id="a-title"),
])
def test_annotations_that_do_not_prove_it_fail_closed(notes):
    job = by_id(jobs(), TESTS)
    read = reader()
    assert runner_lost.lost(job, notes) == ""
    assert runner_lost.job_lost(job, CORE, lambda path: notes if path.endswith("annotations?per_page=100") else read(path)) == ""


def test_the_real_row_is_exactly_what_github_writes():
    assert runner_lost.github_row(FIXTURE["annotations"][0]) and FIXTURE["annotations"][0]["message"] == runner_lost.TEXT


def test_an_unbounded_annotation_list_is_unreadable_even_when_every_row_is_real():
    job = by_id(jobs(), TESTS)
    read = reader()
    many = annotations() * 100
    assert runner_lost.lost(job, many)  # the rows themselves would prove it
    assert runner_lost.read_annotations(job, CORE, lambda path: many) is None
    assert runner_lost.job_lost(job, CORE, lambda path: many if path.endswith("annotations?per_page=100") else read(path)) == ""
    assert runner_lost.read_annotations(job, CORE, lambda path: annotations() * 99) is not None


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out", "action_required", None])
def test_a_job_that_did_not_pass_beside_a_lost_runner_fails_closed(conclusion):
    rows = jobs()
    rows.append({**by_id(rows, GREEN), "id": 8, "name": "macOS smoke", "conclusion": conclusion, "steps": []})
    assert runner_lost.run_lost(rows, CORE, reader(rows), "CI OK") == {}
    rows[-1]["conclusion"] = "skipped"
    assert set(runner_lost.run_lost(rows, CORE, reader(rows), "CI OK")) == {"macOS tests", "macOS supervised and web end-to-end"}


def test_an_unreadable_api_and_a_real_failure_beside_it_fail_closed():
    assert runner_lost.job_lost(by_id(jobs(), TESTS), CORE, reader(fail=True)) == ""
    rows = jobs()
    rows.append({**by_id(rows, GREEN), "id": 7, "name": "Lint", "conclusion": "failure",
                 "steps": [{"name": "ruff", "status": "completed", "conclusion": "failure"}]})
    assert runner_lost.run_lost(rows, CORE, reader(rows), "CI OK") == {}
    assert runner_lost.attempt_jobs(CORE, RUN, 1, reader(fail=True)) is None
    assert runner_lost.attempt_jobs(CORE, RUN, 1, lambda path: {"total_count": 46, "jobs": jobs()}) is None  # incomplete


# ------------------------------------------------------------------ sm ci why / sm ci faillog
def gh_job(job: dict) -> dict:
    """The job as `gh run view --json jobs` shows it."""
    return {"databaseId": job["id"], "name": job["name"], "status": job["status"], "conclusion": job["conclusion"],
            "steps": [{"name": s["name"], "conclusion": s["conclusion"], "number": s["number"]} for s in job["steps"]]}


def fake_for(notes=None) -> FakeGh:
    rows = jobs()
    fake = FakeGh().on(f"run view {RUN} -R {CORE} --json", {"status": "completed", "conclusion": "failure", "workflowName": "CI", "attempt": 1,
                                                          "headSha": rows[0]["head_sha"], "jobs": [gh_job(j) for j in rows]})
    fake.on("--log-failed", "")  # GitHub has no log of a job whose runner was lost
    for job in rows:
        fake.on(f"api repos/{CORE}/actions/jobs/{job['id']}", job)
        fake.on(f"api repos/{CORE}/check-runs/{job['id']}/annotations", annotations() if notes is None else notes)
    return fake


def runtime(tmp_path, fake):
    from test_native_ci_read import runtime_for

    return runtime_for(tmp_path, fake)


def test_why_names_runner_lost_with_each_runner_and_never_writes(tmp_path):
    fake = fake_for()
    out = invoke(runtime(tmp_path, fake), ["ci", "why", str(RUN)])
    assert out.exit_code == 0, out
    lines = out.stdout.splitlines()
    assert lines[0].startswith(f"CAUSE    run {RUN}: every failed job lost its self-hosted runner (runner-lost) -> ")
    assert "  runner-lost macOS tests (runner ghr-air-2-20261217-021240 lost at 2026-12-17 01:34 UTC)" in lines  # stamps as rendered
    assert any(line.startswith("  runner-lost macOS supervised and web end-to-end (runner ghr-air-1") for line in lines)
    assert lines[-1] == f"TRAP     {ci_read.TRAPS['runner_lost']}" and "sm queue why" in lines[-2]
    assert not fake.writes()


@pytest.mark.parametrize("notes", [404, [], [{"annotation_level": "failure", "message": "Process completed with exit code 1."}]])
def test_why_stays_unknown_without_the_annotation(tmp_path, notes):
    out = invoke(runtime(tmp_path, fake_for(notes)), ["ci", "why", str(RUN)])
    assert "cause not identified" in out.stdout.splitlines()[0] and "runner-lost" not in out.stdout
    assert out.stdout.splitlines()[-1] == f"TRAP     {ci_read.TRAPS['unknown']}"


def test_why_never_takes_another_job_answer_for_the_job(tmp_path):
    fake = fake_for()
    other = {**by_id(jobs(), TESTS), "id": 1, "check_run_url": f"https://api.github.com/repos/{CORE}/check-runs/1"}
    fake.on(f"api repos/{CORE}/actions/jobs/{TESTS}", other).on(f"api repos/{CORE}/check-runs/1/annotations", annotations())
    out = invoke(runtime(tmp_path, fake), ["ci", "why", str(RUN)])
    assert "  UNKNOWN   macOS tests" in out.stdout.splitlines() and "every failed job lost" not in out.stdout


def test_a_job_with_a_failing_test_in_its_log_stays_a_test_failure(tmp_path):
    log = "macOS tests\tUNKNOWN STEP\tFAILED tests/unit/test_x.py::test_y - AssertionError\n"
    out = invoke(runtime(tmp_path, fake_for().on("--log-failed", log)), ["ci", "why", str(RUN)])
    assert "  TEST      macOS tests" in out.stdout.splitlines() and "every failed job lost" not in out.stdout


def test_faillog_names_the_lost_runners_even_without_a_log(tmp_path):
    fake = fake_for().on("--log-failed", 404)
    out = invoke(runtime(tmp_path, fake), ["ci", "faillog", str(RUN)])
    assert f"RUNNER-LOST  macOS tests: runner ghr-air-2-20261217-021240 lost at {LOST_AT} (GitHub: {runner_lost.MESSAGE})" in out.stdout
    assert "UNKNOWN  " in out.stdout


def test_why_names_a_job_whose_mac_had_to_stop(tmp_path):
    row = {"annotation_level": "failure", "message": "The operation was canceled.", "path": ".github", "start_line": 887, "title": ""}
    out = invoke(runtime(tmp_path, fake_for([row])), ["ci", "why", str(RUN)])
    assert f"run {RUN}: every failed job was ended from outside -> " in out.stdout.splitlines()[0]
    assert any(line.startswith("  cut off   macOS tests (its machine stopped at 2026-12-17") for line in out.stdout.splitlines())
    assert out.stdout.splitlines()[-1] == f"TRAP     {ci_read.TRAPS['cut_off']}"
    out = invoke(runtime(tmp_path, fake_for([row]).on("--log-failed", 404)), ["ci", "faillog", str(RUN)])
    assert f"CUT OFF  macOS tests: its machine stopped at {LOST_AT}" in out.stdout


def test_decide_runner_lost_only_when_every_job_is():
    lost = ci_read.FailedJob(name="macOS tests", cause="runner-lost", source="runner r lost at t")
    run = ci_read.RunFailure(run=RUN, jobs=[lost])
    assert ci_read.decide(RUN, "run", [run], [], [], None)[2] == ci_read.TRAPS["runner_lost"]
    mixed = run.model_copy(update={"jobs": [lost, ci_read.FailedJob(name="Lint", cause="TEST")]})
    assert ci_read.decide(RUN, "run", [mixed], [], [], None)[2] == ci_read.TRAPS["test"]
    unknown = run.model_copy(update={"jobs": [lost, ci_read.FailedJob(name="Lint", cause="UNKNOWN")]})
    assert ci_read.decide(RUN, "run", [unknown], [], [], None)[2] == ci_read.TRAPS["unknown"]


# ------------------------------------------------------------------ the queue: once per run, on main
SHA = FIXTURE["jobs"][0]["head_sha"]


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(qd, "release_active", lambda: "merge freeze is on [release 0.9.99rc1]")
    monkeypatch.setattr(core_facts, "aggregate", lambda: "CI OK")
    world = SimpleNamespace(sent=[], notes=[], rows=jobs(), notes_of={}, run={"id": RUN, "head_sha": SHA, "status": "completed",
                                                                              "conclusion": "failure", "run_attempt": 1, "event": "workflow_dispatch",
                                                                              "head_branch": "main", "head_repository": {"full_name": hzlib.CORE}},
                            event="workflow_dispatch", branch="main")

    def ghj(*args, default=None):
        if args[:2] == ("run", "list"):
            return [{"status": "completed", "conclusion": world.run["conclusion"], "databaseId": RUN, "headSha": SHA,
                     "attempt": world.run["run_attempt"], "displayTitle": f"CI macOS main {SHA}", "event": world.event,
                     "workflowName": "CI"}]
        if args[:2] == ("pr", "view"):
            return {"state": "OPEN", "headRefOid": SHA, "headRefName": "fix/x"}
        path = args[1]
        if path.endswith("/annotations?per_page=100"):
            number = int(path.split("/")[-2])
            found = world.notes_of.get(number, annotations())
            return default if found is None else found
        if "/jobs" in path:
            return {"total_count": len(world.rows), "jobs": world.rows}
        return world.run

    def gh(*args):
        if args[0] == "api" and args[-1].endswith("/logs"):
            return 1, ""  # GitHub has no log of a job whose runner was lost
        assert args[:2] == ("run", "rerun"), args
        recorded = json.loads(qd.state_path().read_text())[unacquired.STATE][str(RUN)]
        assert world.run["run_attempt"] in recorded["attempts"] and recorded["runner_lost"]  # recorded before the request
        world.sent.append(args)
        return 0, ""

    monkeypatch.setattr(hzlib, "ghj", ghj)
    monkeypatch.setattr(hzlib, "gh", gh)
    monkeypatch.setattr(hzlib, "note", world.notes.append)
    monkeypatch.setattr(unacquired, "_audit", lambda *a: None)
    return world


def q():
    return SimpleNamespace(**vars(qd))


def test_main_red_only_by_lost_runners_is_rerun_once_although_a_release_is_on(queue):
    unacquired.main_runs(q())
    assert queue.sent == [("run", "rerun", str(RUN), "--failed", "-R", hzlib.CORE)]
    assert len(queue.notes) == 1 and "runner-lost (runner ghr-air-1-20261217-020919 lost at 2026-12-17T01:34:58Z)" in queue.notes[0]
    assert "ghr-air-2-20261217-021240" in queue.notes[0] and "requested" in queue.notes[0]
    record = qd.load()[unacquired.STATE][str(RUN)]
    assert record["attempts"] == [1] and set(record["runner_lost"]) == {"macOS tests", "macOS supervised and web end-to-end"}
    queue.run["run_attempt"] = 2  # the rerun lost its runners again: never a second time
    unacquired.main_runs(q())
    assert len(queue.sent) == 1


def test_a_loss_on_a_later_attempt_is_never_rerun_and_said_once(queue, monkeypatch):
    queue.run["run_attempt"] = 2
    unacquired.main_runs(q())
    assert queue.sent == [] and len(queue.notes) == 1
    assert "infra-rerun refused: main run 49948437394" in queue.notes[0] and "runner-lost again at attempt 2" in queue.notes[0]
    assert "ghr-air-2-20261217-021240" in queue.notes[0]
    assert qd.load()[unacquired.STATE][str(RUN)]["lost_refused"]["attempt"] == 2
    reads = []
    monkeypatch.setattr(unacquired, "infra_jobs", lambda *a, **kw: reads.append(a) or {})
    unacquired.main_runs(q())  # remembered: no job or annotation read again, nothing logged again
    assert reads == [] and len(queue.notes) == 1 and queue.sent == []
    [line] = unacquired.why_lines(q())
    assert "runner-lost again at attempt 2, not rerun: macOS supervised and web end-to-end, macOS tests" in line


def test_queue_why_names_the_lost_runners_of_a_rerun(queue):
    unacquired.main_runs(q())
    [line] = unacquired.why_lines(q())
    assert "reran attempt 1" in line and "runner-lost (runner ghr-air-1-20261217-020919 lost at 2026-12-17T01:34:58Z): macOS supervised" in line


@pytest.mark.parametrize("change", [
    pytest.param({"event": "pull_request"}, id="pull-request"),
    pytest.param({"head_branch": "main-x"}, id="other-branch"),
    pytest.param({"head_repository": {"full_name": "fork/heinzel"}}, id="fork-named-main"),
    pytest.param({"head_repository": None}, id="head-repository-unreadable"),
])
def test_only_mains_own_runs_are_rerun_for_a_lost_runner(queue, change):
    queue.run.update(change)
    unacquired.main_runs(q())
    assert queue.sent == [] and queue.notes == []


def test_a_push_run_on_main_qualifies_too(queue):
    queue.run["event"] = "push"
    unacquired.main_runs(q())
    assert len(queue.sent) == 1


def test_a_loss_after_an_earlier_infra_rerun_is_never_rerun(queue):
    qd.update(**{unacquired.STATE: {str(RUN): {"attempts": [0], "at": 0, "sha": SHA}}})
    unacquired.main_runs(q())
    assert queue.sent == []


@pytest.mark.parametrize("break_it", [
    pytest.param(lambda w: w.notes_of.update({TESTS: None}), id="annotation-unreadable"),
    pytest.param(lambda w: w.notes_of.update({TESTS: [{"annotation_level": "failure", "message": "exit code 1"}]}), id="other-annotation"),
    pytest.param(lambda w: by_id(w.rows, TESTS).update(labels=["macos-15"]), id="hosted-runner"),
    pytest.param(lambda w: by_id(w.rows, TESTS)["steps"][6].update(conclusion="failure"), id="mixed-causes"),
])
def test_anything_but_a_proven_loss_is_not_rerun(queue, break_it):
    break_it(queue)
    unacquired.main_runs(q())
    assert queue.sent == [] and queue.notes == []


def test_a_loss_beside_a_never_acquired_job_keeps_the_release_guard(queue, monkeypatch):
    never = {**by_id(queue.rows, GREEN), "id": 11, "name": "macOS smoke", "conclusion": "cancelled", "steps": [],
             "check_run_url": f"https://api.github.com/repos/{CORE}/check-runs/11"}
    queue.rows.append(never)
    monkeypatch.setattr(unacquired, "_not_acquired", lambda job, repo=hzlib.CORE: job["id"] == 11)
    unacquired.main_runs(q())
    assert queue.sent == []
    monkeypatch.setattr(qd, "release_active", lambda: "")
    unacquired.main_runs(q())
    assert len(queue.sent) == 1 and "never acquired: macOS smoke" in queue.notes[0]


def test_a_pull_request_run_is_not_rerun_for_a_lost_runner(queue):
    queue.event = "pull_request"
    assert unacquired.pr_run(q(), {"key": "5", "repo": hzlib.CORE, "pr": "5", "status": "queued", "guarded_head": SHA}) == 0
    assert queue.sent == []


# ------------------------------------------------------------------ sm ci one rerun on main
def focused_module(monkeypatch, rows=None, notes=None):
    import importlib.util

    spec = importlib.util.find_spec("steuermaschine_heinzel.native.dispatch_lib.focused")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.R = CORE
    module.lines = []
    module.WIRE.out = module.lines.append
    read = reader(rows, notes)

    monkeypatch.setattr(core_facts, "aggregate", lambda: "CI OK")
    module.WIRE.commands = FakeGh().on("api", lambda argv: read(argv[2]) if read(argv[2]) is not None else 404)
    return module


def main_run(attempt=1, status="completed"):
    return {"id": RUN, "status": status, "conclusion": "failure", "run_attempt": attempt, "head_branch": "main", "head_sha": SHA}


def test_ci_one_rerun_takes_main_without_force_only_for_a_first_loss(monkeypatch):
    f = focused_module(monkeypatch)
    assert f.runner_lost_only(main_run()) is True and any("runner-lost: " in line for line in f.lines)
    assert f.runner_lost_only(main_run(), "macOS tests") is True
    assert f.runner_lost_only(main_run(), "macOS") is False  # --job must name a lost job exactly
    assert f.runner_lost_only(main_run(attempt=2)) is False
    assert f.runner_lost_only(main_run(status="in_progress")) is False
    assert focused_module(monkeypatch, notes=[]).runner_lost_only(main_run()) is False
    rows = jobs()
    by_id(rows, TESTS)["labels"] = ["macos-15"]
    assert focused_module(monkeypatch, rows=rows).runner_lost_only(main_run()) is False


def test_cmd_rerun_on_main_starts_without_force_for_runner_lost_and_refuses_otherwise(monkeypatch):
    f = focused_module(monkeypatch)
    started = []
    monkeypatch.setattr(f, "run_state", lambda rid, *_: main_run())
    monkeypatch.setattr(f, "jobs_of", lambda rid, *_: [{**j, "labels": j["labels"]} for j in jobs()])
    monkeypatch.setattr(f, "rerun_workflow_refusal", lambda run, targets: None)
    monkeypatch.setattr(f, "start_rerun", lambda run, targets, one, wait, *_: started.append([t["name"] for t in targets]) or 2)
    monkeypatch.setattr(f, "note", lambda text: None)
    args = SimpleNamespace(target=str(RUN), job=None, workflow="CI", repeat=1, wait=False, json=False, force=False,
                           merge_tier=lambda: False)
    assert f.cmd_rerun(args) == 0 and started
    monkeypatch.setattr(f, "run_state", lambda rid, *_: main_run(attempt=2))
    with pytest.raises(SystemExit, match="is main or a release candidate"):
        f.cmd_rerun(args)


def test_cmd_rerun_never_takes_a_release_run_without_force_for_a_lost_runner(monkeypatch):
    f = focused_module(monkeypatch)
    started = []
    release = {**main_run(), "head_branch": "release/v0.9.99"}
    assert f.runner_lost_only(release) is True  # the jobs prove a loss; the branch rule still holds
    monkeypatch.setattr(f, "run_state", lambda rid, *_: release)
    monkeypatch.setattr(f, "jobs_of", lambda rid, *_: jobs())
    monkeypatch.setattr(f, "rerun_workflow_refusal", lambda run, targets: None)
    monkeypatch.setattr(f, "start_rerun", lambda run, targets, one, wait, *_: started.append(targets) or 2)
    monkeypatch.setattr(f, "note", lambda text: None)
    args = SimpleNamespace(target=str(RUN), job=None, workflow="CI", repeat=1, wait=False, json=False, force=False,
                           merge_tier=lambda: True)
    with pytest.raises(SystemExit, match="release/v0.9.99 is main or a release candidate"):
        f.cmd_rerun(args)
    assert started == []


# ------------------------------------------------------------------ the release driver's STOPPED line
@pytest.fixture
def rel(monkeypatch):
    from steuermaschine_heinzel.native.release_lib import runner

    monkeypatch.setattr(core_facts, "aggregate", lambda: "CI OK")
    return runner


def driver(monkeypatch, rel, attempt=1, notes=None, code=0, **over):
    read = reader(notes=notes)
    run = {"id": RUN, "status": "completed", "conclusion": "failure", "run_attempt": attempt, "head_sha": SHA, **over}
    posts, noted = [], []
    rel.audited = []
    monkeypatch.setattr(rel.overrides, "audit", rel.audited.append)
    monkeypatch.setattr(rel.hzlib, "ghj", lambda *a, default=None: run if a[1].endswith(f"runs/{RUN}") else (read(a[1]) or default))
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: posts.append(a) or (code, ""))
    monkeypatch.setattr(rel.hzlib, "note", noted.append)
    return posts, noted


def test_stopped_names_runner_lost_and_the_rerun_it_started(monkeypatch, rel):
    posts, noted = driver(monkeypatch, rel)
    text = rel.runner_lost_text(RUN)
    assert text.startswith("runner-lost: macOS supervised and web end-to-end (runner ghr-air-1-20261217-020919 lost at")
    assert "the rerun of its failed jobs was started (attempt 2, once per run)" in text
    assert posts == [("api", "--method", "POST", f"repos/{hzlib.CORE}/actions/runs/{RUN}/rerun-failed-jobs")] and noted
    [entry] = rel.audited
    assert entry["gate"] == "infra-rerun" and entry["identities"] == {"repo": hzlib.CORE, "run": RUN, "head": SHA, "attempt": 1}
    assert "ghr-air-1-20261217-020919" in entry["reason"]


@pytest.mark.parametrize("over", [{"id": RUN + 1}, {"status": "in_progress"}, {"run_attempt": None}])
def test_stopped_reads_nothing_more_from_a_run_it_cannot_bind(monkeypatch, rel, over):
    posts, _ = driver(monkeypatch, rel, **over)
    assert rel.runner_lost_text(RUN) == "" and posts == [] and rel.audited == []


def test_stopped_never_reruns_a_second_loss_or_an_unproven_one(monkeypatch, rel):
    posts, _ = driver(monkeypatch, rel, attempt=2)
    assert "never rerun a second time" in rel.runner_lost_text(RUN) and posts == []
    posts, _ = driver(monkeypatch, rel, notes=[])
    assert rel.runner_lost_text(RUN) == "" and posts == []
    posts, _ = driver(monkeypatch, rel, code=1)
    assert "the rerun request failed (exit 1)" in rel.runner_lost_text(RUN)


def test_main_tip_green_stop_carries_the_runner_lost_line(monkeypatch, rel):
    tip = SHA
    lane = {"databaseId": RUN, "headSha": tip, "status": "completed", "conclusion": "failure", "displayTitle": "CI macOS main",
            "event": "workflow_dispatch"}
    push = {"databaseId": 1, "headSha": tip, "status": "completed", "conclusion": "success", "displayTitle": "CI", "event": "push"}
    monkeypatch.setattr(rel.hzlib, "resolve_main_runs", lambda rows: rows)
    monkeypatch.setattr(rel, "runs", lambda *a, **kw: [lane, push])
    monkeypatch.setattr(rel.hzlib, "only_never_started_macos_jobs_failed", lambda repo, rid: False)
    monkeypatch.setattr(rel, "runner_lost_text", lambda rid: "runner-lost: macOS tests (runner r lost at t); the rerun ... was started")
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (0, tip + "\n"))
    with pytest.raises(rel.Stop, match=r"macOS lane is failure \(run 49948437394\); runner-lost: macOS tests"):
        rel.main_tip_green()
    monkeypatch.setattr(rel, "runner_lost_text", lambda rid: "")
    with pytest.raises(rel.Stop, match="fix main first"):
        rel.main_tip_green()
