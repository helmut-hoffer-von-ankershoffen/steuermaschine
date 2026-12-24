"""`sm work` keeps this Mac's tracker copy in step with the Dolt remote (tasks_lib/sync.py).

The first half drives the sync with scripted bd answers. The second half runs the real bd and dolt on two copies with a
local file:// Dolt remote in a temp directory; it is skipped where bd or dolt is not installed."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from coord_kit import app_runtime, ok
from test_native_coord_tasks import FULL

from steuermaschine.defaults import Subprocess
from steuermaschine.engine import Refuse, Wait
from steuermaschine.github.author import NOREPLY
from steuermaschine.native import NativeRuntime, using
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeClock, FakeCommands, MemoryStore, invoke
from steuermaschine_heinzel.native.alarm_lib import trackersync
from steuermaschine_heinzel.native.tasks_lib import mirror, sync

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
    c.on(["bd", "export"], ok('{"id": "heinzel-management-abc", "status": "open"}\n'))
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


def state_of(rt) -> sync.SyncState:
    return sync.SyncState.model_validate(rt.providers.store.load(sync.STATE_KIND, sync.STATE_KEY) or {})


def syncer(rt) -> sync.TrackerSync:
    return sync.TrackerSync.of(NativeRuntime(rt.providers, rt.settings, rt.project))


def test_a_write_neither_pulls_nor_pushes_and_the_tick_does_both_once(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    done = invoke(rt, ["work", "note", "abc", "found the cause"])
    assert done.exit_code == 0, done.stderr
    assert verbs(c)[:4] == ["remote", "show", "update", "export"] and not {"pull", "push"} & set(verbs(c)) and state_of(rt).queued == 1  # the export for the reads right after the write
    c.calls.clear()
    syncer(rt).tick()
    assert verbs(c)[:5] == ["remote", "pull", "kv set", "commit", "export"]
    # the export is new right before the push, which holds the tracker, and after it, for the push changes the database too
    assert [v for v in verbs(c) if v in ("export", "push")] == ["export", "push", "export"] and state_of(rt).queued == 0
    stamp = next(call for call in c.calls if call[:3] == ["bd", "kv", "set"])
    assert stamp[3].startswith(sync.KV_PREFIX) and stamp[4].endswith("Z")
    assert not any("--strategy" in call or "--force" in call for call in c.calls)
    c.calls.clear()
    syncer(rt).tick()
    assert not {"pull", "push"} & set(verbs(c))  # nothing changed, and nothing is due


def test_no_work_write_syncs_on_its_own(tmp_path):
    for args in (["add", "Logo is cut off on phones", *FULL, "--via", "work", "--source", "#1"], ["done", "abc", "verified live"],
                 ["claim", "abc", "builder"], ["pr", "abc", "12", "closed"], ["set", "abc", "due=10:30"]):
        c = world()
        rt = app_runtime(tmp_path / args[0], c)
        done = invoke(rt, ["work", *args])
        assert done.exit_code == 0, (args, done.stderr)
        assert not {"pull", "push"} & set(verbs(c)) and "export" in verbs(c) and state_of(rt).queued == 1, args


def test_a_changed_tracker_is_pushed_at_most_every_ten_minutes(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    pushes = []
    for _ in range(5):  # a write before each tick, a tick every five minutes
        invoke(rt, ["work", "note", "abc", "x"])
        c.calls.clear()
        syncer(rt).tick()
        pushes.append(verbs(c).count("push"))
        rt.providers.clock.t += 301
    assert pushes == [1, 0, 1, 0, 1]


def test_a_tick_that_meets_a_write_or_another_push_leaves_it_to_the_next(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    invoke(rt, ["work", "note", "abc", "x"])
    c.calls.clear()
    rt.providers.store.held.add(sync.LOCK_NAME)
    syncer(rt).tick()
    assert verbs(c) == ["remote"] and not rt.providers.clock.slept and state_of(rt).queued == 1


def test_a_write_that_meets_a_push_says_so_once_waits_three_minutes_and_exits_75(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    rt.providers.store.held.add(sync.LOCK_NAME)
    rt.providers.store.save(sync.STATE_KIND, sync.HOLDER, {"what": "the push of the tracker to GitHub", "since": rt.providers.clock.now() - 20})
    done = invoke(rt, ["work", "note", "abc", "x"])
    assert done.exit_code == 75 and done.stderr.count("waiting at most 3 minutes for the push of the tracker to GitHub (since ") == 1, done
    assert "nothing was written" in done.stderr and "update" not in verbs(c) and 180 <= sum(rt.providers.clock.slept) < 183
    rt.providers.clock.t += 1000  # the record of a push that was killed is no reason
    assert "another sm command that writes" in invoke(rt, ["work", "note", "abc", "x"]).stderr


def test_a_write_waits_for_a_program_outside_sm_before_it_writes_anything(tmp_path):
    c = world()
    answers = [Result(124, "", "timed out after 10s")] * 3 + [ok("origin\tfile:///remote\n")]
    c.on(["bd", "dolt", "remote", "list"], lambda argv: answers.pop(0) if len(answers) > 1 else answers[0])
    rt = app_runtime(tmp_path, c)
    done = invoke(rt, ["work", "note", "abc", "x"])
    assert done.exit_code == 0 and done.stderr.count("another program that holds the tracker") == 1 and verbs(c)[:4] == ["remote"] * 4 and "update" in verbs(c)
    c.on(["bd", "dolt", "remote", "list"], Result(124, "", "timed out after 10s"))
    c.calls.clear()
    done = invoke(rt, ["work", "note", "abc", "x"])
    assert done.exit_code == 75 and "held by another program" in done.stderr and set(verbs(c)) == {"remote"}
    c.calls.clear()
    syncer(rt).tick()
    assert verbs(c) == ["remote"]  # the tick asks once


def test_a_dry_run_neither_pulls_nor_pushes(tmp_path):
    c = world()
    invoke(app_runtime(tmp_path, c), ["work", "add", "Logo is cut off on phones", *FULL, "--via", "work", "--source", "#1", "--dry-run"])
    assert not {"pull", "push"} & set(verbs(c))


def test_after_a_conflict_every_write_stops_and_names_the_command_until_it_is_resolved(tmp_path):
    c = world(pull=fail("error: merge conflict in issues: 2 rows; pull aborted"))
    rt = app_runtime(tmp_path, c)
    syncer(rt).tick()
    assert verbs(c).count("pull") == 1 and "push" not in verbs(c)  # a conflict is never retried, and nothing is pushed over it
    done = invoke(rt, ["work", "note", "abc", "x"])
    assert done.exit_code == 1
    assert "tracker sync stopped" in done.stderr and "nothing was written" in done.stderr
    assert "bd dolt pull --remote origin" in done.stderr and "--strategy ours" in done.stderr
    assert "update" not in verbs(c)
    view = syncer(rt).view()
    assert view.alarm and view.conflict and any(line.startswith("ALARM    tracker conflict") for line in view.lines())
    listed = invoke(rt, ["work", "list", "all"])  # a read goes on, and says it
    assert listed.exit_code == 0 and "changed the same rows" in listed.stderr and "bd dolt pull --remote origin" in listed.stderr
    c.on(["bd", "dolt", "pull"], ok("Pulled\n"))
    assert invoke(rt, ["work", "sync"]).exit_code == 0 and invoke(rt, ["work", "note", "abc", "x"]).exit_code == 0


def test_offline_the_writes_stay_queued_and_the_next_tick_pushes_them(tmp_path):
    down = fail("fatal: could not resolve host")
    c = world(pull=down, push=down)
    rt = app_runtime(tmp_path, c)
    assert "no tick has synced this Mac yet: this write is only here" in invoke(rt, ["work", "note", "abc", "x"]).stderr
    syncer(rt).tick()
    assert invoke(rt, ["work", "note", "abc", "y"]).stderr == ""  # a tick comes, whether it reaches the remote or not
    assert verbs(c).count("pull") == 1 and "push" not in verbs(c) and state_of(rt).queued == 2 and state_of(rt).error.startswith("pull: fatal:")
    syncer(rt).tick()
    assert verbs(c).count("pull") == 1  # a failed attempt counts: it backs off
    c.on(["bd", "dolt", "pull"], ok("Pulled\n"))
    c.on(["bd", "dolt", "push"], ok("Pushed\n"))
    rt.providers.clock.t += 301
    syncer(rt).tick()
    assert "push" in verbs(c) and state_of(rt).queued == 0 and state_of(rt).error == ""


REFUSED = """Pushing to Dolt remote "origin"...
Error: push to origin/main: Error 1105: unknown push error; addTableFiles, updateManifestAddFiles: remote: error: GH007: Your push would publish a private email address.
error: failed to push some refs to 'https://example.invalid/tracker.git'
!	refs/dolt/blobstore/origin/dolt/data/1:refs/dolt/data	[remote rejected] (push declined due to email privacy restrictions)
Done
hint: dolt does not support interactive credential prompts
hint: ensure non-interactive auth is configured for GCM
"""


def test_a_push_refused_three_times_is_one_alarm_in_plain_words_and_goes_away_by_itself(tmp_path):
    """24 December 2026: GitHub refused every push for four hours, and sm showed bd's closing hint."""
    c = world()
    rt = app_runtime(tmp_path, c, alarm_state_file=str(tmp_path / "alarm.json"))
    inner = NativeRuntime(rt.providers, rt.settings, rt.project)
    invoke(rt, ["work", "note", "abc", "x"])
    syncer(rt).tick()
    since = time.strftime("%H:%M", time.localtime(state_of(rt).pushed_at))
    c.on(["bd", "dolt", "push"], fail(REFUSED))
    c.calls.clear()
    said, started = [], rt.providers.clock.t
    while len(said) < 12:  # a tick every five minutes
        invoke(rt, ["work", "note", "abc", "x"])
        rt.providers.clock.t += 301
        syncer(rt).tick()
        with using(inner):
            said.append(trackersync.record(inner, rt.providers.clock.now()))
        if said[-1]:
            break
    assert verbs(c).count("push") == 3 == state_of(rt).failed and 60 * 55 < rt.providers.clock.t - started < 60 * 75  # further apart each time: a refused push holds the tracker
    assert said[-1].startswith(f"The tracker has not reached GitHub since {since}: GitHub refuses the private email address. "
                               f"What was written since is only on this Mac; fix: sm work sync --now (it names the noreply address")
    recorded = json.loads((tmp_path / "alarm.json").read_text())
    assert recorded[trackersync.KEY]["cls"] == "ALERT" and "hint" not in recorded[trackersync.KEY]["text"]
    assert "GH007" in syncer(rt).view().error and any(line.startswith("ALARM    The tracker has not reached GitHub") for line in syncer(rt).view().lines())
    assert "The tracker has not reached GitHub" in invoke(rt, ["work", "list", "all"]).stderr  # every read says it
    c.on(["bd", "dolt", "push"], ok("Push complete.\n"))
    assert invoke(rt, ["work", "sync", "--now"]).exit_code == 0
    with using(inner):
        assert trackersync.record(inner, rt.providers.clock.now()) == ""
    assert trackersync.KEY not in json.loads((tmp_path / "alarm.json").read_text())


def test_a_write_that_waits_an_hour_is_an_alarm_whatever_the_reason(tmp_path):
    c = world(pull=fail("fatal: could not resolve host"))
    rt = app_runtime(tmp_path, c)
    invoke(rt, ["work", "note", "abc", "x"])
    syncer(rt).tick()
    rt.providers.clock.t += 3500
    assert syncer(rt).stuck() is None
    rt.providers.clock.t += 200
    assert syncer(rt).stuck() == ("The tracker has not reached GitHub yet: GitHub cannot be reached. What was written since is only on this Mac", "sm work sync --now")
    rt = app_runtime(tmp_path / "still", world())
    invoke(rt, ["work", "note", "abc", "x"])
    rt.providers.clock.t += 3700  # no tick at all
    assert "the service's tick has not pushed" in str(syncer(rt).stuck())


def test_a_write_on_a_mac_without_a_tick_says_that_it_is_only_here(tmp_path):
    rt = app_runtime(tmp_path, world())
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=NOW - 3 * 86400, pushed_at=NOW - 3 * 86400, attempted_at=NOW - 3 * 86400).model_dump())
    said = invoke(rt, ["work", "note", "abc", "x"])
    assert said.exit_code == 0 and "tracker: no tick has synced this Mac since " in said.stderr and "fix: sm work sync --now" in said.stderr
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=NOW - 600, attempted_at=NOW - 600).model_dump())
    assert invoke(rt, ["work", "note", "abc", "x"]).stderr == ""
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=NOW, attempted_at=NOW, queued=1, queued_since=NOW - 3700).model_dump())
    assert "The tracker has not reached GitHub yet" in invoke(rt, ["work", "note", "abc", "x"]).stderr  # a write says it too, not only a read


def test_a_tracker_that_does_not_answer_once_is_no_lost_remote_and_a_waiting_time_ends_with_nothing_to_send(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    embedded(tmp_path)
    c.on(["dolt"], ok({"rows": []}))
    c.on(["dolt", "sql"], lambda argv: ok({"rows": [{"n": 0}] if "count(*)" in argv[-1] else [H] if "hashof" in argv[-1] else []}))
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=NOW - 60, attempted_at=NOW - 60, pushed_at=NOW - 60).model_dump())
    c.on(["bd", "dolt", "remote", "list"], fail("Error: workspace gate held by another process"))
    syncer(rt).tick()
    assert state_of(rt).queued_since == 0
    with pytest.raises(Wait) as held, syncer(rt).write(patience=0):  # and a write says what bd said, before it writes anything
        pytest.fail("it wrote")
    assert "another program (bd: Error: workspace gate held by another process)" in held.value.message
    c.on(["bd", "dolt", "remote", "list"], Result(127, "", "bd: command not found"))
    said = invoke(rt, ["work", "note", "abc", "x"])  # broken, not held: nothing to wait for, the write itself shows it
    assert said.exit_code == 0 and "waiting" not in said.stderr and rt.providers.clock.slept == [] and state_of(rt).queued == 0
    c.on(["bd", "dolt", "remote", "list"], ok("origin\tfile:///remote\n"))
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pulled_at=NOW - 4000, attempted_at=NOW - 4000, pushed_at=NOW - 60, queued_since=NOW - 3900).model_dump())
    assert syncer(rt).stuck()
    syncer(rt).tick()
    assert state_of(rt).queued_since == 0 and syncer(rt).stuck() is None


def test_a_tracker_that_lost_its_remote_is_an_alarm_and_one_that_never_had_one_is_not(tmp_path):
    rt = app_runtime(tmp_path, world(remotes=""))
    syncer(rt).tick()
    rt.providers.clock.t += 4000
    assert syncer(rt).stuck() is None
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pushed_at=NOW).model_dump())
    syncer(rt).tick()
    rt.providers.clock.t += 4000
    assert "has no remote origin any more" in str(syncer(rt).stuck())


def test_every_push_names_the_noreply_address_whatever_git_is_set_to(tmp_path):
    c = world()
    c.on(["git"], ok("someone@private.example\n"))
    seen: list[dict] = []
    run = c.run

    def watched(argv, cwd=None, timeout=None, env=None):
        if argv[:3] == ["bd", "dolt", "push"]:
            seen.append(env)
        return run(argv, cwd, timeout, env)

    c.run = watched  # type: ignore[method-assign]
    assert invoke(app_runtime(tmp_path, c), ["work", "sync", "--now"]).exit_code == 0
    assert NOREPLY.fullmatch(seen[0]["GIT_AUTHOR_EMAIL"]) and seen[0]["GIT_COMMITTER_EMAIL"] == seen[0]["GIT_AUTHOR_EMAIL"] and seen[0]["PATH"]


@pytest.mark.parametrize(("text", "says"), [
    (REFUSED, "remote: error: GH007: Your push would publish a private email address."), ("fatal: could not resolve host: x\nhint: check", "fatal: could not resolve host: x"),
    ("! [remote rejected] main (hook declined)\nhint: x", "remote rejected] main (hook declined)"), ("timed out after 300s: bd", "timed out after 300s: bd"),
    ("error: someone@private.example is refused", "error: [address] is refused"), ("hint: only this", "hint: only this"), ("", "no output")])
def test_the_line_that_says_why_is_kept_not_the_closing_hint(text, says):
    assert sync.cause(text) == says


def test_a_refusal_of_the_server_is_no_reason_to_pull(tmp_path):
    assert not sync.behind(REFUSED) and sync.behind("! [rejected] main -> main (non-fast-forward)")
    c = world(push=fail(REFUSED))
    assert invoke(app_runtime(tmp_path, c), ["work", "sync", "--now"]).exit_code == 1 and verbs(c).count("push") == 1 and verbs(c).count("pull") == 1


def test_reads_never_sync(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    invoke(rt, ["work", "note", "abc", "x"])
    c.calls.clear()
    for _ in range(3):
        rt.providers.clock.t += 1000
        assert invoke(rt, ["work", "list", "all"]).exit_code == 0 and invoke(rt, ["work", "show", "abc"]).exit_code == 0
    assert not {"pull", "push", "kv set"} & set(verbs(c))


def test_a_push_behind_the_remote_pulls_and_pushes_once_more(tmp_path):
    c = world(push=sequence(fail("rejected: non-fast-forward"), ok("Pushed")))
    assert invoke(app_runtime(tmp_path, c), ["work", "sync", "--now"]).exit_code == 0
    assert [v for v in verbs(c) if v in ("pull", "push", "export")] == ["pull", "export", "push", "pull", "export", "push", "export"]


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
    clock.slept.clear()
    with pytest.raises(Wait), s.write(patience=0):  # the lint alarm of the tick does not wait at all
        pass
    assert not clock.slept


def test_the_sync_command_pulls_and_pushes_what_changed_or_refuses(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    done = invoke(rt, ["work", "sync"])
    assert done.exit_code == 0 and done.stdout.startswith("tracker synced: ") and "last push never" in done.stdout
    assert verbs(c)[:3] == ["remote", "pull", "export"] and "push" not in verbs(c)  # nothing changed here
    c.calls.clear()
    assert invoke(rt, ["work", "sync", "--now"]).exit_code == 0 and verbs(c).count("push") == 1
    invoke(rt, ["work", "note", "abc", "x"])
    done = invoke(rt, ["work", "sync"])  # pushed a moment ago: the tick's next push takes it
    assert "1 write(s) go with the tick's next push" in done.stdout and verbs(c).count("push") == 1
    assert invoke(app_runtime(tmp_path / "c", world(pull=fail("conflict"))), ["work", "sync"]).exit_code == 1
    down = invoke(app_runtime(tmp_path / "d", world(pull=fail("fatal: network down"))), ["work", "sync"])
    assert down.exit_code == 1 and "the pull failed: fatal: network down" in down.stderr
    down = invoke(app_runtime(tmp_path / "p", world(push=fail("fatal: network down"))), ["work", "sync", "--now"])
    assert down.exit_code == 1 and "the push failed: fatal: network down" in down.stderr
    assert "sync is off" in invoke(app_runtime(tmp_path / "n", world(remotes="")), ["work", "sync"]).stderr


def test_sync_unsent_does_nothing_at_all_when_nothing_waits(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    embedded(tmp_path)
    c.on(["dolt"], lambda argv: ok({"rows": [{"n": 0}]}))
    rt.providers.store.held.add(sync.LOCK_NAME)  # a lock it asked for would be waited for
    done = invoke(rt, ["work", "sync", "--unsent"])
    assert done.exit_code == 0 and done.stdout == "" and done.stderr == "", done.stderr
    assert not [call for call in c.calls if call[0] == "bd" or call[1] != "sql"] and not rt.providers.clock.slept


@pytest.mark.parametrize("queued, ahead", [(1, 0), (0, 2)])
def test_sync_unsent_pushes_what_waits_without_the_ten_minutes(tmp_path, queued, ahead):
    c = world()
    rt = app_runtime(tmp_path, c)
    embedded(tmp_path)
    c.on(["dolt"], ok({"rows": []}))
    c.on(["dolt", "sql"], lambda argv: ok({"rows": [{"n": ahead}] if "count(*)" in argv[-1] else [H] if "hashof" in argv[-1] else []}))
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pushed_at=NOW - 60, queued=queued).model_dump())
    done = invoke(rt, ["work", "sync", "--unsent"])
    assert done.exit_code == 0 and done.stdout.startswith("tracker synced: "), done.stderr
    assert [v for v in verbs(c) if v in ("pull", "push")] == ["pull", "push"] and state_of(rt).queued == 0


def test_sync_unsent_backs_off_like_the_tick_after_a_refused_push(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(push_tried_at=NOW - 300, failed=1, queued=1).model_dump())
    assert invoke(rt, ["work", "sync", "--unsent"]).exit_code == 0 and c.calls == []
    rt.providers.clock.t += 3600
    assert invoke(rt, ["work", "sync", "--unsent"]).exit_code == 0 and "push" in verbs(c)


def test_a_tracker_that_another_program_holds_is_not_sync_off(tmp_path):
    c = world()
    rt = app_runtime(tmp_path, c)
    rt.providers.store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(queued=1).model_dump())
    c.on(["bd", "dolt", "remote", "list"], fail("Error: workspace gate held by another process"))
    done = invoke(rt, ["work", "sync", "--now"])
    assert done.exit_code == 75 and "held by another program" in done.stderr and "sync is off" not in done.stderr, done.stderr
    done = invoke(rt, ["work", "sync", "--unsent"])
    assert done.exit_code == 0 and done.stdout == "" and done.stderr == "" and not {"pull", "push"} & set(verbs(c))
    c.calls.clear()
    rt.providers.store.held.add(sync.LOCK_NAME)  # the tick's push: not waited for
    assert invoke(rt, ["work", "sync", "--unsent"]).exit_code == 0 and c.calls == [] and not rt.providers.clock.slept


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
    pro.tick()  # the write itself did not push
    mini.sync(now=True)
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
    pro.tick()
    bd(b, "update", first, "--title", "The title as the Mini wrote it")  # written outside sm: not pushed
    with pytest.raises(Refuse):
        mini.sync()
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
    pro.sync(now=True)
    with mini.write():
        bd(b, "update", second, "--append-notes", "mini note")
    mini.sync(now=True)
    pro.sync()
    listed = bd(a, "list", "--json", "--limit", "0")
    assert second in listed and "pro note" in bd(a, "show", first, "--json")


class Near(Subprocess):
    """ssh and rsync to the other Mac end in its folder here."""

    def __init__(self, here: Path, there: Path):
        super().__init__()
        self.here, self.there = str(here), there

    def run(self, argv, **options):
        if argv[0] == "ssh":
            return super().run(["/bin/sh", "-c", argv[-1].replace(self.here, str(self.there))], cwd=str(self.there), env=bd_env(self.there), timeout=60)
        if argv[0] == "rsync":
            return super().run(["rsync", "-a", *[x for x in argv if x.startswith("--exclude")], argv[-2], f"{self.there}/.beads/"], timeout=60)
        return super().run(argv, **options)


@needs_bd
@pytest.mark.parametrize("newer", ["the same bead", "another bead"])
def test_real_the_mirror_never_overwrites_a_write_that_waits_for_its_push(two_macs, newer):
    a, b, first = two_macs
    second = json.loads(bd(a, "create", "A second bead of the test", "--json"))["id"]
    pro = sync.TrackerSync(Near(a, b), FakeClock(NOW), a, bd_env(a), MemoryStore(), mac="pro", backoff=0.0)
    mini = real(b, "mini")
    pro.sync(now=True)
    mini.sync()
    look = lambda later=0.0: mirror.Mirror(pro, ["mini"], time.time() + later).run()["mini"]  # noqa: E731
    with mini.write():
        bd(b, "comment", first, "written on the Mini") if newer == "another bead" else bd(b, "update", first, "--append-notes", "written on the Mini")
    time.sleep(1.1)  # bd's times have whole seconds
    with pro.write():
        bd(a, "update", second if newer == "another bead" else first, "--priority", "1")
    state, line = look()
    assert (state, "holds writes that are not on the driver yet" in line) == ("waiting", True), line
    assert "written on the Mini" in bd(b, "export")
    state, line = look(later=mirror.GRACE_SECONDS + 60)
    assert state == "alarm" and " UTC that the driver has not got; nothing was copied over them; on mini: sm work sync --now" in line
    mini.sync(now=True)
    if newer == "the same bead":
        with pytest.raises(Refuse, match="changed on both sides"):  # a person decides; both writes are still there
            pro.sync()
        assert look()[0] == "waiting" and "written on the Mini" in bd(b, "export")
        return
    pro.sync()  # different rows merge: the driver has both writes now, and the copy may go
    with pro.write():
        bd(a, "update", second, "--append-notes", "only on the Pro")
    assert look()[0] == "copied"
    assert "written on the Mini" in (there := bd(b, "export")) and "only on the Pro" in there
    bd(b, "kv", "set", "a", "word")  # bd leaves it without a commit
    with pro.write():
        bd(a, "update", second, "--append-notes", "again")
    assert look()[0] == "alarm" and '"a"' in bd(b, "kv", "list", "--json")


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
    with pytest.raises(Refuse) as stopped:
        s.sync()
    assert "1 row(s) changed on both sides: issues tt-abc" in stopped.value.message and stopped.value.next_cmd == f"cd {db} && dolt diff main origin/main"
    assert not any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls)
    query = next(call[-1] for call in c.calls if call[:2] == ["dolt", "sql"] and "join dolt_diff" in call[-1])
    assert f"dolt_diff('{H['base']}', '{H['ours']}', 'issues')" in query and f"dolt_diff('{H['base']}', '{H['theirs']}', 'issues')" in query
    assert "o.`to_title` <=> t.`to_title`" in query and "row_lock" not in query  # bookkeeping is not content


def test_every_table_both_sides_changed_is_checked_not_only_issues(tmp_path):
    embedded(tmp_path)
    c = dolt_world(conflicts=["7"], tables=("comments", "labels", "issues", "config"))
    s = sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini")
    with pytest.raises(Refuse, match=r"4 row\(s\) changed on both sides: comments 7, config 7, issues 7, labels 7"):
        s.sync()
    checked = [call[-1] for call in c.calls if call[:2] == ["dolt", "sql"] and "join dolt_diff" in call[-1]]
    assert len(checked) == 4 and any("'comments')" in q for q in checked) and any("'labels')" in q for q in checked)


def test_nothing_new_on_the_remote_or_no_overlap_pulls(tmp_path):
    embedded(tmp_path)
    same = {"ours": H["ours"], "theirs": H["base"], "base": H["base"]}
    c = dolt_world(heads=same)
    sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini").sync()
    assert any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls) and not any("join dolt_diff" in call[-1] for call in c.calls)
    c = dolt_world()  # the remote has new commits, but no row changed on both sides
    sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="mini").sync()
    assert any(call[:3] == ["bd", "dolt", "pull"] for call in c.calls)


def test_unreadable_heads_or_diffs_stop_unknown_is_not_clean(tmp_path):
    embedded(tmp_path)
    c = dolt_world()
    c.on(["dolt", "sql"], Result(1, "", "boom"))
    with pytest.raises(Refuse, match="cannot compare"):
        sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").sync()
    c = dolt_world(tables=("bad table;",))
    with pytest.raises(Refuse, match="cannot compare"):
        sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").sync()


def test_uncommitted_bd_writes_are_committed_before_the_check(tmp_path):
    embedded(tmp_path)
    c = dolt_world()
    inner = c.rules[-1][1]
    c.on(["dolt", "sql"], lambda argv: ok({"rows": [{"table_name": "config"}]}) if "dolt_status" in argv[-1] else inner(argv))
    sync.TrackerSync(c, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").sync()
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
    with pytest.raises(Refuse, match="the remote moved during the pull; the pull was undone"):
        s.sync()
    assert ["dolt", "reset", "--hard", H["ours"]] in c.calls
    late = [call[-1] for call in c.calls if "join dolt_diff" in call[-1]][1]
    assert f"dolt_diff('{H['theirs']}', '{'n' * 32}', 'issues')" in late  # only what the remote added after the check
    c2 = dolt_world(after={"ours": "m" * 32, "theirs": H["theirs"], "base": H["base"]})  # the remote did not move: no second check
    sync.TrackerSync(c2, FakeClock(NOW), tmp_path, {}, MemoryStore(), mac="m").sync()
    assert len([call for call in c2.calls if "join dolt_diff" in call[-1]]) == 1 and not any(call[:2] == ["dolt", "reset"] for call in c2.calls)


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
    sync.TrackerSync(c, FakeClock(NOW + 600), tmp_path, {}, store, mac="pro").tick()  # and are pushed
    assert any(call[:3] == ["bd", "dolt", "push"] for call in c.calls)


def test_stamp_lint_fix_and_backfill_apply_are_synced_their_dry_runs_are_not(tmp_path):
    from steuermaschine_heinzel.native import coord, tasks_schema

    for fn in (coord.beads_stamp, coord.beads_stamp_released, tasks_schema.beads_lint):  # backfill takes the lock itself, once its plan stands
        assert fn.__wrapped__ is not None  # wrapped by the sync session
    c = world()
    assert invoke(app_runtime(tmp_path, c), ["work", "lint", "--fix"]) and "remote" in verbs(c)  # the lock is taken, the count goes up
    for args in (["work", "lint"], ["work", "backfill"], ["work", "stamp-released", "--dry-run"]):
        c = world()
        invoke(app_runtime(tmp_path / args[1], c), args)
        assert "remote" not in verbs(c), args
    c, old = world(), json.dumps([{"id": "heinzel-management-old", "title": "An old bead", "status": "open", "issue_type": "task"}])
    c.on(["bd", "list"], ok(old))
    c.on(["bd", "show"], ok(old))
    invoke(app_runtime(tmp_path / "bf", c), ["work", "backfill", "--apply"])
    assert "remote" in verbs(c)
    c = world()
    invoke(app_runtime(tmp_path / "st", c), ["work", "stamp-released"])
    assert "remote" in verbs(c)


@needs_bd
def test_real_the_same_edit_on_both_macs_does_not_stop(two_macs):
    a, b, first = two_macs
    pro, mini = real(a, "pro"), real(b, "mini")
    mini.sync()
    with pro.write():
        bd(a, "update", first, "--title", "The same title on both Macs")
    pro.sync(now=True)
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
        s.tick()  # the tick does not wait
        assert not said and "pull" not in verbs(c)
        with pytest.raises(Wait), s.write():  # the write waits its bounded time, then exit 75
            pass
    finally:
        release.set()
        t.join()


@needs_bd
def test_real_what_the_driver_copied_over_does_not_wait_on_the_follower_its_own_write_does(two_macs, tmp_path):
    a, b, first = two_macs
    pro = real(a, "pro")
    real(b, "mini").sync()
    bd(a, "update", first, "--append-notes", "pro, not pushed yet")
    mirror.Mirror(pro, [], NOW).mark()
    shutil.rmtree(b / ".beads")
    shutil.copytree(a / ".beads", b / ".beads", ignore=shutil.ignore_patterns(*mirror.SKIP))
    mini = real(b, "mini")
    assert mini.ahead() and mini.sync_unsent() is None
    bd(b, "update", first, "--append-notes", "written by hand on the Mini")
    assert mini.sync_unsent() is not None
    pro.sync()
    assert "written by hand on the Mini" in bd(a, "show", first, "--json")
