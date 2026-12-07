"""`sm queue main-rerun` and `sm queue checkpoint` through the command tree, on a scripted `gh` and a copy of the real
queue state. No network, no real process, every path in a sandbox."""

import fcntl
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.github.testing import FakeGh
from steuermaschine.plugins import stack_of
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import queue as queue_area
from steuermaschine_heinzel.native import queue_main as area
from steuermaschine_heinzel.plugin import plugin

REAL = Path(__file__).parent / "fixtures" / "queue" / "state-2026-11-12.json"
CORE = "helmut-hoffer-von-ankershoffen/heinzel"
MAIN = "1" * 40
GREEN_MAIN = [{"status": "completed", "conclusion": "success", "databaseId": 500, "headSha": MAIN, "attempt": 1, "displayTitle": "feat: x (#700)"}]


@pytest.fixture(autouse=True)
def nothing_real(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    monkeypatch.setenv("HZ_ALARM_NOTIFY", "off")
    monkeypatch.delenv("HZ_QUEUE_STATE", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: pytest.fail(f"a real process was started: {argv}"))
    yield
    queue_area.reset()


@pytest.fixture
def gh():
    return FakeGh()


@pytest.fixture
def rt(tmp_path, gh):
    state = tmp_path / ".cache" / "queue.json"
    shutil.copy(REAL, state)
    records = tmp_path / "records"
    (records / "research").mkdir(parents=True)
    (records / "AGENTS.md").write_text("## 9. Log\n")
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"queue_state_file": str(state), "queue_records_dir": str(records)}}, Path("."))
    runtime = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                      _providers=fake_providers(commands=gh))
    runtime.state_file, runtime.records = state, records
    return runtime


def test_main_rerun_dry_run_says_nothing_to_rerun_on_a_green_main_and_writes_nothing(rt, gh):
    gh.on("run list", GREEN_MAIN)
    before = rt.state_file.read_text()
    out = invoke(rt, ["--format", "json", "queue", "main-rerun", "--dry-run"])
    doc = area.QueueMain.model_validate(json.loads(out.stdout))
    assert out.exit_code == 0 and doc.lines == ["main-rerun: nothing to rerun: main's latest run 500 is success"], out
    assert not gh.writes() and not any("rerun" in c for c in gh.calls) and rt.state_file.read_text() == before


def test_main_rerun_refuses_with_exit_1_when_main_ci_cannot_be_read_and_starts_nothing(rt, gh):
    out = invoke(rt, ["queue", "main-rerun"])
    assert out.exit_code == 1 and "main-rerun: refused: main CI evidence is unknown" in out.stderr and out.stdout.strip() == ""
    assert not any(c[:3] == ["gh", "run", "rerun"] for c in gh.calls)


def test_main_rerun_leaves_the_rerun_to_the_loop_that_holds_the_lock(rt, gh, tmp_path):
    gh.on("run list", GREEN_MAIN)
    with (statedir.root() / "queue.lock").open("a+") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        out = invoke(rt, ["queue", "main-rerun"])
    assert out.exit_code == 1 and "queue lock unavailable; let the automatic tick act" in out.stderr and not gh.calls


def test_checkpoint_needs_the_idle_queue_lock(rt, gh, tmp_path):
    with (statedir.root() / "queue.lock").open("a+") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        out = invoke(rt, ["queue", "checkpoint", "--pr", "795", "--run", "7", "--core-repo", str(tmp_path)])
    assert out.exit_code == 1 and "sm queue: checkpoint requires the idle queue lock" in out.stderr and not gh.calls


CHECKPOINT = ["queue", "checkpoint", "--pr", "795", "--run", "7"]


def test_checkpoint_beside_a_loop_of_an_older_release_says_why_it_cannot_wait(rt, gh, tmp_path):
    with (statedir.root() / "queue.lock").open("a+") as other:  # a loop that announced nothing takes no tick lock
        fcntl.flock(other, fcntl.LOCK_EX)
        out = invoke(rt, [*CHECKPOINT, "--core-repo", str(tmp_path)])
        other.write("1 tick-lock\n")  # not a loop's pid
        other.flush()
        again = invoke(rt, [*CHECKPOINT, "--core-repo", str(tmp_path)])
        other.truncate(0)
        other.write("999999999 tick-lock\n")  # a loop that is gone
        other.flush()
        gone = invoke(rt, [*CHECKPOINT, "--core-repo", str(tmp_path)])
    for done in (out, again, gone):
        assert done.exit_code == 1 and "the running loop takes no tick lock" in done.stderr and "sm mini loops" in done.stderr and not gh.calls


def loop_lock(pid=None):
    """The loop's lock as the loop of this release leaves it: held for its life, its pid and the tick-lock word inside."""
    import os

    handle = (statedir.root() / "queue.lock").open("a+")
    fcntl.flock(handle, fcntl.LOCK_EX)
    handle.write(f"{pid or os.getpid()} tick-lock\n")
    handle.flush()
    return handle


def test_checkpoint_takes_the_idle_window_of_a_running_loop(rt, gh, tmp_path, monkeypatch):
    """0.9.76: the loop holds its lock for life, so 40 retries over 10 minutes never got it. The loop now takes a tick lock
    around each tick, and the checkpoint waits for that one."""
    from steuermaschine_heinzel.native.queue_lib import hzlib

    with loop_lock(), (statedir.root() / "queue.tick.lock").open("a+") as ticking:
        idle = invoke(rt, [*CHECKPOINT, "--core-repo", str(tmp_path)])
        assert idle.exit_code == 1 and "checkpoint refused:" in idle.stderr and "idle queue lock" not in idle.stderr  # it got in
        fcntl.flock(ticking, fcntl.LOCK_EX)  # a tick runs
        busy = invoke(rt, [*CHECKPOINT, "--core-repo", str(tmp_path), "--wait", "0"])
        assert busy.exit_code == 1 and "requires the idle queue lock: a tick of the loop ran for the whole 0 seconds" in busy.stderr
        slept = []

        def tick_ends(seconds):
            slept.append(seconds)
            fcntl.flock(ticking, fcntl.LOCK_UN)

        monkeypatch.setattr(hzlib, "sleep", tick_ends)
        waited = invoke(rt, [*CHECKPOINT, "--core-repo", str(tmp_path), "--wait", "30"])
        assert slept == [1.0] and waited.exit_code == 1 and "checkpoint refused:" in waited.stderr and "idle queue lock" not in waited.stderr


def test_the_loop_announces_itself_and_ticks_under_the_tick_lock(rt, gh, monkeypatch):
    import os

    real, seen, modules = queue_area._queue, [], []

    def tick():
        with (statedir.root() / "queue.tick.lock").open("a+") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
            except OSError:
                seen.append("held")

    def patched():
        modules.append(real())
        monkeypatch.setattr(modules[-1], "tick", tick)
        return modules[-1]

    monkeypatch.setattr(queue_area, "_queue", patched)
    monkeypatch.setattr(queue_area, "_main_proof", lambda module: None)
    assert invoke(rt, ["daemon", "queue"]).exit_code == 0
    assert seen == ["held"] and (statedir.root() / "queue.lock").read_text() == f"{os.getpid()} tick-lock\n" and modules[0].loop_takes_tick_lock()
    tick()
    assert seen == ["held", "free"]  # between ticks the window is open


def test_checkpoint_refuses_evidence_it_cannot_accept_as_a_refusal_not_a_traceback(rt, gh, tmp_path):
    before = rt.state_file.read_text()
    out = invoke(rt, ["queue", "checkpoint", "--pr", "795", "--run", "7", "--core-repo", str(tmp_path), "--apply"])
    assert out.exit_code == 1 and "checkpoint refused:" in out.stderr and "Traceback" not in out.stderr, out
    assert rt.state_file.read_text() == before and not (tmp_path / ".cache" / "hz-queue.checkpoint.json").exists()
    assert not gh.writes()




def test_a_checkpoint_whose_last_line_is_not_json_has_no_proof_and_the_model_renders_its_lines(monkeypatch):
    monkeypatch.setattr(area.area, "_queue", lambda: object())
    monkeypatch.setattr(area.area, "_run", lambda module, argv: (0, ["established", "not json"], []))
    monkeypatch.setattr(area.area, "_translate", lambda lines: lines)
    monkeypatch.setattr(area, "runtime", lambda: type("R", (), {"say": lambda self, line: None})())
    result = area._call("checkpoint", ["checkpoint"])
    assert result.proof is None and result.render() == ["established", "not json"] and result.exit_code == 0
