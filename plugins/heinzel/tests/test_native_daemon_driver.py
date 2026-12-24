"""One driver at a time (`driver` in config/hosts.toml) and `sm daemon tick` / `sm daemon install`.

The hosts file and machine names are fictional; every process goes through the scripted runner."""

import json
import socket
from datetime import UTC, datetime

import pytest
import test_native_queue_commands as queue_tests

from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import daemon, driver, queue
from steuermaschine_heinzel.native.tasks_lib import sync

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


def bead(i, at="2026-12-20T10:00:00Z"):
    return {"id": i, "updated_at": at}


KNOWN = {"h": "c" * 32, "at": "2026-12-20 10:00:00"}  # a commit that both have


def tracker_fake(gh, mine, theirs_before, theirs_after=None, rsync=Result(0, "", ""), own=[]):  # noqa: B006 - only read
    """bd on the driver, ssh to the follower (first list, then the list after the copy; OWN: its writes that are not sent), rsync."""
    seen = [theirs_before, theirs_after if theirs_after is not None else theirs_before]
    gh.on("dolt remote list", "origin\tfile:///remote\n").on("dolt pull", "").on("dolt push", "").on("dolt commit", "").on("kv set", "").on("kv list", "{}")
    gh.on("--exclude", rsync).on("fetch origin", "")
    heads = [{"ours": "a" * 32, "theirs": "b" * 32, "base": "b" * 32}]
    gh.on("sql -r json", lambda argv: json.dumps({"rows": heads if "hashof" in argv[-1] else [{"n": 1}] if "count(*)" in argv[-1] else [*own, KNOWN] if argv[0] == "ssh" else [KNOWN]}))
    gh.on("export", "".join(json.dumps(row) + "\n" for row in mine)).on("ready --json", "[]")

    def listing(argv):
        return json.dumps(mine if argv[0] == "bd" else seen.pop(0) if len(seen) > 1 else seen[0])

    gh.on("list --all --json --limit 0", listing)
    return gh


@pytest.fixture
def driver_with_follower(rt, gh, hosts, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-A.local")
    rt.settings.of("heinzel")["daemon_tracker_followers"] = ["build-b.example"]
    gh.on("pull --ff-only", "")
    (rt.records / ".beads" / "embeddeddolt" / "tt" / ".dolt").mkdir(parents=True, exist_ok=True)
    (rt.records / ".beads" / "metadata.json").write_text(json.dumps({"dolt_database": "tt"}))
    rt.providers.clock.t = datetime(2026, 12, 22, tzinfo=UTC).timestamp()
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(queued=1, queued_since=rt.providers.clock.t - 60).model_dump())  # a write waits
    return gh


def tick(rt):
    return json.loads(invoke(rt, ["--format", "json", "daemon", "tick"]).stdout)


def test_the_driver_pushes_and_copies_its_tracker_to_a_follower_that_holds_nothing_new(rt, driver_with_follower):
    gh = tracker_fake(driver_with_follower, [bead("a"), bead("b"), bead("c")], [bead("a")], [bead("a"), bead("b"), bead("c")])
    doc = tick(rt)
    assert doc["tracker"] == {"push": "ok", "build-b.example": "copied"}, doc["lines"]
    assert "tracker mirror: build-b.example copied from the driver (1 -> 3 beads)" in doc["lines"]
    rsync = next(c for c in gh.calls if c[0] == "rsync")
    assert "--exclude=*.lock" in rsync and "--exclude=daemon.*" in rsync and "--delete" not in rsync
    assert rsync[-1].startswith("build-b.example:") and rsync[-1].endswith("/.beads/") and rsync[-2].endswith("/.beads/")
    pushes = [c for c in gh.calls if c[:3] == ["bd", "dolt", "push"]]
    assert pushes == [["bd", "dolt", "push", "--remote", "origin", "--no-adopt"]]  # by the sync alone: the mirror has no push of its own


def test_a_follower_in_step_is_left_alone_and_the_tick_says_nothing(rt, driver_with_follower):
    gh = tracker_fake(driver_with_follower, [bead("a"), bead("b")], [bead("b"), bead("a")])
    doc = tick(rt)
    assert doc["tracker"] == {"push": "ok", "build-b.example": "ok"} and not [x for x in doc["lines"] if "tracker" in x]
    assert not any(c[0] == "rsync" for c in gh.calls)


def test_a_follower_with_a_bead_the_driver_lacks_or_a_newer_edit_is_an_alarm_and_nothing_is_copied(rt, driver_with_follower):
    for theirs in ([bead("a"), bead("z")], [bead("a", "2026-12-21T09:00:00Z")]):
        gh = tracker_fake(driver_with_follower, [bead("a")], theirs)
        doc = tick(rt)
        assert doc["tracker"]["build-b.example"] == "alarm"
        assert any(x.startswith("ALARM    tracker mirror: build-b.example holds 1 bead(s) the driver lacks or has older") for x in doc["lines"])
        assert not any(c[0] == "rsync" for c in gh.calls)
        gh.calls.clear()
    logged = "".join(f.read_text() for f in (rt.records / "research" / "log").glob("*.md"))
    assert logged.count("tracker mirror: build-b.example holds 1 bead(s)") == 2  # a new alarm text is one note; the same text is not noted again


def test_what_a_follower_wrote_just_now_is_on_its_way_and_no_alarm(rt, driver_with_follower):
    """A write waits up to ten minutes for the follower's push and five for the driver's pull. Nothing is copied over it meanwhile."""
    just_now = datetime.fromtimestamp(rt.providers.clock.t - 900, UTC).isoformat()
    gh = tracker_fake(driver_with_follower, [bead("a")], [bead("a"), bead("z", just_now)])
    doc = tick(rt)
    assert doc["tracker"]["build-b.example"] == "waiting" and not any("mirror" in x for x in doc["lines"]) and not any(c[0] == "rsync" for c in gh.calls)
    rt.providers.clock.t += 1000
    assert tick(rt)["tracker"]["build-b.example"] == "alarm"


@pytest.mark.parametrize("answer", [Result(1, "", "locked"), "", "{}", "no json"])
def test_a_follower_that_does_not_say_what_it_has_written_is_an_alarm_and_keeps_its_tracker(rt, driver_with_follower, answer):
    gh = tracker_fake(driver_with_follower, [bead("a"), bead("b")], [bead("a")])
    gh.on("dolt sql -r json -q '", answer)  # as ssh gets it
    doc = tick(rt)
    assert doc["tracker"]["build-b.example"] == "alarm" and any("did not say what it has written; nothing was copied" in x for x in doc["lines"])
    assert not any(c[0] == "rsync" for c in gh.calls)


def test_a_follower_s_own_commit_waits_half_an_hour_then_is_an_alarm_and_a_change_without_a_commit_is_one_at_once(rt, driver_with_follower):
    now = rt.providers.clock.t
    for own, state in (({"h": "d" * 32, "at": f"{datetime.fromtimestamp(now - 900, UTC):%Y-%m-%d %H:%M:%S.123}"}, "waiting"),
                       ({"h": "d" * 32, "at": f"{datetime.fromtimestamp(now - 1900, UTC):%Y-%m-%d %H:%M:%S}"}, "alarm"), ({"h": "config", "at": ""}, "alarm")):
        gh = tracker_fake(driver_with_follower, [bead("a"), bead("b")], [bead("a")], own=[own])
        doc = tick(rt)
        assert doc["tracker"]["build-b.example"] == state and any("nothing was copied over them" in x for x in doc["lines"]) and not any(c[0] == "rsync" for c in gh.calls)


def test_a_count_mismatch_after_the_copy_and_an_unreachable_follower_are_alarms(rt, driver_with_follower):
    tracker_fake(driver_with_follower, [bead("a"), bead("b")], [bead("a")], [bead("a")])
    doc = tick(rt)
    assert doc["tracker"]["build-b.example"] == "alarm" and any("has 1 beads after the copy, the driver 2" in x for x in doc["lines"])
    driver_with_follower.on("list --all --json --limit 0", lambda argv: json.dumps([bead("a")]) if argv[0] == "bd" else Result(255, "", "ssh: no route"))
    assert any("did not answer `bd list` over ssh" in x for x in tick(rt)["lines"])
    tracker_fake(driver_with_follower, [bead("a")], [], rsync=Result(23, "", "rsync: permission denied"))
    assert any("the copy to build-b.example failed: rsync: permission denied" in x for x in tick(rt)["lines"])


def test_an_unreadable_driver_list_is_an_alarm_and_copies_nothing(rt, driver_with_follower):
    gh = tracker_fake(driver_with_follower, [bead("a")], [])
    gh.on("list --all --json --limit 0", lambda argv: "not json" if argv[0] == "bd" else "[]")
    doc = tick(rt)
    assert doc["tracker"] == {"push": "ok", "driver": "alarm"} and not any(c[0] == "rsync" for c in gh.calls)


def test_a_push_that_fails_three_times_is_the_ticks_alarm_until_one_goes_through(rt, driver_with_follower):
    gh = tracker_fake(driver_with_follower, [bead("a")], [bead("a")])
    gh.on("dolt push", Result(1, "", "remote: error: GH007: Your push would publish a private email address.\nhint: ensure non-interactive auth is configured for GCM"))
    found = []
    for _ in range(3):
        found.append(tick(rt))
        rt.providers.clock.t += 1801
    assert [doc["tracker"]["push"] for doc in found] == ["ok", "ok", "alarm"]
    assert any(line.startswith("ALARM    The tracker has not reached GitHub yet: GitHub refuses the private email address.") for line in found[-1]["lines"])
    gh.on("dolt push", "Push complete.")
    assert tick(rt)["tracker"]["push"] == "ok"


def test_the_mirror_is_off_without_followers_and_never_runs_off_the_driver(rt, gh, hosts):
    gh.on("pull --ff-only", "")
    rt.settings.of("heinzel")["daemon_tracker_followers"] = ["build-a.example"]
    assert tick(rt)["tracker"] == {} and not any(c[:2] == ["bd", "dolt"] for c in gh.calls)  # build-b does not drive


def test_the_follower_directory_is_the_same_place_below_home():
    from pathlib import Path

    from steuermaschine_heinzel.native.tasks_lib import mirror

    assert mirror.remote_dir(Path.home() / "Code" / "x") == "$HOME/Code/x"
    assert mirror.remote_dir(Path("/srv/x y")) == "'/srv/x y'"
    assert mirror.rows_of('{"issues": [{"id": "a"}]}') == {"a": ""} and mirror.rows_of("x") is None and mirror.rows_of("3") is None
    assert not mirror.later("garbage", "2026-12-20T10:00:00Z")
