"""`sm check` through the whole command tree on a scripted machine: which checks a change starts, where each command
comes from (the checkout's selector and hook, never a list in sm), and the receipt bound to the commit.
No network, no real git, uv or node; the lock files live under tmp_path."""

import json
import os
import shutil
import sys
import time
from pathlib import Path
from shlex import split

import pytest
from test_native_preflight import HEAD, MAIN, Machine, core, rt  # noqa: F401  (core and rt are fixtures)

from steuermaschine import verdicts
from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import check

# The checkout's own selector: `sm check` runs what THIS says, so a test of another name proves nothing is listed in sm.
SELECTOR = '''
class Repo:
    def __init__(self, root):
        self.root, self.lanes = root, {}
def classify(repo, changed):
    full = "pyproject.toml" in changed
    pytest = (["tests/unit/prose_rules_test.py"] if any(p.endswith(".md") for p in changed) else []) + (["tests/unit/x_test.py"] if any(p.startswith("src/") for p in changed) else [])
    return {"files": sorted(changed), "full": full, "pytest": ["ALL"] if full else pytest,
            "vitest": ["ALL"] if full else [p.replace(".ts", ".test.ts") for p in changed if p.startswith("web/src/")],
            "e2e_lanes": ["web-1"] if any(p.startswith("web/") for p in changed) else [], "jobs": [], "reasons": []}
'''
WEB = {"web": ["web-prepare=uv run --script scripts/web_build.py prepare", "&web-lint=uv run --script scripts/web_build.py exec biome ci .",
               "&web-types=uv run --script scripts/web_build.py exec tsc --noEmit -p .", "&web-tests=uv run --script scripts/web_build.py exec vitest run --maxWorkers=2 src/a.test.ts"],
       "docs": [], "guards": [], "web_files": ["web/src/a.ts"], "doc_files": [], "note": ""}
DOCS = {"web": [], "docs": ["template=uv run --script scripts/sync_template.py --check", "&typos=uv run typos", "tests=uv run pytest tests/unit/documentation_test.py -n 2 -x -q"],
        "guards": [["uv", "run", "pytest", "tests/integration/guides_test.py", "-n", "2", "-x", "-q"]], "web_files": [], "doc_files": ["docs/adr/0001-x.md"], "note": ""}
NONE = {"web": [], "docs": [], "guards": [], "web_files": [], "doc_files": [], "note": ""}


def checkout(core, hook=NONE, **files):  # noqa: F811
    for path, text in {"Makefile": "all:\n", "scripts/affected.py": SELECTOR, "scripts/scoped_checks.py": "", "src/heinzel/x.py": "X = 1\n", "tests/unit/x_test.py": "",
                       "tests/unit/prose_rules_test.py": "", **files}.items():
        (core / path).parent.mkdir(parents=True, exist_ok=True)
        (core / path).write_text(text)
    def pass_x_test(argv):
        report = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--junitxml=")))
        report.write_text('<testsuite><testcase file="tests/unit/x_test.py" name="test_x"/></testsuite>')
        return "1 passed"

    return Machine(**{"core_scoped_checks": json.dumps(hook)}).on("tests/unit/x_test.py -o junit_family=xunit1", pass_x_test)


def report(done):
    return check.HeadCheck.model_validate(json.loads(done.stdout))


def step(found, name):
    return next(s for s in found.steps if s.name == name)


def test_a_web_change_runs_the_hooks_web_steps_and_the_selected_vitest_file_and_writes_the_receipt(core, rt, tmp_path):  # noqa: F811
    machine = checkout(core, WEB)
    runtime = rt(machine)
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == 0, done
    lines = done.stdout.splitlines()
    assert lines[0] == "sm check aaaaaaaaa (feat/thing) vs origin/main bbbbbbbbb"
    assert [line.split(":")[0].split("] ")[1] for line in lines if line.startswith("  [")] == list(check.cheap.STEPS)
    assert "  [PASS] web: 1 changed web file(s): web-prepare, web-lint, web-types, web-tests green" in lines
    assert "  [PASS] types: only documents, web/, desktop/ or plugins/ changed: the hook runs no type check" in lines and "  [PASS] docs: no document(s) changed" in lines
    assert "         warning: e2e lanes the selector names are not run here: web-1" in lines and "READY" in lines
    assert lines[-1].startswith(f"receipt: checks {HEAD} (written), measured from {MAIN[:12]}: an approval of this exact commit on that base can be recorded. Steps run: tree, ruff,")
    assert "  [PASS] hook: scripts/scoped_checks.py answered: 1 web file(s), 0 document(s), 0 early guard command(s)" in lines
    # the hook was asked with the changed paths and the Vitest files the checkout's selector named
    (probe, where, _), = machine.ran("core_scoped_checks")
    assert json.loads(probe[-1]) == {"changed": ["web/src/a.ts"], "vitest": ["web/src/a.test.ts"]} and probe[-2] == str(core) and where == str(core)
    # its steps ran as it printed them, through the run lock, in the worktree
    history = [json.loads(line)["cmd"] for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    web_steps = [step.split("=", 1)[1] for step in WEB["web"]]
    assert [cmd for cmd in history if cmd in web_steps] == web_steps
    # and they are kept word for word, with their time and tools: a push of sm need not repeat them for an hour
    kept = runtime.providers.store.load(check.RAN_KIND, HEAD)
    assert [" ".join(argv) for argv in kept["ran"]] == web_steps and kept["test_files"] and all(name.endswith("_test.py") for name in kept["test_files"])
    assert kept["at"] == runtime.providers.clock.now() and kept["base"] == MAIN and len(kept["tools"]) == 2 and "ran" not in runtime.providers.store.get_receipt("checks", HEAD)
    assert history.index(web_steps[0]) > max(i for i, cmd in enumerate(history) if "standards" in cmd)  # the cheap checks ran first (m1l9u)
    assert all(call[1] == str(core) and call[2]["HZ_GATE_HELD"] for call in machine.ran("web_build.py"))
    # every gated command runs as on a hosted runner: no global git configuration, so no identity (h1x3g)
    gated = [call for call in machine.calls if (call[2] or {}).get("HZ_GATE_HELD")]
    assert gated and all(call[2]["GIT_CONFIG_GLOBAL"] == "/dev/null" for call in gated)
    assert not machine.ran("ruff") and not machine.ran("mypy") and not machine.ran("coverage run")  # nothing a web change does not need
    # the diff is against the merge-base, and nothing is pushed or read from GitHub
    assert machine.ran("git merge-base origin/main HEAD") and machine.ran(f"git diff --name-only --no-renames {MAIN} HEAD")
    assert not machine.ran("git push") and not [call for call in machine.calls if call[0][0] == "gh"]
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["green"] is True and receipt["head"] == HEAD and receipt["base"] == MAIN and receipt["branch"] == "feat/thing"
    assert receipt["requires_full_pr"] is False
    assert [row["name"] for row in receipt["checks"]] == list(check.cheap.STEPS)
    again = invoke(runtime, ["check", str(core)])  # the same commit again: the receipt is written once
    assert again.exit_code == 0 and again.stdout.splitlines()[-1].startswith(f"receipt: checks {HEAD} (this commit already had one)")


def test_deferred_whole_vitest_is_bound_to_check_receipt(core, rt, tmp_path):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"vitest": ["web/src/a.test.ts"]}))
    hook = {**WEB, "web": ["web-tests=web exec vitest run ./src/a.test.ts"]}
    machine = checkout(core, hook).on("git diff --name-only", "pyproject.toml")
    machine.on("web exec vitest run", vitest_report(core, ["web/src/a.test.ts"]))
    runtime = rt(machine)
    result = invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel)])
    found = report(result)
    assert found.ready and "the whole Vitest suite" in found.ci_must_run
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["head"] == HEAD and receipt["base"] == MAIN and receipt["requires_full_pr"] is True


def vitest_report(worktree, names):
    def write(argv):
        assert "--reporter=default" in argv and "--reporter=json" in argv
        report = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--outputFile.json=")))
        assert not report.exists() and not report.is_relative_to(worktree)
        results = [{"name": str(worktree / name), "status": "passed", "assertionResults": [{"status": "passed"}]} for name in names]
        report.write_text(json.dumps({"success": True, "testResults": results}), encoding="utf-8")
        return "Vitest passed"

    return write


@pytest.mark.parametrize("changed", ["pyproject.toml", "web/src/a.ts"])
def test_named_vitest_green_exit_cannot_hide_a_dropped_suite(core, rt, tmp_path, changed):  # noqa: F811
    wanted = ["web/src/a.test.ts", "web/src/b.test.ts"]
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"vitest": wanted}))
    command = "web exec vitest run ./src/a.test.ts ./src/b.test.ts"
    machine = checkout(core, {**WEB, "web": [f"web-tests={command}"]}).on("git diff --name-only", changed)
    machine.on(command, vitest_report(core, wanted[:1]))
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel)]))
    assert not found.ready and not found.receipt
    assert [failure.step for failure in found.failures] == ["web"]
    assert "omits a selection" in found.failures[0].message
    assert not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)


@pytest.mark.parametrize("automatic, deferred", [("web/src/a.ts\nweb/src/b.ts", True), ("web/src/a.ts", False)])
def test_exact_vitest_runs_only_named_files_and_records_full_pr_when_it_omits_tests(core, rt, tmp_path, automatic, deferred):  # noqa: F811
    wanted = "web/src/a.test.ts"
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"vitest": [wanted]}))
    command = "web exec vitest run ./src/a.test.ts"
    hook = {**WEB, "web": [*WEB["web"][:-1], f"web-tests={command}"]}
    machine = checkout(core, hook).on("git diff --name-only", automatic).on(command, vitest_report(core, [wanted]))
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel), "--vitest-exact"]))
    assert found.ready and found.receipt
    (probe, _, _), = machine.ran("core_scoped_checks")
    assert json.loads(probe[-1])["vitest"] == [wanted]
    assert machine.ran(command) and machine.ran("biome ci") and machine.ran("tsc --noEmit")
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["head"] == HEAD and receipt["base"] == MAIN and receipt["requires_full_pr"] is deferred
    assert found.ci_must_run == receipt["ci_must_run"] == (["the whole Vitest suite"] if deferred else [])


@pytest.mark.parametrize("reported", [["web/src/a.test.ts", "web/src/nested/src/a.test.ts"], ["web/src/nested/src/a.test.ts"], []])
def test_exact_vitest_green_exit_cannot_hide_extra_or_missing_results(core, rt, tmp_path, reported):  # noqa: F811
    wanted = "web/src/a.test.ts"
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"vitest": [wanted]}))
    command = "web exec vitest run ./src/a.test.ts"
    machine = checkout(core, {**WEB, "web": [f"web-tests={command}"]}).on(command, vitest_report(core, reported))
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel), "--vitest-exact"]))
    assert not found.ready and not found.receipt
    assert [failure.step for failure in found.failures] == ["web"]
    assert "reported Vitest" in found.failures[0].message
    assert not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)


@pytest.mark.parametrize("selection", [None, {}, {"vitest": []}, {"vitest": ["web/src/a b.test.ts"]}])
def test_exact_vitest_refuses_missing_empty_or_invalid_selection(core, rt, tmp_path, selection):  # noqa: F811
    machine = checkout(core)
    runtime = rt(machine)
    args = ["check", str(core), "--vitest-exact"]
    if selection is not None:
        sel = tmp_path / "sel.json"
        sel.write_text(json.dumps(selection))
        args.extend(["--sel", str(sel)])
    result = invoke(runtime, args)
    assert result.exit_code == 2, result
    assert not machine.ran("core_scoped_checks") and not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)


def test_a_document_change_runs_the_docs_style_test_the_selector_names_and_the_hooks_document_steps(core, rt):  # noqa: F811
    machine = checkout(core, DOCS).on("git diff --name-only", "docs/adr/0001-x.md")
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert found.ready and found.receipt and found.selector == "core" and found.changed == 1
    assert step(found, "docs").detail == "1 changed document(s): template, typos, tests green" and step(found, "web").detail == "no web file(s) changed"
    assert machine.ran("sync_template.py --check") and machine.ran("uv run typos") and machine.ran("tests/unit/documentation_test.py")
    pytest_roots = {call[2]["PYTEST_DEBUG_TEMPROOT"] for call in machine.ran("uv run pytest")}
    assert len(pytest_roots) == 1
    assert machine.ran("tests/integration/guides_test.py")  # the hook's early guard, as the hook prints it
    (selected,) = [call[0] for call in machine.ran("tests/unit/prose_rules_test.py")]  # the selector's test: no name of it exists in sm
    assert selected[:5] == ["uv", "run", "python", "-m", "pytest"] and selected[-4] == "tests/unit/prose_rules_test.py" and selected[-1].startswith("--junit-xml=")
    assert step(found, "tests").data == {"tests": ["tests/unit/prose_rules_test.py"], "guards": 1, "selector": "core", "unit_suite": False}
    assert not machine.ran("biome") and not machine.ran("coverage run") and not machine.ran("ruff")


def test_a_source_change_runs_ruff_types_and_the_selected_tests_on_it_and_no_coverage(core, rt):  # noqa: F811
    machine = checkout(core).on("git diff --name-only", "src/heinzel/x.py")
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert found.ready and found.receipt, found
    assert [call[0][2:] for call in machine.ran("uv run ruff")] == [["ruff", "format", "--check", "--force-exclude", "--", "src/heinzel/x.py"],
                                                                    ["ruff", "check", "--no-fix", "--force-exclude", "--", "src/heinzel/x.py"]]
    # the type checks name the changed files: never the whole project
    assert [call[0][-3:] for call in machine.ran("uv run mypy")] == [["run", "mypy", "src/heinzel/x.py"]]
    assert [call[0][-3:] for call in machine.ran("uv run pyright")] == [["run", "pyright", "src/heinzel/x.py"]]
    assert not machine.ran("coverage") and "coverage" not in [s.name for s in found.steps]
    assert [call for call in machine.ran("uv run python -m pytest") if "tests/unit/x_test.py" in call[0]]
    assert "clean over 1 changed Python file(s)" in step(found, "types").detail and step(found, "tests").detail == "1 selected test file(s)"


def src_change(core, **rules):  # noqa: F811
    machine = checkout(core).on("git diff --name-only", "src/heinzel/x.py")
    for needle, answer in rules.items():
        machine.on(needle, answer)
    return machine


@pytest.mark.parametrize("rc", [75, 124])
def test_a_types_step_with_no_slot_or_a_timeout_fails_and_writes_no_receipt(core, rt, rc):  # noqa: F811
    found = report(invoke(rt(src_change(core, **{"uv run pyright": Result(rc, "", "")})), ["--format", "json", "check", str(core)]))
    assert not found.ready and not found.receipt and [f.step for f in found.failures] == ["types"]
    assert "pyright" in found.failures[0].message and f"(exit {rc})" in found.failures[0].message and step(found, "types").status != "SKIP"


def test_the_receipt_names_the_steps_that_ran_and_says_coverage_and_types_are_ci_enforced(core, rt):  # noqa: F811
    found = report(invoke(rt(src_change(core)), ["--format", "json", "check", str(core)]))
    assert found.ready and found.receipt and "Steps run: " in found.receipt_note and "types" in found.receipt_note and "PR CI enforces" in found.receipt_note


def test_a_real_type_error_and_a_busy_type_check_both_fail(core, rt):  # noqa: F811
    machine = src_change(core, **{"uv run mypy": Result(1, "x.py:1: error: bad\n", ""), "uv run pyright": Result(124, "", "")})
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert not found.ready and [f.step for f in found.failures] == ["types", "types"]
    assert "mypy failed on the changed files (exit 1)" in found.failures[0].message and "pyright ran out of time" in found.failures[1].message


def test_a_timeout_of_a_gating_step_fails_and_is_never_skipped(core, rt):  # noqa: F811
    found = report(invoke(rt(src_change(core, **{"tests/unit/x_test.py": Result(124, "", "")})), ["--format", "json", "check", str(core)]))
    assert not found.ready and [f.step for f in found.failures] == ["tests"] and "exit 124" in found.failures[0].message and not found.receipt


def hold(directory, kind, count):
    """Hold `count` slot files of the pool the way other runs do: an exclusive flock each."""
    import fcntl
    import os

    fds = []
    for n in range(count):
        fd = os.open(directory / f"sm-{kind}.slot.{n}", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        fds.append(fd)
    return fds


def release(fds):
    import fcntl
    import os

    for fd in fds:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.fixture(autouse=True)
def small_machine(monkeypatch):
    """Every test here runs on a machine of 8 cores and 16 GB (4 slots, load bar 30), whatever the machine that runs the tests."""
    from steuermaschine_heinzel.native.check_lib import slots

    monkeypatch.setattr(slots, "machine", lambda: slots.Machine(cores=8, memory_gb=16))


@pytest.mark.parametrize("cores,memory_gb,count,limit", [
    (0, 0, 4, 30), (8, 16, 4, 30), (10, 24, 4, 30), (15, 48, 7, 30), (18, 48, 9, 36), (18, 24, 4, 36), (32, 40, 8, 64), (32, 128, 16, 64),
])
def test_slots_and_the_load_bar_follow_cores_and_memory_and_never_fall_under_4_and_30(cores, memory_gb, count, limit):
    from steuermaschine_heinzel.native.check_lib import slots

    host = slots.Machine(cores=cores, memory_gb=memory_gb)
    assert slots.check_slots(host) == count and slots.start_max_load(host) == limit


def test_the_machine_is_read_from_the_system_and_an_unknown_memory_counts_as_none(monkeypatch):
    from steuermaschine_heinzel.native.check_lib import slots

    monkeypatch.undo()  # the real machine(), not the small one of this file
    monkeypatch.setattr(slots.os, "cpu_count", lambda: 18)
    monkeypatch.setattr(slots.os, "sysconf", {"SC_PAGE_SIZE": 16384, "SC_PHYS_PAGES": 48 * 1024**3 // 16384}.__getitem__)
    assert slots.machine() == slots.Machine(cores=18, memory_gb=48)

    def unknown(name):
        raise ValueError(name)

    monkeypatch.setattr(slots.os, "sysconf", unknown)
    monkeypatch.setattr(slots.os, "cpu_count", lambda: None)
    assert slots.machine() == slots.Machine(cores=0, memory_gb=0)


def test_a_machine_of_18_cores_and_48_gb_runs_9_checks_and_starts_one_at_load_36(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    pro, stack = slots.Machine(cores=18, memory_gb=48), __import__("contextlib").ExitStack()
    with stack:
        grants = [stack.enter_context(slots.pool(tmp_path, host=pro, wait=0.0, demote=lambda: None)) for _ in range(10)]
        assert sorted(g.slot for g in grants if g.granted) == list(range(9))
        assert not grants[9].granted and "no check slot of 9 was free" in grants[9].deferred
    with slots.pool(tmp_path, host=pro, load=lambda: 36.0, demote=lambda: None) as wire:
        assert wire.granted
    with slots.pool(tmp_path, host=pro, load=lambda: 37.0, wait=0.0) as busy:
        assert not busy.granted and "load 37 is over 36" in busy.deferred


def test_a_check_beside_another_waits_for_its_turn_on_any_machine_and_is_never_ready(core, rt, tmp_path, monkeypatch):  # noqa: F811
    from steuermaschine_heinzel.native.check_lib import slots

    monkeypatch.setattr(slots, "machine", lambda: slots.Machine(cores=18, memory_gb=48))
    fds = hold(tmp_path / "locks", "check", 1)
    try:
        machine = src_change(core)
        runtime = rt(machine)
        done = invoke(runtime, ["check", "--no-wait", str(core)])
    finally:
        release(fds)
    assert done.exit_code == 75 and "no check slot of 1 was free within 0 s" in done.stderr and "READY" not in done.stdout
    assert not machine.ran("ruff") and not machine.ran("mypy") and not machine.ran("pytest") and not machine.ran("scoped_checks")  # nothing ran
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


def test_the_pool_gives_four_check_slots_and_defers_the_fifth_after_its_wait_without_failing(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    said, now = [], [0.0]

    def nap(seconds):
        now[0] += seconds

    demoted = []
    with slots.pool(tmp_path, demote=lambda: demoted.append(1)) as a, slots.pool(tmp_path) as b, slots.pool(tmp_path) as c, slots.pool(tmp_path) as d:
        assert sorted(g.slot for g in (a, b, c, d)) == [0, 1, 2, 3] and all(g.granted for g in (a, b, c, d)) and demoted == [1]
        with slots.pool(tmp_path, say=said.append, sleep=nap, clock=lambda: now[0]) as fifth:  # never raises, never waits longer than its wait
            assert not fifth.granted and now[0] == 540.0 and "no check slot of 4 was free within 540 s" in fifth.deferred
        assert len(said) == 1 and "waiting in line up to 540 s" in said[0]
    with slots.pool(tmp_path) as again:  # released: the next run gets a slot at once
        assert again.granted


def test_a_slot_freed_while_waiting_goes_to_the_waiting_run(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    fds = hold(tmp_path, "check", 4)
    with slots.pool(tmp_path, sleep=lambda _s: release(fds[:1]) if fds else None, demote=lambda: None) as grant:
        assert grant.granted and grant.slot == 0


def test_a_check_waits_out_a_load_over_30_and_starts_at_30(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    naps = []
    with slots.pool(tmp_path, load=lambda: 31.0, sleep=naps.append, wait=0.0) as busy:
        assert not busy.granted and "load 31 is over 30" in busy.deferred and not naps
    loads = iter([31.0, 31.0, 12.0])
    with slots.pool(tmp_path, load=lambda: next(loads), sleep=naps.append, demote=lambda: None) as later:
        assert later.granted and len(naps) == 2
    with slots.pool(tmp_path, load=lambda: 30.0, demote=lambda: None) as wire:
        assert wire.granted  # a check starts at 30, not over it
    assert not hasattr(slots, "SIM_SLOTS")  # no simulator slot: sm check starts no simulator


def test_the_priority_is_lowered_to_background_on_a_grant_only(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native.check_lib import slots

    class Commands:
        calls: list = []

        def run(self, argv, cwd=None, timeout=None, env=None):
            self.calls.append(argv)
            return Result(0, "", "")

    commands = Commands()
    niced: list = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(slots.os, "nice", lambda n: niced.append(n) or n)
    with slots.pool(tmp_path, demote=lambda: slots.lower_priority(commands)):
        pass
    # macOS too: nice, never taskpolicy -b (it confines a run to the efficiency cores and timed guards fail on time)
    assert niced == [10] and not commands.calls
    niced.clear()
    with slots.pool(tmp_path, load=lambda: 99.0, wait=0.0, demote=lambda: slots.lower_priority(commands)):
        pass
    assert not niced  # a deferred run is never demoted: it runs nothing


def _which(*found):
    return lambda name: f"/usr/sbin/{name}" if name in found else None


def _nowhere(place):
    return False


UTILITY = ["/usr/sbin/taskpolicy", "-c", "utility"]


def test_the_clamp_applies_only_where_runner_vms_run_unless_set():
    from steuermaschine_heinzel.native.check_lib import slots

    assert slots.clamp("auto", _which("tart", "taskpolicy"), _nowhere) == UTILITY
    assert slots.clamp("auto", _which("taskpolicy"), _nowhere) == []  # a hosted runner or a VM guest: no tart
    assert slots.clamp("on", _which("taskpolicy"), _nowhere) == UTILITY
    assert slots.clamp("off", _which("tart", "taskpolicy"), lambda place: True) == []
    assert slots.clamp("on", _which("tart"), _nowhere) == []  # fails open: no taskpolicy (not macOS), the command runs as is
    assert slots.clamp() == []  # under pytest without an injected lookup: never the real host's tools
    assert check.CheckSettings().check_low_priority == "auto"


@pytest.mark.parametrize("place", ["/opt/homebrew/bin/tart", "/usr/local/bin/tart", "~/Library/Application Support/gh-vm-runner"])
def test_auto_finds_runner_vms_without_a_login_path(place):
    """ssh, launchd and bare agent hosts have no /opt/homebrew/bin on PATH: the fixed places still turn the clamp on."""
    from steuermaschine_heinzel.native.check_lib import slots

    assert slots.clamp("auto", _which("taskpolicy"), lambda found: found == place) == UTILITY


def test_the_state_line_says_whether_the_clamp_is_on():
    from steuermaschine_heinzel.native.check_lib import slots

    assert "under taskpolicy -c utility" in slots.state(UTILITY, "auto")
    assert "normal priority (check_low_priority=auto: no runner VMs" in slots.state([], "auto")
    assert slots.state([], "off").endswith("(check_low_priority=off)")


def test_the_budget_names_the_clamp_when_it_runs_out():
    from steuermaschine_heinzel.native.check_lib import budget, slots

    now = [0.0]
    spent = budget.Budget(lambda: now[0], seconds=90, note=slots.SLOW)
    now[0] = 91
    with pytest.raises(budget.OverBudget, match="spent \\(slow under the clamp"):
        spent.ensure()
    assert budget.Budget(lambda: 0.0).reason() == "the local budget of 120 s is spent"


def test_only_a_command_that_can_start_is_clamped(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    script = tmp_path / "bin" / "tool"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    assert not slots.startable(["bin/tool"], str(tmp_path))  # not executable: 126 must stay 126
    script.chmod(0o755)
    assert slots.startable(["bin/tool"], str(tmp_path)) and slots.startable([str(script)])
    assert slots.startable(["tool"], env={"PATH": str(script.parent)})
    assert not slots.startable(["tool"], env={"PATH": str(tmp_path)}) and not slots.startable(["no-such-tool-ckj3b"]) and not slots.startable([])


def test_the_clamped_runner_prefixes_every_start_and_keeps_its_exit_code():
    from steuermaschine_heinzel.native.check_lib import slots

    class Spawner:
        calls: list = []
        name = "fake"

        def run(self, argv, cwd=None, timeout=None, env=None):
            self.calls.append(("run", argv, cwd, timeout))
            return Result(3, "out", "err")

        def run_bytes(self, argv, cwd, timeout, env, *, input=None):
            self.calls.append(("bytes", argv, cwd, timeout))
            return 4, b""

        def passthrough(self, argv, cwd=None, env=None, timeout=None):
            self.calls.append(("pass", argv, cwd, timeout))
            return 5

    python, inner = sys.executable, Spawner()
    runner = slots.Clamped.of(inner, UTILITY)
    assert runner.run([python, "-V"], cwd="/", timeout=150).rc == 3
    assert runner.run_bytes([python, "-V"], "/", 30, {}) == (4, b"")
    assert runner.passthrough([python, "-V"], timeout=60) == 5 and runner.name == "fake"
    assert runner.run(["no-such-tool-ckj3b", "run"]).rc == 3  # cannot start: passed on as is, for the runner's own 127
    assert Spawner.calls == [("run", [*UTILITY, python, "-V"], "/", 150), ("bytes", [*UTILITY, python, "-V"], "/", 30),
                             ("pass", [*UTILITY, python, "-V"], None, 60), ("run", ["no-such-tool-ckj3b", "run"], None, None)]
    assert slots.Clamped.of(inner, []) is inner and slots.Clamped.of(runner, UTILITY) is runner  # off: untouched; never twice


def test_a_check_on_a_vm_host_starts_its_commands_clamped(core, rt, monkeypatch):  # noqa: F811
    from steuermaschine_heinzel.native.check_lib import slots

    monkeypatch.setattr(slots, "clamp", lambda mode="auto", which=None, exists=None: UTILITY if mode == "auto" else [])
    monkeypatch.setattr(slots, "startable", lambda argv, cwd=None, env=None: True)
    machine = src_change(core)
    done = invoke(rt(machine), ["--format", "json", "check", str(core)])
    assert report(done).ready
    for needle in ("uv run ruff", "uv run mypy", "git rev-parse"):
        started = [argv for argv, _, _ in machine.ran(needle)]
        assert started and all(argv[:3] == UTILITY for argv in started), needle
    tests = [argv for argv, _, _ in machine.ran("python -m pytest")]
    assert tests and not any("taskpolicy" in argv[0] for argv in tests)  # Core's rule on CPU time must not depend on the core a test lands on


VM = "/System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine"


@pytest.mark.parametrize(("listing", "given", "workers"), [
    (f"  1.3 {VM}\n 387.5 {VM}\n  90.0 /usr/bin/python3\n", {}, "4"), (f"387,5 {VM}\n", {"PYTEST_XDIST_AUTO_NUM_WORKERS": "8"}, "4"),
    (f"387.5 {VM}\n", {"PYTEST_XDIST_AUTO_NUM_WORKERS": "3"}, "3"),  # the run lock's own cap is lower
    (f"  1.3 {VM}\n  1.0 {VM}\n", {"PYTEST_XDIST_AUTO_NUM_WORKERS": "8"}, "8"), (" 90.0 /usr/bin/python3\n", {}, None),  # they only wait; none is up
    (None, {}, "4")])  # nobody can tell
def test_pytest_gets_fewer_workers_only_while_a_runner_vm_works(listing, given, workers):
    from steuermaschine_heinzel.native.check_lib import slots

    seen = []

    class Commands:
        def run(self, argv, cwd=None, timeout=None, env=None):
            if argv[0] == "ps":
                return Result(1, "", "x") if listing is None else Result(0, listing, "")
            seen.append((argv, env))
            return Result(0, "", "")

        def passthrough(self, argv, cwd=None, env=None, timeout=None):
            seen.append((argv, env))
            return 0

    runner = slots.Clamped.of(Commands(), UTILITY)
    for argv in (["uv", "run", "python", "-m", "pytest", "-q", "-n", "auto", "tests/unit/a_test.py"], ["/x/.venv/bin/pytest", "tests"]):
        runner.run(argv, env=dict(given))
        runner.passthrough(argv, env=dict(given))
    assert len(seen) == 4 and all(argv[0] != UTILITY[0] and (env or {}).get("PYTEST_XDIST_AUTO_NUM_WORKERS") == workers for argv, env in seen)
    seen.clear()
    runner.run(["sh", "-c", "true"], env=dict(given))
    assert seen == [([*UTILITY, "sh", "-c", "true"], given)]  # and nothing else knows of it


def test_a_check_with_the_setting_off_starts_its_commands_as_they_are(core, rt, monkeypatch):  # noqa: F811
    from steuermaschine_heinzel.native.check_lib import slots

    monkeypatch.setenv("SM_HEINZEL__CHECK_LOW_PRIORITY", "off")
    monkeypatch.setattr(slots, "clamp", lambda mode="auto", which=None, exists=None: UTILITY if mode == "auto" else [])
    machine = src_change(core)
    assert report(invoke(rt(machine), ["--format", "json", "check", str(core)])).ready
    assert not [call for call in machine.calls if "taskpolicy" in call[0][0]]


@pytest.mark.skipif(sys.platform != "darwin" or shutil.which("taskpolicy") is None, reason="macOS taskpolicy only")
def test_the_real_clamp_runs_at_pri_20_keeps_exit_codes_and_a_missing_tool_stays_127():
    """The real tool and the real runner, prefix from the source: the command runs in taskpolicy's own process at pri 20
    (the utility bucket, whatever pytest itself runs at), its exit code kept; a missing tool is 127 with or without it."""
    from steuermaschine.defaults import Subprocess
    from steuermaschine_heinzel.native.check_lib import slots

    prefix = slots.clamp("on", shutil.which, _nowhere)
    assert prefix == [shutil.which("taskpolicy"), "-c", "utility"]
    runner = slots.Clamped.of(Subprocess(), prefix)
    done = runner.run(["/bin/sh", "-c", "ps -o pri= -p $$; ps -o comm= -p $PPID; exit 7"], timeout=30)
    pri, parent = done.out.split("\n")[:2]
    assert done.rc == 7 and int(pri) == 20 and "taskpolicy" not in parent
    assert runner.run(["no-such-tool-ckj3b"], timeout=30).rc == Subprocess().run(["no-such-tool-ckj3b"], timeout=30).rc == 127


def test_a_check_at_load_40_with_no_wait_exits_75_at_once(core, rt, monkeypatch):  # noqa: F811
    monkeypatch.setattr("steuermaschine_heinzel.native.check_lib.slots.os.getloadavg", lambda: (40.0, 30.0, 20.0))
    machine = src_change(core)
    runtime = rt(machine)
    done = invoke(runtime, ["check", "--no-wait", str(core)])
    assert done.exit_code == 75 and "load 40 is over 30" in done.stderr and not machine.ran("ruff") and not runtime.providers.clock.slept


def test_fifteen_checks_at_once_run_four_and_defer_eleven(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    stack, grants = __import__("contextlib").ExitStack(), []
    with stack:
        for _ in range(15):
            grants.append(stack.enter_context(slots.pool(tmp_path, wait=0.0, demote=lambda: None)))
        assert sum(g.granted for g in grants) == 4 and sum(not g.granted for g in grants) == 11 and all(g.deferred for g in grants if not g.granted)


def many_tests(core, count, owned=True):  # noqa: F811
    """A selection of COUNT test files for a change of src/heinzel/x.py; with `owned` the first, x_test.py, is named for the module."""
    names = [f"tests/unit/t{n}_test.py" for n in range(count)]
    if owned:
        names[0] = "tests/unit/x_test.py"
    selector = SELECTOR.replace('(["tests/unit/x_test.py"] if any(p.startswith("src/") for p in changed) else [])', f"({names!r} if any(p.startswith('src/') for p in changed) else [])")
    return checkout(core, **{"scripts/affected.py": selector}).on("git diff --name-only", "src/heinzel/x.py")


def costing(core, seconds, files):  # noqa: F811
    """FILES in the checkout, and Core's table that says what each of them costs."""
    for path in files:
        (core / path).parent.mkdir(parents=True, exist_ok=True)
        (core / path).write_text("")
    rows = "".join(f'"{path.removeprefix("tests/")}" = {seconds}\n' for path in files)
    (core / "tests/unit/lane_costs.toml").write_text(f"[linux]\n{rows}")


def test_a_selection_over_five_minutes_runs_the_closest_tests_and_names_the_rest(core, rt):  # noqa: F811
    files = ["tests/unit/x_test.py", *(f"tests/unit/t{n}_test.py" for n in range(1, 41))]
    machine = many_tests(core, 41)
    costing(core, 100, files)
    (core / "scripts/related_tests.py").write_text("")
    machine.on("related_tests.py --closest", "\n".join([files[0], *reversed(files[1:]), "not covered: every end-to-end test"]))
    runtime = rt(machine)
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    found = report(done)
    assert done.exit_code == 0 and found.ready and found.receipt, done
    here, left = [files[0], *files[:-12:-1]], [*reversed(files[1:-11])]  # 12 files of 100 s are 5 minutes on 4 workers
    ran = [word for argv, _, _ in machine.ran("python -m pytest") for word in argv if word in files]
    assert ran == here and all("-n 4" in " ".join(argv) for argv, _, _ in machine.ran("python -m pytest") if here[0] in argv)
    said = f"29 of 41 selected test files, the least related, about 12 min ({', '.join(left[:3])} and 26 more)"
    assert found.ci_must_run == [said] and f"deferred to CI: {said}" in found.receipt_note and not found.requires_full_pr
    assert step(found, "tests").status == "WARN" and "12 of 41 selected test file(s) ran, 29 deferred to PR CI (over 5 min)" in step(found, "tests").detail
    assert machine.ran("ruff") and machine.ran("mypy")  # the cheap checks of the change still did
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["deferred"] is True and receipt["ci_must_run"] == [said] and receipt["tests_left_out"] == left
    assert (receipt["tests_ran"], receipt["tests_selected"]) == (12, 41)
    stored, _ = verdicts.check_receipt(runtime.providers.store, HEAD)
    assert verdicts.deferred_note(stored) == "12 of 41 test files ran locally; 29 deferred to PR CI (required check)"


def test_many_cheap_tests_all_run_here(core, rt):  # noqa: F811
    """The old limit was 40 files, whatever they took."""
    files = ["tests/unit/x_test.py", *(f"tests/unit/t{n}_test.py" for n in range(1, 90))]
    machine = many_tests(core, 90)
    costing(core, 0.5, files)
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready and found.ci_must_run == [] and step(found, "tests").detail.startswith("90 selected test file(s)")
    batches = [[word for word in argv if word in files] for argv, _, _ in machine.ran("python -m pytest")]
    assert [len(batch) for batch in batches if batch] == [40, 40, 10]


def test_a_selected_test_that_ran_among_the_standards_does_not_run_again(core, rt):  # noqa: F811
    (core / "scripts").mkdir(parents=True, exist_ok=True)
    (core / "scripts/preflight_standards.txt").write_text("tests/unit/x_test.py\n")
    machine = checkout(core).on("git diff --name-only", "src/heinzel/x.py")
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert found.ready and "1 selected test file(s), 1 of them among the standards tests" in step(found, "tests").detail
    assert len([argv for argv, _, _ in machine.ran("python -m pytest") if "tests/unit/x_test.py" in argv]) == 1


@pytest.mark.parametrize("count", [1, 41])
def test_changed_test_fallback_runs_only_conventional_unit_files(core, rt, count):  # noqa: F811
    units = ["tests/unit/nested/changed_test.py", "tests/unit/test_other.py"]
    outside = ["tests/e2e/x_test.py", "tests/integration/test_x.py", "tests/unit/helpers.py", "tests/unit/conftest.py"]
    machine = many_tests(core, count)
    for path in [*units, *outside, *(f"tests/unit/t{n}_test.py" for n in range(1, count))]:
        target = core / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("")
    changed = ["src/heinzel/x.py", *units, *outside]
    machine.on("git diff --name-only", "\n".join(changed))
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert found.ready
    runs = [argv for argv, _, _ in machine.ran("python -m pytest")]
    assert all(any(path in argv for argv in runs) for path in ["tests/unit/x_test.py", *units])
    assert not any(path in argv for argv in runs for path in outside)


@pytest.mark.parametrize("outside", [False, True])
def test_a_selection_over_five_minutes_that_no_test_owns_is_exit_75_and_writes_no_receipt(core, rt, outside):  # noqa: F811
    machine = many_tests(core, 41, owned=False)
    costing(core, 100, [f"tests/unit/t{n}_test.py" for n in range(41)])
    if outside:
        target = core.parent / "outside_test.py"
        target.write_text("")
        path = "tests/unit/changed_test.py"
        (core / path).symlink_to(target)
        machine.on("git diff --name-only", f"src/heinzel/x.py\n{path}")
    runtime = rt(machine)
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    assert done.exit_code == 75 and "no test owns a changed module" in done.stdout + done.stderr, done
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    assert not [call for call in machine.ran("pytest")
                if any(word.startswith("tests/unit/t") or word == "tests/unit/changed_test.py" for word in call[0])]


def test_a_full_selection_without_a_test_of_the_change_itself_needs_the_full_ci(core, rt):  # noqa: F811
    """Where the selector says "everything", sm ran nothing before: now the closest tests run and the full CI is demanded."""
    files = [f"tests/unit/t{n}_test.py" for n in range(41)]
    machine = checkout(core, **{"scripts/related_tests.py": ""}).on("git diff --name-only", "pyproject.toml\nsrc/heinzel/x.py")
    costing(core, 100, files)
    machine.on("related_tests.py --closest", "\n".join([*files, "not covered: every end-to-end test"]))
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready and found.requires_full_pr and "12 of 41 selected test file(s) ran" in step(found, "tests").detail
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)["requires_full_pr"]


@pytest.mark.parametrize("fallback", ["changed", "named", "both"])
def test_wide_selection_runs_local_fallback_and_requires_full_ci(core, rt, tmp_path, fallback):  # noqa: F811
    files = [f"tests/unit/t{n}_test.py" for n in range(256)]
    machine = many_tests(core, 256, owned=False)
    costing(core, 1300, files)  # nothing fits the time but what runs in any case
    args = ["--format", "json", "check", "--extended", str(core)]
    expected = set()
    if fallback in {"changed", "both"}:
        machine.on("git diff --name-only", f"src/heinzel/x.py\n{files[1]}")
        expected.add(files[1])
    if fallback in {"named", "both"}:
        sel = tmp_path / "sel.json"
        sel.write_text(json.dumps({"python": [files[2]]}))
        machine.on("junit_family=xunit1", pytest_report(core, f'<testcase file="{files[2]}"/>'))
        args += ["--sel", str(sel)]
        expected.add(files[2])
    runtime = rt(machine)
    done = invoke(runtime, args)
    found = report(done)
    assert done.exit_code == 0 and found.ready and found.requires_full_pr, found
    if fallback in {"named", "both"}:
        (command, _, _), = machine.ran("junit_family=xunit1")
        assert command[:5] == ["uv", "run", "python", "-m", "pytest"]
    assert {file for argv, _, _ in machine.ran("pytest") for file in files if file in argv} == expected
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["deferred"] and receipt["requires_full_pr"]
    assert receipt["ci_must_run"][0].startswith(f"{256 - len(expected)} of 256 selected test files, the least related, about ")
    assert set(receipt["tests_left_out"]) == {*files} - expected
    assert (receipt["tests_ran"], receipt["tests_selected"]) == (len(expected), 256)


def test_wide_selection_with_only_a_locked_fallback_still_waits(core, rt):  # noqa: F811
    locked = "tests/unit/heads/desktop_installation_test.py"
    (core / locked).parent.mkdir(parents=True, exist_ok=True)
    (core / locked).write_text("")
    machine = many_tests(core, 41, owned=False).on("git diff --name-only", f"src/heinzel/x.py\n{locked}")
    costing(core, 1300, [f"tests/unit/t{n}_test.py" for n in range(41)])
    runtime = rt(machine)
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    assert done.exit_code == 75 and "the run lock refused every selected test file that fits the time" in done.stdout, done
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    assert all(locked not in argv for argv, _, _ in machine.ran("pytest"))


def test_a_test_that_imports_the_changed_module_owns_it(core, rt):  # noqa: F811
    """It runs, although 30 others stand before it and only 12 fit: this Core cannot say which test is the closest."""
    machine = many_tests(core, 41, owned=False)
    costing(core, 100, [f"tests/unit/t{n}_test.py" for n in range(41)])
    (core / "tests/unit/t30_test.py").write_text("from heinzel.x import X\n")
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert found.ready and not found.requires_full_pr and found.ci_must_run[0].startswith("29 of 41 selected test files")
    assert any("tests/unit/t30_test.py" in call[0] for call in machine.ran("pytest"))


def test_package_initializer_ownership_is_exact_and_keeps_explicit_and_changed_tests(core):  # noqa: F811
    from steuermaschine_heinzel.native.check_lib import cheap

    paths = [
        "tests/unit/descendant_test.py",
        "tests/unit/prefix_package_test.py",
        "tests/unit/exact_test.py",
        "tests/unit/changed_test.py",
        "tests/unit/explicit_test.py",
    ]
    texts = {
        paths[0]: "from heinzel.package.child import Value\n",
        paths[1]: "from heinzel.package_tools import Value\n",
        paths[2]: "from heinzel.package import Value\n",
        paths[3]: "VALUE = 1\n",
        paths[4]: "VALUE = 2\n",
    }
    for path, text in texts.items():
        target = core / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    source = "src/heinzel/package/__init__.py"
    changed = [source, paths[3]]
    ctx = cheap.Ctx(wt=core)
    ctx.changed = lambda *prefixes, filter_="": [path for path in changed if not prefixes or any(path.startswith(prefix) for prefix in prefixes)]
    ctx.plan.changed = changed
    ctx.plan.pytest = paths[:3]
    ctx.plan.extra = [paths[4]]

    assert cheap.owning_tests(ctx, paths[:3]) == [paths[2]]
    assert cheap.selected_tests(ctx) == [*paths[:3], paths[4], paths[3]]


def test_a_package_initializer_without_an_exact_local_owner_still_fails_closed(core, rt):  # noqa: F811
    machine = many_tests(core, 41, owned=False).on("git diff --name-only", "src/heinzel/package/__init__.py")
    costing(core, 100, [f"tests/unit/t{n}_test.py" for n in range(41)])
    for n in range(41):
        (core / "tests/unit" / f"t{n}_test.py").write_text("from heinzel.package.child import Value\n")
    runtime = rt(machine)
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    assert done.exit_code == 75 and "no test owns a changed module" in done.stdout + done.stderr
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


def test_40_test_files_still_run_here(core, rt):  # noqa: F811
    for n in range(40):
        (core / "tests/unit" / f"t{n}_test.py").parent.mkdir(parents=True, exist_ok=True)
        (core / "tests/unit" / f"t{n}_test.py").write_text("")
    machine = many_tests(core, 40)
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert found.ready and not found.ci_must_run and any("tests/unit/x_test.py" in call[0] for call in machine.ran("pytest"))


def test_a_150_file_mechanical_change_is_checked_cheaply_and_ships_without_a_failure(core, rt):  # noqa: F811
    paths = [f"src/heinzel/m{n}.py" for n in range(150)]
    for path in paths:
        (core / path).parent.mkdir(parents=True, exist_ok=True)
        (core / path).write_text("X = 1\n")
    paths.append("src/heinzel/x.py")  # the one module whose test (x_test.py) is among the selected files
    machine = many_tests(core, 41).on("git diff --name-only", "\n".join(paths)).on("git ls-files", "\n".join(paths))
    costing(core, 1200, ["tests/unit/x_test.py", *(f"tests/unit/t{n}_test.py" for n in range(1, 41))])  # one of them is five minutes
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert found.ready and found.changed == 151 and found.ci_must_run[0].startswith("40 of 41 selected test files")


def test_a_budget_spent_between_steps_exits_75_and_is_never_ready(core, rt):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)
    clock = runtime.providers.clock

    def slow_ruff(argv):  # the formatter "takes" 121 s: the budget is gone before the next step starts
        clock.t += 121
        return Result(0, "", "")

    machine.on("ruff format", slow_ruff)
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == 75, done
    assert "local budget of 120 s is spent" in done.stderr
    # what ran and what did not, by name (m1l9u): the run says it, it does not fail
    assert "green before the budget ended: tree, ruff, bound; not run: hook, guards, parity, standards, docs, types, web, tests" in " ".join(done.stderr.split())
    assert split(done.stderr.splitlines()[-1]) == ["sm", "check", str(core), "--extended"]
    assert "the same focused checks more time" in done.stderr
    assert "rerun your original sm head admit command to adopt that receipt" in done.stderr
    assert "goes on from here: what passed for this commit does not run again for 35 minutes" in done.stderr
    assert not machine.ran("mypy") and runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


def test_a_check_that_ran_out_of_time_goes_on_where_it_stopped(core, rt):  # noqa: F811
    """Twice on 23 December 2026 a check ended after its 600 s with nothing failed, on a Mac loaded by our own work, and the next
    one began with the first test again."""
    machine = src_change(core)
    runtime = rt(machine)
    clock = runtime.providers.clock
    began = clock.t

    def slow(argv):
        clock.t += 121
        return Result(0, "", "")

    machine.on("uv run mypy", slow)
    first = invoke(runtime, ["check", str(core)])
    assert first.exit_code == 75 and "goes on from here" in first.stderr and len(machine.ran("uv run mypy")) == 1 and not machine.ran("uv run pyright")
    assert runtime.providers.store.load(check.RAN_KIND, HEAD) is None and runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    clock.t += 600
    second = invoke(runtime, ["check", str(core)])
    assert second.exit_code == 0 and "passed 10 min ago for this very commit; not run again" in second.stderr, second
    assert len(machine.ran("uv run mypy")) == 1 and machine.ran("uv run pyright")  # with mypy again it would have ended the same way
    assert runtime.providers.store.load(check.RAN_KIND, HEAD)["at"] == began  # a push counts its hour from the oldest part
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)  # and whoever approves it can read what it stands on
    assert receipt["since"] == began and any(name.startswith("uv run mypy") for name in receipt["taken_over"])
    assert f"{len(receipt['taken_over'])} command(s) taken over from an earlier check of this commit, the oldest from 2027-01-15 08:00 UTC: " in second.stdout


@pytest.mark.parametrize(("change", "runs"), [("nothing", 1), ("a cache folder", 1), ("a variable", 2), ("an install", 2), ("a file put back between", 2), ("a file put back during", 2)])
def test_what_no_commit_says_is_looked_at_too(core, rt, monkeypatch, change, runs):  # noqa: F811
    """The first run ends in one state, the second would take its passes over in another: the one way in which a broken head could
    get a receipt that it could not get before (review of 9beaf644)."""
    machine, file = src_change(core).on("git ls-files -z", "src/heinzel/x.py\0"), core / "src/heinzel/x.py"
    installed = core / ".venv/lib/python3.15/site-packages"
    installed.mkdir(parents=True)

    def put_back():
        text = file.read_text()
        time.sleep(0.01)
        file.write_text("X = 2\n")
        file.write_text(text)

    def mypy(argv):
        time.sleep(0.01)
        if change == "a file put back during":
            put_back()
        elif change == "a cache folder":
            (core / ".mypy_cache").mkdir(exist_ok=True)
        return Result(0, "", "")

    machine.on("uv run mypy", mypy)
    runtime = rt(machine)
    assert invoke(runtime, ["check", str(core)]).exit_code == 0
    if change == "a variable":
        monkeypatch.setenv("PYTEST_ADDOPTS", "--maxfail=1")
    elif change == "an install":
        (installed / "new_package").mkdir()
    elif change == "a file put back between":
        put_back()
    assert invoke(runtime, ["check", str(core)]).exit_code == 0 and len(machine.ran("uv run mypy")) == runs


def test_a_check_that_took_nothing_over_says_nothing_of_it(core, rt):  # noqa: F811
    runtime = rt(src_change(core))
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == 0 and "taken over" not in done.stdout and "taken_over" not in runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)


def test_what_a_suite_receipt_answered_is_asked_again_and_not_remembered(core, rt, monkeypatch):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)
    monkeypatch.setattr(check.suite, "receipt", lambda *a: {"tree": "t" * 40})
    monkeypatch.setattr(check.patient, "ran", lambda receipt, file, worktree: True)
    assert invoke(runtime, ["check", str(core)]).exit_code == 0
    kept = " ".join((runtime.providers.store.load(check.parts.KIND, HEAD) or {}).get("green", {}))
    assert "mypy" in kept and "x_test.py" not in kept


@pytest.mark.parametrize("more", [["--rerun-flaky", "the disk was full"], ["--skip", "tree"], ["--skip", "bound"], ["--fresh"]])
def test_a_check_asked_for_again_or_not_bound_to_its_commit_takes_nothing_over(core, rt, more):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)
    for options in ([], more, more):
        runtime.providers.clock.t += 60
        assert invoke(runtime, ["check", str(core), *options]).exit_code == 0
    assert len(machine.ran("uv run mypy")) == 3


@pytest.mark.parametrize(("base", "skipped"), [(True, False), (False, True), (True, True)])
def test_budget_next_is_a_runnable_command_that_preserves_non_receipting_options(core, rt, tmp_path, base, skipped):  # noqa: F811
    wt = core.rename(core.with_name("work tree"))
    selection = tmp_path / "selected tests.json"
    selection.write_text('{"python": ["tests/unit/x_test.py"]}')
    options = []
    if base:
        options += ["--base", "refs/heads/integration"]
    options += ["--sel", str(selection)]
    if skipped:
        options += ["--skip", "web", "--skip", "docs"]
    machine = src_change(wt)
    runtime = rt(machine)
    machine.on("ruff format", lambda argv: (setattr(runtime.providers.clock, "t", runtime.providers.clock.t + 121), Result(0, "", ""))[1])

    done = invoke(runtime, ["--format", "json", "check", str(wt), *options])
    assert done.exit_code == 75, done
    message = json.loads(done.stdout)
    retry = split(message["hint"])
    assert retry == ["sm", "check", str(wt), "--extended", *options]
    assert "An admission receipt requires the default base and every check." in message["error"]
    assert "adopt" not in message["error"]
    assert invoke(runtime, retry[1:]).exit_code == 0
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


def test_extended_budget_runs_selected_guards_without_the_whole_suite(core, rt, tmp_path, monkeypatch):  # noqa: F811
    sel = tmp_path / "owning.json"
    sel.write_text('{"python": ["tests/unit/x_test.py"]}')
    machine = checkout(core, DOCS).on("git diff --name-only", "pyproject.toml").on("scripts/related_tests.py", "ALL\n")
    runtime = rt(machine)

    def slow_docs(argv):
        runtime.providers.clock.t += 121
        return Result(0, "", "")

    calls = []
    original = check._preflight.gated

    def observe(allow_full, full, timeout, **more):
        calls.append((allow_full, full, timeout))
        return original(allow_full, full, timeout, **more)

    monkeypatch.setattr(check._preflight, "gated", observe)
    machine.on("uv run typos", slow_docs)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--extended", "--sel", str(sel)]))
    assert found.ready and found.receipt
    assert step(found, "tests").data["unit_suite"] is False
    assert machine.ran("tests/integration/guides_test.py")
    assert machine.ran("tests/unit/x_test.py") and not machine.ran("unit and not perf")
    assert calls and all(not allow_full and not full and 0 < timeout <= check.cheap.FAST_SECONDS for allow_full, full, timeout in calls)
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["head"] == HEAD and receipt["base"] == MAIN


def loaded(monkeypatch, over=1):
    """A load OVER the number of cores: the run may start, and every step takes longer."""
    monkeypatch.setattr(os, "getloadavg", lambda: (float((os.cpu_count() or 1) + over), 1.0, 1.0))


def test_a_check_that_the_machines_load_slows_down_goes_on_by_itself_to_its_verdict(core, rt, monkeypatch):  # noqa: F811
    """25 December 2026: 61 commands were cut off at 120 s with 53 s of work left in the median, and asked for again."""
    machine = src_change(core)
    runtime = rt(machine)
    loaded(monkeypatch)
    limits = []

    def slow_ruff(argv):
        runtime.providers.clock.t += 121
        return Result(0, "", "")

    machine.on("ruff format", slow_ruff)
    real = check._preflight.gated
    monkeypatch.setattr(check._preflight, "gated", lambda local, heavy, seconds, **kw: limits.append(seconds) or real(local, heavy, seconds, **kw))
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == 0, done
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)["head"] == HEAD
    assert done.stderr.count("goes on up to 600 s instead of 120 s") == 1
    assert limits and max(limits) == check.cheap.FAST_SECONDS  # what ends a hanging command is its own limit, as before


@pytest.mark.parametrize(("elapsed", "rc", "expected"), [(601, 0, 75), (150, 124, 1), (150, 1, 1)])
def test_a_loaded_machine_neither_checks_without_end_nor_excuses_a_hanging_or_failed_command(core, rt, monkeypatch, elapsed, rc, expected):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)
    loaded(monkeypatch)

    def slow_type_check(argv):
        runtime.providers.clock.t += elapsed
        return Result(rc, "", "")

    machine.on("uv run mypy", slow_type_check)
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == expected, done
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    if expected == 75:
        assert "local budget of 600 s is spent" in done.stderr and "the extended budget is already in use" in done.stderr


def test_a_load_that_comes_during_the_check_counts_too(monkeypatch):
    from steuermaschine_heinzel.native.check_lib import budget

    now, busy, said = [0.0], [""], []
    spent = budget.Budget(lambda: now[0], busy=lambda: busy[0], say=said.append)
    now[0] = 100.0
    spent.ensure()
    assert spent.left() == 20.0 and said == []
    busy[0] = "load 40 on 18 cores"
    now[0] = 121.0
    spent.ensure()
    assert spent.left() == 479.0 and said == ["sm check: load 40 on 18 cores slows every step down: this run goes on up to 600 s instead of 120 s"]
    busy[0] = ""  # the time stays: the run said so
    now[0] = 601.0
    with pytest.raises(budget.OverBudget, match="budget of 600 s is spent"):
        spent.ensure()


@pytest.mark.parametrize(("elapsed", "rc", "expected"), [(150, 124, 1), (601, 124, 75), (150, 1, 1)])
def test_extended_budget_does_not_accept_unfinished_or_failed_mandatory_work(core, rt, elapsed, rc, expected):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)

    def stopped_type_check(argv):
        runtime.providers.clock.t += elapsed
        return Result(rc, "", "")

    machine.on("uv run mypy", stopped_type_check)
    done = invoke(runtime, ["check", str(core), "--extended"])
    assert done.exit_code == expected
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    if expected == 75:
        assert "local budget of 600 s is spent" in done.stderr
        assert "the extended budget is already in use" in done.stderr
    else:
        assert "types:" in done.stdout


@pytest.mark.parametrize("full_option", ["--allow-full", "--full"])
def test_extended_and_full_modes_are_mutually_exclusive(core, rt, full_option):  # noqa: F811
    machine = checkout(core)
    done = invoke(rt(machine), ["check", str(core), "--extended", full_option])
    assert done.exit_code == 2 and "applies to focused checks" in done.stderr
    assert machine.calls == []


def test_extended_refuses_plugin_gallery_checks_before_running_them(core, rt):  # noqa: F811
    (core / ".git").touch()
    machine = checkout(core).on("remote get-url origin", "https://github.com/example/heinzel-plugins.git")
    machine.on("screenshots-check --all --json", '{"ok": true, "stale": [], "failed": []}')
    runtime = rt(machine)

    done = invoke(runtime, ["check", str(core), "--extended"])
    assert done.exit_code == 2 and "--extended applies to Core checks" in done.stderr
    assert machine.ran("remote get-url origin") and not machine.ran("screenshots-check")

    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready and not found.receipt
    assert step(found, "gallery").detail.startswith("every screenshot gallery is fresh")
    assert machine.ran("screenshots-check") and not machine.ran("git merge-base")


def test_a_failure_before_the_budget_ends_still_fails_the_run(core, rt):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)
    machine.on("ruff format", lambda argv: (setattr(runtime.providers.clock, "t", runtime.providers.clock.t + 121), Result(1, "would reformat\n", ""))[1])
    done = invoke(runtime, ["--format", "json", "check", str(core)])
    found = report(done)
    assert done.exit_code == 1 and not found.ready and [f.step for f in found.failures] == ["ruff"] and found.deferred


def test_a_type_check_stopped_at_the_budgets_end_exits_75_but_one_stopped_at_its_own_limit_fails(core, rt):  # noqa: F811
    machine = src_change(core)
    runtime = rt(machine)
    clock = runtime.providers.clock
    machine.on("uv run mypy", lambda argv: (setattr(clock, "t", clock.t + 121), Result(124, "", ""))[1])  # stopped when the 120 s were up
    assert invoke(runtime, ["check", str(core)]).exit_code == 75
    plain = report(invoke(rt(src_change(core, **{"uv run mypy": Result(124, "", "")})), ["--format", "json", "check", str(core)]))
    assert not plain.ready and [f.step for f in plain.failures] == ["types"] and "ran out of time" in plain.failures[0].message


def test_every_finding_comes_in_one_pass_and_a_red_run_writes_no_receipt(core, rt):  # noqa: F811
    machine = checkout(core, WEB).on("exec biome ci", Result(1, "a.ts:1 lint/style\n", "")).on("tsc --noEmit", Result(2, "a.ts(1,1): error TS2322\n", ""))
    machine.on("tests/unit/standards_test.py", Result(1, "FAILED pane actions\n", ""))
    runtime = rt(machine)
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == 1 and "NOT READY: 3 failure(s)" in done.stdout
    assert "  1. standards: standards tests failed (exit 1)" in done.stdout  # the cheap deterministic checks first
    assert "  2. web: web-lint failed (exit 1): `uv run --script scripts/web_build.py exec biome ci .`" in done.stdout and "| a.ts:1 lint/style" in done.stdout
    assert "  3. web: web-types failed (exit 2)" in done.stdout and "| a.ts(1,1): error TS2322" in done.stdout
    assert done.stdout.splitlines()[-1] == "receipt: none: fix every numbered failure in one commit, then run sm check again"
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    assert runtime.providers.store.load(check.SUMMARY_KIND, HEAD)["ready"] is False  # the red report is kept, as state


def test_no_receipt_for_a_dirty_tree_a_skipped_check_or_a_head_that_moved(core, rt):  # noqa: F811
    dirty = rt(checkout(core, WEB).on("git status --porcelain", " M web/src/a.ts\n"))
    done = invoke(dirty, ["check", str(core)])
    assert done.exit_code == 1 and "NOT READY: 1 failure(s)" in done.stdout and "1. tree: working tree is not clean (1 paths, first: M web/src/a.ts)" in done.stdout
    assert dirty.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    skipped = rt(checkout(core, WEB))
    done = invoke(skipped, ["check", str(core), "--skip", "standards"])
    assert done.exit_code == 0 and "READY (SKIPPED by flag: standards)" in done.stdout
    assert done.stdout.splitlines()[-1] == "receipt: none: standards left out by --skip; a receipt needs every check"
    assert skipped.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    states = iter(["", " M web/src/a.ts\n"])  # clean at the start, edited while the checks ran
    edited = rt(checkout(core, WEB).on("git status --porcelain", lambda argv: next(states)))
    done = invoke(edited, ["check", str(core)])
    assert done.exit_code == 1 and "1. bound: the tree changed while the checks ran" in done.stdout and edited.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    heads = iter([HEAD, "c" * 40])
    moved = rt(checkout(core, WEB).on("git rev-parse HEAD", lambda argv: next(heads) if argv[-1] == "HEAD" else "t" * 40))  # the run lock reads HEAD^{tree}
    done = invoke(moved, ["check", str(core)])
    assert done.exit_code == 1 and "bound: HEAD moved while the checks ran (aaaaaaaaa -> ccccccccc)" in done.stdout
    assert moved.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None and moved.providers.store.get_receipt(verdicts.CHECKS, "c" * 40) is None


def test_a_change_nothing_narrows_leaves_the_whole_unit_suite_to_pr_ci_unless_a_full_run_is_asked_for(core, rt, tmp_path):  # noqa: F811
    """The selector says everything and Core's import graph says ALL. A fast check never runs the whole unit suite (PR CI does): it
    says so and stays READY. Only --allow-full (or the hidden --full) runs it, through the heavy lane; where the lock refuses it the run is red."""
    machine = checkout(core).on("git diff --name-only", "pyproject.toml").on("scripts/related_tests.py", "ALL\n")
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready and not found.failures and step(found, "tests").data["unit_suite"] is False
    assert any("runs on PR CI, not here" in w for w in step(found, "tests").data["warnings"]) and not machine.ran("unit and not perf")  # nothing ran locally
    allowed = rt(machine)
    found = report(invoke(allowed, ["--format", "json", "check", str(core), "--allow-full"]))
    assert found.ready and found.receipt and step(found, "tests").data["unit_suite"] is True
    (suite, where, _), = machine.ran("unit and not perf")
    assert suite[:7] == ["uv", "run", "python", "-m", "pytest", "-m", "unit and not perf"] and where == str(core)
    failing = rt(checkout(core).on("git diff --name-only", "pyproject.toml").on("scripts/related_tests.py", "ALL\n").on("unit and not perf", Result(1, "1 failed\n", "")))
    found = report(invoke(failing, ["--format", "json", "check", str(core), "--allow-full"]))
    assert not found.ready and "| 1 failed" in found.failures[0].message and failing.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


def test_full_failure_evidence_is_private_complete_and_unique(core, rt, tmp_path, monkeypatch):  # noqa: F811
    import tempfile
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    details = "first failure traceback\n" + "worker stack\n" * 24
    machine = checkout(core).on("git diff --name-only", "pyproject.toml").on("scripts/related_tests.py", "ALL\n")
    runtime = rt(machine.on("unit and not perf", Result(1, details, "two failed\n")))
    done = invoke(runtime, ["--format", "json", "check", str(core), "--allow-full"])
    assert done.exit_code == 1 and "first failure traceback" not in done.stdout + done.stderr
    message = report(done).failures[0].message
    path = Path(message.split("; log ", 1)[1].splitlines()[0])
    assert path.read_text() == details + "two failed\n" and path.stat().st_mode & 0o777 == 0o600
    assert path.parent == tmp_path and "| two failed" in message
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None

    ctx = check.cheap.Ctx(wt=core, outdir=tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = list(pool.map(lambda value: Path(ctx.log("../../same", value)), ["first", "second"]))
    assert all(p.parent == tmp_path for p in paths)
    assert [p.read_text() for p in paths] == ["first", "second"] and len({path, *paths}) == 3


def test_a_failing_import_graph_fails_the_run_instead_of_passing_for_everything(core, rt):  # noqa: F811
    """B1 (the reviewer's probe): scripts/related_tests.py fails or prints something odd. That is no "ALL": red, no receipt."""
    for answer, why in ((Result(3, "", "Traceback"), "scripts/related_tests.py failed (exit 3)"), ("something odd\n", "printed something that is no test path")):
        machine = checkout(core).on("git diff --name-only", "pyproject.toml").on("scripts/related_tests.py", answer)
        runtime = rt(machine)
        found = report(invoke(runtime, ["--format", "json", "check", str(core), "--allow-full"]))
        assert not found.ready and [f.step for f in found.failures] == ["tests"] and why in found.failures[0].message, answer
        assert not machine.ran("unit and not perf") and runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


def test_a_full_selection_runs_the_closest_unit_and_integration_tests_and_says_what_they_miss(core, rt):  # noqa: F811
    near = ["tests/unit/x_test.py", "tests/integration/y_test.py"]
    missed = "3 changed file(s) that no test names (apple/ 3); every end-to-end test"
    machine = checkout(core, **{near[1]: "", "scripts/related_tests.py": ""}).on("git diff --name-only", "pyproject.toml\nsrc/heinzel/x.py\napple/a.swift")
    machine.on("related_tests.py --closest", "\n".join([*near, f"not covered: {missed}"]))
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready and [any(path in argv for argv, _, _ in machine.ran("python -m pytest")) for path in near] == [True, True]
    assert f"what no selected test covers: {missed}" in found.ci_must_run and "the whole unit suite" not in found.ci_must_run
    (asked, _, _), = machine.ran("related_tests.py")
    assert asked[-3:] == ["apple/a.swift", "pyproject.toml", "src/heinzel/x.py"] or set(asked[-3:]) == {"apple/a.swift", "pyproject.toml", "src/heinzel/x.py"}


def test_a_full_selection_the_import_graph_narrows_runs_those_tests_and_the_ones_of_sel(core, rt, tmp_path):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": ["tests/unit/x_test.py"]}))
    machine = checkout(core).on("git diff --name-only", "pyproject.toml").on("scripts/related_tests.py", "tests/unit/x_test.py\n")
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core), "--sel", str(sel)]))
    assert found.ready and step(found, "tests").data["tests"] == ["tests/unit/x_test.py"] and not machine.ran("unit and not perf")
    assert "scripts/related_tests.py narrows the unit tests to 1 file(s)" in step(found, "tests").data["warnings"][0]
    machine = checkout(core).on("git diff --name-only", "pyproject.toml\nsrc/heinzel/x.py").on("scripts/related_tests.py", "ALL\n")
    found = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))  # src/ changed and no test named: fails, as before
    assert not found.ready and [f.step for f in found.failures] == ["tests"] and "no test is selected" in found.failures[0].message and "--sel FILE" in found.failures[0].fix


@pytest.mark.parametrize("outcome", [
    pytest.param("", id="passed"),
    pytest.param(None, id="absent"),
    pytest.param('<skipped type="pytest.skip"/>', id="skipped"),
    pytest.param('<skipped type="pytest.xfail"/>', id="xfailed"),
    pytest.param("<failure/>", id="failed"),
    pytest.param("<error/>", id="error"),
])
@pytest.mark.parametrize("route", ["guard", "standalone", "explicit-batch", "docs-and-guard"])
def test_named_python_needs_its_own_passing_case(core, rt, tmp_path, outcome, route):  # noqa: F811
    wanted, other = "tests/unit/wanted_test.py", "tests/unit/other_test.py"
    for name in (wanted, other):
        (core / name).write_text("def test_ok(): pass\n")
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": [other, wanted] if route == "explicit-batch" else [wanted]}))
    cmd = ["uv", "run", "pytest", other, wanted, "-m", "unit"]

    def emit(argv):
        output = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--junitxml=")))
        assert not output.exists() and not output.is_relative_to(core)
        sibling = f'<testcase file="{other}" name="test_sibling"/>'
        requested = "" if outcome is None else f'<testcase file="{wanted}" name="test_requested">{outcome}</testcase>'
        output.write_text(f"<testsuite>{sibling}{requested}</testsuite>")
        return "pytest returned success"

    grouped = route in {"guard", "docs-and-guard"}
    guards = [cmd] if grouped else []
    docs = ["named-docs=" + " ".join(cmd)] if route == "docs-and-guard" else []
    named = [other, wanted] if route == "explicit-batch" else [wanted]
    match = " ".join(cmd if grouped else [*check.cheap.head.PYTEST_FILES_CMD, *named])
    machine = checkout(core, {**NONE, "guards": guards, "docs": docs}).on(match, emit)
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel)]))
    passed = outcome == ""
    assert found.ready is passed and bool(found.receipt) is passed
    assert bool(runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)) is passed
    calls = [argv for argv, *_ in machine.calls if "pytest" in argv and wanted in argv]
    assert len(calls) == (2 if docs and not passed else 1)
    assert step(found, "docs").data.get("reused_from_guards", []) == ([cmd] if docs and passed else [])  # the guards run first now
    if not passed:
        assert "pytest reported no passing case from" in found.failures[0].message


def test_named_python_files_cannot_disappear_from_a_receipt(core, rt, tmp_path):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": ["tests/unit/x_test.py", "tests/unit/missing_test.py"]}))
    machine = checkout(core).on("git diff --name-only", "src/heinzel/x.py")
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel)]))
    assert not found.ready and "missing_test.py" in next(f.message for f in found.failures if f.step == "tests")
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    sel.write_text(json.dumps({"python": ["tests/unit/x_test.py::missing_case"]}))
    done = invoke(runtime, ["check", str(core), "--sel", str(sel)])
    assert done.exit_code == 2 and "individual pytest node IDs" in done.stderr


def test_a_hook_that_does_not_answer_fails_the_run_whatever_changed(core, rt, tmp_path):  # noqa: F811
    """B1 (the reviewer's probe): scripts/scoped_checks.py crashes and no web file or document changed. The early
    guards of the change are unknown, so the run is red; and a checkout without the hook gets no receipt either."""
    for changed in ("src/heinzel/x.py", "web/src/a.ts", "docs/adr/0001-x.md"):
        machine = checkout(core).on("core_scoped_checks", json.dumps({"error": "AttributeError: no scoped_steps"})).on("git diff --name-only", changed)
        machine.on("-m coverage run", Result(1, "", ""))
        runtime = rt(machine)
        found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
        assert "hook" in [f.step for f in found.failures] and not found.receipt and runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None, changed
        hook = next(f for f in found.failures if f.step == "hook")
        assert "scripts/scoped_checks.py does not answer: AttributeError" in hook.message and "early guards of this head are unknown" in hook.message
        assert step(found, "web").status == "SKIP" and step(found, "docs").status == "SKIP"
    silent = rt(checkout(core).on("core_scoped_checks", Result(1, "", "uv: error")))
    assert [f.message.split(":")[0] for f in report(invoke(silent, ["--format", "json", "check", str(core)])).failures] == ["scripts/scoped_checks.py could not be asked (exit 1)"]
    machine = checkout(core)
    (core / "scripts/scoped_checks.py").unlink()
    absent = rt(machine)
    found = report(invoke(absent, ["--format", "json", "check", str(core)]))
    assert [f.step for f in found.failures] == ["hook"] and "Core has no scripts/scoped_checks.py" in found.failures[0].message
    assert absent.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None and not machine.ran("core_scoped_checks")


def test_checks_measured_from_another_base_write_no_receipt(core, rt):  # noqa: F811
    """B2 (the reviewer's probe): `--base HEAD~1` checks the last commit only. Green, but no receipt."""
    runtime = rt(checkout(core, WEB))
    done = invoke(runtime, ["check", str(core), "--base", "HEAD~1"])
    assert done.exit_code == 0 and "READY" in done.stdout.splitlines()
    assert done.stdout.splitlines()[-1] == "receipt: none: measured from --base HEAD~1, not from origin/main (the setting preflight_base); run sm check without --base for the receipt"
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None
    done = invoke(runtime, ["check", str(core), "--base", "origin/main"])  # naming the setting's own base is the default
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)["base"] == MAIN and "(written), measured from bbbbbbbbbbbb" in done.stdout


def test_usage_errors_run_nothing(core, rt, tmp_path):  # noqa: F811
    machine = Machine()
    for argv in ([str(tmp_path / "nowhere")], [str(core), "--skip", "everything"]):
        done = invoke(rt(machine), ["--format", "json", "check", *argv])
        assert done.exit_code == 2 and json.loads(done.stdout)["code"] == 2, argv
    assert machine.calls == []
    done = invoke(rt(checkout(core)), ["check", str(core), "--sel", str(tmp_path / "missing.json")])
    assert done.exit_code == 2 and "unreadable selection" in done.stderr
    (core / "Makefile").unlink()  # no core checkout for the selector: a refusal that names the command to look with
    done = invoke(rt(Machine()), ["check", str(core)])
    assert done.exit_code == 2 and "the selector of" in done.stderr and "sm head select --repo" in done.stderr
    no_base = invoke(rt(Machine(**{"git merge-base": Result(1, "", "fatal: no merge base")})), ["check", str(core), "--base", "origin/nope"])
    assert no_base.exit_code == 2 and "has no merge-base with origin/nope" in no_base.stderr


def test_concurrent_checks_keep_pytest_cleanup_private(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Barrier

    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path))
    case = tmp_path / "test_child.py"
    case.write_text("import os\nfrom pathlib import Path\n"
                    "def test_fixture(tmp_path):\n"
                    "    assert Path(os.environ['PYTEST_DEBUG_TEMPROOT']) in tmp_path.parents\n"
                    "    assert os.environ['CHECK_CASE'] == 'inherited'\n")
    sentinel = tmp_path / "keep"
    sentinel.touch()
    overlap = Barrier(2)

    def subprocess_gate(cmd, cwd, env):
        result = subprocess.run(cmd, cwd=cwd, env=os.environ | env, text=True, capture_output=True, timeout=30)
        return result.returncode, result.stdout + result.stderr

    def check_worker():
        with check.isolated_gate(subprocess_gate) as gate:
            def call(*args):
                return gate([sys.executable, *args], cwd=tmp_path, env={"CHECK_CASE": "inherited", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
            root = Path(call("-c", "import os; print(os.environ['PYTEST_DEBUG_TEMPROOT'])")[1].strip())
            overlap.wait(timeout=15)
            rc, output = call("-m", "pytest", "-q", "-p", "no:cacheprovider", str(case))
            assert rc == 0, output
            assert list(root.glob("pytest-of-*/pytest-*/test_fixture*"))
            assert call("-c", "import sys; print('failed child'); sys.exit(7)") == (7, "failed child\n")
        return root

    with ThreadPoolExecutor(max_workers=2) as executor:
        roots = list(executor.map(lambda _: check_worker(), range(2)))
    assert roots[0] != roots[1]
    assert all(root.parent == tmp_path and not root.exists() for root in roots)
    assert sentinel.exists()


def test_the_test_homes_of_a_check_are_deleted_after_it_not_before_it_returns(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path))
    spawned = []
    monkeypatch.setattr(check, "SPAWN", lambda argv, env, cwd, log: spawned.append(argv) or 1)
    with check.isolated_gate(lambda cmd, cwd=None, env=None: (0, "")):
        (root := next(tmp_path.glob("sm-check-*"))).joinpath("pytest-of-x").mkdir()
    (gone,) = tmp_path.glob("sm-check-*")
    assert not root.exists() and gone.name.endswith(".gone") and (gone / "pytest-of-x").is_dir()  # still there: the caller did not wait for it
    assert spawned == [["nice", "-n", "19", "rm", "-rf", "--", str(gone)]]


def test_a_delete_that_cannot_start_in_the_background_is_done_at_once(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path))

    def refuse(*_):
        raise OSError("no process")

    monkeypatch.setattr(check, "SPAWN", refuse)
    with check.isolated_gate(lambda cmd, cwd=None, env=None: (0, "")):
        pass
    assert list(tmp_path.glob("sm-check-*")) == []


def pytest_report(worktree, cases):
    def write(argv):
        assert "junit_family=xunit1" in argv
        report = Path(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--junitxml=")))
        assert not report.exists() and not report.is_relative_to(worktree)
        if cases is not None:
            report.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", encoding="utf-8")
        return "pytest exited successfully"

    return write


@pytest.mark.parametrize(("changes", "wanted", "deferred"), [
    ("src/heinzel/x.py", "tests/unit/x_test.py", False),
    ("src/heinzel/x.py", "tests/unit/prose_rules_test.py", True),
    ("pyproject.toml", "tests/unit/x_test.py", True),
    ("tests/unit/x_test.py", "tests/unit/prose_rules_test.py", True),
])
def test_exact_pytest_limits_selection_and_preserves_guards(core, rt, tmp_path, changes, wanted, deferred):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": [wanted]}))
    machine = checkout(core, DOCS).on("git diff --name-only", changes).on(
        "junit_family=xunit1", pytest_report(core, f'<testcase file="{wanted}"/>'),
    )
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel), "--pytest-exact"]))
    assert found.ready and found.receipt
    (command, _, _), = machine.ran("junit_family=xunit1")
    assert command[:5] == ["uv", "run", "python", "-m", "pytest"]
    assert command[command.index("--") + 1:] == [wanted]
    assert machine.ran("tests/integration/guides_test.py") and machine.ran("tests/unit/documentation_test.py")
    assert step(found, "standards").status == "PASS"
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["requires_full_pr"] is deferred
    assert ("automatic Python test selection" in receipt["ci_must_run"]) is deferred


@pytest.mark.parametrize("cases", [
    None, "",
    '<testcase file="tests/unit/x_test.py"><skipped/></testcase>',
    '<testcase file="tests/unit/x_test.py"><failure/></testcase>',
    '<testcase file="tests/unit/x_test.py"/><testcase file="tests/unit/prose_rules_test.py"/>',
])
def test_exact_pytest_rejects_incomplete_or_unsuccessful_evidence(core, rt, tmp_path, cases):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": ["tests/unit/x_test.py"]}))
    machine = checkout(core).on("junit_family=xunit1", pytest_report(core, cases))
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel), "--pytest-exact"]))
    assert not found.ready and not found.receipt
    assert any("invalid exact pytest evidence" in failure.message for failure in found.failures)
    assert not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)


@pytest.mark.parametrize(("paths", "exit_code"), [
    ([], 2), (["tests/unit/x_test.py::test_x"], 2), (["tests/unit"], 1),
    (["tests/unit/../unit/x_test.py"], 1), (["tests/unit/missing_test.py"], 1),
    (["/tests/unit/x_test.py"], 1), (["--help"], 1),
])
def test_exact_pytest_rejects_invalid_paths_without_running_the_selection(core, rt, tmp_path, paths, exit_code):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": paths}))
    machine = checkout(core)
    runtime = rt(machine)
    assert invoke(runtime, ["check", str(core), "--sel", str(sel), "--pytest-exact"]).exit_code == exit_code
    assert not machine.ran("junit_family=xunit1")
    assert not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)


@pytest.mark.parametrize(("guard_suffix", "skipped", "guard_failure", "executions"), [
    ([], [], False, 1),
    ([], ["--skip", "guards"], False, 1),
    (["-k", "one"], [], False, 2),
    ([], [], True, 1),
])
def test_docs_tooling_and_guards_share_only_an_identical_scheduled_pytest(
    core, rt, tmp_path, guard_suffix, skipped, guard_failure, executions,  # noqa: F811
):
    test_file = "tests/unit/x_test.py"
    cmd = ["uv", "run", "pytest", test_file, "-n", "2", "-x", "-q", "--session-timeout=120"]
    hook = {**DOCS, "docs": [f"tooling-x_test={' '.join(cmd)}"], "guards": [cmd + guard_suffix]}
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": [test_file]}))
    machine = checkout(core, hook).on("junit_family=xunit1", pytest_report(core, f'<testcase file="{test_file}"/>'))
    if guard_failure:
        machine.on(" ".join(cmd), Result(1, "", "guard failed"))
    runtime = rt(machine)
    result = report(invoke(runtime, ["--format", "json", "check", str(core), "--sel", str(sel), "--pytest-exact", *skipped]))
    assert len(machine.ran(" ".join(cmd))) == executions
    assert ("ran as early guards" in step(result, "docs").detail) == (not skipped and not guard_suffix)
    # The docs step may verify the named file through its own JUnit report; only the exact batch uses "--".
    assert any("--" in argv for argv, _, _ in machine.ran("junit_family=xunit1"))
    assert bool(result.receipt) == (not skipped and not guard_failure)
    if guard_failure:
        assert step(result, "guards").status == "FAIL"


def test_shared_docs_guard_runs_once_as_a_guard_and_env_wrappers_stay_separate(core, rt):  # noqa: F811
    file = "tests/unit/x_test.py"
    command = ["uv", "run", "pytest", file, "-n", "2", "-x", "-q", "--session-timeout=120"]
    hook = {**DOCS, "docs": [f"tooling-x_test={' '.join(command)}"], "guards": [command, ["env", "MODE=extra", *command]]}
    machine = checkout(core, hook).on(" ".join(command), lambda argv: Result(1, "", "wrapped guard failed") if argv[0] == "env" else "")
    result = report(invoke(rt(machine), ["--format", "json", "check", str(core)]))
    assert [call[0][:-3] for call in machine.ran(" ".join(command))] == hook["guards"]  # without the report `check` asks for; each guard once; the docs copy is not run again
    assert step(result, "guards").status == "FAIL" and "tooling-x_test ran as early guards" in step(result, "docs").detail and not result.receipt


def test_budget_ending_before_shared_docs_guard_names_the_unrun_command_and_withholds_receipt(core, rt):  # noqa: F811
    command = "uv run pytest tests/unit/x_test.py -n 2 -x -q --session-timeout=120"
    hook = {**DOCS, "docs": [f"tooling-x_test={command}"], "guards": [split(command)]}
    machine = checkout(core, hook)
    runtime = rt(machine)

    def spend_budget(argv):
        runtime.providers.clock.t += 121
        return Result(0, "", "")

    machine.on("git status --porcelain", spend_budget)  # the tree check: the budget ends before the guards
    result = invoke(runtime, ["check", str(core)])
    assert result.exit_code == 75
    assert f"docs/tooling-x_test ({command})" in " ".join(result.stderr.split())
    assert not machine.ran(command)
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


@pytest.mark.parametrize(("problem", "expected_batches"), [
    ("none", 3), ("first", 1), ("last", 3), ("missing", 2), ("wrong_batch", 2),
])
def test_exact_pytest_batches_require_every_selected_file(core, rt, tmp_path, problem, expected_batches):  # noqa: F811
    files = [f"tests/unit/part_{n}_test.py" for n in range(13)]
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": files}))
    machine = checkout(core, **dict.fromkeys(files, ""))
    runtime = rt(machine)
    batches = []

    def run_batch(argv):
        batch = argv[argv.index("--") + 1:]
        batches.append(batch)
        number = len(batches)
        if (problem, number) in {("first", 1), ("last", 3)}:
            return Result(1, "", "assertion failed")
        actual = batch
        if number == 2 and problem == "missing":
            actual = batch[:-1]
        if number == 2 and problem == "wrong_batch":
            actual = batches[0]
        return pytest_report(core, "".join(f'<testcase file="{path}"/>' for path in actual))(argv)

    machine.on("junit_family=xunit1", run_batch)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--extended", "--pytest-exact", "--sel", str(sel)]))
    assert len(batches) == expected_batches
    assert found.ready == found.receipt == (problem == "none")
    assert bool(runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)) == found.ready
    verified_batches = batches if found.ready else batches[:-1]
    assert step(found, "tests").data["verified_files"] == [path for batch in verified_batches for path in batch]
    if found.ready:
        assert [path for batch in batches for path in batch] == files
        assert max(map(len, batches)) - min(map(len, batches)) <= 1
        assert step(found, "tests").data["tests"] == files


def test_exact_pytest_batches_share_the_extended_wall_budget(core, rt, tmp_path):  # noqa: F811
    files = [f"tests/unit/part_{n}_test.py" for n in range(36)]
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": files}))
    machine = checkout(core, **dict.fromkeys(files, ""))
    runtime = rt(machine)
    batches = []

    def run_batch(argv):
        batch = argv[argv.index("--") + 1:]
        batches.append(batch)
        runtime.providers.clock.t += 120
        return pytest_report(core, "".join(f'<testcase file="{path}"/>' for path in batch))(argv)

    machine.on("junit_family=xunit1", run_batch)
    done = invoke(runtime, ["check", str(core), "--extended", "--pytest-exact", "--sel", str(sel)])
    assert done.exit_code == 75 and "local budget of 600 s is spent" in done.stderr
    assert len(batches) == 5
    assert not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)


@pytest.mark.parametrize("route", ["automatic", "named", "exact"])
@pytest.mark.parametrize("outcome", ["green", "timeout", "wall-budget"])
def test_selected_integration_batches_keep_every_file_under_the_same_limits(core, rt, tmp_path, route, outcome):  # noqa: F811
    unit = [f"tests/unit/unit_{n}_test.py" for n in range(8)]
    integration = [f"tests/integration/slow_{n}_test.py" for n in range(13)]
    files = [*integration[:5], *unit, *integration[5:]]
    machine = checkout(core, **dict.fromkeys(files, ""))
    runtime = rt(machine)
    args = ["--format", "json", "check", str(core), "--extended"]
    if route == "automatic":
        selector = SELECTOR.replace('    return {"files":', f'    pytest = {files!r}\n    return {{"files":')
        (core / "scripts/affected.py").write_text(selector)
    else:
        sel = tmp_path / "sel.json"
        sel.write_text(json.dumps({"python": files}))
        args += ["--sel", str(sel)]
        if route == "exact":
            args.append("--pytest-exact")
    batches = []

    def run_batch(argv):
        batch = [path for path in argv if path in files]
        if not batch:
            return "standards passed"
        batches.append(batch)
        if outcome == "timeout" and batch[0] in integration:
            runtime.providers.clock.t += 150
            return Result(124, "", "pytest stopped at its time limit")
        if outcome == "wall-budget":
            runtime.providers.clock.t += spent
        if route != "automatic":
            return pytest_report(core, "".join(f'<testcase file="{path}"/>' for path in batch))(argv)
        return "pytest passed"

    # The chosen tests bring their own time: 8 commands, and 13 integration files at 60 worker-seconds each, with 8 others.
    spent, wall = (120, 600) if route == "exact" else (200, 881)
    machine.on("pytest -q -n 2 -p no:cacheprovider", run_batch).on("pytest -q -n 4 -p no:cacheprovider", run_batch)
    done = invoke(runtime, args)
    ran = [path for batch in batches for path in batch]
    assert ran == [*unit, *integration][:len(ran)]
    unit_batches = 2 if route == "exact" else 1
    assert all(1 <= len(batch) <= 3 and set(batch) <= set(integration) for batch in batches[unit_batches:])
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    if outcome == "green":
        found = report(done)
        assert found.ready and receipt and ran == [*unit, *integration]
        assert len(batches) == unit_batches + (5 if route == "exact" else 7)
        assert step(found, "tests").data["tests"] == files
    elif outcome == "wall-budget":
        assert done.exit_code == 75 and f"local budget of {wall} s is spent" in json.loads(done.stdout)["error"]
        assert len(batches) == 5 and not receipt
    else:
        assert done.exit_code == 1 and "exit 124" in report(done).failures[0].message
        assert len(batches) == unit_batches + 1 and not receipt


def test_a_kept_receipt_names_its_own_base_not_this_runs(core, rt):  # noqa: F811
    runtime = rt(checkout(core, WEB))
    runtime.providers.store.put_receipt(verdicts.CHECKS, HEAD, {"green": True, "head": HEAD, "base": "d" * 40})
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == 0, done
    note = done.stdout.splitlines()[-1]
    assert note.startswith(f"receipt: checks {HEAD} (this commit already had one), measured from dddddddddddd, not from this run's {MAIN[:12]}"), note


WHOLE_WEB = {**WEB, "web": [*WEB["web"][:3], "&web-tests=uv run --script scripts/web_build.py exec vitest run"]}


def test_the_whole_vitest_suite_runs_in_the_heavy_lane_never_in_a_fast_slot(core, rt, monkeypatch):  # noqa: F811
    """A builder's note: beside three fast slots the whole Vitest suite (about 55 s alone, 335 CPU-s) outgrew the
    150 s fast-check limit. It now takes the heavy lane, alone under the load bars; the other web steps stay fast."""
    machine = checkout(core, WHOLE_WEB).on("git diff --name-only", "web/src/a.ts")
    runtime = rt(machine)
    lanes: list[tuple[bool, str]] = []
    original = check._preflight.gated

    def observe(allow_full, full, timeout, **more):
        gate = original(allow_full, full, timeout, **more)

        def run(cmd, cwd=None, env=None):
            lanes.append((full, " ".join(str(word) for word in cmd)))
            return gate(cmd, cwd=cwd, env=env)

        return run

    monkeypatch.setattr(check._preflight, "gated", observe)
    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready, found
    whole = [full for full, cmd in lanes if cmd.endswith("exec vitest run")]
    assert whole == [True]  # the whole suite: the heavy lane, once
    assert all(not full for full, cmd in lanes if "biome ci" in cmd or "tsc --noEmit" in cmd)  # the rest: fast slots


def test_only_a_web_tests_step_without_test_files_is_the_whole_suite():
    from steuermaschine_heinzel.native.check_lib import cheap

    assert cheap.whole_vitest("web-tests", split("web exec vitest run --maxWorkers=2"))
    assert not cheap.whole_vitest("web-tests", split("web exec vitest run src/a.test.ts"))
    assert not cheap.whole_vitest("web-tests", split("web exec vitest run ./src/b.spec.tsx"))
    assert not cheap.whole_vitest("web-lint", split("web exec biome ci ."))


@pytest.mark.parametrize("option", ["--vitest-exact", "--pytest-exact"])
def test_the_exact_selections_are_core_only_and_refuse_before_any_plugin_check(core, rt, option):  # noqa: F811
    (core / ".git").touch()
    machine = checkout(core).on("remote get-url origin", "https://github.com/example/heinzel-plugins.git")
    done = invoke(rt(machine), ["check", str(core), option])
    assert done.exit_code == 2 and f"{option} applies to Core checks" in done.stderr and not machine.ran("screenshots-check")


@pytest.mark.parametrize("full_option", ["--allow-full", "--full"])
def test_pytest_exact_is_not_a_full_run(core, rt, full_option):  # noqa: F811
    machine = checkout(core)
    done = invoke(rt(machine), ["check", str(core), "--pytest-exact", full_option])
    assert done.exit_code == 2 and "--pytest-exact cannot be combined" in done.stderr and machine.calls == []


@pytest.mark.parametrize(("selection", "why"), [({"python": "x"}, "must be lists of test paths"), ({}, "--pytest-exact requires --sel")])
def test_pytest_exact_needs_a_python_list(core, rt, tmp_path, selection, why):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps(selection))
    done = invoke(rt(checkout(core)), ["check", str(core), "--sel", str(sel), "--pytest-exact"])
    assert done.exit_code == 2 and why in done.stderr


# ----------------------------------------------------------------------------- test files the run lock refuses here
@pytest.mark.parametrize("exact", [False, True])
def test_a_test_file_the_run_lock_refuses_is_left_to_ci_by_name_and_never_run(core, rt, tmp_path, exact):  # noqa: F811
    locked, other = "tests/unit/heads/desktop_installation_test.py", "tests/unit/x_test.py"
    machine = checkout(core).on("git diff --name-only", f"src/heinzel/x.py\n{locked}")
    for path in (locked, other):
        (core / path).parent.mkdir(parents=True, exist_ok=True)
        (core / path).write_text("")
    argv = ["--format", "json", "check", str(core)]
    if exact:
        sel = tmp_path / "sel.json"
        sel.write_text(json.dumps({"python": [locked]}))
        argv += ["--sel", str(sel), "--pytest-exact"]
    runtime = rt(machine)
    found = report(invoke(runtime, argv))
    assert found.ready and f"{locked} (the run lock refuses it on this machine)" in found.ci_must_run, found
    assert not [call for call in machine.ran("pytest") if locked in call[0]]
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["deferred"] and receipt["requires_full_pr"] and any(locked in item for item in receipt["ci_must_run"])
    assert not any(other in item for item in found.ci_must_run)


@pytest.mark.parametrize("changed", ["Makefile", "pyproject.toml"])
def test_the_whole_unit_suite_runs_here_without_the_test_file_the_run_lock_refuses(core, rt, changed):  # noqa: F811
    """A change of these files selects everything. The full run named no path, so the lock found the desktop test in it and refused
    the whole command; no option admits that test on this machine."""
    locked = "tests/unit/heads/desktop_installation_test.py"
    machine = checkout(core, **{locked: ""}).on("git diff --name-only", changed).on("scripts/related_tests.py", "ALL\n")
    (core / "scripts/affected.py").write_text(SELECTOR.replace('"pyproject.toml" in changed', "True"))
    runtime = rt(machine)
    found = report(invoke(runtime, ["--format", "json", "check", str(core), "--allow-full"]))
    assert found.ready and found.receipt and not found.failures, found
    (suite, _, _), = machine.ran("unit and not perf")
    assert f"--ignore={locked}" in suite and locked not in suite
    receipt = runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    assert receipt["requires_full_pr"] and f"{locked} (the run lock refuses it on this machine)" in receipt["ci_must_run"]


# ----------------------------------------------------------------------------- a test command a loaded machine failed
def test_a_repeat_names_rerun_flaky_and_that_flag_runs_the_failed_tests_once_more_with_the_reason_in_the_receipt(core, rt):  # noqa: F811
    """Builders were stuck: load 45 failed a selected test at its five-second timeout, the run lock then refused the same
    tree and named --force-rerun, which `sm check` and `sm ship` do not have."""
    answers = [Result(3, "worker 'gw1' crashed", "")]
    machine = src_change(core, **{"tests/unit/x_test.py": lambda argv: answers.pop() if answers else "1 passed"})
    runtime, args = rt(machine), ["--format", "json", "check", str(core)]
    first = invoke(runtime, args)
    assert first.exit_code == 1 and not report(first).ready
    again = invoke(runtime, args)
    text = json.dumps(report(again).model_dump(mode="json"))
    assert again.exit_code == 1 and f"sm check {core} --rerun-flaky" in text and "--force-rerun" not in text
    bad = invoke(runtime, [*args, "--rerun-flaky", "short"])
    assert bad.exit_code == 2 and "--rerun-flaky needs a reason" in bad.stdout and "before the `--`" not in bad.stdout
    why = "load 45: a worker crashed at the test timeout"
    found = report(invoke(runtime, [*args, "--rerun-flaky", why]))
    assert found.ready and found.receipt
    assert verdicts.check_receipt(runtime.providers.store, HEAD)[0]["rerun_flaky"] == why


def test_a_check_with_all_slots_held_waits_in_line_and_then_passes(core, rt, tmp_path):  # noqa: F811
    runtime = rt(src_change(core))
    fds = hold(tmp_path / "locks", "check", 4)
    clock, naps = runtime.providers.clock, []
    sleep = clock.sleep

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 100 and fds:
            release(fds)
            fds.clear()
        sleep(seconds)

    clock.sleep = nap
    found = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert found.ready and found.receipt and len(naps) == 100


def test_the_line_is_first_come_first_served_and_a_dead_waiter_is_dropped(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    queue = tmp_path / "sm-check.queue"
    queue.mkdir()
    (queue / "00000000000000000001-1-000000").write_text("")  # its process is gone: nobody holds the lock
    with slots.pool(tmp_path, demote=lambda: None) as grant:
        assert grant.granted
    assert list(queue.iterdir()) == []
    with slots._ticket(queue), slots.pool(tmp_path, wait=0.0, demote=lambda: None) as behind:
        assert not behind.granted  # an earlier run is in line: its turn comes first, though a slot is free


def test_an_old_queue_file_nobody_holds_is_replaced_by_the_folder(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    (tmp_path / "sm-check.queue").write_text("")  # the lock file of sm before the line of tickets
    with slots.pool(tmp_path, demote=lambda: None) as grant:
        assert grant.granted
    assert (tmp_path / "sm-check.queue").is_dir() and not (tmp_path / "sm-check.line").exists()


def test_a_queue_folder_already_there_is_used_as_it_is(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    (tmp_path / "sm-check.queue").mkdir()
    with slots.pool(tmp_path, demote=lambda: None) as grant:
        assert grant.granted
    assert slots.line_dir(tmp_path, "check") == tmp_path / "sm-check.queue"


def test_an_old_queue_file_somebody_holds_is_kept_and_the_line_moves_beside_it(tmp_path):
    import fcntl

    from steuermaschine_heinzel.native.check_lib import slots

    old = tmp_path / "sm-check.queue"
    old.write_text("")
    fd = os.open(old, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a live old run
    try:
        with slots.pool(tmp_path, demote=lambda: None) as grant:
            assert grant.granted
        assert old.is_file() and (tmp_path / "sm-check.line").is_dir()
        with pytest.raises(BlockingIOError):  # its lock is still ours: nothing took it
            other = os.open(old, os.O_RDWR)
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_two_runs_at_once_over_an_old_queue_file_do_not_crash_or_corrupt_each_other(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from steuermaschine_heinzel.native.check_lib import slots

    (tmp_path / "sm-check.queue").write_text("")

    def run(_):
        with slots.pool(tmp_path, demote=lambda: None, wait=30.0) as grant:
            return grant.granted

    with ThreadPoolExecutor(6) as workers:
        assert all(workers.map(run, range(6)))
    assert list((tmp_path / "sm-check.queue").iterdir()) == []


def test_an_unreadable_old_queue_file_does_not_crash_the_check(tmp_path):
    from steuermaschine_heinzel.native.check_lib import slots

    old = tmp_path / "sm-check.queue"
    old.write_text("")
    old.chmod(0)
    try:
        with slots.pool(tmp_path, demote=lambda: None) as grant:
            assert grant.granted
        assert old.is_file() and (tmp_path / "sm-check.line").is_dir()
    finally:
        old.chmod(0o644)


def test_a_queued_command_holds_no_check_slot_and_its_queue_time_is_not_budget(tmp_path):
    from steuermaschine_heinzel.native.check_lib import budget, slots

    now = [0.0]
    with slots.pool(tmp_path, demote=lambda: None) as grant:
        lease = grant.lease
        spent = budget.Budget(lambda: now[0])
        lease.queued_for = spent.credit
        lease.release()
        held = hold(tmp_path, "check", 4)  # every slot, this run's too, is free for others
        lease.retake()
        assert lease.fd is None  # none free: the command runs anyway, inside its run-lock slot
        release(held)
        lease.retake()
        assert lease.fd is not None
        now[0] = 200.0
        lease.queued(150.0)
        assert spent.left() == 70.0 and lease.left() == pytest.approx(390.0, abs=1.0)


@pytest.mark.parametrize("failing", [False, True])
def test_a_command_the_run_lock_never_admits_ends_the_check_with_75_and_no_receipt(core, rt, tmp_path, monkeypatch, failing):  # noqa: F811
    from steuermaschine.runlock import Outcome, RunLock

    real = RunLock.run

    def run(self, request):
        if "pytest" in request.argv:
            assert request.max_wait_seconds > 0
            self.queued()
            return Outcome("gave_up", 75, "fast", 540.0, reason="all 9 fast slot(s) are taken")
        return real(self, request)

    monkeypatch.setattr(RunLock, "run", run)
    machine = src_change(core, **({"ruff check": Result(1, "bad\n", "")} if failing else {}))  # found before the first test command
    runtime = rt(machine)
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == (1 if failing else 75), done
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD) is None


def test_full_pr_selection_cannot_seal_a_head_that_changes_its_execution_inputs(core, rt, tmp_path):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": ["tests/unit/x_test.py"], "vitest": ["web/src/a.test.ts"]}))
    hook = {**WEB, "web": ["web-tests=web exec vitest run ./src/a.test.ts"]}
    machine = checkout(core, hook).on("git diff --name-only", "pyproject.toml")
    machine.on("web exec vitest run", vitest_report(core, ["web/src/a.test.ts"]))
    machine.on("junit_family=xunit1", pytest_report(core, '<testcase file="tests/unit/x_test.py"/>'))
    machine.on("git ls-tree", "scripts/focused_plan.py\0scripts/focused_gate.py\0")
    machine.on(f"git show {MAIN}:scripts/focused_plan.py", 'PROTECTED_FILES = ("Makefile",)')
    machine.on(f"git show {MAIN}:scripts/focused_gate.py", 'FULL_EXECUTION_INPUTS = (*PROTECTED_FILES, "pyproject.toml", ".github/workflows/ci.yml")')
    machine.on("git diff --name-only --no-renames -z", "Makefile\0.github/workflows/ci.yml\0pyproject.toml\0")
    runtime = rt(machine)
    done = invoke(runtime, ["check", str(core), "--sel", str(sel), "--pytest-exact", "--vitest-exact"])
    assert done.exit_code != 0
    assert all(path in done.stderr for path in ["Makefile", ".github/workflows/ci.yml", "pyproject.toml"])
    assert "default selection" in done.stderr
    assert not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
    machine.on("web exec vitest run", "Vitest passed")  # the default run does not request a named-files JSON report
    default = report(invoke(runtime, ["--format", "json", "check", str(core)]))
    assert default.ready and default.receipt and not default.requires_full_pr
    assert runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)["requires_full_pr"] is False


@pytest.mark.parametrize(("problem", "why"), [
    ("list", "cannot read ls-tree"),
    ("blob", "cannot read show"),
    ("malformed", "FULL_EXECUTION_INPUTS"),
    ("diff", "cannot read diff"),
    ("stale", "not bound"),
])
def test_unreadable_full_pr_inputs_never_seal_a_report(core, rt, problem, why):  # noqa: F811
    machine = checkout(core)
    machine.on("git ls-tree", "scripts/focused_gate.py\0")
    machine.on(f"git show {MAIN}:scripts/focused_gate.py", 'FULL_EXECUTION_INPUTS = ("policy.txt",)')
    if problem == "list":
        machine.on("git ls-tree", Result(128))
    elif problem == "blob":
        machine.on(f"git show {MAIN}:scripts/focused_gate.py", Result(128))
    elif problem == "malformed":
        machine.on(f"git show {MAIN}:scripts/focused_gate.py", "FULL_EXECUTION_INPUTS = paths()")
    elif problem == "diff":
        machine.on("git diff --name-only", Result(128))
    else:
        machine.on("git merge-base", "c" * 40)
    runtime = rt(machine)
    green = check.HeadCheck.of("remote result", [], [], [], worktree=str(core), head=HEAD, base=MAIN, requires_full_pr=True)
    from steuermaschine.engine import Refuse
    with pytest.raises(Refuse, match=why):
        check.settle(runtime, green, "origin/main", "origin/main", "")
    assert not runtime.providers.store.get_receipt(verdicts.CHECKS, HEAD)
