"""The RC timer: the decision rules, the slot schedule, the state row, and the live drive (lock, start, settle, ALERT).
GitHub is `FakeGh`; the drive's process is a fake `spawn`, nothing real is ever started."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_native_release_ci import make

from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.native import using
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import lock
from steuermaschine_heinzel.native import queue as queue_cmd
from steuermaschine_heinzel.native import rc_timer as t

REPO = "helmut-hoffer-von-ankershoffen/heinzel"
A, B, C = "a" * 40, "b" * 40, "c" * 40
REAL_LOCAL_STATE = t.local_state
def at(hour, minute=0, second=0):
    return datetime(2026, 12, 20, hour, minute, second, tzinfo=t.TZ).timestamp()


NOW = at(15, 20)


def run(id, sha, conclusion="success", title="CI batch admission", event="push", status="completed"):
    return {"databaseId": id, "headSha": sha, "conclusion": conclusion, "status": status, "event": event,
            "displayTitle": f"{title} {sha}"}


def lane(id, sha, conclusion="success", status="completed"):
    return run(id, sha, conclusion, "CI macOS main", "workflow_dispatch", status)


@pytest.fixture
def gh():
    return FakeGh()


@pytest.fixture
def rt(tmp_path, monkeypatch, gh):
    monkeypatch.setenv("HOME", str(tmp_path))
    return make(tmp_path, monkeypatch, gh)


def facts_for(gh, runs, subjects=("fix: a bug (#1)",), tags=("v0.9.98", "v0.9.99rc3"), pinned=None, load=1.0, bar=12.0):
    gh.on("run list", runs)
    gh.on("git/matching-refs/tags/v", "".join(f"refs/tags/{x}\n" for x in tags))
    gh.on("release list", [{"tagName": x, "isDraft": False} for x in tags])
    gh.on("/compare/", {"commits": [{"commit": {"message": s + "\n\nbody"}} for s in subjects]})
    g = Gh(gh, repo=REPO)
    return t.gather(g, None, REPO, "ci.yml", pinned or {}, load, bar=bar)


@pytest.fixture(autouse=True)
def quiet_local(monkeypatch, rt):
    monkeypatch.setattr(t, "local_state", lambda store: ("", "", ""))
    with using(rt):
        yield


def test_a_green_commit_with_a_user_facing_change_would_cut_the_next_rc(gh):
    f = facts_for(gh, [run(5, B), lane(6, B), run(3, A), lane(4, A)], ["feat(x): new thing (#2)", "ci: tune (#3)"])
    action, reason, version, sha = t.decide("shadow", f)
    assert (action, version, sha) == ("would-cut", "0.9.99rc4", B) and "1 user-facing of 2 commits since v0.9.99rc3" in reason
    assert t.Decision(mode="shadow", action=action, reason=reason, version=version, sha=sha).line().startswith(f"would cut 0.9.99rc4 on {B[:8]}: ")
    assert gh.writes() == [] and not [c for c in gh.calls if "workflow" in c[1:2]]


def test_the_newest_commit_still_waiting_for_its_macos_lane_is_passed_over(gh):
    f = facts_for(gh, [run(5, B), lane(6, B, "", "in_progress"), run(3, A), lane(4, A)])
    assert f.sha == A and f.red == ""


def test_a_failed_newest_run_or_a_pinned_failure_is_a_red_main(gh):
    f = facts_for(gh, [run(5, B, "failure"), run(3, A), lane(4, A)])
    assert f.red.startswith("run 5") and t.decide("shadow", f)[:2] == ("skipped", f"main is red: {f.red}")
    f = facts_for(gh, [run(3, A), lane(4, A)], pinned={"databaseId": 9, "headSha": C})
    assert "pinned failure run 9" in f.red


def test_no_commit_green_in_both_lanes_skips(gh):
    f = facts_for(gh, [run(5, B), run(3, A), lane(4, A, None, "in_progress")])
    assert f.sha == "" and t.decide("shadow", f)[0] == "skipped" and "macOS lane" in t.decide("shadow", f)[1]
    f = facts_for(gh, [run(5, B), run(3, A), lane(4, A, "failure")])
    assert f.red and t.decide("shadow", f)[0] == "skipped"


def test_only_non_user_facing_or_nothing_new_skips(gh):
    f = facts_for(gh, [run(3, A), lane(4, A)], ["ci: x (#1)", "docs: y (#2)", "chore(deps): z (#3)", "test: w (#4)"])
    assert t.decide("shadow", f)[:2] == ("skipped", "only ci/docs/test/chore since v0.9.99rc3 (4 commits)")
    f = facts_for(gh, [run(3, A), lane(4, A)], [])
    assert "nothing new" in t.decide("shadow", f)[1]


def test_a_version_that_never_came_out_is_not_the_last_one(gh, tmp_path):
    """v0.9.99rc35 was tagged, its Publish was refused, and the timer said "nothing new since v0.9.99rc35"."""
    tags = ("v0.9.98", "v0.9.99rc34", "v0.9.99rc35")
    facts_for(gh, [run(3, A), lane(4, A)], tags=tags)
    gh.on("release list", [{"tagName": "v0.9.99rc35", "isDraft": True}, {"tagName": "v0.9.99rc34", "isDraft": False}, {"tagName": "v0.9.98", "isDraft": False}])
    gh.on("compare/v0.9.99rc35", {"commits": []}).on("compare/v0.9.99rc34", {"commits": [{"commit": {"message": "fix: a"}}]})
    gh.on("publish.yml/runs?branch=v0.9.99rc35", {"workflow_runs": [{"status": "completed", "conclusion": "failure"}]})
    g, store = Gh(gh, repo=REPO), t.runtime().providers.store
    f = t.gather(g, store, REPO, "ci.yml", {}, 1.0)
    action, reason, version, _sha = t.decide("shadow", f)
    assert (action, version, f.since) == ("would-cut", "0.9.99rc36", "v0.9.99rc34") and "since v0.9.99rc34 (v0.9.99rc35 never came out): fix: a" in reason
    store.save(t.rc.REQUEST_KIND, t.rc.REQUEST_KEY, {"requests": [{"version": "0.9.99rc35", "state": t.rc.TAGGED}]})
    assert "nothing new" in t.decide("shadow", t.gather(g, store, REPO, "ci.yml", {}, 1.0))[1]  # it is on its way out
    store.save(t.rc.REQUEST_KIND, t.rc.REQUEST_KEY, {"requests": [{"version": "0.9.99rc35", "state": t.rc.PUBLISHED}]})
    assert "nothing new" in t.decide("shadow", t.gather(g, store, REPO, "ci.yml", {}, 1.0))[1]  # out, and withdrawn by a person: GitHub shows a draft too
    store.save(t.rc.REQUEST_KIND, t.rc.REQUEST_KEY, {"requests": [{"version": "0.9.99rc35", "state": t.rc.FAILED}]})
    assert t.decide("shadow", t.gather(g, store, REPO, "ci.yml", {}, 1.0))[0] == "would-cut"
    gh.on("publish.yml/runs?branch=v0.9.99rc35", {"workflow_runs": [{"status": "in_progress"}, {"status": "completed"}]})  # cut by hand in Core's own workflow
    assert "nothing new" in t.decide("shadow", t.gather(g, store, REPO, "ci.yml", {}, 1.0))[1]
    gh.on("publish.yml/runs?branch=v0.9.99rc35", 502)
    assert "the Publish run of v0.9.99rc35" in t.decide("shadow", t.gather(g, store, REPO, "ci.yml", {}, 1.0))[1]
    gh.on("release list", 502)
    assert "the published versions" in t.decide("shadow", t.gather(g, store, REPO, "ci.yml", {}, 1.0))[1]


def test_perf_and_breaking_feat_count_as_user_facing():
    assert t.user_facing(["perf(core): faster", "feat!: drop", "fix(a)!: b", "refactor: c", "feature: d"]) == ["perf(core): faster", "feat!: drop", "fix(a)!: b"]


@pytest.mark.parametrize("field,value,needle", [
    ("frozen", "scope release", "merge freeze"), ("drive", "a release command is running", "release command"),
    ("previous", "the previous build 0.9.99rc3 failed and is unresolved", "failed and is unresolved"), ("load", 25.0, "load 25.0 is at or above 25"),
    ("unreadable", "the tags (boom)", "fails closed")])
def test_each_skip_rule_names_its_reason(field, value, needle):
    f = t.Facts(sha=A, since="v1", subjects=["fix: x"], tags=["v0.9.99rc3"], bar=25.0, **{field: value})
    action, reason, _, _ = t.decide("shadow", f)
    assert action == "skipped" and needle in reason


def test_a_busy_machine_or_a_freeze_reads_no_github(gh):
    g = Gh(gh, repo=REPO)
    assert t.gather(g, None, REPO, "ci.yml", {}, 40.0, bar=40.0).load == 40.0 and gh.calls == []


def test_off_decides_nothing_and_live_decides_by_the_shadow_rules():
    assert t.decide("off", t.Facts(sha=A, subjects=["fix: x"]))[0] == "off"
    f = t.Facts(sha=A, since="v0.9.99rc3", subjects=["fix: x"], tags=["v0.9.98", "v0.9.99rc3"])
    assert t.decide("live", f) == t.decide("shadow", f) and t.decide("live", f)[2] == "0.9.99rc4"


def test_the_setting_defaults_to_shadow_and_rejects_unknown_values():
    assert t.RcTimerSettings().rc_timer == "shadow"
    with pytest.raises(ValueError):
        t.RcTimerSettings(rc_timer="auto")


def test_slots_run_round_the_clock_by_default_and_over_midnight():
    assert t.RcTimerSettings().rc_timer_hours == "0-24"
    assert t.slot_of(at(2, 15)) == "2026-12-20 02:15" and t.slot_of(at(23, 59, 59)) == "2026-12-20 23:45"
    assert t.slot_of(at(23, 59, 59) + 1) == "2026-12-21 00:00"


def test_slots_with_seven_to_twenty_three():
    assert t.slot_of(NOW, "7-23") == "2026-12-20 15:15" and t.slot_of(at(2, 15), "7-23") is None
    assert t.slot_of(at(7), "7-23") == "2026-12-20 07:00" and t.slot_of(at(6, 59, 59), "7-23") is None
    assert t.slot_of(at(22, 59, 59), "7-23") == "2026-12-20 22:45" and t.slot_of(at(23), "7-23") is None


def test_a_window_may_run_over_midnight():
    slots = [t.slot_of(at(hour), "22-6") for hour in (21, 22, 0, 5, 6)]
    assert [bool(s) for s in slots] == [False, True, True, True, False]


@pytest.mark.parametrize(("day", "hours", "count"), [
    ((2027, 3, 28), "0-24", 92), ((2027, 10, 31), "0-24", 100), ((2027, 3, 28), "7-23", 64), ((2027, 10, 31), "7-23", 64),
    ((2027, 3, 28), "0-6", 20), ((2027, 10, 31), "0-6", 28)])
def test_daylight_saving_days_have_every_slot_once(day, hours, count):
    start = datetime(*day, tzinfo=t.TZ).timestamp()
    end = datetime(day[0], day[1], day[2] + 1, tzinfo=t.TZ).timestamp() if day[1] == 3 else datetime(2027, 11, 1, tzinfo=t.TZ).timestamp()
    slots = [s for s in (t.slot_of(now, hours) for now in range(int(start), int(end), 15 * 60)) if s]
    assert len(slots) == len(set(slots)) == count


@pytest.mark.parametrize("value", ["", "7", "7-25", "24-6", "7-7", "7:00-23:00", "-1-5", "a-b"])
def test_invalid_hours_are_refused_with_a_clear_message(value):
    with pytest.raises(ValueError, match='rc_timer_hours must be "OPEN-CLOSE"'):
        t.RcTimerSettings(rc_timer_hours=value)


def test_a_slot_at_night_decides_by_default_and_is_skipped_with_seven_to_twenty_three(rt, gh, tmp_path, monkeypatch):
    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    facts_for(gh, [run(3, A), lane(4, A)])
    logs = []
    monkeypatch.setenv("SM_HEINZEL__RC_TIMER_HOURS", "7-23")
    day = make(tmp_path, monkeypatch, gh)
    assert t.slot(day, at(2, 15), {}, "ci.yml", logs.append, logs.append) is None and logs == []
    assert t.evaluate(day, at(2, 15), {}, "ci.yml", 1.0).render()[1] == "slots: 7-23 Europe/Berlin (rc_timer_hours), closed now"
    decision = t.slot(rt, at(2, 15), {}, "ci.yml", logs.append, logs.append)
    assert decision.action == "would-cut" and decision.slot == "2026-12-20 02:15" and decision.hours == "0-24"
    assert decision.render()[1] == "slots: 0-24 Europe/Berlin (rc_timer_hours), open now"


def test_a_slot_logs_once_writes_the_row_and_notes_a_change(rt, gh, tmp_path, monkeypatch):
    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    facts_for(gh, [run(3, A), lane(4, A)])
    logs, notes = [], []
    first = t.slot(rt, NOW, {}, "ci.yml", logs.append, notes.append)
    assert first.action == "would-cut" and logs[0].startswith("rc timer (shadow): would cut 0.9.99rc4 on aaaaaaaa") and len(notes) == 1
    row = json.loads((tmp_path / t.STATE_FILE).read_text())
    assert row["slot"] == "2026-12-20 15:15" and row["action"] == "would-cut" and row["sha"] == A
    assert t.slot(rt, NOW + 60, {}, "ci.yml", logs.append, notes.append) is None and len(logs) == 1  # same slot
    again = t.slot(rt, NOW + 900, {}, "ci.yml", logs.append, notes.append)
    assert again and len(logs) == 2 and len(notes) == 1  # same line: logged, not noted again
    assert row["since"] == int(NOW) and json.loads((tmp_path / t.STATE_FILE).read_text())["since"] == int(NOW)  # rc-due reads it
    assert gh.writes() == []


# ----------------------------------------------------------------------------- live: the drive
@pytest.fixture
def drive(tmp_path, monkeypatch, gh):
    """A live runtime with a fake spawn, liveness, process start time, stop, alarms and audit log; the state directory is
    TMP_PATH."""
    from steuermaschine_heinzel.native.queue_lib import overrides, wire

    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setenv("SM_HEINZEL__RC_TIMER", "live")
    d = SimpleNamespace(rt=make(tmp_path, monkeypatch, gh), spawned=[], alarms={}, audit=[], running={}, stops=[], logs=[], notes=[], fail=None,
                        pid=4242)

    def spawn(argv, log):
        if d.fail:
            raise d.fail
        d.spawned.append(argv)
        d.running[d.pid] = "Mon Dec 21 15:20:00 2026"
        return d.pid

    monkeypatch.setattr(t, "spawn", spawn)
    monkeypatch.setattr(t, "alive", lambda pid: pid in d.running)
    monkeypatch.setattr(t, "proc_start", lambda pid: d.running.get(pid, ""))
    monkeypatch.setattr(t, "stop", lambda pid, sig: d.stops.append((pid, sig)))
    monkeypatch.setattr(wire, "raise_alarm", lambda key, level, text, source="queue": d.alarms.__setitem__(key, (level, text)))
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": d.alarms.pop(key, None) is not None)
    monkeypatch.setattr(overrides, "auto_audit", lambda action, **fields: d.audit.append({"action": action, **fields}))
    d.tick = lambda now: t.slot(d.rt, now, {}, "ci.yml", d.logs.append, d.notes.append)
    d.end = lambda code: (tmp_path / t.DRIVE_EXIT).write_text(f"{code}\n") or d.running.pop(d.pid, None)
    d.state = lambda: json.loads((tmp_path / t.DRIVE_STATE).read_text())
    d.ack = lambda at: d.rt.providers.store.save("alarms", "acks", {t.FAILED_ALARM: at})
    return d


def test_live_starts_exactly_one_drive_of_the_next_rc_with_the_drafted_intro(drive, gh, tmp_path):
    assert drive.rt.settings.get("rc_timer") == "live"
    facts_for(gh, [run(3, A), lane(4, A)], ["feat(x): new thing (#2)", "fix: a bug (#3)", "ci: tune (#4)", "docs: y (#5)"])
    got = drive.tick(NOW)
    assert got.action == "cut" and got.version == "0.9.99rc4" and got.pid == 4242 and len(drive.spawned) == 1
    argv = drive.spawned[0]
    assert argv[:2] == ["/bin/sh", "-c"] and argv[3:5] == [str(tmp_path / t.DRIVE_PID), str(tmp_path / t.DRIVE_EXIT)]
    assert argv[6:] == ["-m", "steuermaschine.app", "release", "drive", "0.9.99rc4", "--intro", "New thing; A bug."]
    lock = json.loads((tmp_path / t.DRIVE_LOCK).read_text())
    assert lock["pid"] == 4242 and lock["version"] == "0.9.99rc4" and lock["sha"] == A and lock["started"] == "Mon Dec 21 15:20:00 2026"
    row = json.loads((tmp_path / t.STATE_FILE).read_text())
    assert row["action"] == "cut" and row["pid"] == 4242 and row["intro"] == "New thing; A bug."
    assert [a["action"] for a in drive.audit] == ["rc-timer-cut"] and drive.audit[0]["outcome"] == "started" and drive.audit[0]["green_sha"] == A
    assert drive.logs[0].startswith("rc timer (live): cut 0.9.99rc4, main green at aaaaaaaa when decided (sm release drive, pid 4242)")
    assert len(drive.notes) == 1 and gh.writes() == [] and drive.alarms == {}


def test_the_wrapper_records_its_own_pid_and_the_exit_code(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    argv = t.drive_argv("0.9.99rc4", "x")
    script = [*argv[:5], "/bin/sh", "-c", "exit 75"]
    subprocess.run(script, check=True)
    assert int((tmp_path / t.DRIVE_PID).read_text()) > 0 and (tmp_path / t.DRIVE_EXIT).read_text().strip() == "75"


def test_live_never_starts_a_second_drive_while_one_holds_the_lock(drive, gh, tmp_path):
    facts_for(gh, [run(3, A), lane(4, A)])
    assert drive.tick(NOW).action == "cut"
    calls = len(gh.calls)
    later = drive.tick(NOW + 900)  # the next slot, still would-cut on GitHub: the running drive wins and GitHub is not read
    assert later.action == "skipped" and "drive of 0.9.99rc4 runs (pid 4242" in later.reason and len(drive.spawned) == 1
    assert len(gh.calls) == calls
    assert t.take_lock({"pid": 0}) is False and len(drive.spawned) == 1


def test_a_lock_without_a_pid_is_a_drive_being_started_then_the_wrapper_pid_counts(drive, tmp_path):
    (tmp_path / t.DRIVE_LOCK).write_text(json.dumps({"pid": 0, "version": "0.9.99rc4", "at": int(NOW)}))
    assert "is starting" in t.drive_running(NOW + 60)
    # the tick died after the spawn: the wrapper's own pid file still names the drive, no false ALERT
    (tmp_path / t.DRIVE_PID).write_text("4242\n")
    drive.running[4242] = ""
    assert "runs (pid 4242" in t.drive_running(NOW + 3600) and t.settle(None, NOW + 3600, drive.logs.append, drive.notes.append)
    assert drive.alarms == {}
    drive.running.clear()
    (tmp_path / t.DRIVE_PID).unlink()
    assert t.lock_state(NOW + 3600)[2] == "unknown (it never recorded its pid)"


def test_a_drive_that_ends_with_exit_0_is_settled_and_clears_alerts_and_backoff(drive, gh, tmp_path, monkeypatch):
    facts_for(gh, [run(3, A), lane(4, A)])
    drive.alarms[t.FAILED_ALARM] = ("ALERT", "old")
    drive.alarms[t.STUCK_ALARM] = ("ALERT", "old")
    drive.tick(NOW)
    drive.end(0)
    monkeypatch.setenv("SM_HEINZEL__RC_TIMER_HOURS", "7-23")
    drive.rt = make(tmp_path, monkeypatch, gh)
    assert t.slot(drive.rt, at(23, 30), {}, "ci.yml", drive.logs.append, drive.notes.append) is None  # settled outside the slots too
    for name in (t.DRIVE_LOCK, t.DRIVE_EXIT, t.DRIVE_PID):
        assert not (tmp_path / name).exists()
    assert drive.audit[-1] == {"action": "rc-timer-drive-end", "version": "0.9.99rc4", "pid": 4242, "outcome": "exit 0"}
    assert drive.alarms == {} and "ended with exit 0" in drive.logs[-1] and drive.state() == {}


@pytest.mark.parametrize("code,needle", [(1, "exit 1"), (2, "exit 2"), (None, "exit unknown")])
def test_a_failed_drive_raises_the_alert_and_backs_off_until_acknowledged(drive, gh, tmp_path, code, needle):
    facts_for(gh, [run(3, A), lane(4, A)])
    drive.tick(NOW)
    if code is None:
        drive.running.pop(4242)  # it died without writing its exit code
    else:
        drive.end(code)
    second = drive.tick(NOW + 900)  # GitHub still says would-cut: no second drive of the same version
    level, text = drive.alarms[t.FAILED_ALARM]
    assert level == "ALERT" and "sm release drive 0.9.99rc4" in text and needle in text and "sm alarm ack rc-timer-drive-failed" in text
    assert drive.audit[1]["action"] == "rc-timer-drive-end" and needle in drive.audit[1]["outcome"]
    assert not (tmp_path / t.DRIVE_LOCK).exists() and any("failed" in n for n in drive.notes)
    assert second.action == "skipped" and "no new drive of it until sm alarm ack" in second.reason and len(drive.spawned) == 1
    assert drive.tick(NOW + 1800).action == "skipped" and len(drive.spawned) == 1  # every later slot too
    drive.ack(NOW + 1900)
    assert drive.tick(NOW + 2700).action == "cut" and len(drive.spawned) == 2  # the owner acknowledged: one more try
    drive.end(1)
    assert drive.tick(NOW + 3600).action == "skipped" and len(drive.spawned) == 2  # failed again: the ack is gone, it backs off again
    assert drive.rt.providers.store.load("alarms", "acks") == {}


def test_a_failure_of_another_version_does_not_hold_the_next_one(drive, gh, tmp_path):
    (tmp_path / t.DRIVE_STATE).write_text(json.dumps({"failed": {"version": "0.9.99rc3", "at": int(NOW), "outcome": "exit 1"}}))
    facts_for(gh, [run(3, A), lane(4, A)])
    assert drive.tick(NOW).action == "cut"


def test_exit_75_runs_the_same_drive_again_at_the_next_slot_a_bounded_number_of_times(drive, gh, tmp_path, monkeypatch):
    facts_for(gh, [run(3, A), lane(4, A)])
    monkeypatch.setattr(t.os, "getloadavg", lambda: (1.0, 0.0, 0.0))
    assert drive.tick(NOW + 900).action == "cut"
    calls = len(gh.calls)
    # the drive left its own unfinished receipt: the normal path would skip on it, the re-run resumes it
    monkeypatch.setattr(t, "local_state", lambda store: ("", "", "the previous build 0.9.99rc4 stopped unfinished"))
    for n in range(1, t.RETRIES + 1):
        drive.end(75)
        again = drive.tick(NOW + 900 * (n + 1))
        assert again.action == "cut" and again.version == "0.9.99rc4" and f"({n}/{t.RETRIES})" in again.reason, n
        assert drive.spawned[-1] == drive.spawned[0] and t.FAILED_ALARM not in drive.alarms
        assert json.loads((tmp_path / t.DRIVE_LOCK).read_text())["retries"] == n
    assert len(gh.calls) == calls  # a re-run reads no GitHub: the same command again
    drive.end(75)
    over = drive.tick(NOW + 900 * (t.RETRIES + 2))
    assert over.action == "skipped" and len(drive.spawned) == t.RETRIES + 1
    assert f"exit 75 after {t.RETRIES} re-runs" in drive.alarms[t.FAILED_ALARM][1] and drive.state()["retry"] is None


def test_a_re_run_waits_for_the_load_a_freeze_or_another_failed_rc(drive, gh, tmp_path, monkeypatch):
    (tmp_path / t.DRIVE_STATE).write_text(json.dumps({"retry": {"version": "0.9.99rc4", "sha": A, "intro": "X.", "count": 1}}))
    for local, load, needle in [(("", "", ""), 30.0, "load 30.0"), (("scope release", "", ""), 1.0, "merge freeze"),
                                (("", "", "the previous build 0.9.99rc3 failed and is unresolved"), 1.0, "0.9.99rc3 failed")]:
        monkeypatch.setattr(t, "local_state", lambda store, local=local: local)
        got = t.rerun(drive.rt, {"version": "0.9.99rc4", "sha": A, "intro": "X.", "count": 1}, NOW, load=load)
        assert got.action == "skipped" and needle in got.reason and "re-run of 0.9.99rc4 after exit 75 waits" in got.reason
    monkeypatch.setattr(t, "local_state", lambda store: ("", "", ""))
    t.slot(drive.rt, NOW, {"sonar": "the Sonar ratings of main at d813900e are red (run 5): sm alarm list"}, "ci.yml", drive.logs.append, drive.notes.append)
    assert "waits: main is red: the Sonar ratings of main at d813900e are red" in json.loads((tmp_path / t.STATE_FILE).read_text())["line"]
    assert drive.spawned == []


# ----------------------------------------------------------------------------- the load
def loaded(monkeypatch, *loads):
    """The timer's measure answers LOADS one after the other, the last one for good; how often it was asked."""
    left, asked = list(loads), []
    monkeypatch.setattr(t, "load_now", lambda rt: asked.append(1) or (left.pop(0) if len(left) > 1 else left[0]))
    return asked


def configured(drive, tmp_path, monkeypatch, gh, **settings):
    for name, value in settings.items():
        monkeypatch.setenv(f"SM_HEINZEL__{name.upper()}", str(value))
    drive.rt = make(tmp_path, monkeypatch, gh)


@pytest.mark.parametrize("setting,bar", [(30, 30.0), (60, lock.MAX_LOAD), (0, 0.0)])
def test_the_drive_goes_by_the_run_locks_start_bar_and_measure(drive, gh, tmp_path, monkeypatch, setting, bar):
    configured(drive, tmp_path, monkeypatch, gh, lock_start_load=setting, lock_load_root="/code")
    with using(drive.rt):
        policy = lock.policy(drive.rt.settings, drive.rt.providers.commands, drive.rt.providers.clock)
    assert t.load_bar(drive.rt) == policy.start_load == bar
    table = "  1 0 0.0 /sbin/launchd\n 10 1 250.0 /code/x/pytest\n 11 1 900.0 mds_stores\n"
    commands = SimpleNamespace(run=lambda argv, timeout: SimpleNamespace(rc=0, out=table))
    machine = SimpleNamespace(settings=drive.rt.settings, providers=SimpleNamespace(commands=commands))
    monkeypatch.setattr(t.os, "getloadavg", lambda: (99.0, 99.0, 99.0))
    assert t.load_now(machine) == 2.5  # our own processes, not the indexer, as every start bar


def test_a_slot_skipped_for_the_load_is_decided_again_within_minutes(drive, gh, tmp_path, monkeypatch):
    facts_for(gh, [run(3, A), lane(4, A)])
    asked = loaded(monkeypatch, 50.0, 51.0, 3.0)
    first = drive.tick(at(15, 15))
    assert first.action == "skipped" and first.busy and first.reason.startswith("load 50.0 is at or above 12")
    assert drive.tick(at(15, 17)) is None and len(asked) == 1
    assert drive.tick(at(15, 18)).busy and len(drive.logs) == len(drive.notes) == 1  # still busy: nothing new to say
    assert drive.tick(at(15, 20)) is None and drive.spawned == []
    assert drive.tick(at(15, 21)).action == "cut" and len(drive.spawned) == 1 and len(drive.logs) == 2
    assert drive.tick(at(15, 25)) is None and len(drive.spawned) == 1  # the slot is spent


@pytest.mark.parametrize("local", [("scope release", "", ""), ("", "a release command is running", ""),
                                   ("", "", "the previous build 0.9.99rc3 failed and is unresolved")])
def test_only_the_load_is_decided_again_and_every_other_rule_still_holds_then(drive, gh, monkeypatch, local):
    facts_for(gh, [run(3, A), lane(4, A)])
    loaded(monkeypatch, 50.0, 1.0)
    monkeypatch.setattr(t, "local_state", lambda store: local)
    assert drive.tick(at(15, 15)).busy
    again = drive.tick(at(15, 18))
    assert again.action == "skipped" and not again.busy and "load" not in again.reason
    assert drive.tick(at(15, 22)) is None and drive.spawned == []


def test_a_re_run_held_by_the_load_starts_within_the_slot(drive, tmp_path, monkeypatch):
    (tmp_path / t.DRIVE_STATE).write_text(json.dumps({"retry": {"version": "0.9.99rc4", "sha": A, "intro": "X.", "count": 1}}))
    loaded(monkeypatch, 50.0, 1.0)
    assert drive.tick(at(15, 15)).busy and drive.spawned == []
    assert drive.tick(at(15, 18)).action == "cut" and len(drive.spawned) == 1


def test_no_load_holds_a_cut_on_a_release_branch_but_a_red_main_does(drive, gh, tmp_path, monkeypatch):
    configured(drive, tmp_path, monkeypatch, gh, rc_path="branch")
    monkeypatch.setattr(t.rc_follow, "resume", lambda store: False)
    monkeypatch.setattr(t.rc_follow, "unasked_tags", lambda rt: [])
    monkeypatch.setattr(t, "main_tip", lambda gh, repo: A)
    gh.on("actions/variables/RELEASE_CHANNELS", {"value": "rc"})
    loaded(monkeypatch, 500.0)
    facts_for(gh, [run(5, B, "failure"), run(3, A), lane(4, A)])
    red = drive.tick(at(15, 15))
    assert red.action == "skipped" and "main is red" in red.reason and not red.busy and drive.spawned == []
    facts_for(gh, [run(3, A), lane(4, A)])
    assert drive.tick(at(15, 30)).action == "cut" and drive.spawned[0][-1] == "build"
    assert t.rerun(drive.rt, {"version": "0.9.99rc4", "sha": A, "count": 1}, at(15, 45), load=500.0).reason.find("load") == -1


def test_a_reused_pid_counts_as_an_ended_drive(drive, gh, tmp_path):
    facts_for(gh, [run(3, A), lane(4, A)])
    drive.tick(NOW)
    drive.running[4242] = "Tue Dec 22 03:00:00 2026"  # after a reboot another process got the pid
    assert t.lock_state(NOW + 600)[2] == "unknown (pid 4242 now belongs to another process)"
    t.settle(drive.rt.providers.store, NOW + 600, drive.logs.append, drive.notes.append)
    assert not (tmp_path / t.DRIVE_LOCK).exists() and "another process" in drive.alarms[t.FAILED_ALARM][1]


def test_a_hung_drive_is_stopped_with_the_stuck_alert_then_settled(drive, gh, tmp_path):
    import signal

    facts_for(gh, [run(3, A), lane(4, A)])
    drive.tick(NOW)
    late = NOW + t.DRIVE_MAX_SECONDS + 60
    assert "longer than 12 h" in t.drive_running(late)
    assert "longer than 12 h" in t.settle(drive.rt.providers.store, late, drive.logs.append, drive.notes.append)
    assert drive.stops == [(4242, signal.SIGTERM)] and drive.alarms[t.STUCK_ALARM][0] == "ALERT"
    assert drive.audit[-1]["action"] == "rc-timer-drive-stuck"
    t.settle(drive.rt.providers.store, late + 60, drive.logs.append, drive.notes.append)
    assert drive.stops[-1] == (4242, signal.SIGKILL)  # still there: killed
    drive.running.pop(4242)
    t.settle(drive.rt.providers.store, late + 120, drive.logs.append, drive.notes.append)
    assert not (tmp_path / t.DRIVE_LOCK).exists() and "over the 12 h limit" in drive.alarms[t.FAILED_ALARM][1]


@pytest.mark.parametrize("content", ["not json", "[]", json.dumps({"pid": "x", "version": "0.9.99rc4", "at": 1}),
                                     json.dumps({"pid": 1, "version": "0.9.99rc4", "at": "noon"}),
                                     json.dumps({"pid": 0, "version": "0.9.99rc4", "at": 4e10}),
                                     json.dumps({"pid": 1, "version": "0.9.99", "at": 1})])
def test_a_malformed_lock_raises_the_stuck_alert_and_is_removed(drive, gh, tmp_path, content):
    (tmp_path / t.DRIVE_LOCK).write_text(content)
    assert "fails closed" in t.drive_running(NOW)
    facts_for(gh, [run(3, A), lane(4, A)])
    got = drive.tick(NOW)
    assert drive.alarms[t.STUCK_ALARM][0] == "ALERT" and "removed" in drive.alarms[t.STUCK_ALARM][1]
    assert got.action == "cut" and len(drive.spawned) == 1  # recovered without a hand edit


def test_a_drive_that_cannot_start_raises_the_alert_frees_the_lock_and_backs_off(drive, gh, tmp_path):
    facts_for(gh, [run(3, A), lane(4, A)])
    drive.fail = OSError("no exec")
    got = drive.tick(NOW)
    assert got.action == "cut-failed" and "could not start" in got.reason and drive.spawned == []
    assert drive.alarms[t.FAILED_ALARM][0] == "ALERT" and not (tmp_path / t.DRIVE_LOCK).exists()
    assert drive.audit[-1]["action"] == "rc-timer-cut" and drive.audit[-1]["outcome"].startswith("could not start")
    drive.fail = None
    assert drive.tick(NOW + 900).action == "skipped" and drive.spawned == []


def test_a_green_push_run_beside_the_lane_hides_no_red_lane(gh):
    """Review of c1635989, S1: T1's lane is red, T2 was merged beside it, and T2's push run is green."""
    gh.on("run list", [run(5, B), lane(4, A, "failure"), run(3, A), lane(2, "c" * 40), run(1, "c" * 40)])
    assert t.read_main(Gh(gh, repo="o/r"), "o/r", "ci.yml", {})[0] == f"run 4 at {A[:8]} failure"
    gh.on("run list", [lane(6, B), run(5, B), lane(4, A, "failure"), run(3, A)])  # the lane of T2 has A in it, and is green
    assert t.read_main(Gh(gh, repo="o/r"), "o/r", "ci.yml", {})[:2] == ("", B)
    gh.on("run list", [lane(6, B), run(5, B, "failure"), run(3, A)])
    assert t.read_main(Gh(gh, repo="o/r"), "o/r", "ci.yml", {})[0] == f"run 5 at {B[:8]} failure"


def test_a_cut_that_waited_for_main_alone_is_decided_again_at_the_next_tick_of_its_slot(drive, gh, tmp_path):
    """A main that turned green a minute after the slot's decision waited up to a quarter of an hour for the next slot."""
    facts_for(gh, [run(5, B, "failure"), run(3, A), lane(4, A)])
    assert drive.tick(NOW).reason.startswith("main is red") and json.loads((tmp_path / t.STATE_FILE).read_text())["waits_main"] is True
    said = len(drive.logs)
    assert drive.tick(NOW + 60).action == "skipped" and len(drive.logs) == said  # looked again, and nothing new to say
    facts_for(gh, [run(6, B), lane(7, B)])
    assert drive.tick(NOW + 120).action == "cut" and json.loads((tmp_path / t.STATE_FILE).read_text())["waits_main"] is False
    assert drive.tick(NOW + 180) is None  # decided: once per slot, as ever


def test_a_cut_off_compare_gives_no_intro_and_a_dash_intro_is_kept_a_value(drive, gh):
    facts_for(gh, [run(3, A), lane(4, A)])
    gh.on("/compare/", {"commits": [{"commit": {"message": "fix: a"}}], "total_commits": 300})
    got = drive.tick(NOW)
    assert got.action == "cut" and got.intro == "" and "--intro" not in drive.spawned[0]
    assert t.safe_intro("--verbose works.") == "Changes: --verbose works." and t.safe_intro("Fine.") == "Fine."


@pytest.mark.parametrize("facts", [
    {"runs": [run(5, B, "failure"), run(3, A), lane(4, A)]},  # red main
    {"runs": [run(3, A), run(4, A, "failure", "CI macOS main", "workflow_dispatch")]},  # no macOS-green commit
    {"runs": [run(3, A), lane(4, A)], "subjects": ["ci: x (#1)", "docs: y (#2)"]},  # nothing user-facing
    {"runs": [run(3, A), lane(4, A)], "subjects": []},  # nothing new
    {"runs": [run(3, A), lane(4, A)], "load": 30.0}])
def test_live_starts_nothing_when_a_skip_rule_holds(drive, gh, facts, monkeypatch):
    load = facts.pop("load", 1.0)
    facts_for(gh, facts.pop("runs"), **facts)
    monkeypatch.setattr(t.os, "getloadavg", lambda: (load, 0.0, 0.0))
    got = drive.tick(NOW)
    assert got.action == "skipped" and drive.spawned == [] and drive.audit == []


@pytest.mark.parametrize("local", [("scope release", "", ""), ("", "a release command is running", ""),
                                   ("", "", "the previous build 0.9.99rc3 failed and is unresolved")])
def test_live_starts_nothing_under_a_freeze_a_running_drive_or_a_failed_rc(drive, gh, monkeypatch, local):
    facts_for(gh, [run(3, A), lane(4, A)])
    monkeypatch.setattr(t, "local_state", lambda store: local)
    assert drive.tick(NOW).action == "skipped" and drive.spawned == []


def test_live_starts_nothing_outside_the_hours(drive, gh, tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HEINZEL__RC_TIMER_HOURS", "7-23")
    drive.rt = make(tmp_path, monkeypatch, gh)
    facts_for(gh, [run(3, A), lane(4, A)])
    assert drive.tick(at(6, 50)) is None and drive.tick(at(23, 0)) is None and drive.spawned == []


def test_shadow_and_off_start_no_drive(drive, gh, tmp_path, monkeypatch):
    facts_for(gh, [run(3, A), lane(4, A)])
    for mode in ("shadow", "off"):
        monkeypatch.setenv("SM_HEINZEL__RC_TIMER", mode)
        got = t.slot(make(tmp_path, monkeypatch, gh), NOW if mode == "shadow" else NOW + 900, {}, "ci.yml", drive.logs.append, drive.notes.append)
        assert got.action == ("would-cut" if mode == "shadow" else "off") and not got.intro
    assert drive.spawned == [] and drive.audit == [] and not (tmp_path / t.DRIVE_LOCK).exists()


def test_the_intro_follows_the_release_train_rule():
    assert t.intro(["feat(a): one (#1)", "ci: two (#2)", "perf: three (#3)"]) == "One; Three."
    assert t.intro(["fix: a", "fix: b", "fix: c", "fix: d", "feat: e"]) == "A; B; C; D; and 1 more."


def test_the_drive_argv_runs_this_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    argv = t.drive_argv("0.9.99rc4", "Text.")
    assert argv[5] == t.sys.executable and argv[-4:] == ["drive", "0.9.99rc4", "--intro", "Text."]
    assert t.drive_argv("0.9.99rc4", "")[-1] == "0.9.99rc4"


def test_process_helpers_read_real_processes(tmp_path):
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        assert t.alive(child.pid) is True
        t.stop(child.pid, 15)
        deadline = t.time.time() + 5
        while t.alive(child.pid) and t.time.time() < deadline:
            t.time.sleep(0.05)
        assert t.alive(child.pid) is False
    finally:
        child.kill()
    t.stop(child.pid, 15)  # gone: no error


def test_proc_start_asks_ps_through_the_runner(monkeypatch):
    from steuermaschine.protocols import Result

    calls = []
    answers = iter([Result(0, "Mon Dec 21 15:20:00 2026\n"), Result(1, ""), RuntimeError("no ps")])

    def run(argv, timeout=None, **kwargs):
        calls.append(argv)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(t, "runtime", lambda: SimpleNamespace(providers=SimpleNamespace(commands=SimpleNamespace(run=run))))
    assert t.proc_start(7) == "Mon Dec 21 15:20:00 2026" and t.proc_start(7) == "" and t.proc_start(7) == ""
    assert calls[0] == ["ps", "-o", "lstart=", "-p", "7"]


def test_the_previous_failed_rc_and_a_held_lock_are_read_from_the_release_files(tmp_path, monkeypatch):
    monkeypatch.undo()
    state = tmp_path / "release"
    state.mkdir()
    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setattr(t, "local_state", t.__dict__["local_state"])
    (state / "v0.9.99rc3.json").write_text(json.dumps({"finished": True, "accepted": True}))
    (state / "v0.9.99rc4.json").write_text(json.dumps({"finished": True, "accepted": False}))
    from steuermaschine_heinzel.native.queue_lib import hzlib

    monkeypatch.setattr(hzlib, "merge_frozen", lambda: False)
    assert "0.9.99rc4 failed and is unresolved" in t.local_state(None)[2]
    (state / "v0.9.99rc4.json").write_text(json.dumps({"finished": True, "accepted": False, "absorbed_by": "0.9.99rc5"}))
    assert t.local_state(None) == ("", "", "")
    (state / "v0.9.99rc4.json").write_text(json.dumps({"version": "0.9.99rc4"}))
    assert "stopped unfinished" in t.local_state(None)[2]


def test_the_command_prints_the_decision_and_dispatches_nothing(rt, gh, monkeypatch):
    facts_for(gh, [run(3, A), lane(4, A)])
    monkeypatch.setattr(queue_cmd, "_queue", lambda: SimpleNamespace(load=lambda: {}, ci_workflow=lambda: "ci.yml"))
    out = invoke(rt, ["release", "rc-timer"])
    assert out.exit_code == 0 and "rc timer (shadow): would cut 0.9.99rc4 on aaaaaaaa" in out.stdout and gh.writes() == []


def test_the_queue_tick_hook_never_stops_merges(monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import queue_daemon as q

    lines = []
    monkeypatch.setattr(q, "log", lines.append)
    monkeypatch.setattr(q, "load", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    q.record_rc_timer(NOW)
    assert lines and lines[0].startswith("rc timer failed")


def test_lock_held_probes_a_flock_without_keeping_it(tmp_path):
    import fcntl

    path = tmp_path / "x.lock"
    assert t.lock_held(path) is False  # missing file
    path.write_text("")
    assert t.lock_held(path) is False
    with path.open() as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert t.lock_held(path) is True
    assert t.lock_held(path) is False


def test_local_state_reads_freeze_pending_dispatch_running_drive_and_bad_receipts(tmp_path, monkeypatch):
    import fcntl

    from steuermaschine_heinzel.native.queue_lib import hzlib

    monkeypatch.undo()
    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setattr(hzlib, "merge_frozen", lambda: True)
    monkeypatch.setattr(hzlib, "freeze_scope", lambda: "release")
    store = SimpleNamespace(load=lambda kind, key: {"pending": {"at": "10:00", "version": "0.9.99rc4"}})
    frozen, drive, _ = t.local_state(store)
    assert frozen == "scope release" and "unconfirmed" in drive

    def boom():
        raise RuntimeError("bad")

    monkeypatch.setattr(hzlib, "merge_frozen", boom)
    assert t.local_state(None)[0].startswith("unreadable")
    monkeypatch.setattr(hzlib, "merge_frozen", lambda: False)

    (tmp_path / "release.lock").write_text("")
    with (tmp_path / "release.lock").open() as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert t.local_state(None)[1] == "a release command is running"

    state = tmp_path / "release"
    state.mkdir()
    (state / "v0.9.99rc4.json").write_text("not json")
    assert "cannot be read" in t.local_state(None)[2]
    (state / "v0.9.99rc4.json").write_text("[]")
    assert "cannot be read" in t.local_state(None)[2]
    (state / "v0.9.99rc4.json").write_text(json.dumps({"version": "0.9.99rc4"}))
    (state / "v0.9.99rc4.lock").write_text("")
    with (state / "v0.9.99rc4.lock").open() as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        frozen, drive, previous = t.local_state(None)
    assert drive == "the release drive of 0.9.99rc4 is running" and previous == ""


def test_main_reading_odd_cases(gh):
    g = Gh(gh, repo=REPO)
    gh.on("run list", [])
    assert t.read_main(g, REPO, "ci.yml", {})[2].startswith("main's runs (")
    # cancelled and skipped runs are passed over; without a macOS lane the push run alone decides
    gh.on("run list", [run(7, C, "cancelled"), run(6, B, "skipped"), run(5, A)])
    assert t.read_main(g, REPO, "ci.yml", {}) == ("", A, "")


def test_unreadable_tags_last_tag_and_compare_fail_closed(gh):
    g = Gh(gh, repo=REPO)
    gh.on("run list", [run(3, A), lane(4, A)])
    gh.on("git/matching-refs/tags/v", "")
    f = t.gather(g, None, REPO, "ci.yml", {}, 1.0)
    assert f.unreadable.startswith("the tags (") and t.decide("shadow", f)[0] == "skipped"
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.98\n").on("release list", [{"tagName": "v0.9.98", "isDraft": False}])
    gh.on("/compare/", {"nope": 1})
    assert t.gather(g, None, REPO, "ci.yml", {}, 1.0).unreadable.startswith("the commits since v0.9.98")


def test_the_queue_tick_hook_runs_the_timer_with_the_main_failure_pin(monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import queue_daemon as q

    calls = []
    monkeypatch.setattr(q, "load", lambda: {"main_failure": {"databaseId": 1}})
    monkeypatch.setattr(q.core_facts, "at_main", lambda: SimpleNamespace(workflow_file="ci.yml"))
    monkeypatch.setattr(t, "slot", lambda *args: calls.append(args))
    monkeypatch.setattr("steuermaschine.native.runtime", lambda: "rt")
    q.record_rc_timer(NOW)
    assert calls and calls[0][1:4] == (NOW, {"databaseId": 1}, "ci.yml")


def test_a_queue_tick_crossing_a_slot_boundary_can_cut_in_the_new_slot(drive, gh, tmp_path, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import auto_arm, batch_queue
    from steuermaschine_heinzel.native.queue_lib import queue_daemon as q

    clock = drive.rt.providers.clock
    clock.t = at(15, 29, 15)
    monkeypatch.setattr(q, "time", SimpleNamespace(time=clock.now))
    monkeypatch.setattr(q, "load", lambda: {"items": []})
    monkeypatch.setattr(q, "log", drive.logs.append)
    monkeypatch.setattr(q.hzlib, "load", lambda *_: None)
    monkeypatch.setattr(q.hzlib, "note", drive.notes.append)
    monkeypatch.setattr(q.core_facts, "at_main", lambda: SimpleNamespace(workflow_file="ci.yml"))
    monkeypatch.setattr(q.sonar_main, "red", lambda _: "")
    monkeypatch.setattr(q.sonar_main, "tick", lambda _: clock.sleep(50))
    monkeypatch.setattr(t, "load_now", lambda _: 0.0)
    for module in (q.unacquired, q.held_main, q.standstill, q.closed_rows, q.red_alarm, auto_arm):
        monkeypatch.setattr(module, "tick", lambda *args: None)
    monkeypatch.setattr(batch_queue, "batch_tick", lambda _: None)
    for name in ("_main_rerun", "recheck_needs_work", "rebind_reviewed", "record_pin_hold", "merge_direct", "record_flaky_main",
                 "record_stale", "record_release_workflows", "record_sm_main", "renew_beads", "record_asks", "record_beadlint", "record_stall_wake"):
        monkeypatch.setattr(q, name, lambda *args, **kwargs: None)

    facts_for(gh, [run(3, A), lane(4, A)])
    state = tmp_path / t.STATE_FILE
    state.write_text(json.dumps({"slot": t.slot_of(clock.now())}))
    with using(drive.rt):
        q.tick()

    row = json.loads(state.read_text())
    assert row["slot"] == t.slot_of(at(15, 30, 5))
    assert row["action"] == "cut" and len(drive.spawned) == 1


# ----------------------------------------------------------------------------- RCA 2026-12-21: RC due, mode mismatch
def test_live_keeps_the_rc_due_since_while_the_cut_cannot_start_and_clears_it_while_a_drive_runs(drive, gh, tmp_path):
    from steuermaschine_heinzel.native.queue_lib import stall_wake

    facts_for(gh, [run(3, A), lane(4, A)])
    drive.tick(NOW)
    row = lambda: json.loads((tmp_path / t.STATE_FILE).read_text())  # noqa: E731
    assert row()["action"] == "cut" and row()["due_since"] == int(NOW)
    drive.end(1)  # the drive failed: the backoff holds the next cut, nothing drives, the RC stays due
    assert drive.tick(NOW + 900).action == "skipped" and row()["due_since"] == int(NOW)
    assert drive.tick(NOW + 1800).action == "skipped" and row()["due_since"] == int(NOW)
    assert "for 30 min and nothing cut it" in stall_wake.rc_due(row(), NOW + 1800, "", 0.0)
    drive.ack(NOW + 1900)
    drive.tick(NOW + 2700)  # cut again: its drive runs
    assert drive.tick(NOW + 3600).action == "skipped" and row()["due_since"] == 0  # the running drive is not due


def test_a_re_run_after_exit_75_is_due_also_while_it_waits(drive):
    retry = {"version": "0.9.99rc4", "sha": A, "count": 1}
    held = t.rerun(drive.rt, retry, NOW, load=99.0)
    assert held.action == "skipped" and "waits: load 99.0" in held.reason and held.due


@pytest.mark.parametrize(("configured", "running", "row", "alarm"), [
    ("live", "shadow", {"mode": "shadow", "at": "2026-12-21 18:00"}, True),  # 21 Dec: set live at 17:25, the daemon kept shadow
    ("live", "shadow", None, True),
    ("live", "live", {"mode": "shadow"}, False),  # restarted: the next slot prints live
    ("shadow", "shadow", {"mode": "shadow"}, False),
    ("", "shadow", {"mode": "shadow"}, False),  # the setting cannot be read: no alarm on a guess
    ("off", "live", {"mode": "off"}, False),
])
def test_mode_mismatch(configured, running, row, alarm):
    text = t.mode_mismatch(configured, running, row)
    assert bool(text) is alarm
    if alarm:
        assert f"the setting rc_timer is {configured}, but the queue daemon runs {running}" in text and "restart the queue daemon" in text


def test_check_mode_raises_and_clears_the_alert(drive, tmp_path):
    (tmp_path / t.STATE_FILE).write_text(json.dumps({"mode": "shadow", "at": "2026-12-21 18:00"}))
    stale = SimpleNamespace(settings={"rc_timer": "shadow"})
    text = t.check_mode(stale, "live")
    assert drive.alarms[t.MODE_ALARM] == ("ALERT", text) and "its log last printed `rc timer (shadow)` at 2026-12-21 18:00" in text
    assert t.check_mode(SimpleNamespace(settings={"rc_timer": "live"}), "live") == "" and t.MODE_ALARM not in drive.alarms


def test_configured_mode_reads_the_environment_then_the_files_fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HEINZEL__RC_TIMER", "live")
    assert t.configured_mode() == "live"
    monkeypatch.delenv("SM_HEINZEL__RC_TIMER")
    project = tmp_path / "proj"
    project.mkdir()
    file = project / "steuermaschine.toml"
    file.write_text('[project]\nname = "p"\nplugin = "heinzel"\n\n[heinzel]\nrc_timer = "shadow"\n')
    monkeypatch.setenv("STEUERMASCHINE_PROJECT", str(project))
    monkeypatch.setenv("STEUERMASCHINE_USER_CONFIG", str(tmp_path / "none.toml"))
    assert t.configured_mode() == "shadow"
    file.write_text(file.read_text().replace('"shadow"', '"live"'))
    assert t.configured_mode() == "live"  # a changed file is seen without a restart
    file.write_text("[project\n")
    assert t.configured_mode() == ""
    file.write_text('[project]\nname = "p"\nplugin = "heinzel"\n\n[heinzel]\nrc_timer = "bogus"\n')
    assert t.configured_mode() == ""


def test_the_queue_tick_checks_the_mode_after_the_slot(monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import queue_daemon as q

    calls, lines = [], []
    monkeypatch.setattr(q, "log", lines.append)
    monkeypatch.setattr(q, "load", lambda: {})
    monkeypatch.setattr(q.core_facts, "at_main", lambda: SimpleNamespace(workflow_file="ci.yml"))
    monkeypatch.setattr(t, "slot", lambda *args: calls.append("slot"))
    monkeypatch.setattr(t, "check_mode", lambda rt: calls.append(("mode", rt)))
    monkeypatch.setattr("steuermaschine.native.runtime", lambda: "rt")
    q.record_rc_timer(NOW)
    assert calls == ["slot", ("mode", "rt")] and lines == []
    monkeypatch.setattr(t, "check_mode", lambda rt: (_ for _ in ()).throw(RuntimeError("x")))
    q.record_rc_timer(NOW)
    assert lines == ["rc timer mode check failed: RuntimeError('x')"]


# -- a drive stopped by hand while GitHub finished the release (rc20, 22 Dec 2026) -------------------------------------
RC20 = Path(__file__).parent / "fixtures" / "release" / "receipt-0.9.99rc20-stopped.json"
RC20_TAIL = {"databaseId": 50945857782, "status": "completed", "conclusion": "success", "displayTitle": "Release tail v0.9.99rc20",
             "createdAt": "2026-12-22T01:34:22Z"}
RC20_RELEASE = {"tag_name": "v0.9.99rc20", "draft": False, "prerelease": True, "published_at": "2026-12-22T01:34:06Z",
                "assets": [{"name": n} for n in ("acceptance.json", "artifact-manifest.json", "release-record.json")]}


@pytest.fixture
def stopped(tmp_path, monkeypatch, gh):
    """rc20's real receipt (no `finished`), its published release and its hosted tail; GATHER decides from them."""
    from steuermaschine_heinzel.native.queue_lib import hzlib

    (tmp_path / "release").mkdir(exist_ok=True)
    (tmp_path / "release" / "v0.9.99rc20.json").write_text(RC20.read_text())
    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setattr(hzlib, "merge_frozen", lambda: False)
    monkeypatch.setattr(t, "local_state", REAL_LOCAL_STATE)
    world = SimpleNamespace(release=RC20_RELEASE, tail=[RC20_TAIL], marker={"version": "0.9.99rc20", "accepted": True})
    monkeypatch.setattr(hzlib, "ghj", lambda *args, default=None: world.tail if args[:2] == ("run", "list") else world.release or default)
    monkeypatch.setattr(hzlib, "gh", lambda *args: (0, json.dumps(world.marker)))
    world.gather = lambda: facts_for(gh, [run(3, A), lane(4, A)], tags=("v0.9.98", "v0.9.99rc20"))
    return world


def test_the_night_a_stopped_drive_of_a_published_rc_does_not_hold_the_next_cut(stopped):
    assert t.local_state(None)[2] == "the previous build 0.9.99rc20 stopped unfinished"  # the receipt alone, as that night
    facts = stopped.gather()
    assert facts.previous == "" and t.decide("live", facts)[:3:2] == ("would-cut", "0.9.99rc21")
    stopped.tail = [RC20_TAIL | {"status": "in_progress", "conclusion": None}]  # 01:47 UTC: the tail may still run
    stopped.release = RC20_RELEASE | {"assets": RC20_RELEASE["assets"][1:]}
    assert stopped.gather().previous == ""


@pytest.mark.parametrize(("change", "why"), [
    ({"release": None}, "it is not published"),
    ({"release": RC20_RELEASE | {"draft": True}}, "it is not published"),
    ({"tail": None}, "unreadable"),
    ({"tail": [RC20_TAIL | {"conclusion": "failure"}]}, "ended failure"),
    ({"marker": {"version": "0.9.99rc20", "accepted": False}}, "no ACCEPTED verdict"),
])
def test_a_stopped_drive_of_an_rc_that_is_not_out_or_red_still_holds_and_says_why(stopped, change, why):
    vars(stopped).update(change)
    action, reason, version, _sha = t.decide("live", stopped.gather())
    assert (action, version) == ("skipped", "") and reason.startswith("the previous build 0.9.99rc20 stopped unfinished: ") and why in reason


def test_an_unreadable_receipt_still_holds(stopped, tmp_path, monkeypatch):
    monkeypatch.setattr(t, "local_state", lambda store: ("", "", "the previous build 0.9.99rc21 stopped unfinished"))
    assert "is unreadable" in stopped.gather().previous
