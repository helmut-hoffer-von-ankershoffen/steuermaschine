"""`sm check` on a loaded machine: tests the suite of this tree ran are not run again, a failure of the load runs once more
by itself, and checks of two worktrees run one after the other (the three packages of 22 Dec 2026, each 25 minutes late)."""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from test_native_check import HEAD, core, invoke, report, rt, src_change  # noqa: F401 - fixtures

from steuermaschine import verdicts
from steuermaschine.protocols import Result
from steuermaschine.runlock import BY_LOAD
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import suite as native_suite
from steuermaschine_heinzel.native.check_lib import patient, slots
from steuermaschine_heinzel.native.check_lib import suite as evidence
from steuermaschine_heinzel.native.flakes_lib import ledger

COMMAND = native_suite.SuiteSettings().suite_command
RECEIPT = {"tree": "7" * 40, "command": COMMAND, "left_to_ci": ["tests/unit/heads/desktop_installation_test.py"]}
TIMED = "Failed: Timeout (>5.0s) from pytest-timeout."
# Core's time guard, 23 Dec 2026, load 25 to 60: the JUnit reason of an ERROR at the teardown, as pytest wrote it
STARVED = ('failed on teardown with "Waits too long: 8.0 s of wall time with 0.4 s of CPU time, and 5.2 s of wall time with 0.4 s of CPU time when repeated; '
           'the limit is 5 s"')
PYTEST = ("uv", "run", "pytest", "tests/unit/ci_test.py", "tests/unit/web_test.py", "-n", "auto", "-q")
SLOW, RACE = "tests/unit/ci_test.py::test_slow", "tests/unit/web_test.py::TestBoth::test_two_workers_keep_both_items"
CUT = "!!!!!!!!!!!! xdist.dsession.Interrupted: stopping after 1 failures !!!!!!!!!!!!!"
LIMIT = "!!!!!!!! xdist.dsession.Interrupted: session-timeout: 120.0 sec exceeded !!!!!!!!!"


def junit(path, failures, passed=1):
    """A report as pytest writes it with junit_family=xunit1."""
    root = ET.Element("testsuite")
    for n in range(passed):
        ET.SubElement(root, "testcase", classname="tests.unit.ok_test", name=f"test_{n}", file="tests/unit/ok_test.py")
    for test, message in failures.items():
        file, *classes, name = test.split("::")
        case = ET.SubElement(root, "testcase", classname=".".join([file.removesuffix(".py").replace("/", "."), *classes]), name=name, file=file, time="5.1")
        ET.SubElement(case, "failure", message=message)
    ET.ElementTree(root).write(path)


class Machine:
    """A gate that answers (exit, {failed test: reason}, output), a clock and a load that falls by itself."""

    def __init__(self, tmp_path, *answers, load=44.0, step=9.0):
        self.answers, self.load, self.step, self.at, self.ran, self.reasons, self.said, self.credited, self.kept = list(answers), load, step, 0.0, [], [], [], 0.0, []
        self.reports = tmp_path / "reports"

    def sleep(self, seconds):
        self.at += seconds
        self.load -= self.step

    def gate(self, cmd, cwd=None, env=None):
        self.ran.append(list(cmd))
        rc, failures, out = self.answers.pop(0)
        if failures is not None:
            junit(next(word.partition("=")[2] for word in cmd if word.startswith(("--junitxml=", "--junit-xml="))), failures)
        return rc, out

    def again(self, reason):
        self.reasons.append(reason)
        return self.gate

    def credit(self, seconds):
        self.credited += seconds

    def passed(self, *row):
        self.kept.append(row)

    def go(self, cmd=PYTEST):
        return patient.repeated(self.gate, patient.Repeat(self.again, lambda: self.load, 18, self.reports, lambda: self.at, self.sleep, self.said.append, self.credit,
                                                          self.passed, "sm check wt --rerun-flaky"))(cmd)


@pytest.mark.parametrize("reason", [TIMED, "subprocess.TimeoutExpired: Command '['make', '-n']' timed out after 4 seconds", "TimeoutError", "asyncio.exceptions.TimeoutError: x",
                                    "failed on setup with \"worker 'gw1' crashed while running 'tests/unit/ci_test.py::test_slow'\"",
                                    'failed on setup with "Failed: Timeout (>1.0s) from pytest-timeout."'])
def test_only_the_tests_the_load_failed_run_again_and_are_named(tmp_path, reason):
    m = Machine(tmp_path, (1, {SLOW: reason}, "1 failed, 40 passed"), (0, {}, "1 passed"), step=2.0)
    assert m.go() == (0, "1 passed") and m.load <= 33
    first, second = m.ran
    assert first[: len(PYTEST)] == list(PYTEST) and second[:3] == ["uv", "run", "pytest"] and second[-1] == SLOW and "tests/unit/web_test.py" not in second
    (cmd, _cwd, _env, why, failures, load), = m.kept
    assert cmd == first and [f.test for f in failures] == [SLOW] and load == 44.0 and why == m.reasons[0]
    assert why.startswith(BY_LOAD) and SLOW in why and "at 44, again at 32" in why
    assert m.credited == m.at == 30 and all(SLOW in line for line in m.said) and "passed on the repeat" in m.said[-1]


def test_a_failure_for_another_reason_stays_failed_and_nothing_runs_again(tmp_path):
    """Review of fe73fda, B1: a race in the same command passed as READY, because a repeat of the whole command decided."""
    m = Machine(tmp_path, (1, {SLOW: TIMED, RACE: "AssertionError: one worker lost its item (Timeout >5.0s)"}, "2 failed"))
    rc, out = m.go()
    assert rc == 1 and len(m.ran) == 1 and not m.kept and RACE in out and "did not fail by the load" in out and SLOW not in out.splitlines()[-1]


@pytest.mark.parametrize(("out", "failures"), [(CUT, {SLOW: TIMED}), (LIMIT, {}), (LIMIT, {SLOW: TIMED})])
def test_a_session_that_was_cut_short_runs_again_as_a_whole(tmp_path, out, failures):
    """With -x or a session limit there are tests nobody has seen: the same command, which the run lock lets through once."""
    m = Machine(tmp_path, (2, failures, out), (0, {}, "41 passed"))
    assert m.go() == (0, "41 passed") and m.ran[1] == m.ran[0] and m.kept[0][0] is None and len(m.kept[0][4]) == len(failures)
    m = Machine(tmp_path, (2, {**failures, RACE: "assert 1 == 2"}, out))
    assert m.go()[0] == 2 and len(m.ran) == 1


def test_a_test_that_only_waited_was_starved_by_the_load(tmp_path):
    """Three pushes stopped by it in one night: every CPU second went to the runner VMs."""
    m = Machine(tmp_path, (1, {SLOW: STARVED}, "1465 passed, 1 error"), (0, {}, "1 passed"))
    assert m.go()[0] == 0 and len(m.ran) == 2 and m.ran[1][-1] == SLOW and [f.test for f in m.kept[0][4]] == [SLOW]


@pytest.mark.parametrize(("reason", "load"), [
    (STARVED, True), ("Waits too long: 6.1 s of wall time with 0.2 s of CPU time, and 5.4 s of wall time with 2.5 s of CPU time when repeated; the limit is 5 s", True),
    ("Over the limit of 5 s: 9.0 s of wall time with 0.3 s of CPU time; this kind of test can't be repeated to tell a stall", True),
    ("Over the limit of 5 s: 9.0 s of wall time with 6.3 s of CPU time; this kind of test can't be repeated to tell a stall", False),
    ("Waits too long: 6.1 s of wall time with 4.8 s of CPU time, and 5.4 s of wall time with 0.4 s of CPU time when repeated; the limit is 5 s", False),  # nearly all of its limit
    ("Too slow: 8.0 s of wall time with 5.4 s of CPU time; the limit is 5 s of CPU time", False),
    ("Too slow: 8.0 s of wall time with 0.4 s of CPU time, and 9.2 s of wall time with 5.1 s of CPU time when repeated; the limit is 5 s", False),
    ("AssertionError: Waits too long: 8.0 s of wall time with 0.4 s of CPU time; the limit is 5 s", False), ("Waits too long", False)])
def test_little_cpu_time_is_the_load_and_much_of_it_never(reason, load):
    assert patient.by_load(reason) is load


def test_below_the_runner_vms_one_per_core_is_load_enough(tmp_path):
    assert patient.usual(18, False) == 18 and patient.usual(18, True) == 9
    for cores, runs in ((patient.usual(18, False), 1), (patient.usual(18, True), 2)):
        m = Machine(tmp_path, (1, {SLOW: STARVED}, "x"), (0, {}, "y"), load=18.0)
        patient.repeated(m.gate, patient.Repeat(m.again, lambda m=m: m.load, cores, m.reports, lambda m=m: m.at, m.sleep, m.said.append, m.credit, m.passed, "h"))(PYTEST)
        assert len(m.ran) == runs


def test_a_second_failure_is_the_result_whatever_its_reason(tmp_path):
    for reason in (TIMED, "assert 1 == 2"):
        m = Machine(tmp_path, (1, {SLOW: TIMED}, "first"), (1, {SLOW: reason}, "second"))
        rc, out = m.go()
        assert rc == 1 and len(m.ran) == 2 and not m.kept and out.startswith("second") and SLOW in out


@pytest.mark.parametrize(("answer", "load", "cmd"), [
    ((1, {RACE: "assert 1 == 2"}, "x"), 44.0, PYTEST), ((0, {}, "x"), 44.0, PYTEST), ((1, {SLOW: TIMED}, "x"), 12.0, PYTEST), ((1, None, TIMED), 44.0, PYTEST),
    ((2, {}, "!!!!! Interrupted: 1 error during collection !!!!!"), 44.0, PYTEST), ((1, None, TIMED), 44.0, ("uv", "run", "ruff")), ((75, None, "x"), 44.0, PYTEST),
    ((124, {SLOW: TIMED}, "x"), 44.0, PYTEST), ((2, None, f"sm gate: refusing: {TIMED}"), 44.0, PYTEST)])
def test_everything_else_runs_once(tmp_path, answer, load, cmd):
    m = Machine(tmp_path, answer, load=load)
    assert m.go(cmd) == (answer[0], answer[2]) and len(m.ran) == 1 and not m.reasons


def test_a_report_of_an_earlier_run_is_never_read(tmp_path):
    m = Machine(tmp_path, (1, {SLOW: TIMED}, "x"), load=5.0)
    m.go()
    m.answers, m.load = [(1, None, "the session broke before a report")], 44.0
    assert m.go()[0] == 1 and len(m.ran) == 2 and m.ran[0] == m.ran[1]  # the same words, so the run lock knows a repeat


def test_a_command_with_its_own_report_runs_again_as_a_whole(tmp_path):
    own = tmp_path / "own.xml"
    m = Machine(tmp_path, (1, {SLOW: TIMED}, "x"), (0, {}, "y"))
    assert m.go((*PYTEST, f"--junitxml={own}")) == (0, "y") and m.ran[0] == m.ran[1] == [*PYTEST, f"--junitxml={own}"] and own.is_file()


def test_a_load_that_stays_high_repeats_nothing_and_names_the_way(tmp_path):
    m = Machine(tmp_path, (1, {SLOW: TIMED}, "x"), step=0.0)
    rc, out = m.go()
    assert rc == 1 and len(m.ran) == 1 and "did not fall below 33 within 600 s" in out and out.endswith("sm check wt --rerun-flaky")


def test_a_repeat_the_run_lock_refuses_leaves_the_first_failure(tmp_path):
    rc, out = Machine(tmp_path, (2, {SLOW: TIMED}, CUT), (2, None, "sm gate: refusing: already had its one rerun")).go()
    assert rc == 2 and out.startswith(CUT) and "already had its one rerun" in out


def test_with_a_real_pytest_a_race_beside_a_time_limit_is_not_ready(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/both_test.py").write_text("""import pathlib, pytest
SEEN = pathlib.Path(__file__).with_suffix(".seen")
def test_slow():
    first = not SEEN.exists(); SEEN.touch()
    if first: raise TimeoutError
class TestBoth:
    @pytest.mark.parametrize("n", ["a b", "é[1]"])
    def test_item(self, n):
        if RACE and SEEN.exists() and not SEEN.with_suffix(".two").exists():
            SEEN.with_suffix(".two").touch(); raise AssertionError("one worker lost its item")
""")
    def gate(cmd, cwd=None, env=None):
        done = subprocess.run([sys.executable, "-m", *cmd[2:]], cwd=tmp_path, capture_output=True, text=True, env={**os.environ, "PYTEST_ADDOPTS": ""}, check=False)
        return done.returncode, done.stdout

    for race, ready in ((True, False), (False, True)):
        source = tmp_path / "tests/both_test.py"
        source.write_text(source.read_text().replace("if RACE", f"if {race}").replace(f"if {not race}", f"if {race}"))
        (tmp_path / "tests/both_test.seen").unlink(missing_ok=True)
        m = Machine(tmp_path)
        m.gate = gate
        rc, out = m.go(("uv", "run", "pytest", "tests/both_test.py", "-q", "-p", "no:cacheprovider"))
        assert (rc == 0) is ready and len(m.kept) == ready and ("test_item" in out) is race, out


# ----------------------------------------------------------------------------- the suite receipt of this tree
def test_no_test_file_the_suite_ran_is_run_again(tmp_path):
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "tests/unit/heads").mkdir()
    for name, text in (("a", ""), ("b", ""), ("slow", "pytestmark = pytest.mark.perf"), ("heads/desktop_installation", "")):
        (tmp_path / f"tests/unit/{name}_test.py").write_text(text)
    ran, said = [], []
    gate = patient.covered(lambda cmd, cwd=None, env=None: ran.append(list(cmd)) or (0, "ran"), RECEIPT, tmp_path, said.append)
    a, b, slow, desktop, e2e = "tests/unit/a_test.py", "tests/unit/b_test.py", "tests/unit/slow_test.py", RECEIPT["left_to_ci"][0], "tests/e2e/x_test.py"
    assert gate(["uv", "run", "pytest", a, b, "-n", "auto"])[0] == 0 and not ran and "2 test file(s) not run again: the suite receipt of tree 777777777777" in said[0]
    gate(["uv", "run", "pytest", a, slow, desktop, e2e, "tests/unit/gone_test.py", "-x"])
    assert ran == [["uv", "run", "pytest", slow, desktop, e2e, "tests/unit/gone_test.py", "-x"]]
    for other in (["uv", "run", "pytest", a, "--junitxml=/tmp/r.xml"], ["uv", "run", "ruff", a], ["uv", "run", "pytest", "-m", "unit"], ["uv", "run", "pytest", f"{a}::test_x"]):
        gate(other)
        assert ran[-1] == other


def test_the_check_of_a_tree_with_a_suite_receipt_runs_no_covered_test(core, rt):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)
    tree = runtime.providers.commands.run(["git", "-C", str(core), "rev-parse", "HEAD^{tree}"]).out.strip()
    runtime.providers.store.put_receipt(evidence.RECEIPT, evidence.key(tree, COMMAND), {**RECEIPT, "tree": tree})
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    assert report(done).ready and report(done).receipt, done
    assert not [call for call in machine.ran("pytest") if any(word.startswith("tests/unit/x_test") for word in call[0])] and "not run again" in done.stderr


# ----------------------------------------------------------------------------- the whole command
def watched_pause(monkeypatch):
    """A list that is not empty while `check` has given the writers' lock back."""
    paused = []

    @contextmanager
    def pause():
        paused.append(True)
        try:
            yield
        finally:
            paused.pop()

    monkeypatch.setattr("steuermaschine_heinzel.native.check.writers_paused", pause)
    return paused


def test_sm_check_repeats_a_failure_of_the_load_itself_and_says_so_in_the_receipt(core, rt, monkeypatch):  # noqa: F811
    monkeypatch.setattr("steuermaschine_heinzel.native.check.machine", lambda: SimpleNamespace(cores=18))
    test, ran = "tests/unit/x_test.py::test_x", []

    def pytest_run(argv):
        ran.append(argv)
        junit(next(word.partition("=")[2] for word in argv if word.startswith("--junit-xml=")), {test: TIMED} if len(ran) == 1 else {})
        return Result(1, "1 failed", "") if len(ran) == 1 else "1 passed"

    machine = src_change(core, **{"tests/unit/x_test.py": pytest_run})
    runtime = rt(machine)
    paused, written = watched_pause(monkeypatch), []
    record = native_suite.record_flaky
    monkeypatch.setattr(native_suite, "record_flaky", lambda *a, **k: (written.append(bool(paused)), record(*a, **k))[1])
    # 20 when the check starts, 44 while its tests run, 20 again once it waited for that
    monkeypatch.setattr("steuermaschine_heinzel.native.check.start_load", lambda *_a: 44.0 if ran and not runtime.providers.clock.slept else 20.0)
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    assert report(done).ready and report(done).receipt, done
    assert ran[1][-1] == test and f"passed on the repeat at load 20: {test}" in done.stderr
    assert verdicts.check_receipt(runtime.providers.store, HEAD)[0]["rerun_flaky"].startswith(f"{BY_LOAD}{test} at 44, again at 20")
    assert written == [False]  # review of c407707, S5: with the writers' lock held
    (seen,) = ledger.rows(statedir.path(ledger.FILE))
    assert (seen["test"], seen["load"], seen["head"], seen["message"]) == (test, 44.0, HEAD, TIMED)
    assert report(invoke(runtime, ["--format", "json", "check", str(core)])).ready and len(ran) == 3  # the run lock does not refuse the tree as a failed one


def test_a_check_that_waits_for_its_turn_does_not_hold_the_writers_lock(core, rt, monkeypatch):  # noqa: F811
    """Review of fe73fda, S1: checks that wait for each other, now up to 30 minutes, kept the live sm from being switched."""
    paused, seen = watched_pause(monkeypatch), []
    machine = src_change(core, **{"tests/unit/x_test.py": lambda argv: seen.append(("tests", bool(paused))) or "1 passed"})
    runtime = rt(machine)
    clock, loads = runtime.providers.clock, iter([99.0, 99.0])
    sleep = clock.sleep
    clock.sleep = lambda seconds: (seen.append(("wait", bool(paused))), sleep(seconds))[1]
    monkeypatch.setattr("steuermaschine_heinzel.native.check.start_load", lambda *_a: next(loads, 1.0))
    assert report(invoke(runtime, ["--format", "json", "check", str(core)])).ready
    assert set(seen) == {("wait", True), ("tests", True)} and not paused


def test_checks_of_core_worktrees_run_one_after_the_other(tmp_path):
    said: list[str] = []
    quiet = {"demote": lambda: None, "load": lambda: 1.0, "at_once": slots.AT_ONCE}
    with (slots.pool(tmp_path, **quiet) as first,
          slots.pool(tmp_path, wait=2.0, sleep=lambda _s: None, clock=iter(range(9)).__next__, say=said.append, **quiet) as second):
        assert first.granted and not second.granted and "another check runs; waiting in line" in said[0]
