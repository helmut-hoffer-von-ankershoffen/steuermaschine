"""Native commands: registered with @native, built into the tree, rendered in text and json, gated by a review."""

import contextlib
import json
import sys
import types
from pathlib import Path

import pytest
import typer

from steuermaschine import API_VERSION
from steuermaschine.app import OUT, Runtime
from steuermaschine.config import Project
from steuermaschine.engine import Pipeline, Refuse, Step, Subject, Wait
from steuermaschine.helpdoc import H
from steuermaschine.hookspecs import hookimpl
from steuermaschine.models import Model, ToolMapRow
from steuermaschine.native import Group, NativeRuntime, collect, native, runtime, using
from steuermaschine.plugins import Settings, stack_of
from steuermaschine.testing import fake_providers, invoke

HELP = H("Do one thing.", "Use when testing.", "nothing (read-only).", "sm demo list", "sm go")


class Listing(Model):
    """What `demo list` prints."""

    items: list[str]
    colour: str

    def render(self) -> list[str]:
        return [f"{self.colour} {item}" for item in self.items]

    @property
    def exit_code(self) -> int:
        return 3 if "alarm" in self.items else 0


class Done(Model):
    did: str


area = types.ModuleType("demo_area")
area.__dict__["QUEUE"] = Group("demo", H("demo: the demo area.", "Use when testing.", "nothing by itself.", "sm demo list", "sm go"))


PEERS: list[str] = []


@native("demo list", help=HELP, replaces=("old-list",))
def demo_list(alarm: bool = typer.Option(False, "--alarm", help="Raise an alarm."), fail: str = typer.Option("", "--fail", help="refuse or wait.")) -> Listing:
    rt = runtime()
    rt.say("reading")
    PEERS[:] = [c.path for c in rt.commands() if hasattr(c, "fn")]
    if fail == "refuse":
        raise Refuse("not allowed", "sm demo fix")
    if fail == "wait":
        raise Wait("CI is running", "CI")
    return Listing(items=["a", "alarm"] if alarm else ["a", "b"], colour=rt.settings["colour"])


@native("demo write", writes=True, help=H("Write one thing.", "Use when testing.", "writes one thing on this machine.", "sm demo write x", "sm go"))
def demo_write(what: str = typer.Argument(..., help="What to write.")) -> Done:
    return Done(did=what)


@native("demo sync", writes=True, writes_if="write", help=H("Read, or with --write write.", "Use when testing.", "nothing without --write.", "sm demo sync", "sm go"))
def demo_sync(write: bool = typer.Option(False, "--write", help="Write.")) -> Done:
    return Done(did="wrote" if write else "read")


@native("demo list more", help=HELP)
def demo_list_more() -> Done:  # makes `demo list` a command that also has a command below it
    return Done(did="more")


TICKS = []


@native("daemon demo", tick=True, help=HELP)
def daemon_demo() -> Done:
    TICKS.append(runtime().providers.clock.now())
    if len(TICKS) >= 3:
        raise KeyboardInterrupt
    return Done(did=f"tick {len(TICKS)}")


for fn in (demo_list, demo_list_more, demo_write, demo_sync, daemon_demo):
    fn.__module__ = "demo_area"
    setattr(area, fn.__name__, fn)
sys.modules["demo_area"] = area


class Demo:
    name = "demo"

    @hookimpl
    def sm_api_version(self):
        return API_VERSION

    @hookimpl
    def sm_native(self):
        return collect(area)

    @hookimpl
    def sm_tool_map(self):
        return [ToolMapRow(tool="old-list", path="demo list"), ToolMapRow(tool="old-push", path="demo push", owner="slice-x"),
                ToolMapRow(tool="old-lib", kind="internal", note="inside demo list"), ToolMapRow(tool="old-gone", kind="retired", note="no caller"),
                ToolMapRow(tool="old-go", path="go", owner="slice-y"),
                ToolMapRow(tool="old-lint", path="self lint", core=True),
                ToolMapRow(tool="old-area", path="demo", requires=["demo list"]),  # a group: every old subcommand is ported
                ToolMapRow(tool="old-half", path="demo", requires=["demo list", "demo push"], owner="slice-x"),  # partial port
                ToolMapRow(tool="old-bare", path="demo", owner="slice-x")]  # a group without its list of subcommands


@pytest.fixture(autouse=True)
def text_format(monkeypatch):
    monkeypatch.delenv("SM_FORMAT", raising=False)
    OUT["format"] = "text"


def rt(**project):
    stack = stack_of(Demo())
    return Runtime(Project(name="p", plugin="demo", root=Path("."), plugins=["demo"], **project), stack, Settings({"demo": {"colour": "blue"}}), _providers=fake_providers())


def test_text_is_render_and_progress_goes_to_stderr():
    out = invoke(rt(), ["demo", "list"])
    assert (out.exit_code, out.stdout, out.stderr) == (0, "blue a\nblue b\n", "reading\n")


def test_json_is_exactly_one_document_of_the_model():
    out = invoke(rt(), ["--format", "json", "demo", "list"])
    assert Listing.model_validate(json.loads(out.stdout)).items == ["a", "b"] and out.stdout.count("\n") == 1


def test_the_models_exit_code_is_the_commands():
    assert invoke(rt(), ["demo", "list", "--alarm"]).exit_code == 3


def test_refuse_and_wait_become_exit_codes_and_in_json_an_error_object():
    out = invoke(rt(), ["demo", "list", "--fail", "refuse"])
    assert out.exit_code == 1 and "not allowed" in out.stderr and "sm demo fix" in out.stderr and out.stdout == ""
    out = invoke(rt(), ["--format", "json", "demo", "list", "--fail", "wait"])
    assert out.exit_code == 75 and json.loads(out.stdout)["code"] == 75 and "CI" in json.loads(out.stdout)["hint"]


def test_a_write_command_runs_without_a_per_command_review_file():
    """Review is one verdict per promoted commit (bin/promote_verdict.py); nothing checks a review file at run time."""
    out = invoke(rt(), ["demo", "write", "x"])
    assert (out.exit_code, out.stdout) == (0, "did: x\n")


@pytest.fixture
def reviewed_package(tmp_path, monkeypatch):
    """A real package on disk with one write command, so its code files are real."""
    package = tmp_path / "gated_pkg"
    (package / "reviews").mkdir(parents=True)
    (package / "area_lib").mkdir()
    (package / "__init__.py").write_text("")
    (package / "area_lib" / "__init__.py").write_text("VALUE = 1\n")
    (package / "area.py").write_text(
        "from steuermaschine.helpdoc import H\nfrom steuermaschine.models import Model\nfrom steuermaschine.native import native\n\n\n"
        "class Wrote(Model):\n    did: str\n\n\n"
        "@native('gated write', writes=True, help=H('Write.', 'Use when testing.', 'writes a thing.', 'sm gated write', 'sm go'))\n"
        "def gated_write() -> Wrote:\n    return Wrote(did='written')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [m for m in sys.modules if m.startswith("gated_pkg")]:
        del sys.modules[name]
    import importlib

    module = importlib.import_module("gated_pkg.area")

    class Gated:
        name = "gated"

        @hookimpl
        def sm_api_version(self):
            return API_VERSION

        @hookimpl
        def sm_native(self):
            return collect(module)

    return package, module.gated_write.__sm_native__, Gated()


def test_no_review_file_is_read_at_run_time(reviewed_package):
    package, cmd, _ = reviewed_package
    (package / "reviews" / "gated-write.md").write_text("VERDICT: REJECT\n")  # a stale or rejecting file changes nothing
    assert not hasattr(cmd, "review_state") and not hasattr(cmd, "reviewed")
    assert not hasattr(cmd, "code_digest") and not hasattr(cmd, "review_file")
    assert [p.name for p in cmd.code_files()] == ["area.py", "__init__.py"]


def test_no_command_declares_a_review_file_its_files_or_an_exemption(reviewed_package):
    from steuermaschine import lint
    from steuermaschine.native import native, unit

    _, cmd, _ = reviewed_package
    for argument in ("review", "files", "exempt"):
        with pytest.raises(TypeError):
            native("gated other", help="x", writes=True, **{argument: "x"})
        assert not hasattr(cmd, argument)
    with pytest.raises(TypeError):
        unit("gated other", cmd.fn, "gated-other.md")
    assert not hasattr(lint, "review_unit_gaps")  # the reach follows every import; there is no declared unit to have a gap


def test_a_write_command_runs_through_the_real_entry_point_without_a_review_file(reviewed_package, tmp_path, monkeypatch, capsys):
    from steuermaschine import app, plugins

    _, _, plugin = reviewed_package
    plugins.register(plugin)
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "xdg" / "steuermaschine").mkdir(parents=True)
    (tmp_path / "xdg" / "steuermaschine" / "config.toml").write_text('[project]\nname = "p"\nplugin = "gated"\n')
    monkeypatch.chdir(work)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / "state"))
    for var in ("STEUERMASCHINE_PLUGIN", "STEUERMASCHINE_PROJECT", "SM_FORMAT"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(SystemExit) as stop:
        app.main(["gated", "write"])
    assert stop.value.code == 0 and "written" in capsys.readouterr().out


def test_a_tick_command_gets_loop_and_repeats_with_the_clock():
    TICKS.clear()
    r = rt()
    assert "--loop" in invoke(r, ["daemon", "demo", "--help"]).stdout
    TICKS.clear()
    out = invoke(r, ["daemon", "demo", "--loop", "30"])  # the third tick is interrupted, as a service manager stops it
    assert out.exit_code == 130 and out.stdout.splitlines()[:2] == ["did: tick 1", "did: tick 2"]
    assert len(TICKS) == 3 and r.providers.clock.slept == [30.0, 30.0]


def test_a_write_command_waits_while_a_promote_switches_the_live_sm(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    pending = tmp_path / ".cache" / "sm-promote-switch-pending"
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")  # a live pid: the switch is pending
    r = rt(allow_unreviewed=True)
    held = invoke(r, ["demo", "write", "x"])
    assert held.exit_code == 75 and "is switching the live sm" in held.stderr and held.stdout == ""
    assert invoke(r, ["demo", "list"]).exit_code == 0  # read commands are not held
    pending.write_text("999999999 2026-11-13T16:00:00Z\n")  # a dead pid: stale, ignored
    assert invoke(r, ["demo", "write", "x"]).stdout == "did: x\n"


def moved_state(r, ago=0.0):
    """What `self migrate-state` leaves when it moved a state file, AGO seconds before the clock of R."""
    import os

    from steuermaschine import native as native_mod

    log = Path(r.project.home) / native_mod.STATE_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("1 /old/queue -> /new/queue\n")
    os.utime(log, (r.providers.clock.now() - ago,) * 2)


def test_a_write_command_waits_out_a_short_switch_and_then_runs_unless_another_release_is_live(tmp_path, monkeypatch):
    import os

    from steuermaschine import native as native_mod

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    pending = tmp_path / ".cache" / "sm-promote-switch-pending"
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
    r = rt(allow_unreviewed=True)
    clock, slept = r.providers.clock, []

    def sleep(seconds):
        slept.append(seconds)
        clock.t += seconds
        if len(slept) == 7:
            pending.unlink()  # the switch needed seven seconds

    monkeypatch.setattr(clock, "sleep", sleep)
    assert invoke(r, ["demo", "write", "x"]).stdout == "did: x\n" and slept == [1.0] * 7
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
    slept.clear()
    moved_state(r)
    with monkeypatch.context() as switched:  # another release is live after the wait, and it moved the state
        switched.setattr(native_mod, "_release", lambda: "/releases/a" if pending.exists() else "/releases/b")
        changed = invoke(r, ["demo", "write", "x"])
    assert changed.exit_code == 75 and changed.stdout == "" and "run the same command again" in changed.stderr
    monkeypatch.setattr(clock, "sleep", lambda seconds: setattr(clock, "t", clock.t + seconds))
    before = clock.t
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
    assert invoke(r, ["demo", "write", "x"]).exit_code == 75 and clock.t - before == native_mod.SWITCH_SECONDS  # one that hangs: refused as before


def test_a_paused_write_command_lets_a_switch_in_and_takes_every_lock_again(tmp_path):
    import fcntl
    from types import SimpleNamespace

    from steuermaschine import native as native_mod

    r = SimpleNamespace(project=SimpleNamespace(home=tmp_path))
    outer, inner = SimpleNamespace(path="ship", writes=True), SimpleNamespace(path="check", writes=True)

    def free():
        with (tmp_path / native_mod.WRITERS_LOCK).open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    with native_mod.writers_paused():  # no lock held: nothing to give back
        pass
    with native_mod.writers_lock(r, outer), native_mod.writers_lock(r, inner):
        assert not free()
        with native_mod.writers_paused():
            assert free()  # both are given back
            with native_mod.writers_paused():
                pass
            assert free()  # a pause in a pause takes nothing
        assert not free()
        with contextlib.suppress(ValueError), native_mod.writers_paused():
            raise ValueError
        assert not free()  # taken again after an error too
        assert native_mod.writers_done() and not native_mod.writers_done() and not free()  # the outer command still writes
        with native_mod.writers_paused():
            assert free()
        assert not free()
    assert free()


def test_a_thread_beside_a_waiting_write_command_takes_the_lock_for_each_write(tmp_path):
    import fcntl
    import threading
    from types import SimpleNamespace

    from steuermaschine import native as native_mod

    r = SimpleNamespace(project=SimpleNamespace(home=tmp_path))

    def free():
        with (tmp_path / native_mod.WRITERS_LOCK).open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def write():
        with native_mod.writers_turn():
            seen.append(free())
        seen.append(free())

    def beside():
        thread = threading.Thread(target=native_mod.writers_beside().run, args=(write,))
        thread.start()
        thread.join()

    seen = []
    write()  # outside a write command: nothing to take
    assert seen == [True, True]
    with native_mod.writers_lock(r, SimpleNamespace(path="release rc-follow", writes=True)):
        seen.clear()
        write()
        beside()
        assert seen == [False] * 4  # the command holds it all the time
        with native_mod.writers_paused():
            seen.clear()
            write()
            beside()
            assert seen == [False, True] * 2  # only for the write itself
        assert not free()
    with native_mod.writers_lock(r, SimpleNamespace(path="self migrate-state", writes=True), exclusive=True), native_mod.writers_paused():
        seen.clear()
        write()
        assert seen == [True, True]  # the switch itself has no turns


def test_a_check_keeps_a_switch_waiting_also_while_it_gave_the_writers_lock_back(tmp_path):
    import fcntl

    from steuermaschine import native as native_mod

    r, cmd = types.SimpleNamespace(project=types.SimpleNamespace(home=tmp_path)), types.SimpleNamespace(path="demo write", writes=True)
    later = tmp_path / native_mod.SWITCH_LATER_LOCK

    def free():
        with later.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    with native_mod.switch_later():  # no write command: nobody is asked to wait
        assert not later.exists()
    with native_mod.writers_lock(r, cmd):
        with native_mod.switch_later(), native_mod.switch_later(), native_mod.writers_paused():  # two at once, as two `sm ship`
            assert not free()
        assert free()
        with contextlib.suppress(ValueError), native_mod.switch_later():
            raise ValueError
        assert free()


def test_another_release_counts_from_the_begin_of_the_run_not_from_the_one_this_process_runs(tmp_path, monkeypatch):
    from steuermaschine import native as native_mod

    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    pointer = tmp_path / "current"
    pointer.symlink_to(tmp_path / "a")
    monkeypatch.setenv("STEUERMASCHINE_RELEASE", str(pointer))
    monkeypatch.setenv("STEUERMASCHINE_PINNED", str(tmp_path / "b"))  # the canary: it runs b while a is live
    r, cmd = rt(allow_unreviewed=True), types.SimpleNamespace(path="demo write", writes=True)
    assert not native_mod.state_moved()  # no write run
    moved_state(r, ago=3600)  # by a switch before this run
    with native_mod.writing(r, cmd) as pending:
        assert pending is None and not native_mod.state_moved()
        with native_mod.writers_paused():
            pointer.unlink()
            pointer.symlink_to(tmp_path / "b")
        assert not native_mod.state_moved()  # both releases read the same state: this run goes on in its own
        moved_state(r)
        assert native_mod.state_moved()
        (Path(r.project.home) / native_mod.STATE_LOG).unlink()
        assert not native_mod.state_moved()
    moved_state(r)
    with native_mod.writing(r, cmd) as pending:
        assert pending is None and not native_mod.state_moved()  # the next run begins with b


@pytest.mark.parametrize(("runs", "live", "at_start", "refused"), [
    ("a", "b", "a", True),  # a switch between the launcher and the first look of this process: it would go on in the old version
    ("a", "a", "a", False),
    ("b", "a", "a", False),  # the canary
    ("a", "b", "b", False),  # started by an sm of the release before, after the switch: one process tree, one release
    ("a", "b", "", False),  # a launcher from before the variable
])
def test_a_command_that_starts_while_a_switch_moves_the_state_is_refused(tmp_path, monkeypatch, runs, live, at_start, refused):
    """Review of fec1be5: `sm` needs about 0.6 s from its launcher to `writing`; a switch in that time went unseen."""

    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    (tmp_path / "current").symlink_to(tmp_path / live)
    monkeypatch.setenv("STEUERMASCHINE_RELEASE", str(tmp_path / "current"))
    monkeypatch.setenv("STEUERMASCHINE_PINNED", str(tmp_path / runs))
    if at_start:
        monkeypatch.setenv("STEUERMASCHINE_LIVE", str(tmp_path / at_start))
    r = rt(allow_unreviewed=True)
    assert invoke(r, ["demo", "write", "x"]).stdout == "did: x\n"  # a switch that moved nothing holds nobody back
    moved_state(r)
    done = invoke(r, ["demo", "write", "x"])
    assert (done.exit_code, done.stdout) == ((75, "") if refused else (0, "did: x\n")), done.stderr
    assert invoke(r, ["demo", "list"]).exit_code == 0  # a read goes on
    monkeypatch.delenv("STEUERMASCHINE_RELEASE")  # no install: nothing is switched here
    assert invoke(r, ["demo", "write", "x"]).stdout == "did: x\n"


def test_a_run_that_got_the_lock_only_after_a_whole_switch_is_refused(tmp_path, monkeypatch):
    from steuermaschine import native as native_mod

    monkeypatch.setenv("HOME", str(tmp_path))
    releases = iter(["/releases/a", "/releases/b"])  # nothing was announced when it looked: before, and after
    monkeypatch.setattr(native_mod, "_release", lambda: next(releases))
    r = rt(allow_unreviewed=True)
    moved_state(r)
    with native_mod.writing(r, types.SimpleNamespace(path="demo write", writes=True)) as pending:
        assert pending == 0


def test_a_command_whose_pause_ends_between_the_two_moves_of_a_switch_keeps_what_it_saves(tmp_path, monkeypatch, capsys):
    """Review of 801acdd: the switch copies the runs out of the journals, then moves the copies in again. A state saved
    between the two was replaced by the older copy."""
    import fcntl
    import os

    from steuermaschine import native as native_mod
    from steuermaschine import subjects

    monkeypatch.setenv("HOME", str(tmp_path))
    pending = tmp_path / ".cache" / "sm-promote-switch-pending"
    pending.parent.mkdir()
    r = rt(allow_unreviewed=True)
    home, clock, waited = Path(r.project.home), r.providers.clock, []
    store = subjects.JournalStore(home)
    store.save("runs.head.admit", "k", {"status": "running", "label": "fix/a k", "updated": "2026-12-22T22:03:00+0100"})

    @contextlib.contextmanager
    def alone():  # as `sm self migrate-state` does; it fails when the paused command holds the lock
        with (home / native_mod.WRITERS_LOCK).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def seven_seconds(seconds):
        waited.append(seconds)
        clock.t += seconds
        if len(waited) == 7:
            with alone():
                assert subjects.migrate_runs(home) == ["runs.head.admit/k.json -> journals/branch/fix--a.jsonl"]
            pending.unlink()

    monkeypatch.setattr(clock, "sleep", seven_seconds)
    with native_mod.writing(r, types.SimpleNamespace(path="ship", writes=True)) as refused:
        assert refused is None
        with native_mod.writers_paused():
            pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
            with alone():
                subjects.unmigrate_runs(home)
        assert waited == [1.0] * 7 and not pending.exists()
        store.save("runs.head.admit", "k", {"status": "finished", "label": "fix/a k", "updated": "2026-12-22T22:03:04+0100"})
    assert store.load("runs.head.admit", "k")["status"] == "finished" and not (home / "state" / "runs.head.admit").exists()
    assert capsys.readouterr().err.count(f"waits until the switch of the live sm is over (pid {os.getpid()})") == 1


@pytest.mark.parametrize("run", ["new", "paused"])
def test_a_switch_announced_between_the_look_and_the_lock_is_waited_out_too(tmp_path, monkeypatch, run):
    from steuermaschine import native as native_mod

    monkeypatch.setenv("HOME", str(tmp_path))
    r, cmd = rt(allow_unreviewed=True), types.SimpleNamespace(path="ship", writes=True)
    looks = [None, 4711, 4711, None, None]  # free, then announced under the lock, once more without it, then over

    def look(*_):
        return looks.pop(0) if looks else None

    if run == "new":
        monkeypatch.setattr(native_mod, "switch_pending", look)
        with native_mod.writing(r, cmd) as pending:
            assert pending is None
    else:
        with native_mod.writing(r, cmd):
            with native_mod.writers_paused():
                monkeypatch.setattr(native_mod, "switch_pending", look)
            assert not looks
    assert not looks and r.providers.clock.slept == [1.0]


def test_a_command_that_writes_only_with_its_option_is_a_read_during_a_promote(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "sm-promote-switch-pending").write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
    r = rt(allow_unreviewed=True)
    assert invoke(r, ["demo", "sync"]).stdout == "did: read\n"  # a read keeps working while the promote waits and switches
    held = invoke(r, ["demo", "sync", "--write"])
    assert held.exit_code == 75 and "is switching the live sm" in held.stderr and held.stdout == ""  # the write still waits
    assert invoke(r, ["demo", "write", "x"]).exit_code == 75


def test_a_pending_file_whose_pid_was_reused_by_a_later_process_is_ignored(tmp_path, monkeypatch):
    import os

    from steuermaschine import native as native_mod
    from steuermaschine.protocols import Result
    from steuermaschine.testing import FakeCommands

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    pending = tmp_path / ".cache" / "sm-promote-switch-pending"
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
    written = 1_794_585_600.0  # 2026-11-13T16:00:00Z
    commands = FakeCommands()
    commands.on(["ps"], Result(0, "   05:00\n", ""))  # started five minutes ago
    assert native_mod.switch_pending(commands, written + 60) == os.getpid()  # started before the file: the promote
    assert native_mod.switch_pending(commands, written + 3600) is None  # started 55 min after the file: a reused pid
    assert commands.calls[-1] == ["ps", "-o", "etime=", "-p", str(os.getpid())]
    commands.on(["ps"], Result(0, "1-02:03:04\n", ""))
    assert native_mod.switch_pending(commands, written + 3600) == os.getpid()  # started a day earlier
    for unreadable in (Result(1, "", "no such process"), Result(0, "soon\n", ""), Result(0, "x-01:02\n", ""), Result(0, "", "")):
        commands.on(["ps"], unreadable)
        assert native_mod.switch_pending(commands, written + 3600) == os.getpid()  # unknown start: the file holds (fail closed)
    pending.write_text(f"{os.getpid()} not-a-time\n")
    calls = len(commands.calls)
    assert native_mod.switch_pending(commands, written + 3600) == os.getpid() and len(commands.calls) == calls
    r = rt(allow_unreviewed=True)
    r.providers.clock.t = written + 3600
    r.providers.commands.on(["ps"], Result(0, "05:00\n", ""))
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
    assert invoke(r, ["demo", "write", "x"]).stdout == "did: x\n"  # a stale file no longer blocks a write


def test_a_path_can_be_a_command_and_a_group():
    r = rt()
    assert invoke(r, ["demo", "list", "--alarm"]).stdout.splitlines() == ["blue a", "blue alarm"]
    assert invoke(r, ["demo", "list", "more"]).stdout == "did: more\n"
    assert "Do one thing." in invoke(r, ["demo", "list", "--help"]).stdout  # the group shows the command's help


def test_a_loop_pinned_to_an_older_release_ends_after_its_first_tick(tmp_path, monkeypatch):
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    monkeypatch.setenv("STEUERMASCHINE_PINNED", str(tmp_path / "old"))  # this process runs the old release
    monkeypatch.setenv("STEUERMASCHINE_RELEASE", str(tmp_path / "new"))  # the pointer already names the new one
    TICKS.clear()
    out = invoke(rt(), ["daemon", "demo", "--loop", "30"])
    assert out.exit_code == 0 and len(TICKS) == 1 and "another release is live now" in out.stderr


def test_help_contract_and_schema_cover_native_commands():
    r = rt()
    assert invoke(r, ["self", "lint"]).exit_code == 0
    assert "demo: the demo area." in invoke(r, ["demo", "--help"]).stdout
    assert json.loads(invoke(r, ["self", "schema", "Listing"]).stdout)["title"] == "Listing"


def test_a_native_function_can_be_called_directly_in_a_test():
    with using(NativeRuntime(fake_providers(), {"colour": "red"}, None, say=lambda text: None)):
        assert demo_list(alarm=False, fail="").render() == ["red a", "red b"]
    with pytest.raises(RuntimeError):
        runtime()


def test_tool_map_status_comes_from_the_command_tree():
    r = rt()
    rows = {row["tool"]: row["status"] for row in json.loads(invoke(r, ["--format", "json", "tools", "map"]).stdout)}
    assert rows == {"old-list": "native", "old-push": "missing", "old-lib": "internal", "old-gone": "retired",
                    "old-go": "missing",  # the core has a `go`, but only a plugin's command knows what the old tool knew
                    "old-lint": "native",  # declared: the core command replaces it
                    "old-area": "native", "old-half": "missing", "old-bare": "missing"}
    gaps = invoke(r, ["tools", "gaps"])
    assert gaps.exit_code == 1 and gaps.stdout.splitlines() == ["MISSING old-push: becomes `sm demo push`   owner: slice-x", "MISSING old-go: becomes `sm go`   owner: slice-y",
                                                           "MISSING old-half: becomes `sm demo` (1 of 2 commands)   owner: slice-x", "MISSING old-bare: becomes `sm demo`   owner: slice-x",
                                                           "4 missing, 3 native, 1 internal, 1 retired; 0 wrapped"]
    assert invoke(r, ["tools", "gaps", "--wrapped"]).stdout == "0\n"
    assert invoke(r, ["tools", "where", "old-list"]).stdout == "old-list -> sm demo list\n"
    missing = invoke(r, ["tools", "where", "push"])
    assert missing.exit_code == 1 and missing.stdout == "old-push: not ported yet; it becomes `sm demo push` (owner: slice-x)\n"
    assert "retired" in invoke(r, ["tools", "where", "old-gone"]).stdout and invoke(r, ["tools", "where", "nope"]).exit_code == 1


class WithPipeline(Demo):
    @hookimpl
    def sm_pipelines(self, settings):
        return [Pipeline("head", "admit", "Admit one head.", [Step("ci", lambda ctx: "green")], lambda p, s, arg: Subject(key=arg, label=arg))]

    @hookimpl
    def sm_tool_map(self):
        return [ToolMapRow(tool="old-admit", path="head admit", owner="slice-z"), ToolMapRow(tool="old-cut", path="release cut", owner="slice-z")]


def test_a_pipeline_of_the_project_counts_as_ported():
    stack = stack_of(WithPipeline())
    r = Runtime(Project(name="p", plugin="demo", root=Path("."), plugins=["demo"]), stack, Settings({"demo": {"colour": "blue"}}), _providers=fake_providers())
    assert invoke(r, ["tools", "where", "old-admit"]).stdout == "old-admit -> sm head admit\n"
    assert invoke(r, ["tools", "where", "old-cut"]).exit_code == 1  # no such pipeline: still missing


def test_a_native_command_finds_the_registered_commands_through_its_runtime():
    assert invoke(rt(), ["demo", "list"]).exit_code == 0
    assert {"demo list", "demo write", "daemon demo"} <= set(PEERS)  # the stack's registry, without importing it
    assert NativeRuntime(fake_providers(), {}, None).commands() == []  # a bare runtime knows no commands


def test_wrapped_command_signature_keeps_variadic_types_without_evaluating_strings():
    import functools
    import inspect

    from steuermaschine.native import NativeCommand, _command

    def add(numbers, after):
        pass

    add.__annotations__ = {"numbers": "list[str]", "after": "list[str]"}

    @functools.wraps(add)
    def decorated(*args, **kwargs):
        return add(*args, **kwargs)

    callback = _command(NativeCommand("demo add", decorated, ""), None, print, print)
    params = inspect.signature(callback).parameters
    assert params["numbers"].annotation == params["after"].annotation == list[str]
