"""The operator's `main-red` override and its advisor (owner 2026-12-09): one green, authorized Core PR at its pinned
head is armed while main is red for an unrelated reason; nothing else of the merge path is skipped."""

from types import SimpleNamespace

import pytest
from test_native_queue_auto_arm_rules import RED_CHECK, RED_MAIN, merges, tick
from test_native_queue_commands import ARM, CORE, HEAD, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine_heinzel.native.queue_lib import auto_arm, hzlib, main_plan, main_red, overrides

REASON = "main red by a flaky e2e test, unrelated"


def record(head=HEAD, pr=801, gate="main-red", reason=REASON):
    entry = overrides.entry(overrides.QUEUE, gate, reason, repo=CORE, pr=pr, head=head, main_run=501, main_failed_jobs=["E2E"])
    return entry


# --- the arm: only the main-green rule is skipped


def test_a_main_red_override_arms_its_pr_while_main_is_red(rt, gh):  # noqa: F811
    gh.on("run list", RED_MAIN).on("pr list", []).on("pr merge", "")
    queue_one(rt, override=record())
    assert tick(rt).exit_code == 0
    assert merges(gh) == [ARM] and items(rt)[-1]["detail"] == "auto-merge armed"


@pytest.mark.parametrize("change", [
    {"override": record(head="c" * 40)},  # a moved head ends it
    {"override": record(pr=802)},  # it names one PR
    {"override": record(gate="merge-freeze")},  # another gate skips another rule
    {"override": record(reason="short")},
    {"override": None},
])
def test_without_a_matching_main_red_override_a_red_main_holds_the_pr(rt, gh, change):  # noqa: F811
    gh.on("run list", RED_MAIN).on("pr list", []).on("pr merge", "")
    queue_one(rt, **change)
    assert tick(rt).exit_code == 0
    assert not merges(gh) and items(rt)[-1]["detail"].startswith("not armed: main's latest run is not green")


def test_the_prs_own_checks_still_hold_under_the_override(rt, gh):  # noqa: F811
    gh.on("run list", RED_MAIN).on("pr list", []).on("pr merge", "")
    gh.on("pr view 801", {**PR, "statusCheckRollup": PR["statusCheckRollup"] + RED_CHECK})
    queue_one(rt, override=record())
    assert tick(rt).exit_code == 0
    assert not merges(gh) and items(rt)[-1]["status"] == "needs work" and "lint" in items(rt)[-1]["detail"]


def test_the_merge_rule_still_holds_under_the_override(rt, gh, monkeypatch):  # noqa: F811
    gh.on("run list", RED_MAIN).on("pr list", []).on("pr merge", "")
    reason = "merge rule: #801 (e9c94381): no verdict is recorded: changed protected paths .github/workflows/ci.yml"
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": reason)
    queue_one(rt, override=record())
    assert tick(rt).exit_code == 0
    assert not merges(gh) and items(rt)[-1]["status"] == "needs work" and items(rt)[-1]["detail"] == reason


def test_a_ready_main_fix_goes_before_the_override(rt, gh):  # noqa: F811
    gh.on("run list", RED_MAIN).on("pr list", []).on("pr merge", "").on("pr view 802", PR)
    queue_one(rt, override=record())
    queue_one(rt, key="802", pr="802", fixes_main=True)
    assert tick(rt).exit_code == 0
    assert merges(gh) == [ARM.replace("801", "802")]
    held = next(i for i in items(rt) if i["key"] == "801")
    assert held["detail"] == "not armed: main's latest run is not green; the main-red override waits for the ready main fix 802"


def test_a_release_candidate_or_an_unreadable_release_state_never_takes_the_override(monkeypatch):
    from steuermaschine_heinzel.native.release_lib import exact_queue

    item = {"key": "801", "repo": CORE, "pr": "801", "guarded_head": HEAD, "reviewed_head": "", "override": record()}
    monkeypatch.setattr(exact_queue, "queue_candidate", lambda item: None)
    assert main_red.applies(item)
    monkeypatch.setattr(exact_queue, "queue_candidate", lambda item: object())
    assert not main_red.applies(item)
    monkeypatch.setattr(exact_queue, "queue_candidate", lambda item: (_ for _ in ()).throw(OSError("unreadable")))
    assert not main_red.applies(item)
    assert not main_red.record_applies(item | {"repo": "o/heinzel-plugins"}), "Core only"


def test_the_override_never_lifts_unknown_main_evidence_or_the_strict_recovery():
    item = {"key": "801", "repo": CORE, "pr": "801", "guarded_head": HEAD, "reviewed_head": "", "override": record()}
    q = SimpleNamespace(main_state=lambda: "unknown", strict_red_recovery=lambda: False)
    assert auto_arm.main_hold(q, item) == "main CI evidence is unknown"
    q = SimpleNamespace(main_state=lambda: "red", strict_red_recovery=lambda: True, reviewed_red_recovery=lambda item: False, pin_text=lambda: "")
    assert auto_arm.main_hold(q, item).startswith("main is red; only a reviewed fix")


@pytest.mark.parametrize("info,why", [
    (None, "cannot be read"),
    ({"headRefName": "release/v0.9.78", "files": []}, "a release PR never takes it"),
    ({"headRefName": "fix/x", "files": [{"path": ".github/workflows/publish.yml"}]}, "publication path"),
    ({"headRefName": "fix/x", "files": [{"path": "scripts/release_candidate.py"}]}, "publication path"),
    ({"headRefName": "fix/x", "files": [{"path": "release/pins.toml"}]}, "publication path"),
    ({"headRefName": "fix/x", "files": [{"path": f"src/f{n}.py"} for n in range(100)]}, "100 files"),
])
def test_release_prs_and_the_publication_path_never_take_the_override(monkeypatch, info, why):
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: info if info is not None else default)
    assert why in main_red.publication_problem(CORE, "801")


def test_only_core_prs_take_the_override(monkeypatch):
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: {"headRefName": "fix/x", "files": [{"path": "src/x.py"}]})
    assert main_red.publication_problem(CORE, "801") == ""
    assert "only Core" in main_red.publication_problem("o/heinzel-plugins", "801")


def test_the_gate_table_and_the_help_name_both_queue_gates():
    assert overrides.gates_of(overrides.QUEUE) == ["merge-freeze", "main-red"]
    assert "main-red:" in overrides.help_lines(overrides.QUEUE)
    assert "skips" not in overrides.problem(overrides.QUEUE, "acceptance", REASON) and "merge-freeze, main-red" in overrides.problem(overrides.QUEUE, "x", REASON)


# --- the advisor: one case per branch

ITEM = {"key": "1148", "repo": CORE, "pr": "1148", "status": "queued", "guarded_head": HEAD, "reviewed_head": "",
        "detail": "not armed: main's latest run is not green; only a PR that fixes it is armed"}
E2E = {"name": "End-to-end web", "conclusion": "failure", "id": 1}
UNIT = {"name": "Test (unit)", "conclusion": "failure", "id": 2}
MAC = {"name": "macOS-specific tests", "conclusion": "failure", "id": 3}


@pytest.fixture
def advisor(monkeypatch):
    """A world where the override fits: green PR, no ready fix, a flaky E2E test, a starved macOS job, and a unit test
    that passed on main's previous green run, which the PR includes."""
    tests = {1: ["tests/e2e/web_ui_test.py::test_login"], 2: ["tests/unit/clock_test.py::test_tick"], 3: []}
    q = SimpleNamespace(failed_tests=lambda job: tests[job["id"]], compare_status=lambda base, head: "ahead", tests=tests)
    monkeypatch.setattr(main_red, "pr_green", lambda item, info=None: True)
    monkeypatch.setattr(main_red, "ready_main_fix", lambda q, item: "")
    monkeypatch.setattr(main_red, "publication_problem", lambda repo, number: "")
    monkeypatch.setattr(main_red, "main_failure", lambda q: {"run": 501, "sha": "2" * 40, "jobs": [E2E, UNIT, MAC]})
    monkeypatch.setattr(main_red, "changed_files", lambda item: ["src/heinzel/modules/notes.py", "tests/unit/notes_test.py"])
    monkeypatch.setattr(main_red, "related_tests", lambda changed: None)
    monkeypatch.setattr(main_red, "previous_green", lambda q, run: "3" * 40)
    monkeypatch.setattr(main_red, "infra", lambda job: "not acquired" if job["id"] == 3 else "")
    monkeypatch.setattr(hzlib, "flaky_node_ids", lambda: {"tests/e2e/web_ui_test.py::test_login": "ab12c"})
    return q


def test_advice_fits_and_prints_the_exact_command(advisor):
    advice = main_red.advise(advisor, ITEM)
    assert advice.fits and advice.line().startswith("advice: main-red override fits: #1148's checks green")
    assert "End-to-end web (flaky bead ab12c)" in advice.line() and "macOS-specific tests (not acquired)" in advice.line()
    assert "Test (unit) (passed on main's previous green run at 33333333, which #1148 includes)" in advice.line()
    assert advice.command.startswith(f'sm queue add 1148 --expected-head {HEAD} --override main-red --reason "main run 501 red, unrelated to #1148: ')
    assert advice.command.count('"') == 2 and advice.evidence["run"] == 501 and advice.evidence["selection"] == "changed files"


def test_advice_no_override_when_the_prs_checks_are_not_green(advisor, monkeypatch):
    monkeypatch.setattr(main_red, "pr_green", lambda item, info=None: False)
    assert main_red.advise(advisor, ITEM).line() == f"advice: no override: #1148's own required checks are not all green at {HEAD[:8]}"


def test_advice_no_override_when_a_main_fix_is_ready(advisor, monkeypatch):
    monkeypatch.setattr(main_red, "ready_main_fix", lambda q, item: "1150")
    assert "the main fix 1150 is queued with green checks and goes first" in main_red.advise(advisor, ITEM).line()


def test_advice_no_override_on_the_publication_path(advisor, monkeypatch):
    monkeypatch.setattr(main_red, "publication_problem", lambda repo, number: "a release PR never takes it")
    assert main_red.advise(advisor, ITEM).line() == "advice: no override: a release PR never takes it"


def test_advice_no_override_when_a_failing_test_touched_the_diff(advisor, monkeypatch):
    advisor.tests[2] = ["tests/unit/notes_test.py::test_save"]  # the PR changes this test file
    assert "main's failing job Test (unit) touched the diff of #1148" in main_red.advise(advisor, ITEM).line()
    advisor.tests[2] = ["tests/unit/notes_extra_test.py::test_save"]  # the related-tests selection picks it
    monkeypatch.setattr(main_red, "related_tests", lambda changed: {"tests/unit/notes_extra_test.py"})
    assert "touched the diff" in main_red.advise(advisor, ITEM).line()


def test_advice_no_override_when_a_failure_is_neither_infra_nor_flaky_nor_passed_before(advisor):
    advisor.compare_status = lambda base, head: "diverged"  # the PR does not include main's previous green run
    assert "Test (unit) is not infrastructure, has no open flaky bead" in main_red.advise(advisor, ITEM).line()


def test_advice_no_override_when_a_job_names_no_test_and_is_not_infra(advisor, monkeypatch):
    monkeypatch.setattr(main_red, "infra", lambda job: "")
    assert "macOS-specific tests names no failing test and is not infrastructure" in main_red.advise(advisor, ITEM).line()


def test_advice_no_override_when_main_or_the_diff_cannot_be_read(advisor, monkeypatch):
    monkeypatch.setattr(main_red, "changed_files", lambda item: None)
    assert "the files #1148 changes cannot be read" in main_red.advise(advisor, ITEM).line()
    monkeypatch.setattr(main_red, "main_failure", lambda q: {})
    assert "main's failing run and jobs cannot be read" in main_red.advise(advisor, ITEM).line()


def test_infra_reads_cancelled_not_acquired_runner_lost_and_mirror_errors(monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import unacquired

    logs = {1: "##[error]The runner has received a shutdown signal.", 2: "ERROR: HTTP Error 503 from https://pypi.org/simple/x",
            3: "FAILED tests/unit/x_test.py::test_y - AssertionError\n1 failed"}
    monkeypatch.setattr(unacquired, "_not_acquired", lambda job: job["id"] == 4)
    monkeypatch.setattr(unacquired, "_log", lambda job: logs.get(job["id"], ""))
    assert main_red.infra({"id": 9, "conclusion": "cancelled"}) == "cancelled"
    assert main_red.infra({"id": 4, "conclusion": "failure"}) == "not acquired"
    assert main_red.infra({"id": 1, "conclusion": "failure"}) == "runner lost"
    assert main_red.infra({"id": 2, "conclusion": "failure"}) == "package mirror error"
    assert main_red.infra({"id": 3, "conclusion": "failure"}) == "", "a test ran: not infrastructure"


def test_why_shows_the_recorded_override_and_the_advice(advisor, monkeypatch):
    lines = main_red.why_lines(advisor, ITEM)
    assert lines[0].startswith("item 1148: advice: main-red override fits:") and lines[1].startswith("  run: sm queue add 1148 ")
    overridden = ITEM | {"override": record(pr=1148)}
    lines = main_red.why_lines(advisor, overridden)
    assert lines == [f"item 1148: OVERRIDE main-red at {HEAD[:8]} since {overridden['override']['at']}, applies: {REASON}; "
                     "main run 501 failed: E2E"]
    moved = main_red.why_lines(advisor, overridden | {"guarded_head": "c" * 40})
    assert "ended (the head moved)" in moved[0] and "advice:" in moved[1]


def test_main_failure_reads_the_attempts_that_failed_of_a_rerun_pass(monkeypatch):
    """Bead vzuep: the jobs of a run green only on a rerun are read from the attempts where they failed; the latest
    attempt shows them green and would make every failing job look unrelated."""
    q = SimpleNamespace(main_red_jobs=lambda: {"run": 5, "sha": "e" * 40, "attempts": {"1": ["E2E web-4"], "2": ["Unit"]},
                                               "jobs": ["E2E web-4", "Unit"]})
    paths: list[str] = []
    web, unit = {"name": "E2E web-4", "conclusion": "failure", "id": 1}, {"name": "Unit", "conclusion": "failure", "id": 3}

    def ghj(*args, default=None):
        paths.append(args[1])
        jobs = {"1": [web, {**unit, "conclusion": "success"}], "2": [{**web, "conclusion": "success"}, unit]}
        attempt = args[1].split("/attempts/")[1].split("/")[0] if "/attempts/" in args[1] else "1"
        return {"total_count": 3, "jobs": [*jobs[attempt], {"name": "Lint", "conclusion": "success", "id": 2}]}

    monkeypatch.setattr(hzlib, "ghj", ghj)
    found = main_red.main_failure(q)
    assert paths == [f"repos/{hzlib.CORE}/actions/runs/5/attempts/{n}/jobs?per_page=30&page=1" for n in (1, 2)]
    assert found["jobs"] == [web, unit] and found["attempts"] == {"1": ["E2E web-4"], "2": ["Unit"]}
    q.main_red_jobs = lambda: {"run": 6, "sha": "e" * 40, "jobs": ["E2E web-4"]}
    assert main_red.main_failure(q)["run"] == 6 and paths[-1].endswith("runs/6/jobs?per_page=30&page=1")


def test_the_override_line_says_a_rerun_pass_failed_on_an_earlier_attempt():
    item = {"key": "801", "repo": CORE, "pr": 801, "reviewed_head": HEAD}
    entry = overrides.entry(overrides.QUEUE, "main-red", REASON, repo=CORE, pr=801, head=HEAD, main_run=5,
                            main_failed_jobs=["E2E web-4"], main_attempts={"1": ["E2E web-4"]})
    assert "main run 5 (attempt 1; green on the rerun) failed: E2E web-4" in main_red.override_line(item, entry)
    assert "main run 501 failed: E2E" in main_red.override_line(item, record())
