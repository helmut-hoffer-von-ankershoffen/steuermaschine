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


def test_read_attempt_targets_exact_failed_steps_and_caches_only_test_names(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    jobs = [job(47, "unit", [step(1, "setup", "success"), step(4, "test")]),
            job(48, "lint", [step(2, "lint", "success")], "success"), job(49, "gate", [step(3, "verdict")])]
    calls = []

    def look(path, *args, seconds):
        calls.append((path, args, seconds))
        text = "\x1b[31mFAILED tests/a.py::test_a - synthetic private text\x1b[0m" if "jobs/47/" in path else "aggregate failed"
        return 0, response("\ufeff" + line(text))

    monkeypatch.setattr(fr.hzlib, "look", look)
    monkeypatch.setattr(fr, "gh", lambda *args: pytest.fail("must not request the run archive"))
    assert fr.read_attempt("o/r", 7, 2, jobs) == {"jobs": ["unit", "gate"], "tests": ["tests/a.py::test_a"]}
    assert fr.read_attempt_by_job("o/r", 7, 2, jobs) == {"unit": ["tests/a.py::test_a"], "gate": []}
    flags = ("--allow-escape-sequences", "--include", "-H", "X-GitHub-Api-Version: 2026-03-10")
    assert calls == [("repos/o/r/actions/jobs/47/steps/4/logs", flags, 8), ("repos/o/r/actions/jobs/49/steps/3/logs", flags, 8)]
    (cache,) = list(tmp_path.rglob("*.json"))
    assert "synthetic private text" not in cache.read_text() and not list(tmp_path.rglob("*.log"))
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("reply", [
    (1, ""), (0, ""), (0, response('{"message": "Not Found"}\n')), (0, response(line("cut short")[:-1])),
    (0, response(line("complete line in partial body"), "206 Partial Content")),
])
def test_targeted_failure_discards_all_results_and_uses_the_attempt_archive(monkeypatch, tmp_path, reply):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    jobs = [job(47, "unit", [step(4, "test")]), job(49, "gate", [step(3, "verdict")])]
    monkeypatch.setattr(fr.hzlib, "look", lambda path, *args, **kw: (
        (0, response(line("FAILED tests/a.py::discard"))) if "jobs/47/" in path else reply))
    calls = []

    def archive(*args):
        calls.append(args)
        return "unit\ttest\t" + line("FAILED tests/a.py::archive") + "gate\tUNKNOWN STEP\t" + line("aggregate failed")

    monkeypatch.setattr(fr, "gh", archive)
    assert fr.read_attempt_by_job("o/r", 7, 2, jobs) == {"unit": ["tests/a.py::archive"], "gate": []}
    assert fr.read_attempt("o/r", 7, 2, jobs)["tests"] == ["tests/a.py::archive"]
    assert calls == [("run", "view", "7", "-R", "o/r", "--attempt", "2", "--log-failed")]


@pytest.mark.parametrize("jobs", [
    [job(47, "unit", [step(4, "test")]) | {"run_attempt": 1}],
    [job(47, "unit", [step(4, "test")]) | {"run_id": 8}],
    [job(47, "unit", [step(4, "test"), step(4, "other")])],
    [job(47, "unit", [step(4, "test"), step(5, "other"), step(6, "third")])],
])
def test_unproven_or_expensive_step_reads_fall_back_without_probing(monkeypatch, tmp_path, jobs):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: pytest.fail("uncertain or over-budget targeting"))
    monkeypatch.setattr(fr, "gh", lambda *args: "unit\tUNKNOWN STEP\t" + line("FAILED tests/a.py::archive"))
    assert fr.read_attempt("o/r", 7, 2, jobs)["tests"] == ["tests/a.py::archive"]


@pytest.mark.parametrize("log", ["", "unit\ttest\t" + line("FAILED tests/a.py::partial")])
def test_failed_or_partial_archive_is_not_cached(monkeypatch, tmp_path, log):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    jobs = [job(47, "unit", [step(4, "test"), step(7, "post")])]
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: (1, ""))
    monkeypatch.setattr(fr, "gh", lambda *args: log)
    with pytest.raises(RuntimeError, match="failed-job log unavailable"):
        fr.read_attempt_by_job("o/r", 7, 2, jobs)
    assert fr.read_attempt("o/r", 7, 2, jobs) == {"jobs": ["unit"], "tests": []}
    assert not list(tmp_path.iterdir())


def test_classifier_requires_all_unknown_jobs_to_have_only_known_tests(monkeypatch, tmp_path):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    jobs = [job(47, "unit", [step(4, "test")]), job(49, "web", [step(3, "test")])]
    monkeypatch.setattr(fr.hzlib, "load", lambda name: fr)
    monkeypatch.setattr(fr.hzlib, "_attempt_jobs", lambda *args: jobs)
    monkeypatch.setattr(fr.hzlib, "_aggregate", lambda: "gate")
    monkeypatch.setattr(fr.hzlib, "_known_registry", lambda: [])
    monkeypatch.setattr(fr.hzlib, "flaky_node_ids", lambda: {"tests/a.py::known": "omr0c"})
    monkeypatch.setattr(fr.hzlib, "look", lambda path, *args, **kw: (0, response(line(
        "FAILED tests/a.py::known" if "/47/" in path else "FAILED tests/b.py::new"))))
    monkeypatch.setattr(fr, "gh", lambda *args: pytest.fail("direct reads were complete"))
    assert fr.hzlib.classify_attempt(7, 2)[0] == "unknown"
    assert fr.read_attempt_by_job("o/r", 7, 2, jobs) == {"unit": ["tests/a.py::known"], "web": ["tests/b.py::new"]}


def test_no_failed_job_means_no_log_read(monkeypatch, tmp_path):
    monkeypatch.setattr(fr, "CACHE", tmp_path)
    monkeypatch.setattr(fr, "gh", lambda *args: pytest.fail("no failures"))
    monkeypatch.setattr(fr.hzlib, "look", lambda *args, **kw: pytest.fail("no failures"))
    assert fr.read_attempt("o/r", 7, 2, [job(48, "lint", [], "success")]) == {"jobs": [], "tests": []}
    assert not list(tmp_path.iterdir())
