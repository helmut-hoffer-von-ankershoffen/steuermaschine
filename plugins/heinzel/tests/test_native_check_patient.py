"""`sm check` on a loaded machine: tests the suite of this tree ran are not run again, a failure of the load runs once more
by itself, and checks of two worktrees run one after the other (the three packages of 22 Dec 2026, each 25 minutes late)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_native_check import HEAD, core, invoke, report, rt, src_change  # noqa: F401 - fixtures

from steuermaschine import verdicts
from steuermaschine.protocols import Result
from steuermaschine.runlock import BY_LOAD
from steuermaschine_heinzel.native import suite as native_suite
from steuermaschine_heinzel.native.check_lib import patient, slots
from steuermaschine_heinzel.native.check_lib import suite as evidence

COMMAND = native_suite.SuiteSettings().suite_command
RECEIPT = {"tree": "7" * 40, "command": COMMAND, "left_to_ci": ["tests/unit/heads/desktop_installation_test.py"]}
TIMED = "E   Failed: Timeout (>5.0s) from pytest-timeout."


class Machine:
    """A gate, a clock and a load that falls by itself."""

    def __init__(self, *answers, loads=(44.0,), step=0.0):
        self.answers, self.load_now, self.step, self.at, self.ran, self.reasons, self.said, self.credited, self.kept = list(answers), loads[0], step, 0.0, [], [], [], 0.0, []

    def now(self):
        return self.at

    def sleep(self, seconds):
        self.at += seconds
        self.load_now -= self.step

    def gate(self, cmd, cwd=None, env=None):
        self.ran.append(list(cmd))
        return self.answers.pop(0)

    def again(self, reason):
        self.reasons.append(reason)
        return self.gate

    def credit(self, seconds):
        self.credited += seconds

    def go(self, cmd=("uv", "run", "pytest", "tests/unit/ci_test.py")):
        return patient.repeated(self.gate, self.again, lambda: self.load_now, 18, self, self.said.append, self.credit, self.kept.append, "sm check wt --rerun-flaky")(cmd)


@pytest.mark.parametrize("out", [TIMED, "[gw3] node down: Not properly terminated", "worker 'gw1' crashed while running", "subprocess.TimeoutExpired: Command '['make', '-n']' timed out",
                                 "!!!!! session-timeout: 120.0 sec exceeded !!!!!"])
def test_a_failure_of_the_load_runs_once_more_when_the_load_is_lower(out):
    m = Machine((1, out), (0, "9 passed"), step=2.0)
    assert m.go() == (0, "9 passed") and len(m.ran) == 2 and m.load_now <= 33
    assert m.reasons == m.kept and m.reasons[0].startswith(BY_LOAD) and "at load 44, again at 32" in m.reasons[0]
    assert m.credited == m.at == 30 and "runs once more under load 33" in m.said[0]


def test_a_second_failure_is_the_result():
    assert Machine((1, TIMED), (1, "E   assert 1 == 2"), step=9.0).go() == (1, "E   assert 1 == 2")


@pytest.mark.parametrize(("answer", "load", "cmd"), [
    ((1, "E   assert 1 == 2"), 44.0, ("uv", "run", "pytest")), ((0, "9 passed"), 44.0, ("uv", "run", "pytest")), ((1, TIMED), 12.0, ("uv", "run", "pytest")),
    ((1, TIMED), 44.0, ("uv", "run", "ruff")), ((75, TIMED), 44.0, ("uv", "run", "pytest")), ((2, f"sm gate: refusing: {TIMED}"), 44.0, ("uv", "run", "pytest"))])
def test_everything_else_runs_once(answer, load, cmd):
    m = Machine(answer, loads=(load,))
    assert m.go(cmd) == answer and len(m.ran) == 1 and not m.reasons


def test_a_load_that_stays_high_repeats_nothing_and_names_the_way():
    m = Machine((1, TIMED))
    rc, out = m.go()
    assert rc == 1 and len(m.ran) == 1 and out.startswith(TIMED) and "did not fall below 33 within 600 s" in out and out.endswith("sm check wt --rerun-flaky")


def test_a_repeat_the_run_lock_refuses_leaves_the_first_failure():
    rc, out = Machine((1, TIMED), (2, "sm gate: refusing: already had its one rerun"), step=9.0).go()
    assert rc == 1 and TIMED in out and "already had its one rerun" in out


# ----------------------------------------------------------------------------- the suite receipt of this tree
def test_no_test_file_the_suite_ran_is_run_again(tmp_path):
    (tmp_path / "tests/unit").mkdir(parents=True)
    for name, text in (("a", ""), ("b", ""), ("slow", "pytestmark = pytest.mark.perf")):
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
def test_sm_check_repeats_a_failure_of_the_load_itself_and_says_so_in_the_receipt(core, rt, monkeypatch):  # noqa: F811
    monkeypatch.setattr("steuermaschine_heinzel.native.check.machine", lambda: SimpleNamespace(cores=18))
    answers = [Result(1, TIMED, "")]
    machine = src_change(core, **{"tests/unit/x_test.py": lambda argv: answers.pop() if answers else "1 passed"})
    runtime = rt(machine)
    # 20 when the check starts, 44 while its tests run, 20 again once it waited for that
    monkeypatch.setattr("steuermaschine_heinzel.native.check.start_load", lambda *_a: 44.0 if machine.ran("pytest") and not runtime.providers.clock.slept else 20.0)
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    assert report(done).ready and report(done).receipt, done
    assert verdicts.check_receipt(runtime.providers.store, HEAD)[0]["rerun_flaky"].startswith(f"{BY_LOAD}Timeout (>")


def test_checks_of_core_worktrees_run_one_after_the_other(tmp_path):
    said: list[str] = []
    quiet = {"demote": lambda: None, "load": lambda: 1.0, "at_once": slots.AT_ONCE}
    with (slots.pool(tmp_path, **quiet) as first,
          slots.pool(tmp_path, wait=2.0, sleep=lambda _s: None, clock=iter(range(9)).__next__, say=said.append, **quiet) as second):
        assert first.granted and not second.granted and "another check runs; waiting in line" in said[0]
