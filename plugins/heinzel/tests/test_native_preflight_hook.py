"""What `sm check` takes over from Core's pre-push hook and the first CI lane (preflight_lib/head.py): the hook's type-check commands,
its own selection of unit tests, and the repository-wide standards tests. Every command is a fake."""
import pytest

from steuermaschine.preflight import FAIL, WARN
from steuermaschine_heinzel.native.preflight_lib import head as p


def tree(core, files):
    for path, text in files.items():
        (core / path).parent.mkdir(parents=True, exist_ok=True)
        (core / path).write_text(text)


class Fake:
    """The run lock and the process runner: every command is recorded with its directory; `answer` gives (exit, output)."""

    def __init__(self, answer=lambda cmd: (0, "")):
        self.calls, self.answer = [], answer

    def __call__(self, cmd, cwd=None, **_):
        self.calls.append((list(cmd), cwd))
        return self.answer(cmd)


@pytest.fixture
def core(tmp_path):
    wt = tmp_path / "core"
    tree(wt, {"tests/unit/standards_test.py": ""})  # no Core list: the setting applies
    return wt


def standards(core, fake=None):
    return p.step_standards(p.Ctx(wt=core, gate=fake or Fake()))


# ---- types: the hook's commands --------------------------------------------------------------------------------------

def test_the_type_commands_are_read_from_the_hook_script(core):
    assert [n for n, _ in p.hook_types(core)[0]] == ["mypy", "pyright"] and p.hook_types(core)[1]  # no hook script: the defaults, nothing to warn about
    tree(core, {p.HOOK_SCRIPT: "TYPES = '\"&mypy=uv run mypy --strict\" \"&ty=uv run ty check\"'\n"})
    assert p.hook_types(core) == ([("mypy", ["uv", "run", "mypy", "--strict"]), ("ty", ["uv", "run", "ty", "check"])], True)
    tree(core, {p.HOOK_SCRIPT: "TYPES = compute()\n"})
    assert p.hook_types(core)[1] is False


# ---- related: the hook's own selection -------------------------------------------------------------------------------

@pytest.mark.parametrize(("rc", "out", "tests", "why"), [
    (0, "tests/unit/a_test.py\ntests/unit/m/b_test.py\n", ["tests/unit/a_test.py", "tests/unit/m/b_test.py"], ""),
    (0, "", [], ""),
    (0, "ALL\n", None, ""),  # it cannot tell: the unit suite
    (0, "warning: x\nALL\n", None, "ALL among other lines"),  # a notice next to ALL never means zero tests
    (0, "warning: something\n", None, "no test path"),
    (1, "", None, "related_tests.py failed (exit 1)")])
def test_the_selection_is_what_the_core_script_prints_and_an_odd_answer_is_never_zero_tests(core, rc, out, tests, why):
    fake = Fake(lambda cmd: (rc, out))
    found, said = p.hook_selection(p.Ctx(wt=core, sh=fake), ["src/heinzel/m.py"])
    assert found == tests and why in said and bool(said) is bool(why)
    (asked, cwd), = fake.calls
    assert asked[:3] == ["sh", "-c", 'exec "$@" 2>/dev/null'] and asked[-2:] == [p.RELATED_SCRIPT, "src/heinzel/m.py"] and cwd == core  # standard output only


# ---- standards -------------------------------------------------------------------------------------------------------

def test_a_long_list_of_standards_runs_in_several_sessions_of_four_workers(core):
    """106 files in one session took 123 s of the 150 s a command may take, at load 45."""
    names = [f"tests/unit/rules/r{n:03}_test.py" for n in range(120)]
    tree(core, {**dict.fromkeys(names, ""), p.STANDARDS_FILE: "tests/unit/rules/*_test.py\n"})
    fake = Fake()
    assert standards(core, fake).detail == "120 repository-wide standards test file(s)"
    ran = [cmd for cmd, _ in fake.calls]
    assert [sum(word in names for word in cmd) for cmd in ran] == [55, 55, 10]
    assert sorted(word for cmd in ran for word in cmd if word in names) == names and all(cmd[cmd.index("-n") + 1] == "4" for cmd in ran)


def test_a_failing_standards_test_fails_the_head_and_the_web_ones_run_from_the_repository_root(core):
    tree(core, {"web/src/test/terminal-standards.test.ts": ""})
    fake = Fake(lambda cmd: (1, "FAILED standards_test\n") if "pytest" in cmd else (0, ""))
    found = standards(core, fake)
    assert found.status == FAIL and "standards tests failed (exit 1): tests/unit/standards_test.py" in found.failures[0][0]
    vitest, cwd = next(call for call in fake.calls if "vitest" in call[0])
    assert "src/test/terminal-standards.test.ts" in vitest and "scripts/web_build.py" in vitest and cwd == core  # the script path is relative to it


def test_no_slot_of_the_run_lock_is_a_failure_that_says_wait(core):
    assert "exit 75 = WAIT" in standards(core, Fake(lambda cmd: (75, ""))).failures[0][0]


def test_an_empty_standards_set_fails_in_every_form(core):
    (core / "tests/unit/standards_test.py").unlink()
    assert "no standards test to run" in standards(core).failures[0][0]
    tree(core, {p.STANDARDS_FILE: "# nothing\n"})
    assert "lists no pattern" in standards(core).failures[0][0]


def test_a_core_standards_file_with_a_stale_pattern_fails_naming_it(core):
    tree(core, {p.STANDARDS_FILE: "tests/unit/standards_test.py\ntests/unit/gone_test.py  # stale\n"})
    fake = Fake()
    assert "tests/unit/gone_test.py" in standards(core, fake).failures[0][0] and fake.calls == []


def test_default_patterns_that_match_nothing_warn_visibly(core):
    found = standards(core)
    assert found.status == WARN and "with no file in this checkout" in found.data["warnings"][0]


def test_the_core_standards_file_replaces_the_setting(core):
    tree(core, {p.STANDARDS_FILE: "# only this\ntests/unit/standards_test.py  # one\n"})
    assert p.standards_globs(core, []) == (["tests/unit/standards_test.py"], True)
