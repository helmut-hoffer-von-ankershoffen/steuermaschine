"""What passed for a commit is not run again, and only for exactly that state (check_lib/parts.py)."""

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
        self.store, self.time, self.ran, self.said, self.rc = Store(), 1000.0, [], [], 0

    def gate(self, cmd, cwd=None, env=None):
        self.ran.append([str(word) for word in cmd])
        return self.rc, "out"

    def parts(self, head=HEAD, on=True, **state):
        return parts.Parts(self.store, lambda: self.time, self.said.append, head, {**STATE, **state}, 3600.0, on=lambda: on)

    def check(self, cmd=TESTS, end=True, **more):
        """One check that runs CMD; END: its last step found commit and tree unchanged."""
        run = self.parts(**more)
        done = run.kept(self.gate)(cmd)
        if end:
            run.save()
        return done


def test_a_command_that_passed_runs_once_and_the_time_it_passed_is_known():
    world = World()
    assert world.check() == (0, "out")
    world.time += 600
    later = world.parts()
    assert later.oldest == 1600.0
    rc, out = later.kept(world.gate)(TESTS)
    assert rc == 0 and out.startswith("passed 10 min ago for this very commit") and len(world.ran) == 1 and world.said and later.oldest == 1000.0


@pytest.mark.parametrize("change", [{"head": "c" * 40}, {"base": "c" * 40}, {"worktree": "/other"}, {"tools": ["rules 1", "uv 2"]}, {"on": False}])
def test_another_commit_base_worktree_or_tool_runs_everything(change):
    world = World()
    world.check()
    world.check(**change)
    assert len(world.ran) == 2 and not world.said


def test_a_tree_that_changed_while_the_tests_ran_leaves_nothing_behind():
    world = World()
    world.check(end=False)
    world.check(on=False)  # not clean from the begin
    world.check()
    assert len(world.ran) == 3 and not world.said


def test_after_an_hour_it_runs_again_and_a_clock_that_went_back_proves_nothing():
    for step in (3601, -60):
        world = World()
        world.check()
        world.time += step
        world.check()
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
    gate = world.parts().kept(world.gate)
    for cmd, cwd, env in ((TESTS, "/w", None), ([*TESTS, "-x"], "/w", None), (TESTS, "/w/web", None), (TESTS, "/w", {"A": "1"})):
        gate(cmd, cwd=cwd, env=env)
    assert len(world.ran) == 4


def test_what_passed_only_on_its_repeat_is_not_taken_over_without_the_reason():
    world, repeats = World(), []

    def twice(cmd, cwd=None, env=None):
        repeats.append("failed by the load")
        return world.gate(cmd)

    run = parts.Parts(world.store, lambda: world.time, world.said.append, HEAD, STATE, 3600.0, repeats=lambda: len(repeats))
    assert run.kept(twice)(TESTS)[0] == 0
    run.kept(world.gate)([*TESTS, "-x"])  # the next one passed at once
    run.save()
    for cmd in (TESTS, [*TESTS, "-x"]):
        world.check(cmd)
    assert [cmd[-1] for cmd in world.ran] == ["-q", "-x", "-q"]


def test_a_record_that_cannot_be_read_is_none():
    for broken in ({"state": STATE, "green": []}, {"state": STATE, "green": {"x": "soon"}}, ["x"], {}):
        world = World()
        world.store.rows[parts.KIND, HEAD] = broken
        world.check()
        assert len(world.ran) == 1
