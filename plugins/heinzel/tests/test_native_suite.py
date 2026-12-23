"""`sm check --suite`: the full local suite, its receipt per git tree, the one second run of a failed test, the ledger, and
the pre-push hook that accepts the receipt. A scripted machine writes the JUnit reports; no real suite runs."""

import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_native_check import DOCS, NONE, WEB, checkout
from test_native_preflight import HEAD, core, native_runtime, rt  # noqa: F401  (core and rt are fixtures)

from steuermaschine.protocols import Busy, Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import check, lock, suite
from steuermaschine_heinzel.native.check_lib import cheap
from steuermaschine_heinzel.native.check_lib import suite as evidence
from steuermaschine_heinzel.native.flakes_lib import ledger
from steuermaschine_heinzel.native.lock import WORKER_CAPS
from steuermaschine_heinzel.native.queue_lib import core_facts

TREE = "7" * 40
A, B = "tests/unit/x_test.py::test_a", "tests/integration/y_test.py::TestB::test_b[1-2]"
SUITE = "tests/unit tests/integration"


def report(argv, failed=(), passed=3, message="assert 1 == 2"):
    """Write the JUnit report the command asks for, as pytest does (xunit1)."""
    root = ET.Element("testsuite")
    for n in range(passed):
        ET.SubElement(root, "testcase", file="tests/unit/ok_test.py", classname="tests.unit.ok_test", name=f"test_{n}")
    for test in failed:
        file, *classes, name = test.split("::")
        case = ET.SubElement(root, "testcase", file=file, classname=".".join([file.removesuffix(".py").replace("/", "."), *classes]), name=name, time="1.5")
        ET.SubElement(case, "failure", message=message)
    Path(next(a.partition("=")[2] for a in argv if a.startswith("--junitxml="))).write_bytes(ET.tostring(ET.ElementTree(root).getroot()))
    return Result(1 if failed else 0, "summary\n", "")


@pytest.fixture
def world(core, rt, monkeypatch):  # noqa: F811
    class World:
        beads: list = []

        def __init__(self, *failed, alone=(), hook=NONE, changed="src/heinzel/x.py", **settings):
            self.machine = checkout(core, hook).on("git diff --name-only", changed).on("rev-parse HEAD", HEAD).on("rev-parse HEAD^{tree}", TREE)
            self.failed, self.alone = failed, alone
            self.machine.on(SUITE, lambda argv: report(argv, self.failed))
            for test in failed:
                self.machine.on(f" {test}", lambda argv: report(argv, [argv[-1]] if argv[-1] in self.alone else [], passed=int(argv[-1] not in self.alone), message="again"))
            self.rt, self.core = rt(self.machine, **settings), core

        def go(self, *args):
            return invoke(self.rt, ["check", str(core), "--suite", *args])

        def ran(self, needle=SUITE):
            return [" ".join(call[0]) for call in self.machine.ran(needle)]

        def receipt(self):
            return self.rt.providers.store.get_receipt(evidence.RECEIPT, evidence.key(TREE, suite.SuiteSettings().suite_command))

        def ledger(self):
            with native_runtime(self.rt):
                return ledger.rows(statedir.path(ledger.FILE))

    World.beads = []
    monkeypatch.setattr(suite, "_call", lambda path, **kw: World.beads.append((path, kw)) or SimpleNamespace(bead="abc12", text="abc12 OPEN"))
    return World


def test_a_green_suite_writes_a_receipt_for_the_tree_and_is_not_run_again(world, tmp_path):
    w = world()
    done = w.go()
    assert done.exit_code == 0 and "3 unit and integration tests passed on tree 777777777777 in" in done.stdout, done
    kept = w.receipt()
    assert (kept["tree"], kept["head"], kept["flaky"]) == (TREE, HEAD, []) and "tests/integration/e2e_lane_partition_test.py" in kept["left_to_ci"]
    assert w.rt.providers.store.load(evidence.HEADS, HEAD) == {"tree": TREE}  # for readers that know only the commit
    (line,) = w.ran()
    assert line.startswith("uv run --no-sync python -m pytest -q -n 6 -p no:cacheprovider tests/unit tests/integration -m (unit or integration) and not perf")
    (call,) = w.machine.ran(SUITE)
    assert call[1] == str(w.core) and call[2]["HZ_GATE_HELD"] and call[2]["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert json.loads((tmp_path / "history.jsonl").read_text().splitlines()[-1])["lane"] == "heavy"
    w.machine.on("rev-parse HEAD", "c" * 40).on("git rev-parse HEAD", "c" * 40)  # a rebase that changes nothing, or a second worktree: another commit, the same tree
    assert "(receipt reused)" in w.go().stdout and len(w.ran()) == 1
    w.machine.on("rev-parse HEAD^{tree}", "8" * 40)
    assert w.go().exit_code == 0 and len(w.ran()) == 2  # another tree: another run


def test_the_bead_of_a_flaky_test_is_one_the_tracker_accepts(world):
    from steuermaschine_heinzel.native import tasks
    from steuermaschine_heinzel.native.tasks_lib import schema

    w = world(A)
    assert w.go().exit_code == 0
    (path, given), *_ = w.beads
    assert path == "beads tasks add"
    new = schema.NewBead(title=given["title"], kind=given["kind"], priority=given["priority"], size=given["size"], repo=tasks.split(given["repo"]), area=tasks.split(given["area"]),
                         tags=tasks.split(given["tag"]), description=given["description"], severity=given["sev"], repro=given["repro"], expected=given["expected"],
                         actual=given["actual"], by=given["by"], via=given.get("via", ""), source=given.get("source", ""), found_in="0.9.98")
    assert schema.problems(new, schema.load()) == []


def test_a_test_that_passes_alone_is_flaky_recorded_and_does_not_stop(world):
    w = world(A, B)
    done = w.go()
    assert done.exit_code == 0 and f"flaky, passed alone: {A}, {B}" in done.stdout, done
    (first, second) = [w.ran(f" {test}") for test in (A, B)]
    assert len(first) == len(second) == 1 and first[0].endswith(A) and "-n" not in first[0].split() and "tests/unit " not in first[0]
    assert w.receipt()["flaky"] == [A, B] and w.receipt()["passed"] == 5
    rows = w.ledger()
    assert [row["test"] for row in rows] == [A, B] and rows[0]["load"] == 1.0 and rows[0]["seconds"] == 1.5 and rows[0]["message"] == "assert 1 == 2" and rows[0]["bead"] == "abc12"
    assert [path for path, _ in w.beads] == ["beads tasks add"] * 2 and w.beads[0][1]["tag"] == "flaky" and len(w.beads[0][1]["title"]) <= 110
    w.machine.on("rev-parse HEAD^{tree}", "8" * 40).on("rev-parse --abbrev-ref HEAD", "feat/other")  # seen again on another branch: the same bead gets a note, no second bead
    assert w.go().exit_code == 0
    assert [path for path, _ in w.beads[2:]] == ["beads tasks show", "beads tasks note"] * 2 and "seen 2 times" in w.beads[3][1]["text"]
    with native_runtime(w.rt):
        (top, _) = ledger.top(statedir.path(ledger.FILE), w.rt.providers.clock.now())
    assert (top.count, top.issue) == (2, "abc12") and "2x tests/" in top.line()


def test_a_test_that_passes_only_alone_twice_in_a_row_on_a_branch_depends_on_order(world):
    w = world(A)
    tree = lambda digit: w.machine.on("rev-parse HEAD^{tree}", digit * 40)  # noqa: E731
    assert w.go().exit_code == 0
    tree("8")
    done = w.go()
    assert done.exit_code == 1 and "passed only alone: not flaky" in done.stderr and f"{A}" in done.stderr and "depends on order: assert 1 == 2" in done.stderr, done
    assert len(w.ledger()) == 1 and "already failed on this tree" in w.go().stderr
    tree("9")
    assert w.go().exit_code == 1  # still in a row
    tree("6")
    w.failed = ()
    assert w.go().exit_code == 0  # a full run in which it passed ends the row
    tree("5")
    w.failed = (A,)
    assert w.go().exit_code == 0


def test_check_suite_and_second_run_get_the_same_short_list_of_variables(world, monkeypatch):
    """Reviews of 9511979c and 240be238: PYTEST_ADDOPTS shrank the suite, UV_ENV_FILE brought it back, and the lockfile
    check looked at another environment than the suite."""
    for name in ("PYTEST_ADDOPTS", "UV_ENV_FILE", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH", "HZ_TEST_TIMEOUT_SCALE", "ANYTHING_ELSE"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    w = world(A)
    assert w.go().exit_code == 0
    own = {"GIT_CONFIG_GLOBAL", "PYTEST_DEBUG_TEMPROOT", *WORKER_CAPS}  # what the check and the run lock add themselves
    calls = [w.machine.ran("uv sync --locked --check"), w.machine.ran(SUITE), w.machine.ran(f" {A}")]
    assert [len(c) for c in calls] == [1, 1, 1]
    seen = []
    for ((_, where, env),) in calls:
        assert where == str(w.core) and set(env) - own <= set(evidence.ENVIRONMENT)
        seen.append({name: env.get(name) for name in evidence.ENVIRONMENT if name != "HZ_GATE_HELD"})
    assert seen[0] == seen[1] == seen[2] and seen[0]["LANG"] == "de_DE.UTF-8" and seen[0]["PATH"]


def test_a_test_another_branch_saw_is_not_held_against_this_one(world):
    """Review of 240be238: a test that main breaks stopped every branch from its second full run on."""
    w = world(A)
    trees = iter("89654")

    def on(branch):
        w.machine.on("rev-parse HEAD^{tree}", next(trees) * 40).on("rev-parse --abbrev-ref HEAD", branch)
        return w.go()

    assert on("main").exit_code == on("feat/a").exit_code == on("feat/a").exit_code == 0  # recorded, not refused
    assert [row["branch"] for row in w.ledger()] == ["main", "feat/a", "feat/a"]
    assert [path for path, _ in w.beads].count("beads tasks add") == 1 and [path for path, _ in w.beads].count("beads tasks note") == 2
    w.rt.providers.clock.t += 15 * 86400  # long ago is no excuse
    assert on("feat/a").exit_code == 1


def test_an_environment_that_is_not_the_lockfiles_is_refused_before_the_run(world):
    w = world()
    w.machine.on("uv sync --locked --check", Result(1, "", "The environment is outdated; run `uv sync` to update the environment"))
    done = w.go()
    assert done.exit_code == 1 and "not the one its uv.lock names" in done.stderr and "uv sync --locked" in done.stderr and not w.ran() and w.receipt() is None, done
    w.machine.on("uv sync --locked --check", "").on("rev-parse HEAD:uv.lock", "f" * 40)
    assert w.go().exit_code == 0 and w.receipt()["uv_lock"] == "f" * 40


def test_both_sides_of_a_rename_are_judged(tmp_path):
    """A module moved from src/ to plugins/ shows its old path too, so it needs the suite."""
    from steuermaschine_heinzel.native.preflight_lib import head

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], capture_output=True, text=True, check=True).stdout

    git("init", "-q")
    (tmp_path / "src").mkdir()
    (tmp_path / "plugins").mkdir()
    (tmp_path / "src/a.py").write_text("X = 1\n" * 20)
    git("add", "-A")
    git("commit", "-qm", "one")
    base = git("rev-parse", "HEAD").strip()
    git("mv", "src/a.py", "plugins/a.py")
    git("commit", "-qm", "two")
    head.bind(base)
    c = head.Ctx(wt=tmp_path, standards=[], sh=lambda cmd, cwd=None, **kw: (0, subprocess.run([str(w) for w in cmd], cwd=cwd, capture_output=True, text=True, check=True).stdout),
                 gate=None, meta=None, scoped=None, gh=None, repo="")
    assert sorted(c.changed()) == ["plugins/a.py", "src/a.py"]


def test_an_endless_wait_is_no_setting():
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        suite.SuiteSettings(suite_wait_seconds=0)


def test_a_tracker_that_does_not_answer_never_stops_the_suite(world, monkeypatch):
    def broken(path, **kw):
        raise RuntimeError("no tracker")

    w = world(A)
    monkeypatch.setattr(suite, "_call", broken)
    assert w.go().exit_code == 0 and w.ledger()[0]["bead"] == ""


def test_a_closed_bead_is_replaced_by_a_new_one(world, monkeypatch):
    w = world(A)
    w.rt.providers.store.save(suite.BEAD, A, {"bead": "old11"})
    calls = []
    monkeypatch.setattr(suite, "_call", lambda path, **kw: calls.append(path) or SimpleNamespace(bead="new22", text="old11 title [P2 CLOSED]\nmore"))
    assert w.go().exit_code == 0 and calls == ["beads tasks show", "beads tasks add"] and w.rt.providers.store.load(suite.BEAD, A) == {"bead": "new22"}


def test_a_test_that_fails_again_alone_is_refused_by_name_and_message_and_not_tried_again(world):
    w = world(A, B, alone=[B])
    done = w.go()
    assert done.exit_code == 1 and w.receipt() is None and w.ledger() == [], done
    assert B in done.stderr and "again" in done.stderr and A not in done.stderr
    again = w.go()
    assert again.exit_code == 1 and "already failed on this tree" in again.stderr and B in again.stderr and len(w.ran()) == 1
    w.failed = ()  # the load was the cause: once more, with a written reason
    done = w.go("--rerun-flaky", "load 60, five-second timeouts")
    assert done.exit_code == 0 and w.receipt()["rerun_flaky"].startswith("load 60") and len(w.ran()) == 2, done


def test_many_failures_are_no_flake(world):
    tests = [f"tests/unit/x_test.py::test_{n}" for n in range(evidence.MAX_RETRY + 1)]
    w = world(*tests)
    done = w.go()
    assert done.exit_code == 1 and "6 tests failed in the full suite" in done.stderr and all(test in done.stderr for test in tests)
    assert len(w.ran("-m pytest")) == 1 and w.receipt() is None


@pytest.mark.parametrize(("answer", "why"), [
    (lambda argv: report(argv, [A]) and Result(1, "!!!!!!!!! session-timeout: 900.0 sec exceeded !!!!!!!!!\n", ""), "pytest stopped early: session-timeout"),
    (lambda argv: Result(4, "ERROR: file or directory not found", ""), "no readable report"),
    (lambda argv: report(argv, passed=0), "0 passed"),
    (lambda argv: report(argv) and Result(3, "INTERNALERROR", ""), "exit 3 with 3 passed"),
    (lambda argv: Result(124, "", "timed out"), "stopped at its time limit"),
])
def test_a_run_that_did_not_end_proves_nothing_and_nothing_is_flaky(world, answer, why):
    w = world(A)
    w.machine.on(SUITE, answer)
    done = w.go()
    assert done.exit_code == 1 and "proves nothing" in done.stderr and why in done.stderr, done
    assert w.receipt() is None and not w.ran(f" {A}") and w.ledger() == []


def test_no_slot_for_the_second_run_decides_nothing_and_continues_there(world, monkeypatch):
    w = world(A)
    real = suite._preflight.gated

    def gated(allow_full=False, full=True, *args, **kw):
        return real(allow_full, full, *args, **kw) if full else (lambda *a, **k: (75, "sm gate: gave up"))

    monkeypatch.setattr(suite._preflight, "gated", gated)
    done = w.go()
    assert done.exit_code == 75 and w.receipt() is None and w.ledger() == [], done
    monkeypatch.setattr(suite._preflight, "gated", real)
    assert w.go().exit_code == 0 and len(w.ran()) == 1 and w.receipt()["flaky"] == [A]  # the suite itself is not repeated


def test_the_heavy_lane_without_a_slot_is_a_wait(world, monkeypatch):
    monkeypatch.setattr(suite._preflight, "gated", lambda *a, **k: lambda *b, **c: (75, "sm gate: the heavy slot is held by 77 /w sleep 9"))
    done = world().go()
    assert done.exit_code == 75 and "held by 77" in done.stderr


@pytest.mark.parametrize(("hook", "changed"), [(DOCS, "docs/adr/0001-x.md"), (WEB, "web/src/a.ts"), (NONE, "plugins/clock/a.py")])
def test_documents_web_and_plugin_files_alone_need_no_suite(world, hook, changed):
    w = world(hook=hook, changed=changed)
    done = w.go()
    assert done.exit_code == 0 and "no suite needed" in done.stdout and not w.ran(), done


@pytest.mark.parametrize(("hook", "changed"), [(DOCS, "docs/adr/0001-x.md\nsrc/heinzel/x.py"), ({"error": "boom"}, "docs/adr/0001-x.md")])
def test_a_code_path_or_a_hook_without_an_answer_needs_the_suite(world, hook, changed):
    w = world(hook=hook, changed=changed)
    assert w.go().exit_code == 0 and len(w.ran()) == 1


def test_uncommitted_paths_a_moved_head_and_a_bad_command_write_no_receipt(world):
    w = world()
    w.machine.on("status --porcelain", " M src/heinzel/x.py")
    assert "uncommitted" in w.go().stderr and not w.ran()
    w = world()
    w.machine.on(SUITE, lambda argv: w.machine.on("rev-parse HEAD^{tree}", "8" * 40) and report(argv))
    done = w.go()
    assert done.exit_code == 1 and "changed while the suite ran" in done.stderr and w.receipt() is None, done
    assert world(suite_command=["make", "test"]).go().exit_code == 2
    assert "no suite is configured" in world(suite_command=[]).go().stdout
    assert world().go("--skip", "web").exit_code == 2


def test_one_suite_at_a_time_and_the_wait_names_the_other(world, monkeypatch):
    w = world(suite_wait_seconds=30)
    store, real = w.rt.providers.store, w.rt.providers.store.lock
    busy = [2]

    def lock(name):
        if name == suite.LOCK and busy[0]:
            busy[0] -= 1
            raise Busy(name, "pid 77 (sm ship) in ~/other")
        return real(name)

    monkeypatch.setattr(store, "lock", lock)
    done = w.go()
    assert done.exit_code == 0 and done.stderr.count("waits for the full suite of pid 77 (sm ship) in ~/other") == 1, done
    busy[0] = 99
    w.machine.on("rev-parse HEAD^{tree}", "8" * 40)
    done = w.go()
    assert done.exit_code == 75 and "pid 77" in done.stderr


def test_the_suite_of_a_repair_does_not_wait_for_one_that_it_holds_back(world, monkeypatch):
    """Review of 4087212f, B1: a builder's suite stands before the heavy lane with the suite slot in its hand, kept back by the repair,
    and the repair's own suite waited for that slot: nothing ran on the machine for half an hour."""
    w = world(suite_wait_seconds=30)
    store, real = w.rt.providers.store, w.rt.providers.store.lock

    def taken(name):
        if name == suite.LOCK:
            raise Busy(name, "pid 77 (sm check) in ~/builder")
        return real(name)

    monkeypatch.setattr(store, "lock", taken)
    with native_runtime(w.rt):
        first = lock.lock_of()
    assert w.go().exit_code == 75 and not w.ran()
    with first.hold_others(w.core / "web"):  # the repair of another worktree: this one waits for the slot as before
        assert "the full suite of pid 77 (sm check) in ~/builder is still running" in w.go().stderr and not w.ran()
    with first.hold_others(w.core):
        done = w.go()
    assert done.exit_code == 0 and len(w.ran()) == 1 and "waits for the full suite" not in done.stderr, done


def test_no_suite_starts_while_a_release_step_runs_or_waits_here(world, monkeypatch):
    w = world(suite_wait_seconds=30)
    claims = ["the TestFlight step archives", "an exclusive run (a release or critical-path push) waits for the load to fall", ""]
    monkeypatch.setattr(suite, "release_at_work", lambda _: claims.pop(0) if len(claims) > 1 else claims[0])
    done = w.go()
    assert done.exit_code == 0 and done.stderr.count("suite: waits for the release:") == 2 and len(w.ran()) == 1, done
    claims[:] = ["the TestFlight step archives"]
    w.machine.on("rev-parse HEAD^{tree}", "8" * 40)
    done = w.go()
    assert done.exit_code == 75 and "no suite starts beside a release: the TestFlight step archives" in done.stderr and len(w.ran()) == 1


PHASES_OF_A_STEP = ["requested", "lock", "checkout", "archive_start", "archive_end", "publish_wait", "published", "upload_start", "upload_end", "listed", "valid"]


@pytest.mark.parametrize("last", PHASES_OF_A_STEP)
def test_a_suite_waits_for_the_archive_and_for_no_other_phase_of_the_testflight_step(world, last):
    """22 Dec 2026: the step held its lock for 22 minutes, 3 of them archived; two suites waited at a load of 13."""
    import fcntl

    w = world()
    now = w.rt.providers.clock.now()

    def stamp(ago):
        return datetime.fromtimestamp(now - ago, UTC).isoformat()

    reached = PHASES_OF_A_STEP[:PHASES_OF_A_STEP.index(last) + 1]
    receipt = {"version": "1.2.3rc4", "running": True, "heartbeat": stamp(20), "phases": {name: stamp(300) for name in reached}}
    with native_runtime(w.rt):
        folder = statedir.path("ios")
        (folder / "work").mkdir(parents=True)
        (folder / "v1.2.2.json").write_text('{"version": "1.2.2", "running": false}')
        kept, busy = folder / "v1.2.3rc4.json", "the TestFlight step archives the iPhone app of 1.2.3rc4"
        with (folder / "work" / "ios.lock").open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            assert suite.release_at_work(w.rt) == ""  # no receipt of it yet
            kept.write_text(json.dumps(receipt))
            assert suite.release_at_work(w.rt) == (busy if last == "archive_start" else "")
            for silent in ({"heartbeat": stamp(180)}, {"heartbeat": ""}, {"heartbeat": "no time"}, {"running": False}, {"phases": None}, {"version": "9.9.9"}):
                kept.write_text(json.dumps(receipt | silent))
                assert suite.release_at_work(w.rt) == "", silent
            kept.write_text("{")
            assert suite.release_at_work(w.rt) == ""
        kept.write_text(json.dumps(receipt))
        assert suite.release_at_work(w.rt) == ""  # nobody holds the step's lock: it died


def test_a_release_is_seen_by_an_exclusive_run_and_not_by_the_lock_of_its_cut(world, tmp_path):
    import fcntl

    w = world()
    with native_runtime(w.rt):
        assert suite.release_at_work(w.rt) == ""
        path = statedir.path("release.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            assert suite.release_at_work(w.rt) == ""  # most of a cut waits for GitHub; its heavy steps are exclusive runs
        with (tmp_path / "locks" / "gate.exclusive.lock").open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            assert "an exclusive run (a release" in suite.release_at_work(w.rt)


def writers_free(home):
    """Whether no write command holds the writers' lock now: what `sm self migrate-state` and bin/promote ask."""
    import fcntl

    with (Path(home) / "writers.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def test_a_suite_of_eleven_minutes_lets_the_live_sm_be_switched_and_a_queue_add_through(world, monkeypatch, tmp_path):
    """22 Dec 2026: a suite held the writers' lock for its whole run; the switch gave up after 600 s, and every other write
    command was refused all that time."""
    import fcntl

    from steuermaschine_heinzel.native import queue

    monkeypatch.setenv("HOME", str(tmp_path))
    w = world(A)
    clock, store, home, pending = w.rt.providers.clock, w.rt.providers.store, Path(w.rt.project.home), tmp_path / ".cache" / "sm-promote-switch-pending"
    for folder in (home, pending.parent):
        folder.mkdir(parents=True, exist_ok=True)
    began, seen, writes = clock.now(), [], []
    monkeypatch.setattr(queue, "_changed", lambda action, argv, prs, after: seen.append((action, prs, writers_free(home))) or queue.QueueChanged.model_construct(action=action))
    switch = (home / "writers.lock").open("a")

    def switched(seconds):  # what the waiting `sm queue add` sees: the switch is over after three seconds
        clock.t += seconds
        if pending.exists() and clock.now() >= until[0]:
            fcntl.flock(switch, fcntl.LOCK_UN)
            pending.unlink()

    until = [0.0]

    def tests_run(argv):
        clock.t += 5 * 60
        seen.append(("quiet", writers_free(home)))  # the switch that only waits sees its moment, and nobody is refused
        assert invoke(w.rt, ["queue", "add", "801"]).exit_code == 0
        fcntl.flock(switch, fcntl.LOCK_EX | fcntl.LOCK_NB)  # now it switches
        pending.write_text(f"{os.getpid()} {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(clock.now()))}\n")
        until[0] = clock.now() + 3
        with monkeypatch.context() as during:
            during.setattr(clock, "sleep", switched)
            assert invoke(w.rt, ["queue", "add", "802"]).exit_code == 0 and clock.now() == until[0]
        clock.t += 6 * 60 - 3
        return report(argv, w.failed)

    w.machine.on(SUITE, tests_run)
    for name in ("save", "put_receipt"):
        real = getattr(store, name)
        monkeypatch.setattr(store, name, lambda *a, _real=real: (writes.append((a[0], writers_free(home))), _real(*a))[1])
    done = w.go()
    switch.close()
    assert done.exit_code == 0 and clock.now() - began >= 660, done
    assert seen == [("quiet", True), ("add", ["801"], False), ("add", ["802"], False)]  # each add held the lock itself while it wrote
    assert {kind for kind, _ in writes} >= {evidence.RECEIPT, evidence.HEADS, evidence.FAILED} and not [kind for kind, free in writes if free]
    assert w.receipt()["tree"] == TREE and w.ledger()[0]["test"] == A
    w.failed = ()
    assert "(receipt reused)" in w.go().stdout  # another process, the version that is live now: it reads the receipt


def test_a_ship_whose_suite_ran_across_a_switch_keeps_the_receipt_and_goes_on_with_the_new_version(monkeypatch):
    from steuermaschine_heinzel.pipelines import head_admit

    ctx = SimpleNamespace(inputs={"suite_local": "yes"}, subject=SimpleNamespace(facts={"worktree": "/w"}))
    monkeypatch.setattr(head_admit, "ok", lambda *a, **k: SimpleNamespace(render=lambda: ["3 tests passed on tree 777777777777"]))
    assert head_admit.suite(ctx) == "3 tests passed on tree 777777777777"
    monkeypatch.setattr(head_admit, "live_changed", lambda: True)
    with pytest.raises(suite.Wait, match=r"another sm is live since the tests started \(3 tests passed on tree 777777777777\); the receipt is kept"):
        head_admit.suite(ctx)


@pytest.mark.parametrize(("answer", "full", "why"), [
    (Result(0, 'note\n{"full": true, "why": "uv.lock: selects the full set"}\n', ""), True, "uv.lock: selects the full set"),
    (Result(0, '{"full": false, "why": "its CI runs only the 74 test files the change can affect"}\n', ""), False, "only the 74 test files"),
    (Result(0, '{"full": "yes", "why": "x"}\n', ""), False, "x"),  # only a plain true counts
    (Result(1, "", "ModuleNotFoundError: No module named 'ci_focus'"), False, "does not say what its CI runs: ModuleNotFoundError"),
    (Result(0, "", ""), False, "no answer"), (Result(0, "[1]", ""), False, "does not say what its CI runs"),
])
def test_whether_the_pull_request_runs_everything_is_cores_own_answer(world, answer, full, why):
    w = world()
    w.machine.on("merge-base origin/main HEAD", "b" * 40 + "\n").on("--no-project --no-build", answer)
    with native_runtime(w.rt):
        found = suite.full_ci_run(w.rt, w.core)
    assert found[0] is full and why in found[1]
    (call,) = w.machine.ran("--no-project --no-build")
    assert call[1] == str(w.core) and call[0][-1] == "b" * 40 and call[0][-2] == evidence.ASK_CI


def test_without_the_start_of_the_change_nobody_is_asked(world):
    w = world()
    w.machine.on("merge-base origin/main HEAD", Result(128, "", "fatal"))
    with native_runtime(w.rt):
        assert suite.full_ci_run(w.rt, w.core) == (False, "the commit its change starts at cannot be read") and not w.machine.ran("--no-project --no-build")


def core_with_a_selector(tmp_path, selection, *changed):
    """A git repository with stand-ins for Core's two scripts; the change is every CHANGED path."""
    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(tmp_path), *who, *args], check=True, capture_output=True)

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ci_focus.py").write_text(f"def selection(root, base):\n    {selection}\n")
    (tmp_path / "scripts" / "contexts.py").write_text("import sys\nassert sys.argv[1:] == ['ci', '--checks', 'python']\n"
                                                      "print('python=' + str(any(not p.startswith('apple/') for p in sys.stdin.read().split())).lower(), 'upgrade=true')\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    for path in changed:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("new")
    git("add", "-A")
    git("commit", "-qm", "change")
    done = subprocess.run([sys.executable, "-c", evidence.ASK_CI, "HEAD^"], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("selection", ["raise KeyError()", "raise TimeoutError()", "import subprocess; raise subprocess.TimeoutExpired('git', 120)"])
def test_a_fault_of_this_machine_is_no_answer_so_the_suite_runs(tmp_path, selection):
    """Review of fe73fda, S2: a git over its time limit here would have said "full run" while CI narrows."""
    with pytest.raises(AssertionError, match=r"KeyError|TimeoutE"):
        core_with_a_selector(tmp_path, selection, "src/a.py")


@pytest.mark.parametrize(("selection", "changed", "full", "why"), [
    ("raise LookupError('uv.lock: shared path,\\n selects the full set')", ("src/a.py",), True, "uv.lock: shared path, selects the full set"),
    ("raise SyntaxError('src/a.py cannot be parsed')", ("src/a.py",), True, "src/a.py cannot be parsed"),  # as in CI: a doubt about the change is the full run
    ("return ['tests/unit/a_test.py'] * 3, ['cli'], '1 changed file(s)'", ("src/a.py",), False, "its CI runs only the 3 test files the change can affect"),
    ("raise LookupError('full set')", ("apple/App/A.swift",), False, "its CI runs no Python tests for this change"),
    ("raise LookupError('full set')", ("docs/a.md", "tests/unit/site_pages_test.py"), False, "only documents and the site changed"),
])
def test_the_question_put_to_cores_selector(tmp_path, selection, changed, full, why):
    assert core_with_a_selector(tmp_path, selection, *changed) == {"full": full, "why": why}


def test_a_suite_left_to_ci_is_recorded_for_the_commit_and_is_no_receipt(world):
    w = world()
    with native_runtime(w.rt):
        assert suite.leave_to_ci(w.rt, w.core, "hotfix for the broken updater") == "the full suite is left to CI: hotfix for the broken updater"
    store = w.rt.providers.store
    assert suite.left_to_ci(store, HEAD) == "hotfix for the broken updater" and suite.left_to_ci(store, "e" * 40) == "" and w.receipt() is None
    assert not push(w)[1][0][0][4].endswith("covered_push.py")  # the push hook runs in full
    w.machine.on("status --porcelain", " M a.py")
    with native_runtime(w.rt), pytest.raises(suite.Refuse, match="uncommitted"):
        suite.leave_to_ci(w.rt, w.core, "hotfix for the broken updater")


def test_a_suite_that_failed_here_is_named_when_it_is_left_to_ci(world):
    """Review of 00a7a3e3: `--suite ci` let a head through whose suite had just failed, without a word."""
    w = world(A, alone=(A,))
    assert w.go().exit_code == 1
    with native_runtime(w.rt):
        said = suite.leave_to_ci(w.rt, w.core, "hotfix for the broken updater")
    assert said == f"the full suite is left to CI: hotfix for the broken updater; the suite had FAILED here: {A}"
    assert suite.left_to_ci(w.rt.providers.store, HEAD).endswith(A) and w.receipt() is None


def test_the_desktop_test_is_left_out_by_name_and_listed_as_left_to_ci(world):
    w = world()
    (w.core / "tests/unit/heads").mkdir(parents=True)
    (w.core / "tests/unit/heads/desktop_installation_test.py").write_text("")
    (w.core / "tests/integration").mkdir()
    assert w.go().exit_code == 0
    assert "--ignore=tests/unit/heads/desktop_installation_test.py" in w.ran()[0]
    assert "tests/unit/heads/desktop_installation_test.py" in w.receipt()["left_to_ci"]


# -- the pre-push hook ------------------------------------------------------------------------------------------------

def push(w, **env):
    seen = []
    w.machine.passthrough = lambda argv, cwd=None, env=None, timeout=None: seen.append((argv, Path(argv[4]).read_text() if argv[4].endswith("covered_push.py") else "")) or 0
    return invoke(w.rt, ["check", str(w.core), "--push-hook", "--base", "origin/main"]), seen


def test_the_push_hook_accepts_the_receipt_of_the_same_tree_only(world, monkeypatch):
    w = world()
    plain = ["uv", "run", "--no-project", "--script", "scripts/scoped_checks.py", "push", "--base", "origin/main"]
    done, seen = push(w)
    assert done.exit_code == 0 and [argv for argv, _ in seen] == [plain]  # no receipt: exactly today's script
    assert w.go().exit_code == 0
    done, seen = push(w)
    ((argv, script),) = seen
    assert argv[:4] == plain[:4] and argv[6:] == plain[4:] and script == evidence.COVERED_PUSH
    assert json.loads(argv[5]) == {"suite": True, "left_to_ci": w.receipt()["left_to_ci"], "ran": [], "files": [], "targets": []}
    assert "receipt of tree 777777777777" in done.stdout
    monkeypatch.setenv("HZ_LOCAL_TEST_SCOPE", "/x")
    assert push(w)[1][0][0] == plain
    monkeypatch.delenv("HZ_LOCAL_TEST_SCOPE")
    w.machine.on("status --porcelain", " M a.py")
    assert push(w)[1][0][0] == plain
    w.machine.on("status --porcelain", "").on("rev-parse HEAD^{tree}", "8" * 40)
    assert push(w)[1][0][0] == plain


HOOK = '''
import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
def python_overrides(changed, selected=None):
    return ["LINT=1", "UNIT_TARGETS=" + " ".join(selected if selected is not None else ["tests/unit/a_test.py"])]
def early_guard_commands(changed):
    return [["uv", "run", "pytest", "tests/unit/ci_test.py", "-x"], ["uv", "run", "pytest", "tests/integration/left_test.py"],
            ["uv", "run", "python", "scripts/generate.py"], ["uv", "run", "pytest", "tests/e2e/z_test.py"]]
def main():
    print(json.dumps({"argv": sys.argv[1:], "guards": early_guard_commands([]), "make": python_overrides([])}))
    sys.exit(3)
'''


@pytest.mark.parametrize("changed", [False, True])
def test_the_covered_push_leaves_out_only_the_tests_the_receipt_covers(tmp_path, changed):
    """The wrapper against a real interpreter: Core's exit code, its other steps and what the suite left out stay."""
    (tmp_path / "scripts").mkdir()
    hook = tmp_path / "scripts/scoped_checks.py"
    hook.write_text(HOOK.replace("def early_guard_commands", "early_guard_commands = None\ndef other") .replace("early_guard_commands([])", "other([])") if changed else HOOK)
    (tmp_path / "w.py").write_text(evidence.COVERED_PUSH)
    proven = json.dumps({"suite": True, "left_to_ci": ["tests/integration/left_test.py"], "ran": [], "files": [], "targets": []})
    done = subprocess.run([sys.executable, str(tmp_path / "w.py"), proven, str(hook), "push", "--base", "B"], capture_output=True, text=True, check=False)
    said = json.loads(done.stdout)
    assert done.returncode == 3 and said["argv"] == ["push", "--base", "B"]
    if changed:
        assert len(said["guards"]) == 4 and said["make"][-1] == "UNIT_TARGETS=tests/unit/a_test.py" and "push script changed" in done.stderr
    else:
        assert [guard[-1] for guard in said["guards"]] == ["tests/integration/left_test.py", "scripts/generate.py", "tests/e2e/z_test.py"]
        assert said["make"] == ["LINT=1", "UNIT_TARGETS=tests/unit/scoped_checks_test.py"]


GUARD, GENERATE, PREPARE, LINT, VITEST = ("uv run pytest tests/unit/ci_test.py -x", "env -u X uv run python scripts/docs.py --check", "uv run web.py prepare", "uv run web.py lint",
                                      "uv run web.py vitest run")
SCOPED = HOOK.replace("def main():", f'''
def scoped_steps(changed):
    return ["docs={GENERATE}", "web-prepare={PREPARE}", "web-lint={LINT}", "&web-tests={VITEST}"] if changed else None
def main():
    print(json.dumps({{"steps": scoped_steps(["web/a.ts"]), "all": scoped_steps([]), "guards": early_guard_commands([]), "make": python_overrides([])}}))
    sys.exit(0)
def unused():''')


@pytest.mark.parametrize(("ran", "steps"), [
    ([GUARD, GENERATE, PREPARE, LINT, VITEST], ["check-receipt=true"]),  # nothing is left: a step that does nothing, for no step would mean the whole gate
    ([GUARD, GENERATE, PREPARE, LINT, f"{VITEST} --maxWorkers=2 ./src/a.test.ts"], [f"web-prepare={PREPARE}", f"&web-tests={VITEST}"]),  # the check ran one Vitest file, the hook runs all
    ([GENERATE], [f"web-prepare={PREPARE}", f"web-lint={LINT}", f"&web-tests={VITEST}"])])
def test_the_covered_push_leaves_out_what_the_check_ran_word_for_word(tmp_path, ran, steps):
    (tmp_path / "scripts").mkdir()
    hook = tmp_path / "scripts/scoped_checks.py"
    hook.write_text(SCOPED)
    (tmp_path / "w.py").write_text(evidence.COVERED_PUSH)
    proven = json.dumps({"suite": False, "left_to_ci": [], "ran": [command.split() for command in ran], "files": [], "targets": []})
    done = subprocess.run([sys.executable, str(tmp_path / "w.py"), proven, str(hook), "push"], capture_output=True, text=True, check=False)
    said = json.loads(done.stdout)
    assert done.returncode == 0 and said["steps"] == steps and said["all"] is None
    assert len(said["guards"]) == (3 if GUARD in ran else 4) and said["make"][-1] == "UNIT_TARGETS=tests/unit/a_test.py"  # without a suite receipt the unit tests stay


MAKE = """check-push:
\t@uv run scripts/scoped_checks.py early-fast
\t@$(MAKE) --no-print-directory check-fast UNIT_TARGETS='$(UNIT_TARGETS) tests/unit/size_test.py'
check-fast:
\t@uv run --quiet --script scripts/steps.py \\
\t\t"format=uv run ruff format ." \\
\t\t"&docs=uv run docs.py --check" \\
\t\t"&mypy=uv run mypy" "&own=uv run own.py" \\
\t\t"unit=uv run pytest $(UNIT_TARGETS) -m 'unit and not perf' -q"
lint:
\t@uv run --quiet --script scripts/steps.py "format=uv run ruff format ."
typecheck:
\t@uv run --quiet --script scripts/steps.py "mypy=uv run mypy" "&pyright=uv run pyright"
"""
PUSH = """
def push_command(changed, selected=None):
    return ["make", "check-push", "UNIT_TARGETS=tests/unit/a_test.py"]
def main():
    print(json.dumps(push_command([])))
    sys.exit(0)
def unused():"""
WHOLE = ["make", "check-push", "UNIT_TARGETS=tests/unit/a_test.py"]
STEPS = ["env", "STEPS_KEEP_GOING=1", "uv", "run", "--quiet", "--script", "scripts/steps.py"]


@pytest.mark.parametrize(("ran", "files", "targets", "makefile", "left"), [
    (["uv run docs.py --check", "uv run own.py"], ["tests/unit/a_test.py", "tests/unit/size_test.py"], ["lint", "typecheck"], MAKE, ["true"]),
    (["uv run docs.py --check"], ["tests/unit/a_test.py"], ["lint", "typecheck"], MAKE,  # what nobody proved stays, and of the unit tests the file that did not run
     [*STEPS, "own=uv run own.py", "unit=uv run pytest tests/unit/size_test.py -m 'unit and not perf' -q"]),
    (["uv run docs.py --check", "uv run own.py"], ["tests/unit/a_test.py", "tests/unit/size_test.py"], ["lint"], MAKE, [*STEPS, "mypy=uv run mypy"]),  # CI does not require the types
    (["uv run docs.py --check", "uv run own.py", "uv run terms.py --confidential"], ["tests/unit/a_test.py", "tests/unit/size_test.py"], ["lint", "typecheck"],
     MAKE.replace('"&own=', '"&terms=uv run terms.py --confidential" "&own='), [*STEPS, "terms=uv run terms.py --confidential"]),  # a look for confidential terms stays, whoever ran it
    (["uv run docs.py --check"], ["tests/unit/a_test.py"], [], MAKE, WHOLE), ([], [], ["lint", "typecheck"], MAKE, WHOLE),
    (["uv run own.py"], [], ["lint", "gone"], MAKE, WHOLE), (["uv run own.py"], [], ["lint"], "check-push:\n\t@echo\nlint:\n\t@echo\n", WHOLE)])  # make tells nothing
def test_a_step_of_the_make_target_is_left_out_only_when_the_check_ran_it_or_ci_requires_it(tmp_path, ran, files, targets, makefile, left):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "Makefile").write_text(makefile)
    hook = tmp_path / "scripts/scoped_checks.py"
    hook.write_text(HOOK.replace("def main():", PUSH))
    (tmp_path / "w.py").write_text(evidence.COVERED_PUSH)
    proven = json.dumps({"suite": False, "left_to_ci": [], "ran": [command.split() for command in ran], "files": files, "targets": targets})
    done = subprocess.run([sys.executable, str(tmp_path / "w.py"), proven, str(hook), "push"], capture_output=True, text=True, check=False)
    assert done.returncode == 0 and json.loads(done.stdout) == left, done


def test_a_push_of_sm_takes_what_a_check_of_exactly_this_state_ran_within_the_hour(world, monkeypatch):
    """1476 waited nine minutes for the hook: the guards twice more, and types that its CI required anyway."""
    w = world()
    base, clock, store = "b" * 40, w.rt.providers.clock, w.rt.providers.store
    w.machine.on("merge-base", base).on("uv --version", "uv 0.13.8")
    monkeypatch.setattr(check.verdicts, "check_receipt", lambda store, head: ({"green": True}, "") if head == HEAD else (None, "none"))
    monkeypatch.setattr(core_facts, "ci_path", lambda: ".github/workflows/x.yml")
    monkeypatch.setattr(core_facts, "aggregate", lambda: "All")
    monkeypatch.setattr(check.required, "targets", lambda sh, wt, workflow, aggregate: ["lint"] if (workflow, aggregate) == (".github/workflows/x.yml", "All") else [])
    monkeypatch.setenv("SM_PUSH_OF", HEAD)
    monkeypatch.setenv("STEUERMASCHINE_PINNED", "/releases/v0.69.0")
    ours = check.tools(SimpleNamespace(providers=SimpleNamespace(commands=w.machine)))
    assert ours == [f"rules {check.RAN_RULES}", "uv 0.13.8"]  # no release of sm: 0.68.0 checked adb41e65, 0.69.0 pushed it and repeated all of it

    def checked(**more):
        store.save(check.RAN_KIND, HEAD, {"at": clock.now() - 1800, "base": base, "tools": ours, "ran": [GUARD.split()],
                                          "test_files": ["tests/unit/a_test.py"], **more})

    def proven():
        argv = push(w)[1][0][0]
        return json.loads(argv[5]) if argv[4].endswith("covered_push.py") else None

    assert proven() is None
    checked()
    assert proven() == {"suite": False, "left_to_ci": [], "ran": [GUARD.split()], "files": ["tests/unit/a_test.py"], "targets": ["lint"]}
    said = push(w)[0].stdout
    assert "of the hook's commands green within the hour" in said and "`make lint` are left to the PR's CI, which requires them" in said
    # review of 8659ace, B1: an ignored file or a tool changes, and neither the commit nor `git status` shows it
    for change in ({"at": clock.now() - 3700}, {"at": clock.now() + 60}, {"at": None}, {"tools": ["rules 0", "uv 0.13.8"]}, {"tools": [ours[0], "uv 0.13.9"]},
                   {"tools": None}, {"base": "c" * 40}, {"ran": []}, {"ran": None}, {"test_files": None}):
        checked(**change)
        assert proven() is None, change
    checked()
    for other in ("", "d" * 40):  # by hand, or left over from another push
        monkeypatch.setenv("SM_PUSH_OF", other)
        assert proven() is None
    monkeypatch.setenv("SM_PUSH_OF", HEAD)
    w.machine.on("status --porcelain", " M a.py")
    assert proven() is None
    w.machine.on("status --porcelain", "")
    monkeypatch.setattr(core_facts, "aggregate", lambda: (_ for _ in ()).throw(core_facts.CandidateError("unreadable")))
    assert proven()["targets"] == []
    monkeypatch.setenv("HZ_LOCAL_TEST_SCOPE", "/x")
    assert proven() is None
    monkeypatch.delenv("HZ_LOCAL_TEST_SCOPE")
    monkeypatch.setattr(check.verdicts, "check_receipt", lambda store, head: (None, "none"))
    assert proven() is None


JUDGE = """
%s
if [ "$SURFACE_ONLY" = true ]; then required=(changes lint); fi
for job in "${required[@]}"; do case "$RESULTS" in *"\\"$job\\": {\\"result\\": \\"success\\""*) ;; *) exit 1 ;; esac; done
"""


@pytest.mark.parametrize(("required", "change", "found"), [
    ("required=(changes lint tests)", {}, ["lint", "typecheck"]), ("required=(changes tests)", {}, []),  # a skipped lint would be green
    ("required=(changes lint tests)", {"goes on": True}, []),  # continue-on-error: green although the types failed
    ("required=(changes lint tests)", {"name": "Other"}, []), ("required=(changes lint tests)", {"if": "false"}, []), ("exit 1; required=()", {}, [])])
def test_only_a_job_without_which_the_aggregate_is_red_takes_steps_off_a_push(tmp_path, required, change, found):
    judge = {"run": JUDGE % required, "env": {"RESULTS": "x", "SURFACE_ONLY": "x"}, **({"if": change["if"]} if "if" in change else {})}
    lint = {"steps": [{"uses": "checkout"}, {"run": "make lint", "if": "needs.changes.outputs.homepage_only != 'true'"},
                      {"run": "make typecheck", **({"continue-on-error": True} if "goes on" in change else {})},
                      {"run": "make managed", "if": "needs.changes.outputs.full_ci == 'true'"}, {"run": "make a && make b"}]}
    jobs = {"changes": {"steps": []}, "lint": lint, "tests": {"steps": [{"run": "pytest"}]}, "last": {"name": change.get("name", "All"), "needs": ["changes", "lint", "tests"],
            "steps": [{"run": "echo"}, judge]}}
    (tmp_path / "x.yml").write_text(json.dumps({"jobs": jobs}))
    (tmp_path / "yaml.py").write_text("from json import loads as safe_load\n")

    def sh(argv, cwd):
        done = subprocess.run([sys.executable, *argv[argv.index("python") + 1:]], cwd=cwd, capture_output=True, text=True, check=False, env={**os.environ, "PYTHONPATH": str(tmp_path)})
        return done.returncode, done.stdout

    assert check.required.targets(sh, tmp_path, "x.yml", "All") == found
    assert check.required.targets(sh, tmp_path, "gone.yml", "All") == []


@pytest.mark.parametrize(("argv", "files"), [
    ("uv run python -m pytest -q -n 2 tests/unit/a_test.py tests/unit/b/c_test.py", {"tests/unit/a_test.py", "tests/unit/b/c_test.py"}),
    ("uv run pytest tests/unit/a_test.py::test_one tests/unit/b_test.py", {"tests/unit/b_test.py"}), ("uv run pytest tests/unit/a_test.py -k one", set()),
    ("uv run pytest tests/unit/a_test.py --collect-only", set()), ("uv run pytest tests/unit/a_test.py -kone", set()), ("uv run pytest tests/unit/a_test.py --last-failed", set()),
    ("uv run pytest tests/unit/a_test.py -n auto -x -q --session-timeout=120 -o junit_family=legacy --junit-xml=/x.xml", {"tests/unit/a_test.py"}), ("uv run pytest", set()),
    ("uv run pytest tests/unit/a_test.py -m unit", set()), ("uv run pytest tests/unit/a_test.py --deselect=tests/unit/a_test.py::x", set()), ("uv run ruff check tests/unit/a_test.py", set())])
def test_a_test_file_counts_as_run_only_when_it_ran_whole(argv, files):
    assert cheap.whole_test_files(argv.split()) == files
    c = SimpleNamespace(test_files=set())
    assert cheap.noting(c, lambda words, **more: (1, ""))(argv.split(), cwd=".") == (1, "") and c.test_files == set()
    cheap.noting(c, lambda words, **more: (0, ""))(argv.split(), cwd=".")
    assert c.test_files == files


def test_the_ledger_skips_what_it_cannot_read_and_counts_only_recent_sightings(tmp_path):
    path = tmp_path / "f.jsonl"
    assert ledger.rows(path) == []
    path.write_text('nonsense\n[]\n{"test": 1, "at": 2}\n')
    for at, load in ((100.0, 5), (20 * 86400.0, 9), (20 * 86400.0 + 5, 7)):
        ledger.append(path, {"at": at, "test": A, "load": load})
    (seen,) = ledger.top(path, 20 * 86400.0 + 10)
    assert (seen.count, seen.max_load) == (2, 9) and seen.line() == f"2x {A} (highest load 9)"


def test_a_long_refusal_is_cut_and_says_so():
    text = evidence.shown([evidence.Failure(f"t::{n}", "m") for n in range(25)])
    assert "t::19" in text and "t::20" not in text and text.endswith("and 5 more")


def test_the_suite_keeps_the_test_folders_of_failed_tests_only(tmp_path):
    words = evidence.argv(["uv", "run", "pytest", "tests/unit"], tmp_path, tmp_path / "r.xml")
    assert "tmp_path_retention_policy=failed" in words and words[words.index("tmp_path_retention_policy=failed") - 1] == "-o"
