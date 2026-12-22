"""PR checks green at the first try: which run counts, why the others were not green, the few reads, and where it shows."""

import json
from datetime import UTC, datetime

import pytest
from test_native_status import runtime_for
from test_native_status_metrics import CORE, NOW, offline, world  # noqa: F401  (offline is an autouse fixture)

from steuermaschine.native import NativeRuntime, using
from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import status
from steuermaschine_heinzel.native.flakes_lib import first_try, ledger
from steuermaschine_heinzel.native.flakes_lib.reads import Reads
from steuermaschine_heinzel.native.status_lib import metrics

OUTSIDE, HERE = status.StatusSettings().status_first_try_outside_jobs, status.StatusSettings().status_first_try_here_jobs
UNIT, SCAN, WEB1 = "Test (ubuntu-24.04, Python 3.15, unit)", "Sonar scan", "End-to-end web-1 (ubuntu-24.04)"
T1 = "tests/unit/x_test.py::test_a"


def run(rid, conclusion="failure", attempt=1, day=0, status_="completed"):
    at = datetime.fromtimestamp(NOW - day * 86400, UTC).strftime("%Y-%m-%dT00:00:01Z")
    return {"databaseId": rid, "attempt": attempt, "conclusion": conclusion, "status": status_, "headBranch": "f", "headSha": f"sha{rid}", "event": "pull_request", "createdAt": at}


@pytest.mark.parametrize(("row", "found", "expected"), [
    (run(1), {"jobs": [SCAN, "CI OK"], "tests": []}, "outside"),
    (run(1), {"jobs": [], "tests": []}, "outside"),  # cancelled or never started: nothing of the change ran red
    (run(1, "success", 2), {"jobs": [SCAN, "CI OK"], "tests": []}, "outside"),  # the outside service, not a flaky test
    (run(1, "success", 2), {"jobs": [UNIT, "CI OK"], "tests": [T1]}, "flaky"),
    (run(1), {"jobs": [UNIT], "tests": [T1]}, "own"),
    (run(1), {"jobs": [UNIT, SCAN], "tests": [T1 + " - boom"]}, "own"),
    (run(1), {"jobs": [UNIT], "tests": ["tests/unit/known_test.py::test_f"]}, "flaky"),  # in the local ledger
    (run(1), {"jobs": [WEB1], "tests": ["tests/e2e/web_test.py::test_w"]}, "ci-only"),
    (run(2), {"jobs": [UNIT], "tests": [T1]}, "ci-only"),  # it passed here on the same commit
    (run(2), {"jobs": ["Lint, contracts and types"], "tests": []}, "own"),
    (run(1), None, "unread"),
])
def test_the_cause_of_a_red_first_attempt(row, found, expected):
    assert first_try.cause(row, found, aggregate="CI OK", outside=OUTSIDE, here=HERE, flaky={"tests/unit/known_test.py::test_f"}, proven={"sha2"}) == expected


@pytest.mark.parametrize(("row", "expected"), [
    (run(1, "success"), True), (run(1), False), (run(1, "success", 2), False), (run(1, "cancelled"), None), (run(1, "", status_="in_progress"), None), ({}, None),
])
def test_a_run_counts_when_its_first_attempt_ended(row, expected):
    assert first_try.first_try(row) is expected


def test_reads_are_bounded_and_kept_answers_are_free():
    asked = []

    def attempt_of(rid, attempt):
        asked.append((rid, attempt))
        return {"jobs": [UNIT], "tests": [T1]}

    runs = [run(n) for n in range(1, 13)] + [run(20, "success", day=1), run(21, "cancelled")]
    (today, before) = first_try.collect(runs, attempt_of, lambda rid, a: rid > 10 or (rid, a) in asked, reads=3, aggregate="CI OK", outside=OUTSIDE, here=HERE, flaky=(), proven=())
    assert sorted(asked) == [(1, 1), (2, 1), (3, 1), (11, 1), (12, 1)] and today.causes == {"own": 5, "unread": 7}
    assert [case.run_id for case in today.cases[:3]] == [1, 2, 3] and today.cases[0].jobs == [UNIT] and today.cases[0].tests == [T1]
    assert (today.runs, today.green, before.runs, before.green) == (12, 0, 1, 1)
    assert first_try.headline([today, before]) == "PR checks green at the first try: today 0 of 12, 2 day(s) 1 of 13 (8%); not: 5 own, 7 unread" and first_try.headline([]) == ""


def fake():
    gh = world()
    gh.on("run list -R " + CORE, [run(1, "success"), run(2), run(3, "success", 2), run(4, "success", day=1)])
    for rid, job in ((2, UNIT), (3, SCAN)):
        gh.on(f"run view {rid} -R {CORE} --attempt 1 --json jobs", {"jobs": [{"name": job, "conclusion": "failure"}, {"name": "CI OK", "conclusion": "failure"}]})
        gh.on(f"run view {rid} -R {CORE} --attempt 1 --log-failed", f"FAILED {T1} - boom\n")
    return gh


def test_status_metrics_shows_the_rate_the_causes_and_the_flaky_tests_with_one_list_read(tmp_path):
    gh = fake()
    runtime = runtime_for(tmp_path, gh)
    assert invoke(runtime, ["status", "--metrics"]).exit_code == 0
    with using(NativeRuntime(runtime.providers, runtime.settings, runtime.project)):
        kept = statedir.path(ledger.FILE)
    ledger.append(kept, {"at": NOW - 5, "test": "tests/unit/f_test.py::test_f", "load": 31, "bead": "abc12"})
    runtime = runtime_for(tmp_path, gh, status_metrics_cache_seconds=0)
    before = len(gh.calls)
    out = invoke(runtime, ["--format", "json", "status", "--metrics"])
    data = json.loads(out.stdout)
    row = next(m for m in data["metrics"] if m["key"] == "first_try")
    assert (round(row["value"]), row["week"], row["n"], row["met"], row["unit"]) == (33, 50.0, 3, False, "%") and "1 own, 1 outside" in row["note"] and "31" in row["note"]
    assert data["first_try"][0]["causes"] == {"own": 1, "outside": 1} and data["flaky"][0]["test"] == "tests/unit/f_test.py::test_f"
    later = [line for line in gh.lines()[before:] if line.startswith("run ")]
    assert len([line for line in later if line.startswith("run list")]) == 1 and not [line for line in later if line.startswith("run view")]  # jobs and logs are kept
    text = invoke(runtime, ["status", "--metrics"]).stdout
    assert "5c. PR checks green at the first try (newest day): 33.3 %" in text and "1 of 3  (1 own, 1 outside)" in text and "FLAKY  1x tests/unit/f_test.py::test_f" in text


def test_bare_status_says_the_last_answer_without_a_read(tmp_path):
    assert status.first_try_line(tmp_path) == ""
    day = first_try.FirstTryDay(day="2026-12-22", runs=4, green=3, causes={"own": 1})
    (tmp_path / "status-metrics.json").write_text(json.dumps({"metrics": metrics.Metrics(first_try=[day]).model_dump(mode="json")}))
    line = status.first_try_line(tmp_path)
    assert line == "PR checks green at the first try: 1 day(s) 3 of 4 (75%); not: 1 own  (sm status --metrics)"
    assert line in status.Status(first_try=line).render()


def test_runs_that_github_does_not_list_are_unknown(tmp_path):
    gh = fake()
    gh.on("run list -R " + CORE, Result(1, "", "HTTP 502"))
    data = json.loads(invoke(runtime_for(tmp_path, gh), ["--format", "json", "status", "--metrics"]).stdout)
    assert data["first_try"] == [] and "PR checks green at the first try: GitHub did not list the runs" in data["unknown"]



def test_a_list_cut_at_its_limit_leaves_out_its_incomplete_oldest_day(tmp_path):
    from steuermaschine.github.testing import FakeGh

    reads = Reads(FakeGh().on("run list", [run(1), run(2, day=1), run(3, day=1)]), CORE, tmp_path)
    assert [r["databaseId"] for r in reads.pr_runs("2026-01-01", limit=3) or []] == [1] and len(reads.pr_runs("2026-01-01") or []) == 3


def test_a_suite_left_to_ci_is_counted_green_or_not():
    runs = [run(1, "success"), run(2), run(3, "success")]
    (day,) = first_try.collect(runs, lambda rid, a: {"jobs": [UNIT], "tests": [T1]}, lambda rid, a: True, aggregate="CI OK", outside=OUTSIDE, here=HERE, flaky=(), proven=(),
                               left={"sha1": "hotfix, users wait", "sha2": "load 90 all day"})
    assert day.suite_left_to_ci == 2 and day.cases[0].suite_left_to_ci == "load 90 all day" and day.line().endswith("(1 own)  suite left to CI: 2")
