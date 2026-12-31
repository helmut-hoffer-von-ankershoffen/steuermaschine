"""Failing tests of one run attempt from targeted logs or the attempt's archive."""
# ruff: noqa: RUF001  (Playwright prints U+203A between the parts of a test name)

from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import flakes_read as fr

LOG = "\n".join([
    "unit\tstep\t2026-11-13T10:00:00.123Z FAILED tests/unit/a_test.py::test_x - assert 1",
    "web\tstep\t2026-11-13T10:00:01Z  FAIL  src/a.test.ts > renders > the logo",
    "e2e\tstep\t  1) [chromium] › journeys/login.spec.ts:3:1 › logs in (12s)",
    "e2e\tstep\t  ✘  2 [webkit] › journeys/chat.spec.ts:9:1 › sends",
    "unit\tstep\tsomething else",
])


def test_test_names_from_pytest_vitest_and_playwright_lines():
    assert fr.test_names(LOG) == ["tests/unit/a_test.py::test_x", "src/a.test.ts > renders > the logo",
                                  "[chromium] › journeys/login.spec.ts:3:1 › logs in", "[webkit] › journeys/chat.spec.ts:9:1 › sends"]


def test_gh_returns_stdout_or_nothing(monkeypatch):
    monkeypatch.setattr(fr.wire, "run", lambda argv, **kw: SimpleNamespace(returncode=0, stdout="out"))
    assert fr.gh("api", "x") == "out"
    monkeypatch.setattr(fr.wire, "run", lambda argv, **kw: SimpleNamespace(returncode=1, stdout="err"))
    assert fr.gh("api", "x") == ""


def step(number, name, conclusion="failure"):
    return {"number": number, "name": name, "status": "completed", "conclusion": conclusion}


def job(job_id, name, steps, conclusion="failure"):
    return {"run_id": 7, "run_attempt": 2, "id": job_id, "name": name, "status": "completed",
            "conclusion": conclusion, "steps": steps}


def line(text):
    return f"2026-11-13T10:00:00.123Z {text}\n"


def response(text, status="200 OK"):
    return f"HTTP/2.0 {status}\nContent-Type: text/plain\r\n\r\n{text}"


def runner_environment(json_tail):
    return (line("##[group]Run verdict") + line("  shell: bash") + line("env:") + line("  RESULTS: {") + json_tail
            + line("  JOB-DESCRIPTION: FAILED tests/untrusted.py::variable") + line("##[endgroup]"))


ENVIRONMENT = runner_environment('  "nested": {\n    "text": "FAILED tests/untrusted.py::json"\n  }\n}\n')


@pytest.mark.parametrize("embedded", ["FAILED tests/b.py::new", "##[group]Run nested"])
def test_stamped_non_environment_line_cannot_be_hidden_by_later_endgroup(embedded):
    raw = ENVIRONMENT.removesuffix(line("##[endgroup]")) + line(embedded) + line("##[endgroup]") + line("FAILED tests/a.py::known")
    archive = "".join(f"unit\ttest\t{row}\n" for row in raw.splitlines())
    assert not fr._log_rows(raw.splitlines())
    assert not fr._step_tests(archive)


def test_read_attempt_targets_exact_failed_steps_and_caches_only_test_names(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    jobs = [job(47, "unit", [step(1, "setup", "success"), step(4, "test")]),
            job(48, "lint", [step(2, "lint", "success")], "success"), job(49, "CI OK", [step(3, "verdict"), step(4, "after", "skipped")])]
    calls = []

    def look(path, *args, seconds):
        calls.append((path, args, seconds))
        raw = (line("FAIL src/a.test.ts > renders") + line("\x1b[31mFAILED tests/a.py::test_a - synthetic private text\x1b[0m")
               if "jobs/47/" in path else ENVIRONMENT + line("aggregate failed"))
        return 0, response("\ufeff" + raw)

    monkeypatch.setattr(fr.hzlib, "look", look)
    monkeypatch.setattr(fr, "gh", lambda *args: pytest.fail("must not request the run archive"))
    tests = ["src/a.test.ts > renders", "tests/a.py::test_a"]
    assert fr.read_attempt("o/r", 7, 2, jobs) == {"jobs": ["unit", "CI OK"], "tests": tests}
    assert fr.read_attempt_by_job("o/r", 7, 2, jobs) == {"unit": tests, "CI OK": []}
    flags = ("--allow-escape-sequences", "--include", "-H", "X-GitHub-Api-Version: 2026-03-10")
    assert calls == [("repos/o/r/actions/jobs/47/steps/4/logs", flags, 8), ("repos/o/r/actions/jobs/49/steps/3/logs", flags, 8)]
    (cache,) = list(tmp_path.rglob("*.json"))
    assert "synthetic private text" not in cache.read_text() and not list(tmp_path.rglob("*.log"))
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("reply", [
    (1, ""), (0, ""), (0, response('{"message": "Not Found"}\n')), (0, response(line("cut short")[:-1])),
    (0, response(line("complete line in partial body"), "206 Partial Content")),
    (0, response(line("unstructured text") + "FAILED tests/b.py::fake\n")),
    (0, response(runner_environment("  this is not JSON\n}\n") + line("aggregate failed"))),
])
def test_targeted_failure_discards_all_results_and_uses_the_attempt_archive(monkeypatch, tmp_path, reply):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    jobs = [job(47, "unit", [step(4, "test")]), job(49, "gate", [step(3, "verdict")])]
    monkeypatch.setattr(fr.hzlib, "look", lambda path, *args, **kw: (
        (0, response(line("FAILED tests/a.py::discard"))) if "jobs/47/" in path else reply))
    calls = []

    def archive(*args):
        calls.append(args)
        aggregate = "".join(f"gate\tUNKNOWN STEP\t{row}\n" for row in (ENVIRONMENT + line("aggregate failed")).splitlines())
        return "unit\ttest\t" + line("FAILED tests/a.py::archive") + aggregate

    monkeypatch.setattr(fr, "gh", archive)
    assert fr.read_attempt_by_job("o/r", 7, 2, jobs) == {"unit": ["tests/a.py::archive"], "gate": []}
    assert fr.read_attempt("o/r", 7, 2, jobs)["tests"] == ["tests/a.py::archive"]
    assert calls == [("run", "view", "7", "-R", "o/r", "--attempt", "2", "--log-failed")]


@pytest.mark.parametrize("jobs,labels", [
    ([job(47, "unit", [step(4, "test")]) | {"run_attempt": None}], ["UNKNOWN STEP"]),
    ([job(47, "unit", [step(4, "test"), step(5, "other"), step(6, "third")])], ["test", "other", "third"]),
])
def test_unproven_or_expensive_step_reads_fall_back_without_probing(monkeypatch, tmp_path, jobs, labels):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: pytest.fail("uncertain or over-budget targeting"))
    monkeypatch.setattr(fr, "gh", lambda *args: "".join(f"unit\t{label}\t" + line("FAILED tests/a.py::archive") for label in labels))
    assert fr.read_attempt("o/r", 7, 2, jobs)["tests"] == ["tests/a.py::archive"] * len(labels)


@pytest.mark.parametrize("log", [
    "", "unit\ttest\t" + line("FAILED tests/a.py::partial"), "unit\tUNKNOWN STEP\t" + line("FAILED tests/a.py::partial"),
    "unit\ttest\t" + line("FAILED tests/a.py::partial") + "unit\tpost\tmalformed\n",
    "unit\ttest\t" + line("FAILED tests/a.py::partial") + "unit\tpost\t" + line("truncated entry")[:-1],
])
def test_failed_or_partial_archive_is_not_cached(monkeypatch, tmp_path, log):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    jobs = [job(47, "unit", [step(4, "test"), step(7, "post")])]
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: (1, ""))
    monkeypatch.setattr(fr, "gh", lambda *args: log)
    with pytest.raises(RuntimeError, match="failed-job log unavailable"):
        fr.read_attempt_by_job("o/r", 7, 2, jobs)
    assert fr.read_attempt("o/r", 7, 2, jobs) == {"jobs": ["unit"], "tests": []}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("jobs, payloads, expected", [
    ([job(47, "unit", [step(4, "test")]), job(49, "web", [step(3, "test")])],
     {("47", "4"): "FAILED tests/a.py::known", ("49", "3"): "FAILED tests/b.py::new"},
     {"unit": ["tests/a.py::known"], "web": ["tests/b.py::new"]}),
    ([job(47, "unit", [step(4, "test")]), job(49, "CI OK", [step(3, "verdict")])],
     {("47", "4"): "compilation failed", ("49", "3"): "FAILED tests/a.py::known"},
     {"unit": [], "CI OK": ["tests/a.py::known"]}),
    ([job(47, "unit", [step(4, "test"), step(5, "post")])],
     {("47", "4"): "FAILED tests/a.py::known", ("47", "5"): "upload failed"}, {"unit": []}),
])
def test_classifier_requires_own_failing_tests_from_every_failed_step(monkeypatch, tmp_path, jobs, payloads, expected):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    monkeypatch.setattr(fr.hzlib, "load", lambda name: fr)
    monkeypatch.setattr(fr.hzlib, "_attempt_jobs", lambda *args: jobs)
    monkeypatch.setattr(fr.hzlib, "_aggregate", lambda: "CI OK")
    monkeypatch.setattr(fr.hzlib, "_known_registry", lambda: [])
    monkeypatch.setattr(fr.hzlib, "flaky_node_ids", lambda: {"tests/a.py::known": "omr0c"})

    def look(path, *args, **kwargs):
        parts = path.split("/")
        return 0, response(line(payloads[(parts[-4], parts[-2])]))

    monkeypatch.setattr(fr.hzlib, "look", look)
    monkeypatch.setattr(fr, "gh", lambda *args: pytest.fail("direct reads were complete"))
    assert fr.hzlib.classify_attempt(7, 2)[0] == "unknown"
    assert fr.read_attempt_by_job("o/r", 7, 2, jobs) == expected


@pytest.mark.parametrize("changes", [{"id": 48}, {"steps": [step(5, "test")]}])
def test_attempt_cache_is_bound_to_job_and_failed_step_ids(monkeypatch, tmp_path, changes):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    first = job(47, "unit", [step(4, "test")])
    replies = iter(["FAILED tests/a.py::known", "FAILED tests/a.py::new"])
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: (0, response(line(next(replies)))))
    assert fr.read_attempt_by_job("o/r", 7, 2, [first]) == {"unit": ["tests/a.py::known"]}
    assert fr.read_attempt_by_job("o/r", 7, 2, [first | changes]) == {"unit": ["tests/a.py::new"]}


@pytest.mark.parametrize("jobs", [
    [job(47, "unit", [step(4, "test")]) | {"run_attempt": 1}],
    [job(47, "unit", [step(4, "test")]) | {"run_id": 8}],
    [job(47, "unit", []), job(47, "success", [], "success")],
    [job(47, "unit", []), job(48, "unknown", [], None)],
    [job(47, "unknown", [], None)],
])
def test_conflicting_inventory_cannot_fall_back_or_classify_by_name(monkeypatch, tmp_path, jobs):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    monkeypatch.setattr(fr.hzlib, "jobs_payload", lambda *args: {"total_count": len(jobs), "jobs": jobs})
    monkeypatch.setattr(fr.hzlib, "_known_registry", lambda: [("unit", "omr0c", "fixture")])
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: pytest.fail("identity is contradicted"))
    monkeypatch.setattr(fr, "gh", lambda *args: pytest.fail("identity is contradicted"))
    assert fr.hzlib.classify_attempt(7, 2)[0] == "unknown"
    with pytest.raises(RuntimeError, match="failed-job log unavailable"):
        fr.read_attempt_by_job("o/r", 7, 2, jobs)
    assert not list(tmp_path.iterdir())


def test_no_failed_job_means_no_log_read(monkeypatch, tmp_path):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    monkeypatch.setattr(fr, "gh", lambda *args: pytest.fail("no failures"))
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: pytest.fail("no failures"))
    assert fr.read_attempt("o/r", 7, 2, [job(48, "lint", [], "success")]) == {"jobs": [], "tests": []}
    assert not list(tmp_path.iterdir())
