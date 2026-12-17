"""`sm work` keeps this Mac's tracker copy in step with the Dolt remote (tasks_lib/sync.py).

The first half drives the sync with scripted bd answers. The second half runs the real bd and dolt on two copies with a
local file:// Dolt remote in a temp directory; it is skipped where bd or dolt is not installed."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from coord_kit import app_runtime, ok
from test_native_coord_tasks import FULL

from steuermaschine.defaults import Subprocess
from steuermaschine.engine import Refuse, Wait
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeClock, FakeCommands, MemoryStore, invoke
from steuermaschine_heinzel.native.tasks_lib import sync

NOW = 1_800_000_000.0


def fail(text: str, rc: int = 1) -> Result:
    return Result(rc, "", text)


def world(pull=None, push=None, remotes: str = "origin\tfile:///remote\n") -> FakeCommands:
    c = FakeCommands()
    c.on(["bd"], ok("updated heinzel-management-abc\n"))
    c.on(["bd", "create"], ok("heinzel-management-xy9\n"))
    c.on(["bd", "close"], ok("closed heinzel-management-abc\n"))
    c.on(["bd", "show"], lambda argv: ok([{"id": argv[2]}]) if "--json" in argv else ok("heinzel-management-abc\n"))
    c.on(["bd", "list"], ok([]))
    c.on(["bd", "ready"], ok([]))
    c.on(["bd", "dolt", "remote", "list"], ok(remotes))
    c.on(["bd", "dolt", "pull"], pull or ok("Pulled\n"))
    c.on(["bd", "dolt", "push"], push or ok("Pushed\n"))
    c.on(["bd", "kv", "list"], ok({}))
    return c


def verbs(c: FakeCommands) -> list[str]:
    """The bd calls as `pull`, `push`, `kv`, `remote` or the bd verb (create, update, show, ...)."""
    out = []
    for call in c.calls:
        if call[:2] == ["bd", "dolt"]:
            out.append(call[2])
        elif call[:2] == ["bd", "kv"]:
            out.append("kv " + call[2])
        else:
            out.append(call[1])
    return out


def sequence(*answers: Result):
    """A bd answer that changes per call: the answers in order, the last one repeated."""
    left = list(answers)

    def answer(argv: list[str]) -> Result:
        return left.pop(0) if len(left) > 1 else left[0]

    return answer


def test_a_write_pulls_first_and_stamps_and_pushes_after(tmp_path):
    c = world()
    done = invoke(app_runtime(tmp_path, c), ["work", "note", "abc", "found the cause"])
    assert done.exit_code == 0, done.stderr
    seen = verbs(c)
    assert seen[:2] == ["remote", "pull"] and seen[-3:] == ["kv set", "commit", "push"]
    assert seen.index("pull") < seen.index("update") < seen.index("push")
    stamp = next(call for call in c.calls if call[:3] == ["bd", "kv", "set"])
    assert stamp[3].startswith(sync.KV_PREFIX) and stamp[4].endswith("Z")
    assert not any("--strategy" in call or "--force" in call for call in c.calls)


def test_every_work_write_is_synced(tmp_path):
    for args in (["add", "Logo is cut off on phones", *FULL, "--via", "work", "--source", "#1"], ["done", "abc", "verified live"],
                 ["tasks", "claim", "abc", "builder"], ["tasks", "pr", "abc", "12", "closed"], ["tasks", "due-set", "abc", "10:30"]):
        c = world()
        done = invoke(app_runtime(tmp_path / args[0], c), ["work", *args])
        assert done.exit_code == 0, (args, done.stderr)
        assert verbs(c)[1] == "pull" and verbs(c)[-1] == "push", args


def test_a_dry_run_neither_pulls_nor_pushes(tmp_path):
    c = world()
    invoke(app_runtime(tmp_path, c), ["work", "add", "Logo is cut off on phones", *FULL, "--via", "work", "--source", "#1", "--dry-run"])
    assert not {"pull", "push"} & set(verbs(c))


def test_a_conflict_stops_before_any_write_and_names_the_command(tmp_path):
    c = world(pull=fail("error: merge conflict in issues: 2 rows; pull aborted"))
    done = invoke(app_runtime(tmp_path, c), ["work", "note", "abc", "x"])
    assert done.exit_code == 1
    assert "tracker sync stopped" in done.stderr and "nothing was written" in done.stderr
    assert "bd dolt pull --remote origin" in done.stderr and "--strategy ours" in done.stderr
    assert "update" not in verbs(c) and "push" not in verbs(c)
    assert verbs(c).count("pull") == 1  # a conflict is never retried


def test_a_conflict_shows_as_an_alarm_in_the_sync_view(tmp_path):
    rt = app_runtime(tmp_path, world(pull=fail("CONFLICT (content): issues")))
    invoke(rt, ["work", "note", "abc", "x"])
    from steuermaschine.native import NativeRuntime

    view = sync.TrackerSync.of(NativeRuntime(rt.providers, rt.settings, rt.project)).view()
    assert view.alarm and view.conflict and any(line.startswith("ALARM    tracker conflict") for line in view.lines())


def test_offline_the_write_lands_locally_is_queued_and_a_later_read_pushes_it(tmp_path):
    down = fail("fatal: could not resolve host")
    c = world(pull=down, push=down)
    rt = app_runtime(tmp_path, c)
    done = invoke(rt, ["work", "note", "abc", "x"])
    assert done.exit_code == 0 and "update" in verbs(c)
    assert verbs(c).count("pull") == 3 and "push" not in verbs(c)  # bounded retries, no push without a pull
    assert "1 write(s)" in done.stderr and "sm work sync" in done.stderr
    state = sync.SyncState.model_validate(rt.providers.store.load(sync.STATE_KIND, sync.STATE_KEY))
    assert state.queued == 1 and state.error.startswith("pull:")
    c.on(["bd", "dolt", "pull"], ok("Pulled\n"))
    c.on(["bd", "dolt", "push"], ok("Pushed\n"))
    c.calls.clear()
    assert invoke(rt, ["work", "show", "abc"]).exit_code == 0
    assert [v for v in verbs(c) if v in ("pull", "kv set", "commit", "push")] == ["pull", "kv set", "commit", "push"]
    assert sync.SyncState.model_validate(rt.providers.store.load(sync.STATE_KIND, sync.STATE_KEY)).queued == 0


def test_reads_pull_at_most_every_n_minutes(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c, coord_tracker_sync_read_minutes=5)
    for _ in range(3):
        assert invoke(rt, ["work", "list", "all"]).exit_code == 0
    assert verbs(c).count("pull") == 1 and "push" not in verbs(c)
    rt.providers.clock.t += 301
    invoke(rt, ["work", "list", "all"])
    assert verbs(c).count("pull") == 2


def test_a_read_with_a_conflict_still_reads_this_macs_copy_and_says_so(tmp_path):
    c = world(pull=fail("merge conflict"))
    done = invoke(app_runtime(tmp_path, c), ["work", "list", "all"])
    assert done.exit_code == 0 and "CONFLICT" in done.stderr and "bd dolt pull --remote origin" in done.stderr


def test_a_push_behind_the_remote_pulls_again_and_retries(tmp_path):
    c = world(push=sequence(fail("rejected: non-fast-forward"), ok("Pushed")))
    assert invoke(app_runtime(tmp_path, c), ["work", "note", "abc", "x"]).exit_code == 0
    assert [v for v in verbs(c) if v in ("pull", "push")] == ["pull", "push", "pull", "push"]


def test_no_remote_or_switched_off_means_no_sync(tmp_path):
    c = world(remotes="")
    assert invoke(app_runtime(tmp_path, c), ["work", "note", "abc", "x"]).exit_code == 0
    assert not {"pull", "push"} & set(verbs(c))
    c = world()
    assert invoke(app_runtime(tmp_path / "off", c, coord_tracker_sync=False), ["work", "note", "abc", "x"]).exit_code == 0
    assert not {"remote", "pull", "push"} & set(verbs(c))


def test_a_held_lock_waits_then_exits_75(tmp_path):
    store, clock = MemoryStore(), FakeClock(NOW)
    store.held.add(sync.LOCK_NAME)
    s = sync.TrackerSync(world(), clock, tmp_path, {}, store, mac="pro")
    with pytest.raises(Wait), s.write():
        pass
    assert clock.slept and sum(clock.slept) >= sync.LOCK_WAIT_SECONDS


def test_the_sync_command_pulls_stamps_and_pushes_or_refuses(tmp_path):
    c = world()
    done = invoke(app_runtime(tmp_path, c), ["work", "sync"])
    assert done.exit_code == 0 and done.stdout.startswith("tracker synced: ")
    assert verbs(c) == ["remote", "pull", "kv set", "commit", "push"]
    assert invoke(app_runtime(tmp_path / "c", world(pull=fail("conflict"))), ["work", "sync"]).exit_code == 1
    assert invoke(app_runtime(tmp_path / "d", world(pull=fail("network down"))), ["work", "sync"]).exit_code == 1
    assert invoke(app_runtime(tmp_path / "p", world(push=fail("network down"))), ["work", "sync"]).exit_code == 1
    assert "sync is off" in invoke(app_runtime(tmp_path / "n", world(remotes="")), ["work", "sync"]).stderr


def test_the_view_shows_each_macs_age_and_alarms_past_the_limit():
    c = world()
    c.on(["bd", "kv", "list"], ok({"sm.sync.pro": "2027-01-15T08:00:00Z", "sm.sync.mini": "2027-01-15T07:00:00Z", "other": "x"}))
    clock = FakeClock(1_800_000_000.0)  # 2027-01-15T08:00:00Z
    store = MemoryStore()
    store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=clock.t - 60).model_dump())
    view = sync.TrackerSync(c, clock, "/t", {}, store, mac="pro").view()
    assert [(m.mac, m.age_minutes, m.alarm) for m in view.macs] == [("mini", 60, True), ("pro", 0, False)]
    assert view.alarm and view.lines()[0].startswith("ALARM    tracker sync per Mac: mini 60m (over 30m), pro 0m")
    c.on(["bd", "kv", "list"], ok([{"key": "sm.sync.pro", "value": "2027-01-15T08:00:00Z"}]))
    calm = sync.TrackerSync(c, clock, "/t", {}, store, mac="pro").view()
    assert not calm.alarm and calm.lines() == ["TRACKER  tracker sync per Mac: pro 0m; pro pulled 1m ago"]
    store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=clock.t - 60, queued=2, queued_since=clock.t - 45 * 60).model_dump())
    queued = sync.TrackerSync(c, clock, "/t", {}, store, mac="pro").view()
    assert queued.alarm and "ALARM    tracker: 2 write(s) on pro not on the remote for 45m" in queued.lines()


def test_status_shows_the_tracker_sync_after_this_mac(tmp_path):
    from steuermaschine_heinzel.native import status

    rt = app_runtime(tmp_path, world())
    from steuermaschine.native import _CURRENT, NativeRuntime

    token = _CURRENT.set(NativeRuntime(rt.providers, rt.settings, rt.project))
    try:
        lines = status.tracker_sync()
    finally:
        _CURRENT.reset(token)
    assert lines[0].startswith("ALARM    tracker sync per Mac: no Mac has synced yet; ")  # never pulled: an alarm
    rendered = status.Status(tracker=["TRACKER  x"]).render()
    assert rendered[:2] == ["TRACKER  x", ""]


# --------------------------------------------------------------------------- real bd and dolt, local file:// remote

needs_bd = pytest.mark.skipif(not (shutil.which("bd") and shutil.which("dolt")), reason="bd and dolt are not installed")


def bd(cwd: Path, *args: str) -> str:
    done = subprocess.run(["bd", *args], cwd=cwd, env=bd_env(cwd), capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, (args, done.stdout, done.stderr)
    return done.stdout


def bd_env(cwd: Path) -> dict[str, str]:
    import os

    return {**os.environ, "BEADS_DIR": str(cwd / ".beads"), "BD_NO_REMOTE_ADOPT": "1", "BEADS_ACTOR": "test"}


@pytest.fixture
def two_macs(tmp_path):
    remote, a, b = tmp_path / "remote", tmp_path / "a", tmp_path / "b"
    for d in (remote, a, b):
        d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=a, check=True)
    bd(a, "init", "--non-interactive", "--prefix", "tt", "-q")
    bd(a, "dolt", "remote", "add", "origin", f"file://{remote}")
    first = json.loads(bd(a, "create", "The first bead of the test", "--json"))["id"]
    bd(a, "dolt", "push")
    subprocess.run(["git", "init", "-q"], cwd=b, check=True)
    bd(b, "init", "--non-interactive", "--prefix", "tt", "--remote", f"file://{remote}", "-q")
    return a, b, first


def real(cwd: Path, mac: str, store: MemoryStore | None = None) -> sync.TrackerSync:
    return sync.TrackerSync(Subprocess(), FakeClock(NOW), cwd, bd_env(cwd), store or MemoryStore(), mac=mac, backoff=0.0)


@needs_bd
def test_real_a_write_on_one_mac_reaches_the_other_and_both_stamps_are_shared(two_macs):
    a, b, first = two_macs
    pro, mini = real(a, "pro"), real(b, "mini")
    assert pro.enabled() and mini.enabled()
    with pro.write():
        bd(a, "update", first, "--append-notes", "from pro")
    mini.sync()
    shown = json.loads(bd(b, "show", first, "--json"))
    assert "from pro" in str(shown)
    pro.sync()
    assert {m.mac for m in pro.view().macs} == {"pro", "mini"}


@needs_bd
def test_real_a_conflict_stops_and_keeps_both_sides(two_macs):
    a, b, first = two_macs
    pro, mini = real(a, "pro"), real(b, "mini")
    mini.sync()
    with pro.write():
        bd(a, "update", first, "--title", "The title as the Pro wrote it")
    bd(b, "update", first, "--title", "The title as the Mini wrote it")  # written outside sm: not pushed
    with pytest.raises(Refuse) as stopped, mini.write():
        pytest.fail("the write ran past a conflict")
    assert "tracker sync stopped" in stopped.value.message and f"1 bead(s) changed on both sides: {first}" in stopped.value.message
    assert stopped.value.next_cmd.endswith("dolt diff main origin/main issues")
    assert "Mini wrote it" in bd(b, "show", first, "--json")  # the Mini's side is still there
    pro_side = real(a, "pro")
    pro_side.sync()
    assert "Pro wrote it" in bd(a, "show", first, "--json")  # and the remote kept the Pro's


@needs_bd
def test_real_edits_of_different_beads_on_both_macs_merge_without_a_stop(two_macs):
    a, b, first = two_macs
    pro, mini = real(a, "pro"), real(b, "mini")
    mini.sync()
    second = json.loads(bd(b, "create", "A second bead filed on the Mini", "--json"))["id"]
    with pro.write():
        bd(a, "update", first, "--append-notes", "pro note")
    with mini.write():
        bd(b, "update", second, "--append-notes", "mini note")
    pro.sync()
    listed = bd(a, "list", "--json", "--limit", "0")
    assert second in listed and "pro note" in bd(a, "show", first, "--json")


def test_a_bead_changed_on_both_sides_stops_before_bd_pulls(tmp_path):
    db = tmp_path / ".beads" / "embeddeddolt" / "tt"
    (db / ".dolt").mkdir(parents=True)
    (tmp_path / ".beads" / "metadata.json").write_text(json.dumps({"dolt_database": "tt"}))
    c = world()
    c.on(["dolt", "fetch"], ok(""))
    c.on(["dolt", "sql"], lambda argv: ok({"rows": [{"base": "b1", "theirs": "t1"}]}) if "dolt_merge_base" in argv[-1] else ok({"rows": [{"id": "tt-abc"}]}))
    s = sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini")
    with pytest.raises(Refuse) as stopped, s.write():
        pytest.fail("wrote past a conflict")
    assert "1 bead(s) changed on both sides: tt-abc" in stopped.value.message and stopped.value.next_cmd == f"cd {db} && dolt diff main origin/main issues"
    assert not any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls)
    query = next(call[-1] for call in c.calls if call[:2] == ["dolt", "sql"] and "dolt_diff" in call[-1])
    assert "'WORKING'" in query and "o.to_title <=> t.to_title" in query and "row_lock" not in query
    c.on(["dolt", "sql"], lambda argv: ok({"rows": [{"base": "t1", "theirs": "t1"}]}))  # the remote has nothing new
    with s.write():
        pass
    assert any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls)
    c.on(["dolt", "sql"], lambda argv: Result(1, "", "boom"))
    with pytest.raises(Refuse, match="cannot compare"), s.write():
        pass
    c.on(["dolt", "fetch"], Result(1, "", "could not resolve host"))
    c.calls.clear()
    with s.write():
        pass  # offline: the write goes to this copy only
    assert [call[:2] for call in c.calls].count(["dolt", "fetch"]) == 3 and not any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls)
