"""One driver at a time (`driver` in config/hosts.toml) and `sm daemon tick` / `sm daemon install`.

The hosts file and machine names are fictional; every process goes through the scripted runner."""

import json
import socket

import pytest
import test_native_queue_commands as queue_tests

from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import daemon, driver, queue

gh, nothing_real, rt = queue_tests.gh, queue_tests.nothing_real, queue_tests.rt  # the queue command fixtures and sandbox

HOSTS = """
driver = "build-a"

[[host]]
name = "build-a"
ssh = "build-a.example"
hostname = "Build-A"
roles = ["runner-ci", "runner-release"]

[[host]]
name = "build-b"
ssh = "build-b.example"
hostname = "Build-B"
roles = ["runner-ci"]
"""


@pytest.fixture
def hosts(rt, monkeypatch):
    path = rt.records / "config" / "hosts.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HOSTS)
    for table in (rt.settings.of("heinzel"), rt.settings):  # the notes of a failed pull; the merged view too
        table["coord_document"] = str(rt.records / "AGENTS.md")
        table["coord_journal_lock_file"] = str(rt.records / "note.lock")
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-B.local")  # this Mac is build-b; build-a drives
    return path


def test_the_hosts_file_names_the_driver_and_this_mac(tmp_path):
    path = tmp_path / "hosts.toml"
    path.write_text(HOSTS)
    assert driver.read(path, "Build-A.local").drives
    other = driver.read(path, "build-b")
    assert (other.driver, other.this, other.drives) == ("build-a", "build-b", False)
    assert other.refusal("the queue") == f'driver is build-a; build-b is not: the queue runs only on the driver. To take over, set driver = "build-b" in {path}, commit and push'
    assert driver.read(path, "Elsewhere").refusal("x").startswith("driver is build-a; this Mac (Elsewhere) is not")
    assert driver.read(None, "x").drives and driver.read(tmp_path / "none.toml", "x").drives  # no file: every Mac may drive
    path.write_text(HOSTS.replace('driver = "build-a"', ""))
    assert driver.read(path, "Build-B").drives  # no driver named: as before


def test_the_queue_loop_idles_on_a_mac_that_does_not_drive_and_says_so_once(rt, hosts):
    from steuermaschine.native import NativeRuntime, using

    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        first = queue.daemon_queue(interval=300.0)
        again = queue.daemon_queue(interval=300.0)
    assert first is not None and not first.ran and first.held.startswith("driver is build-a; build-b is not: the merge queue loop")
    assert again is None
    assert not any(c[0] == "gh" for c in rt.providers.commands.calls)  # no tick: nothing read, nothing armed


def test_the_release_follower_and_the_release_driver_do_nothing_on_a_mac_that_does_not_drive(rt, hosts):
    out = invoke(rt, ["--format", "json", "daemon", "train"])
    assert out.exit_code == 0 and json.loads(out.stdout)["lines"][0].startswith("driver is build-a")
    refused = invoke(rt, ["release", "drive", "1.2.3"])
    assert refused.exit_code == 1 and "driver is build-a; build-b is not: sm release drive runs only on the driver" in refused.stderr


def test_a_tick_follows_pulls_and_runs_no_loop_off_the_driver(rt, gh, hosts):
    rt.settings.of("heinzel")["daemon_follow_command"] = ["python3", "/opt/sm-follow/release_ci.py", "follow"]
    rt.settings.of("heinzel")["daemon_loops"] = ["train"]
    gh.on("release_ci.py follow", "nothing new\n").on("pull --ff-only", "")
    doc = json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)
    assert (doc["follow"], doc["pull"], doc["driver"], doc["drives"], doc["loops"]) == ("ok", "ok", "build-a", False, {})
    assert ["git", "-C", str(rt.records), "pull", "--ff-only", "--quiet"] in gh.calls


def test_a_pull_that_cannot_fast_forward_writes_one_note_until_it_pulls_again(rt, gh, hosts):
    no = Result(1, "", "fatal: Not possible to fast-forward, aborting.")
    gh.on("pull --ff-only", no, no, Result(0, "", ""), no)
    texts = []
    for _ in range(4):
        out = invoke(rt, ["--format", "json", "daemon", "tick"])
        assert "pull" in out.stdout, out.stdout + out.stderr
        texts.append(json.loads(out.stdout)["pull"])
    assert texts == ["not a fast-forward", "not a fast-forward", "ok", "not a fast-forward"]
    logged = "".join(f.read_text() for f in (rt.records / "research" / "log").glob("*.md"))
    assert logged.count("does not pull: not a fast-forward") == 2  # once per new failure


def test_install_writes_one_launchd_agent_for_the_tick(rt, tmp_path):
    out = invoke(rt, ["daemon", "install", "--dry-run"])
    assert out.exit_code == 0 and "<string>daemon</string>" in out.stdout and "<string>tick</string>" in out.stdout
    assert "<integer>300</integer>" in out.stdout and not (tmp_path / "Library" / "LaunchAgents").exists()


def test_this_mac_line_names_its_role_and_the_driver(rt, hosts, monkeypatch):
    from steuermaschine.native import NativeRuntime, using

    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        mine = driver.this_host()
        assert mine is not None and mine.line() == "THIS MAC  build-b: runner-ci; driver is build-a"
        assert (mine.name, mine.roles, mine.is_driver, mine.driver) == ("build-b", ["runner-ci"], False, "build-a")
        monkeypatch.setattr(socket, "gethostname", lambda: "Build-A")
        assert driver.this_host().line() == "THIS MAC  build-a: runner-ci, runner-release; this Mac is the driver"  # type: ignore[union-attr]
        monkeypatch.setattr(socket, "gethostname", lambda: "Stranger.local")
        assert driver.this_host().line() == "THIS MAC  Stranger: not in config/hosts.toml (read-only)"  # type: ignore[union-attr]


def test_main_comes_from_the_api_on_a_mac_without_a_core_checkout(rt):
    from steuermaschine_heinzel.native.go_lib import probes

    sha = "a" * 40
    calls = []

    class World:
        core, repo = "", "owner/core"

        def sh(self, argv, timeout=0):
            calls.append(argv)
            return {"commits/main": sha + "\n", "branches": f"main {sha}\nfeat {'b' * 40}\n", "compare": "3\n"}[next(k for k in ("commits/main", "branches", "compare") if k in " ".join(argv))]

    w = World()
    assert probes.probe_main(w) == {"sha": sha}
    assert probes.probe_remote_heads(w) == {"main": sha, "feat": "b" * 40}
    assert probes.probe_since_tag(w, sha, "1.0.0") == {"count": 3}
    assert all(c[0] == "gh" for c in calls)


def test_next_never_names_a_writing_command_on_a_mac_that_does_not_drive(rt, hosts):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native import go

    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        result = go.Go(phase="queue", kind="queued", next="sm ship --live 1173", next_for="1173")
        go.leave_writes_to_the_driver(result)
        assert result.next == "" and "the driver (build-a) handles this" in result.waiting_on
        assert "do not run a writing command here" in result.trap
        reading = go.Go(phase="queue", kind="queued", next="sm why 1173")
        go.leave_writes_to_the_driver(reading)
        assert reading.next == "sm why 1173"


def test_bare_sm_lists_the_commands_with_this_mac_on_top_and_next_is_the_dashboard(rt, hosts):
    out = invoke(rt, [])
    lines = out.stdout.splitlines()
    assert out.exit_code == 0 and lines[0] == "THIS MAC  build-b: runner-ci; driver is build-a"
    assert any(line.startswith("sm next") for line in lines) and any(line.startswith("sm ship") for line in lines)
    doc = json.loads(invoke(rt, ["--format", "json", "home"]).stdout)
    assert doc["banner"] == [lines[0]] and any(c["path"] == "sm next" for c in doc["commands"])


def test_a_tick_on_the_driver_runs_its_loops_and_names_an_unknown_one(rt, gh, hosts, monkeypatch):
    from steuermaschine_heinzel.native import train

    monkeypatch.setattr(socket, "gethostname", lambda: "Build-A.local")
    rt.settings.of("heinzel")["daemon_follow_command"] = ["python3", "/opt/sm-follow/release_ci.py", "follow"]
    rt.settings.of("heinzel")["daemon_loops"] = ["nope", "train"]
    gh.on("release_ci.py follow", Result(3, "", "broken")).on("pull --ff-only", Result(1, "", "fatal: unable to access"))
    monkeypatch.setattr(daemon, "call", lambda fn: train.TrainTick(action="follow", exit=0, lines=["nothing to do"]))
    doc = json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)
    assert (doc["follow"], doc["pull"], doc["drives"], doc["loops"]) == ("exit 3", "failed: fatal: unable to access", True, {"train": 0})
    assert "loop nope: unknown (known: train, backfill)" in doc["lines"] and "  nothing to do" in doc["lines"]


def test_the_backfill_loop_runs_with_apply_on_the_driver_only(rt, gh, hosts, monkeypatch):
    from steuermaschine_heinzel.native import backfill

    rt.settings.of("heinzel")["daemon_loops"] = ["backfill"]
    gh.on("pull --ff-only", "")
    seen = []
    monkeypatch.setattr(daemon, "call", lambda fn, **kw: seen.append(kw) or backfill.Backfill(applied=True, lines=["hold: x"]))
    off = json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)
    assert off["loops"] == {} and seen == []  # build-b does not drive
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-A.local")
    on = json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)
    assert on["loops"] == {"backfill": 0} and seen == [{"apply": True}] and "  hold: x" in on["lines"]


def test_the_driver_runs_the_backfill_while_another_mac_follows_releases_and_an_error_ends_no_tick(rt, gh, hosts, monkeypatch):
    from steuermaschine_heinzel.native import train

    hosts.write_text(HOSTS + '\n[[host]]\nname = "build-c"\nssh = "build-c.example"\nhostname = "Build-C"\nroles = ["release-test"]\n')
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-A.local")
    rt.settings.of("heinzel")["daemon_loops"] = ["backfill", "train"]
    gh.on("pull --ff-only", "")

    def broken(fn, **kw):
        if kw.get("apply"):
            raise RuntimeError("boom")
        return train.TrainTick(action="follow", exit=0, lines=["nothing to do"])

    monkeypatch.setattr(daemon, "call", broken)
    doc = json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)
    assert doc["loops"] == {"backfill": 1} and any(line.startswith("loop backfill: exit 1: RuntimeError('boom')") for line in doc["lines"])


def test_install_loads_the_agent_and_says_when_launchd_refuses(rt, gh, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    gh.on("bootout gui", Result(3, "", "no such process")).on("bootstrap gui", Result(0, "", ""), Result(5, "", "Bootstrap failed"))
    done = invoke(rt, ["--format", "json", "daemon", "install"])
    assert done.exit_code == 0, done.stderr
    doc = json.loads(done.stdout)
    assert doc["loaded"] and (tmp_path / "Library" / "LaunchAgents" / "sm.daemon.plist").exists()
    assert "installed" in "\n".join(doc["lines"])
    import plistlib
    env = plistlib.loads((tmp_path / "Library" / "LaunchAgents" / "sm.daemon.plist").read_bytes())["EnvironmentVariables"]
    assert env["HOME"] == str(tmp_path) and env["PATH"].split(":")[:2] == [f"{tmp_path}/.local/bin", "/opt/homebrew/bin"]
    refused = invoke(rt, ["daemon", "install"])
    assert refused.exit_code == 1 and "Bootstrap failed" in refused.stderr


def test_the_release_test_mac_follows_releases_while_another_mac_drives(rt, gh, hosts, monkeypatch):
    from steuermaschine_heinzel.native import release_ci

    hosts.write_text(HOSTS.replace('roles = ["runner-ci"]', 'roles = ["runner-ci", "release-test"]'))
    followed = []
    monkeypatch.setattr(release_ci, "follow", lambda dry_run, ios=True: followed.append((socket.gethostname(), ios)) or release_ci.Follow(lines=["followed"]))
    rt.settings.of("heinzel")["daemon_loops"] = ["train"]
    gh.on("pull --ff-only", "")
    tick = json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)  # this Mac: build-b, not the driver
    assert (tick["drives"], tick["loops"]) == (False, {"train": 0}) and "  followed" in tick["lines"]
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-A")  # the driver is not the release-test Mac
    out = json.loads(invoke(rt, ["--format", "json", "daemon", "train"]).stdout)
    assert out["lines"] == [f"the release follower runs on build-b (role release-test in {hosts}); not on build-a"]
    assert json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)["loops"] == {}
    assert followed == [("Build-B.local", False)]  # the release-test Mac proves live; the iOS uploads stay the driver's
