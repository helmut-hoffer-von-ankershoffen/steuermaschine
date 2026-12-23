"""What passed for a commit is not run again, and only for exactly that state (check_lib/parts.py)."""

import os
import subprocess
import time

import pytest

from steuermaschine_heinzel.native.check_lib import parts

HEAD, STATE = "a" * 40, {"base": "b" * 40, "worktree": "/w", "tools": ["rules 1", "uv 1"]}
TESTS = ["uv", "run", "pytest", "tests/unit/a_test.py", "-q"]


class Store:
    def __init__(self):
        self.rows = {}

    def load(self, kind, key):
        return self.rows.get((kind, key))

    def save(self, kind, key, value):
        self.rows[kind, key] = value


class World:
    def __init__(self):
        self.store, self.time, self.ran, self.said, self.rc, self.around = Store(), 1000.0, [], [], 0, ("same", 1)

    def gate(self, cmd, cwd=None, env=None):
        self.ran.append([str(word) for word in cmd])
        return self.rc, "out"

    def parts(self, head=HEAD, on=True, fresh=False, repeats=lambda: 0, **state):
        return parts.Parts(self.store, lambda: self.time, self.said.append, head, {**STATE, **state}, lambda: self.around, on=lambda: on, repeats=repeats, fresh=fresh)

    def check(self, cmd=TESTS, end=True, during=None, **more):
        """One check that runs CMD; END: its last step found commit and tree unchanged; DURING: what is around it when it ends."""
        run = self.parts(**more)
        done = run.kept(self.gate)(cmd)
        self.around = during or self.around
        if end:
            run.save()
        return done


def test_a_command_that_passed_runs_once_and_the_time_it_passed_is_known():
    world = World()
    assert world.check() == (0, "out")
    world.time += 600
    later = world.parts()
    assert later.oldest == 1600.0 and not later.used
    rc, out = later.kept(world.gate)(TESTS)
    assert rc == 0 and out.startswith("passed 10 min ago for this very commit") and len(world.ran) == 1 and world.said
    assert later.oldest == 1000.0 and list(later.used) == [" ".join(TESTS)]


@pytest.mark.parametrize("change", [{"head": "c" * 40}, {"base": "c" * 40}, {"worktree": "/other"}, {"tools": ["rules 1", "uv 2"]}, {"on": False}, {"fresh": True}])
def test_another_commit_base_worktree_or_tool_runs_everything_and_so_does_fresh(change):
    world = World()
    world.check()
    world.check(**change)
    assert len(world.ran) == 2 and not world.said


def test_what_a_fresh_run_passed_counts_for_the_next_one():
    world = World()
    world.check()
    world.time += 600
    world.check(fresh=True)
    world.time += 2000  # too late for the first run, not for the fresh one
    world.check()
    assert len(world.ran) == 2


def test_a_tree_that_changed_while_the_tests_ran_leaves_nothing_behind():
    world = World()
    world.check(end=False)
    world.check(on=False)  # not clean from the begin
    world.check()
    assert len(world.ran) == 3 and not world.said


def test_a_file_edited_and_put_back_while_the_tests_ran_leaves_nothing_behind():
    world = World()
    world.check(during=("other", 2))
    assert not world.store.rows and "was written while the checks ran" in world.said[0]
    world.check()
    assert len(world.ran) == 2


def test_the_first_run_of_a_fresh_worktree_installs_and_is_taken_over_all_the_same():
    world = World()
    world.check(during=("installed", 1))
    world.check()
    assert len(world.ran) == 1


def test_what_changed_between_two_runs_runs_everything():
    world = World()
    world.check()
    world.around = ("other", 1)
    world.check()
    assert len(world.ran) == 2


def test_an_install_during_a_later_run_keeps_only_what_passed_after_it():
    """The first run's pass was seen with the old packages: the second run's end must not vouch for it."""
    world, other = World(), [*TESTS, "-x"]
    world.check()
    world.check(other, during=("installed anew", 1))
    world.check()
    world.check(other)
    assert [cmd[-1] for cmd in world.ran] == ["-q", "-x", "-q"]


def test_after_35_minutes_it_runs_again_and_a_clock_that_went_back_proves_nothing():
    """The push hook counts its hour from the oldest part: with parts of 55 minutes it would repeat all of it."""
    for step, runs in ((2099, 1), (2101, 2), (-60, 2)):
        world = World()
        world.check()
        world.time += step
        world.check()
        assert len(world.ran) == runs, step


def test_taking_a_part_over_does_not_make_it_younger():
    world = World()
    for _ in range(4):
        world.check()
        world.time += 1000
    assert len(world.ran) == 2


@pytest.mark.parametrize("cmd", [
    ["uv", "run", "python", "scripts/web_build.py", "prepare"], ["uv", "run", "lint-imports"],  # quick, or a later step needs what it leaves
    [*TESTS, "--junitxml=/tmp/x/results.xml"], ["pnpm", "vitest", "run", "--outputFile.json=/tmp/r.json"]])  # the caller reads the report
def test_what_somebody_needs_the_result_of_always_runs(cmd):
    world = World()
    for _ in range(2):
        world.check(cmd)
    assert len(world.ran) == 2 and not world.store.rows


def test_what_failed_got_no_slot_or_ran_out_of_time_is_never_remembered():
    world = World()
    for rc in (1, 2, 75, 124):
        world.rc = rc
        assert world.check()[0] == rc
    assert len(world.ran) == 4 and not world.store.rows


def test_other_words_another_folder_or_another_environment_are_another_command():
    world = World()
    for _ in range(2):
        run = world.parts()
        for cmd, cwd, env in ((TESTS, "/w", None), ([*TESTS, "-x"], "/w", None), (TESTS, "/w/web", None), (TESTS, "/w", {"A": "1"})):
            run.kept(world.gate)(cmd, cwd=cwd, env=env)
        run.save()
    assert len(world.ran) == 4


def test_what_passed_only_on_its_repeat_or_by_a_suite_receipt_is_not_remembered():
    world, repeats = World(), []

    def twice(cmd, cwd=None, env=None):
        repeats.append("failed by the load")
        return world.gate(cmd)

    run = world.parts(repeats=lambda: len(repeats))
    assert run.kept(twice)(TESTS)[0] == 0
    run.kept(world.gate)([*TESTS, "-x"])  # the next one passed at once
    run.save()
    for cmd in (TESTS, [*TESTS, "-x"]):
        world.check(cmd)
    assert [cmd[-1] for cmd in world.ran] == ["-q", "-x", "-q"]


def test_a_record_that_cannot_be_read_is_none():
    state = {**STATE, "around": "same"}
    for broken in ({"state": state, "green": []}, {"state": state, "green": {"x": "soon"}}, ["x"], {}):
        world = World()
        world.store.rows[parts.KIND, HEAD] = broken
        world.check()
        assert len(world.ran) == 1


def git(worktree):
    def run(*args):
        done = subprocess.run(["git", "-C", str(worktree), "-c", "user.name=x", "-c", "user.email=x@localhost", *args], capture_output=True, text=True, check=False)
        return done.returncode, done.stdout

    return run


@pytest.fixture
def worktree(tmp_path):
    """A real repository with real packages beside it, and a file name that only `-z` prints as it is."""
    at = tmp_path / "wt"
    for name in ("src/a.py", "docs/Heinzelmännchen \"1\".md", ".venv/lib/python3.15/site-packages/x.py", "web/node_modules/.modules.yaml",
                 "src/heinzel/heads/web/static/index.html", "src/heinzel/heads/web/static/assets/app.js", "notes.txt"):
        (at / name).parent.mkdir(parents=True, exist_ok=True)
        (at / name).write_text("1")
    for words in (("init", "-q"), ("add", "src/a.py", "docs"), ("commit", "-q", "-m", "x")):
        assert git(at)(*words)[0] == 0, words
    time.sleep(0.01)
    return at


def seen(worktree, **environ):
    return parts.around(worktree, {"PATH": "/a:/b", "HOME": "/h", **environ}, git(worktree))


def test_a_variable_the_tests_read_counts_and_the_rest_of_the_shell_does_not(worktree):
    same = seen(worktree)
    assert seen(worktree, PATH="/a:/b:/a", CLAUDE_SESSION="2", HOME="/other", SHLVL="3") == same
    for name in ("PYTEST_ADDOPTS", "PYTHONPATH", "HZ_QUARANTINE", "HEINZEL_X", "NODE_OPTIONS", "VITEST_MAX_WORKERS", "UV_PYTHON", "CI", "TZ", "LANG", "LC_ALL", "PATH"):
        assert seen(worktree, **{name: "/b:/a"})[0] != same[0], name


@pytest.mark.parametrize("change", [
    lambda at: (at / ".venv/lib/python3.15/site-packages/new").mkdir(), lambda at: (at / "web/node_modules/.modules.yaml").write_text("12"),
    lambda at: (at / "src/heinzel/heads/web/static/assets/app.js").write_text("12"), lambda at: (at / "src/heinzel/heads/web/static/index.html").unlink()])
def test_an_install_and_a_build_of_the_web_app_count(worktree, change):
    before = seen(worktree)
    change(worktree)
    after = seen(worktree)
    assert after[0] != before[0] and after[1] == before[1]


def put_back(file):
    """Edit FILE and put it back, its old time too."""
    was = file.stat()
    file.write_text("2")
    file.write_text("1")
    os.utime(file, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert file.stat().st_mtime_ns == was.st_mtime_ns


@pytest.mark.parametrize("name", ["src/a.py", "docs/Heinzelmännchen \"1\".md"])
def test_a_tracked_file_that_was_edited_and_put_back_is_seen(worktree, name):
    before = seen(worktree)
    put_back(worktree / name)
    after = seen(worktree)
    assert after[1] > before[1] and after[0] != before[0] and git(worktree)("status", "--porcelain", "-uno") == (0, "")  # git itself sees nothing


def test_what_the_commands_of_a_check_leave_behind_is_no_change(worktree):
    """The first real check kept nothing: git ends its list with an empty name, that is the worktree itself, and its time changes
    with each cache folder."""
    before = seen(worktree)
    (worktree / "notes.txt").write_text("2")
    for name in (".mypy_cache", ".pytest_cache", "src/__pycache__", "docs/build"):
        (worktree / name).mkdir()
    git(worktree)("status")
    assert seen(worktree) == before


def test_when_git_cannot_say_what_is_tracked_nothing_is_like_before(worktree):
    def fails(*args):
        return 128, ""

    first, second = (parts.around(worktree, {}, fails) for _ in range(2))
    assert first[0] != second[0]
