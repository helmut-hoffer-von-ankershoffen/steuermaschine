"""`sm check` on a steuermaschine worktree: its own hosted static gate and the touched tests, as on a hosted runner.
A scripted machine; no real git, uv or bin/check runs."""

import json

from test_native_preflight import HEAD, MAIN, Machine, core, rt  # noqa: F401  (core and rt are fixtures)

from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import check
from steuermaschine_heinzel.native.check_lib import sm_repo

CHANGED = "\n".join([
    "plugins/heinzel/src/steuermaschine_heinzel/native/check_lib/cheap.py",
    "src/steuermaschine/runlock.py",
    "tests/test_core_runlock_extra.py",
    "docs/DESIGN.md",
])


def sm_tree(wt):
    for name in ("plugins/heinzel/tests/test_native_check.py", "plugins/heinzel/tests/test_native_check_cheap.py", "plugins/heinzel/tests/test_native_checkpoint.py",
                 "plugins/heinzel/tests/moved/test_native_check_old.py", "tests/test_core_runlock.py", "tests/test_core_runlock_extra.py", "bin/check"):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("")
    (wt / ".git").touch()
    return Machine().on("remote get-url origin", "git@github.com:example/steuermaschine.git").on("git diff --name-only", CHANGED).on("git status --porcelain", "")


def report(done):
    return check.HeadCheck.model_validate(json.loads(done.stdout))


def test_the_touched_tests_are_the_changed_ones_and_the_owners_of_a_changed_module(core):  # noqa: F811
    sm_tree(core)
    assert sm_repo.touched_tests(core, CHANGED.splitlines()) == [
        "plugins/heinzel/tests/test_native_check.py", "plugins/heinzel/tests/test_native_check_cheap.py", "plugins/heinzel/tests/moved/test_native_check_old.py",
        "tests/test_core_runlock.py", "tests/test_core_runlock_extra.py",
    ]  # test_native_checkpoint.py belongs to another area
    assert sm_repo.touched_tests(core, ["tests/test_core_gone.py", "README.md"]) == []
    assert sm_repo.is_sm("example/steuermaschine") and not sm_repo.is_sm("example/heinzel") and not sm_repo.is_sm("example/steuermaschine-fork")


def test_a_steuermaschine_worktree_runs_its_hosted_static_gate_and_the_touched_tests_as_on_a_runner(core, rt):  # noqa: F811
    machine = sm_tree(core)
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready and not found.receipt and "no check receipt" in found.receipt_note
    assert [s.name for s in found.steps] == ["tree", "static", "tests", "bound"]
    assert found.title.startswith(f"sm check {HEAD[:9]} (feat/thing) in the steuermaschine repository vs origin/main {MAIN[:9]}")
    (_, cwd, env), = machine.ran("bin/check --hosted-static")
    assert cwd == str(core) and env["HZ_GATE_HELD"]  # through the run lock, in the worktree
    (tests, _, env), = machine.ran("uv run --quiet pytest")
    assert tests[-5:] == sm_repo.touched_tests(core, CHANGED.splitlines()) and env["GIT_CONFIG_GLOBAL"] == "/dev/null" and env["TZ"] == "UTC"
    assert not machine.ran("scoped_checks") and not machine.ran("affected.py")  # nothing of Core's is asked
    assert runtime.providers.store.load(check.SUMMARY_KIND, HEAD) is None


def test_a_red_static_gate_or_test_fails_the_check_with_its_output_and_options_of_core_are_refused(core, rt):  # noqa: F811
    machine = sm_tree(core).on("bin/check --hosted-static", Result(1, "check: FAIL ruff (core, examples, core tests)\n", ""))
    machine.on("uv run --quiet pytest", Result(1, "FAILED tests/test_core_runlock.py::test_x\n", ""))
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert not found.ready and [f.step for f in found.failures] == ["static", "tests"]
    assert "check: FAIL ruff" in found.failures[0].message and "FAILED tests/test_core_runlock.py::test_x" in found.failures[1].message
    done = invoke(rt(sm_tree(core)), ["check", str(core), "--extended"])
    assert done.exit_code == 2 and "takes only --base" in done.stderr


def test_a_dirty_or_empty_head_and_a_module_without_a_test_are_named(core, rt):  # noqa: F811
    machine = sm_tree(core).on("git status --porcelain", " M src/steuermaschine/x.py").on("git rev-list --count", "0")
    machine.on("git diff --name-only", "src/steuermaschine/nothing_tests_this.py")
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert [f.step for f in found.failures] == ["tree", "tree"]
    tests = next(s for s in found.steps if s.name == "tests")
    assert tests.detail == "no touched test file" and "no test touched or owning them" in tests.data["warnings"][0]
    assert not machine.ran("uv run --quiet pytest")


def test_a_steuermaschine_worktree_without_a_merge_base_is_refused(core, rt):  # noqa: F811
    machine = sm_tree(core).on("git merge-base", Result(1, "", "fatal"))
    done = invoke(rt(machine), ["check", str(core)])
    assert done.exit_code == 2 and "no merge-base with origin/main" in done.stderr
