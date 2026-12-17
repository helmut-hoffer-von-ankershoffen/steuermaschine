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
    shown = invoke(rt, ["work", "show", "abc"])  # within the read interval of the failed attempt: no pull, the queue is said
    assert shown.exit_code == 0 and "pull" not in verbs(c) and "1 write(s)" in shown.stderr
    rt.providers.clock.t += 301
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
    assert "tracker sync stopped" in stopped.value.message and f"1 row(s) changed on both sides: issues {first}" in stopped.value.message
    assert stopped.value.next_cmd.endswith("dolt diff main origin/main")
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


def embedded(tmp_path: Path) -> Path:
    db = tmp_path / ".beads" / "embeddeddolt" / "tt"
    (db / ".dolt").mkdir(parents=True)
    (tmp_path / ".beads" / "metadata.json").write_text(json.dumps({"dolt_database": "tt"}))
    return db


H = {k: (k[0] * 32) for k in ("ours", "theirs", "base")}  # three distinct well-formed commit hashes ("ooo...", "ttt...", "bbb...")


def dolt_world(heads=None, conflicts=(), after=None, tables=("issues",)) -> FakeCommands:
    """bd plus a scripted dolt: heads before the pull, the rows both sides changed, the heads after the pull."""
    c = world()
    seen = {"pulled": False}

    def pull(argv):
        seen["pulled"] = True
        return ok("Pulled")

    def sql(argv):
        q = argv[-1]
        if "hashof('main')" in q:
            return ok({"rows": [(after if seen["pulled"] and after else heads or H)]})
        if "dolt_status" in q:
            return ok({"rows": []})
        if "dolt_diff_summary" in q:
            return ok({"rows": [{"t": t} for t in tables]})
        if "information_schema" in q:
            return ok({"rows": [{"c": "id", "pk": 1}, {"c": "title", "pk": 0}, {"c": "row_lock", "pk": 0}]})
        if "dolt_log" in q:
            return ok({"rows": [{"n": 0}]})
        return ok({"rows": [{"k": k} for k in conflicts]})

    c.on(["bd", "dolt", "pull"], pull)
    c.on(["dolt", "fetch"], ok(""))
    c.on(["dolt", "reset"], ok(""))
    c.on(["dolt", "sql"], sql)
    return c


def test_a_row_changed_on_both_sides_stops_before_bd_pulls(tmp_path):
    db = embedded(tmp_path)
    c = dolt_world(conflicts=["tt-abc"])
    s = sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini")
    with pytest.raises(Refuse) as stopped, s.write():
        pytest.fail("wrote past a conflict")
    assert "1 row(s) changed on both sides: issues tt-abc" in stopped.value.message and stopped.value.next_cmd == f"cd {db} && dolt diff main origin/main"
    assert not any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls)
    query = next(call[-1] for call in c.calls if call[:2] == ["dolt", "sql"] and "join dolt_diff" in call[-1])
    assert f"dolt_diff('{H['base']}', '{H['ours']}', 'issues')" in query and f"dolt_diff('{H['base']}', '{H['theirs']}', 'issues')" in query
    assert "o.`to_title` <=> t.`to_title`" in query and "row_lock" not in query  # bookkeeping is not content


def test_every_table_both_sides_changed_is_checked_not_only_issues(tmp_path):
    embedded(tmp_path)
    c = dolt_world(conflicts=["7"], tables=("comments", "labels", "issues", "config"))
    s = sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini")
    with pytest.raises(Refuse, match=r"4 row\(s\) changed on both sides: comments 7, config 7, issues 7, labels 7"), s.write():
        pass
    checked = [call[-1] for call in c.calls if call[:2] == ["dolt", "sql"] and "join dolt_diff" in call[-1]]
    assert len(checked) == 4 and any("'comments')" in q for q in checked) and any("'labels')" in q for q in checked)


def test_nothing_new_on_the_remote_or_no_overlap_pulls(tmp_path):
    embedded(tmp_path)
    same = {"ours": H["ours"], "theirs": H["base"], "base": H["base"]}
    c = dolt_world(heads=same)
    with sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini").write():
        pass
    assert any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls) and not any("join dolt_diff" in call[-1] for call in c.calls)
    c = dolt_world()  # the remote has new commits, but no row changed on both sides
    with sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini").write():
        pass
    assert any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls)


def test_unreadable_heads_or_diffs_stop_unknown_is_not_clean(tmp_path):
    embedded(tmp_path)
    c = dolt_world()
    c.on(["dolt", "sql"], Result(1, "", "boom"))
    with pytest.raises(Refuse, match="cannot compare"), sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").write():
        pass
    c = dolt_world(tables=("bad table;",))
    with pytest.raises(Refuse, match="cannot compare"), sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").write():
        pass


def test_uncommitted_bd_writes_are_committed_before_the_check(tmp_path):
    embedded(tmp_path)
    c = dolt_world()
    inner = c.rules[-1][1]
    c.on(["dolt", "sql"], lambda argv: ok({"rows": [{"table_name": "config"}]}) if "dolt_status" in argv[-1] else inner(argv))
    with sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").write():
        pass
    seen = [call[:3] for call in c.calls]
    assert seen.index(["bd", "dolt", "commit"]) < seen.index(["bd", "dolt", "pull"])


def test_a_remote_that_moved_during_the_pull_is_checked_and_a_conflict_undoes_the_pull(tmp_path):
    embedded(tmp_path)
    moved = {"ours": "m" * 32, "theirs": "n" * 32, "base": H["base"]}
    c = dolt_world(after=moved)  # no conflict before the pull; after it, the new remote commits clash
    calls = {"n": 0}
    inner = c.rules[-1][1]

    def sql(argv):
        if "join dolt_diff" in argv[-1]:
            calls["n"] += 1
            return ok({"rows": [] if calls["n"] == 1 else [{"k": "tt-abc"}]})
        return inner(argv)

    c.on(["dolt", "sql"], sql)
    s = sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m")
    with pytest.raises(Refuse, match="the remote moved during the pull; the pull was undone"), s.write():
        pass
    assert ["dolt", "reset", "--hard", H["ours"]] in c.calls
    late = [call[-1] for call in c.calls if "join dolt_diff" in call[-1]][1]
    assert f"dolt_diff('{H['theirs']}', '{'n' * 32}', 'issues')" in late  # only what the remote added after the check
    c2 = dolt_world(after={"ours": "m" * 32, "theirs": H["theirs"], "base": H["base"]})  # the remote did not move: no second check
    with sync.TrackerSync(c2, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").write():
        pass
    assert len([call for call in c2.calls if "join dolt_diff" in call[-1]]) == 1 and not any(call[:2] == ["dolt", "reset"] for call in c2.calls)


def test_offline_reads_make_one_quick_attempt_and_back_off(tmp_path):
    embedded(tmp_path)
    c = dolt_world()
    c.on(["dolt", "fetch"], Result(1, "", "could not resolve host"))
    rt = app_runtime(tmp_path, c, coord_tracker_dir=tmp_path, coord_tracker_sync_read_minutes=5)
    for _ in range(3):
        done = invoke(rt, ["work", "list", "all"])
        assert done.exit_code == 0 and "as of its last pull" in done.stderr
    fetches = [call for call in c.calls if call[:2] == ["dolt", "fetch"]]
    assert len(fetches) == 1 and not rt.providers.clock.slept  # one attempt, no backoff sleep, then no retry within 5 minutes
    rt.providers.clock.t += 301
    invoke(rt, ["work", "list", "all"])
    assert len([call for call in c.calls if call[:2] == ["dolt", "fetch"]]) == 2


def test_a_read_never_waits_for_the_lock(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    rt.providers.store.held.add(sync.LOCK_NAME)
    done = invoke(rt, ["work", "list", "all"])
    assert done.exit_code == 0 and "another sm command is syncing" in done.stderr
    assert "pull" not in verbs(c) and not rt.providers.clock.slept


def test_the_queue_count_is_saved_before_the_writes(tmp_path):
    store = MemoryStore()
    s = sync.TrackerSync(world(), FakeClock(NOW), tmp_path, {}, store, mac="m")
    with pytest.raises(KeyboardInterrupt), s.write():
        assert sync.SyncState.model_validate(store.load(sync.STATE_KIND, sync.STATE_KEY)).queued == 1  # saved before the command writes
        raise KeyboardInterrupt


def test_commits_the_remote_lacks_count_as_queued_even_without_a_saved_count(tmp_path):
    embedded(tmp_path)
    c = dolt_world()
    inner = c.rules[-1][1]
    c.on(["dolt", "sql"], lambda argv: ok({"rows": [{"n": 2}]}) if "dolt_log" in argv[-1] else inner(argv))
    store = MemoryStore()
    store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=NOW - 60).model_dump())
    view = sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, store, mac="pro").view()
    assert view.queued == 2
    c.calls.clear()
    sync.TrackerSync(c, FakeClock(NOW + 600), tmp_path, {}, store, mac="pro").fresh()  # a read pushes them
    assert any(call[:3] == ["bd", "dolt", "push"] for call in c.calls)


def test_stamp_lint_fix_and_backfill_apply_are_synced_their_dry_runs_are_not(tmp_path):
    from steuermaschine_heinzel.native import coord, tasks_schema

    for fn in (coord.beads_stamp, coord.beads_stamp_released, tasks_schema.beads_lint, tasks_schema.beads_backfill):
        assert fn.__wrapped__ is not None  # wrapped by the sync session
    c = world()
    invoke(app_runtime(tmp_path, c), ["work", "lint", "--fix"])
    assert "pull" in verbs(c) and "push" in verbs(c)
    for args in (["work", "lint"], ["work", "backfill"], ["work", "stamp-released", "--dry-run"]):
        c = world()
        invoke(app_runtime(tmp_path / args[1], c), args)
        assert "pull" not in verbs(c), args
    c = world()
    invoke(app_runtime(tmp_path / "bf", c), ["work", "backfill", "--apply"])
    assert "pull" in verbs(c)
    c = world()
    invoke(app_runtime(tmp_path / "st", c), ["work", "stamp-released"])
    assert "pull" in verbs(c)


@needs_bd
def test_real_the_same_edit_on_both_macs_does_not_stop(two_macs):
    a, b, first = two_macs
    pro, mini = real(a, "pro"), real(b, "mini")
    mini.sync()
    with pro.write():
        bd(a, "update", first, "--title", "The same title on both Macs")
    bd(b, "update", first, "--title", "The same title on both Macs")
    mini.sync()  # no Refuse: only bookkeeping differs
    assert "The same title on both Macs" in bd(b, "show", first, "--json")


@needs_bd
def test_real_offline_a_write_is_queued_and_pushed_when_the_remote_is_back(two_macs, tmp_path):
    a, b, first = two_macs
    remote, away = tmp_path / "remote", tmp_path / "remote-away"
    store = MemoryStore()
    pro = real(a, "pro", store)
    remote.rename(away)
    with pro.write():
        bd(a, "update", first, "--append-notes", "written offline")
    assert sync.SyncState.model_validate(store.load(sync.STATE_KIND, sync.STATE_KEY)).queued == 1
    assert pro.ahead() and pro.ahead() >= 1
    away.rename(remote)
    real(a, "pro", store).sync()
    assert sync.SyncState.model_validate(store.load(sync.STATE_KIND, sync.STATE_KEY)).queued == 0
    mini = real(b, "mini")
    mini.sync()
    assert "written offline" in bd(b, "show", first, "--json")


@needs_bd
def test_real_a_push_behind_the_remote_pulls_and_pushes_again(two_macs):
    a, b, first = two_macs
    pro, mini = real(a, "pro"), real(b, "mini")
    mini.sync()
    second = json.loads(bd(b, "create", "A bead the Mini pushes first", "--json"))["id"]
    bd(b, "dolt", "push")
    bd(a, "update", first, "--append-notes", "pro writes behind the remote")
    state = sync.SyncState()
    assert pro.push(state).ok  # rejected first (the Mini pushed), then pulled and pushed
    mini.sync()
    assert "pro writes behind the remote" in bd(b, "show", first, "--json") and second in bd(a, "list", "--json", "--limit", "0")


def test_two_holders_of_the_real_file_lock(tmp_path):
    import threading

    from steuermaschine.defaults import FileStore

    store = FileStore(tmp_path / "state")
    held, release = threading.Event(), threading.Event()

    def writer() -> None:
        with store.lock(sync.LOCK_NAME):
            held.set()
            release.wait(10)

    t = threading.Thread(target=writer)
    t.start()
    held.wait(10)
    try:
        c = world()
        said: list[str] = []
        s = sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, store, mac="m", say=said.append)
        s.fresh()  # the read does not wait
        assert any("another sm command is syncing" in x for x in said) and "pull" not in verbs(c)
        with pytest.raises(Wait), s.write():  # the write waits its bounded time, then exit 75
            pass
    finally:
        release.set()
        t.join()
