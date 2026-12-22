"""Stall predicates on the queue tick and the rationed coordinator wake (consultation 2026-12-21).

The night of 2026-12-20: the RC timer logged "would cut 0.9.99rc18" for 17 slots, `queue-red:1415..1419` waited for the
owner's morning, and nothing woke a coordinator. `rc-due` and `coordinator-idle` are ALERTs with stable keys; the wake
is shadow by default (it logs what it would start) and live starts one rationed headless coordinator."""

import json
import os
from datetime import datetime

import pytest

from steuermaschine_heinzel.native.queue_lib import stall, stall_wake
from steuermaschine_heinzel.native.queue_lib.stall_wake import TZ

SHA = "b6148c85" + "0" * 32


def at(text):
    """Epoch of a Berlin wall-clock time 'YYYY-MM-DD HH:MM'."""
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp()


NOW = at("2026-12-20 22:56")


def row(since, written=None, action="would-cut"):
    return {"action": action, "version": "0.9.99rc18", "sha": SHA, "since": since, "written": NOW if written is None else written}


# ----------------------------------------------------------------------------- rc-due
def test_rc_due_holds_after_two_slots_of_would_cut_on_the_same_commit():
    reason = stall_wake.rc_due(row(NOW - 30 * 60), NOW, "", 0.0)
    assert "would cut 0.9.99rc18 on b6148c85 for 30 min" in reason and "sm release build" in reason


@pytest.mark.parametrize(("case", "args"), [
    ("one slot only", (row(NOW - 15 * 60), NOW, "", 0.0)),
    ("skipped", (row(NOW - 3600, action="skipped"), NOW, "", 0.0)),
    ("a release step runs", (row(NOW - 3600), NOW, "a release command is running", 0.0)),
    ("a build was cut since", (row(NOW - 3600), NOW, "", NOW - 60)),
    ("the row is older than a night", (row(NOW - 10 * 3600, written=NOW - 10 * 3600), NOW, "", 0.0)),
    ("an old row without since", ({"action": "would-cut", "written": NOW}, NOW, "", 0.0)),
    ("no row", (None, NOW, "", 0.0)),
])
def test_rc_due_does_not_hold(case, args):
    assert stall_wake.rc_due(*args) == "", case


def test_rc_due_holds_over_the_closed_hours_on_the_last_slot():
    last = row(at("2026-12-20 21:49"), written=at("2026-12-20 22:45"))
    assert stall_wake.rc_due(last, at("2026-12-21 06:00"), "", 0.0, "7-23")
    assert stall_wake.rc_due(last, at("2026-12-21 06:00"), "", 0.0) == ""  # round the clock: slots are missing, the row is stale
    assert stall_wake.rc_due(last, at("2026-12-20 23:40"), "", 0.0)


@pytest.mark.parametrize("night", [("2027-03-27", "2027-03-28"), ("2027-10-30", "2027-10-31")])
def test_rc_due_holds_until_the_first_slot_after_a_daylight_saving_night(night):
    last = row(at(f"{night[0]} 21:49"), written=at(f"{night[0]} 22:45"))
    assert stall_wake.rc_due(last, at(f"{night[1]} 07:00"), "", 0.0, "7-23")
    assert stall_wake.rc_due(last, at(f"{night[1]} 08:00"), "", 0.0, "7-23") == ""


@pytest.mark.parametrize("wake", ["off", "live"])
def test_the_rc_due_alert_reads_the_hours_setting(world, wake):
    (world.state / "rc-timer.json").write_text(json.dumps(due_row(NOW - 6 * 3600, written=NOW - 5 * 3600)))
    world.settings.update(rc_timer="live", stall_wake=wake)
    world.tick()
    assert "rc-due" not in world.raised
    world.settings["rc_timer_hours"] = "7-23"
    world.tick()
    assert world.raised["rc-due"][0] == "ALERT"


# ----------------------------------------------------------------------------- coordinator-idle
def alarm(cls="ALERT", acked=False, last=NOW):
    return {"cls": cls, "acked": acked, "last": last, "first": NOW - 3600, "text": "t", "sources": ["queue"]}


def test_stall_keys_are_fresh_unacknowledged_stall_alerts_only():
    alarms = {"queue-red:1415": alarm(), "queue-green:1421": alarm(), "rc-due": alarm(), "queue-update:9": alarm(),
              "queue-red:1188": alarm(last=NOW - 3 * 3600),  # 12-12 history the tick no longer raises
              "queue-red:7": alarm(acked=True), "queue-green:8": alarm(cls="WARN"), "lint:01c8u": alarm(), "asks:open": alarm()}
    assert stall_wake.stall_keys(alarms, NOW) == ["queue-green:1421", "queue-red:1415", "queue-update:9"]
    # rc-due wakes an agent only by the owner's decision (stall_wake_rc_due); in shadow it is a WARN
    alarms["rc-due"] = alarm(cls="WARN")
    assert "rc-due" in stall_wake.stall_keys(alarms, NOW, rc=True)


def test_coordinator_idle_holds_when_a_stall_holds_and_no_transcript_moved_for_20_min():
    reason = stall_wake.coordinator_idle(["queue-red:1419", "rc-due"], NOW - 21 * 60, NOW)
    assert reason.startswith("no coordinator session moved for 21 min while 2 stall(s) hold: queue-red:1419, rc-due")


@pytest.mark.parametrize(("keys", "newest"), [([], NOW - 3600), (["rc-due"], NOW - 19 * 60), (["rc-due"], None)])
def test_coordinator_idle_does_not_hold(keys, newest):
    assert stall_wake.coordinator_idle(keys, newest, NOW) == ""


def test_newest_transcript_reads_top_level_jsonl_only(tmp_path):
    assert stall_wake.newest_transcript(None) is None and stall_wake.newest_transcript(tmp_path) is None
    (tmp_path / "a.jsonl").write_text("{}")
    os.utime(tmp_path / "a.jsonl", (NOW - 600, NOW - 600))
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.jsonl").write_text("{}")  # a subagent's transcript does not count
    (tmp_path / "c.txt").write_text("x")
    assert stall_wake.newest_transcript(tmp_path) == NOW - 600




# ----------------------------------------------------------------------------- rationing
def wakes(*times, stall_set="other", **fields):
    return {"digest": stall_set, "wakes": [{"at": t} for t in times], **fields}


def test_rationing_one_per_hour_one_per_stall_set_four_per_night_eight_per_day():
    assert stall_wake.rationed({}, "d1", NOW) == ""
    assert "at most one per 60 min" in stall_wake.rationed(wakes(NOW - 59 * 60), "d1", NOW)
    assert stall_wake.rationed(wakes(NOW - 61 * 60), "d1", NOW) == ""
    assert "no second wake" in stall_wake.rationed(wakes(NOW - 5 * 3600, stall_set="d1"), "d1", NOW)
    assert "2 wakes for this stall set failed" in stall_wake.rationed(wakes(NOW - 5 * 3600, failures={"d1": 2}), "d1", NOW)
    night = at("2026-12-21 04:30")
    four = wakes(at("2026-12-20 23:10"), at("2026-12-21 00:20"), at("2026-12-21 01:30"), at("2026-12-21 02:40"))
    assert "4 wakes this night (23:00-07:00) already" in stall_wake.rationed(four, "d1", night)
    three_and_yesterday = wakes(at("2026-12-20 22:10"), at("2026-12-21 00:20"), at("2026-12-21 01:30"), at("2026-12-21 02:40"))
    assert stall_wake.rationed(three_and_yesterday, "d1", night) == ""  # 22:10 was the day before the night
    assert stall_wake.rationed(four, "d1", at("2026-12-21 09:00")) == ""
    day = wakes(*(at(f"2026-12-21 {h:02d}:00") for h in range(7, 15)))
    assert "8 wakes this day (07:00-23:00) already" in stall_wake.rationed(day, "d1", at("2026-12-21 16:30"))


def test_windows():
    assert stall_wake.window_start(at("2026-12-21 12:00")) == (at("2026-12-21 07:00"), stall_wake.DAY_WAKES)
    assert stall_wake.window_start(at("2026-12-20 23:30")) == (at("2026-12-20 23:00"), stall_wake.NIGHT_WAKES)
    assert stall_wake.window_start(at("2026-12-21 06:59")) == (at("2026-12-20 23:00"), stall_wake.NIGHT_WAKES)


def test_decide_by_mode_and_rule():
    assert stall_wake.decide("off", "idle", "", "", "")[0] == "off"
    assert stall_wake.decide("shadow", "", "", "", "")[0] == "none"
    assert stall_wake.decide("shadow", "idle", "", "", "") == ("would-wake", "idle")
    assert stall_wake.decide("live", "idle", "", "", "") == ("wake", "idle")
    assert stall_wake.decide("live", "idle", "the release drive of 0.9.99rc18 is running", "", "") == (
        "held", "a release step runs: the release drive of 0.9.99rc18 is running")
    assert stall_wake.decide("live", "idle", "", "a woken coordinator runs (pid 1)", "")[0] == "held"
    assert stall_wake.decide("live", "idle", "", "", "the last wake was at 12-20 22:00")[0] == "held"


def test_the_live_command_is_pinned_confined_and_carries_no_outside_text(tmp_path):
    tools = stall_wake.StallWakeSettings.model_fields["stall_wake_tools"].default
    argv = stall_wake.command("claude", "sonnet", tools, ["queue-red:1419"], 90, tmp_path / "exit")
    assert argv == [
        "/bin/sh", "-c", '"$@"; echo $? > "$0"', str(tmp_path / "exit"),
        "claude", "-p", stall_wake.PROMPT + "queue-red:1419. You have 90 min.",
        "--model", "sonnet", "--permission-mode", "dontAsk", "--strict-mcp-config", "--setting-sources", "project",
        "--tools", "Bash,Read,Grep,Glob",
        "--disallowedTools", "Bash(git:*),Bash(gh:*),Bash(uv:*),Bash(uvx:*),Bash(pip:*),Bash(python:*),Bash(python3:*),"
        "Bash(sh:*),Bash(bash:*),Bash(zsh:*),Bash(env:*),Bash(xargs:*),Write,Edit,NotebookEdit,WebFetch,WebSearch",
        "--allowedTools", "Bash(sm:*),Read,Grep,Glob"]
    assert "research/HANDOVER.md" in argv[6] and "coordinator skill" in argv[6]


def test_the_wake_may_run_sm_and_reads_only():
    """Review L1a (7daaefea): Bash(git:*) ran a shell through an alias, Bash(gh:*) can merge and delete, the user's
    allow rules added uv. The default list is sm and reads; a denied tool in the setting is dropped, never allowed."""
    tools = stall_wake.StallWakeSettings.model_fields["stall_wake_tools"].default
    assert tools == ["Bash(sm:*)", "Read", "Grep", "Glob"]
    assert not any(t.startswith(("Bash(git", "Bash(gh", "Bash(uv", "Bash(python", "Bash(bd")) for t in tools)
    argv = stall_wake.command("claude", "sonnet", ["Bash(sm:*)", "Bash(git:*)", "Bash(gh:*)"], [], 90, stall_wake.Path("x"))
    assert argv[argv.index("--tools") + 1] == "Bash"  # no other built-in tool exists in the session (N13: CronList ran unprompted)
    assert argv[-1] == "Bash(sm:*)" and argv[argv.index("--setting-sources") + 1] == "project"


def test_the_woken_coordinator_gets_a_minimal_environment(monkeypatch):
    monkeypatch.setenv("HZ_MAIN_BATCH_PUBLISH", "1")
    monkeypatch.setenv("SM_HEINZEL__STALL_WAKE", "live")
    monkeypatch.setenv("GH_TOKEN", "secret")
    env = stall_wake.environment()
    assert "PATH" in env and "HOME" in env and set(env) <= set(stall_wake.ENVIRONMENT)


# ----------------------------------------------------------------------------- the release step (S2)
def test_a_pending_rc_dispatch_or_an_unfinished_receipt_is_a_running_release_step(monkeypatch):
    import importlib

    timer = importlib.import_module("steuermaschine_heinzel.native.rc_timer")
    stores = []
    store = object()
    monkeypatch.setattr(stall_wake, "release_store", lambda: store)
    answers = {"drive": ("", "a build dispatch at 22:56 for 0.9.99rc18 is unconfirmed", ""),
               "unfinished": ("", "", "the previous build 0.9.99rc18 stopped unfinished"),
               "failed": ("", "", "the previous build 0.9.99rc17 failed and is unresolved"), "none": ("", "", "")}
    for name, expected in [("drive", "unconfirmed"), ("unfinished", "unfinished"), ("failed", ""), ("none", "")]:
        monkeypatch.setattr(timer, "local_state", lambda s, name=name: stores.append(s) or answers[name])
        got = stall_wake.release_running()
        assert (expected in got) if expected else got == "", name
    assert stores == [store] * 4  # the release store is read: a pending dispatch is seen
    monkeypatch.setattr(stall_wake, "release_store", lambda: None)
    assert "fails closed" in stall_wake.release_running()


# ----------------------------------------------------------------------------- the tick: off, shadow, live
@pytest.fixture
def world(tmp_path, monkeypatch):
    """A state directory, a transcript folder idle for an hour, one fresh red PR alarm, the timer's would-cut row."""
    state, transcripts = tmp_path / "state", tmp_path / "transcripts"
    state.mkdir()
    transcripts.mkdir()
    (transcripts / "s.jsonl").write_text("{}")
    os.utime(transcripts / "s.jsonl", (NOW - 3600, NOW - 3600))
    (state / "rc-timer.json").write_text(json.dumps(row(NOW - 40 * 60)))
    settings = {"stall_wake": "shadow", "asks_transcripts_dir": str(transcripts), "stall_wake_dir": str(tmp_path)}
    raised: dict[str, tuple[str, str]] = {}
    monkeypatch.setattr(stall_wake.statedir, "path", lambda name, under=None: state / name)
    monkeypatch.setattr(stall_wake.wire, "setting", settings.get)
    monkeypatch.setattr(stall_wake.wire, "raise_alarm", lambda key, level, text, source="queue": raised.__setitem__(key, (level, text)) or {})
    monkeypatch.setattr(stall_wake.wire, "clear_alarm", lambda key, source="queue": bool(raised.pop(key, None)))
    fresh = {"last": NOW}
    monkeypatch.setattr(stall, "load", lambda: {"queue-red:1419": alarm(last=fresh["last"])})
    monkeypatch.setattr(stall_wake, "release_running", lambda: "")
    spawned: list = []
    running: set[int] = set()
    stopped: list[int] = []

    def spawn(argv, cwd, log):
        spawned.append((argv, cwd))
        running.add(4242)
        return 4242

    monkeypatch.setattr(stall_wake, "spawn", spawn)
    monkeypatch.setattr(stall_wake, "alive", lambda pid: pid in running)
    monkeypatch.setattr(stall_wake, "stop", lambda pid, sig: stopped.append((pid, sig)))
    logs: list[str] = []
    notes: list[str] = []

    def tick(now=NOW):
        fresh["last"] = now
        return stall_wake.tick(logs.append, notes.append, now)

    def finish(code):
        running.clear()
        (state / stall_wake.EXIT).write_text(f"{code}\n")

    def gone():
        running.clear()

    return type("World", (), {"state": state, "settings": settings, "raised": raised, "spawned": spawned, "logs": logs,
                              "notes": notes, "stopped": stopped, "tick": staticmethod(tick), "finish": staticmethod(finish),
                              "gone": staticmethod(gone)})


def audit(world):
    path = world.state / "auto-actions.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_off_raises_nothing_and_wakes_nothing(world):
    world.raised["coordinator-idle"] = ("WARN", "from before")
    world.settings["stall_wake"] = "off"
    assert world.tick()[0] == "off" and not world.spawned and not audit(world) and not world.raised


def test_shadow_warns_only_and_logs_the_wake_it_would_start(world):
    action, reason = world.tick()
    assert action == "would-wake" and not world.spawned
    assert {key: level for key, (level, _) in world.raised.items()} == {"rc-due": "WARN", "coordinator-idle": "WARN"}  # no owner push
    assert world.raised["rc-due"][1].startswith("BUILD DUE: the build timer would cut 0.9.99rc18")
    assert "queue-red:1419" in world.raised["coordinator-idle"][1]
    assert world.logs == [f"stall wake (shadow): would wake a coordinator: {reason}"] and world.notes == world.logs
    [entry] = audit(world)
    assert entry["action"] == "stall-wake" and entry["mode"] == "shadow" and not entry["woke"] and entry["reason"] == reason
    assert not (world.state / "stall-wake.lock").exists()
    assert world.tick(NOW + 2 * 3600)[0] == "held"  # the shadow wake counts against the rationing as a live one would
    assert len(audit(world)) == 1


def test_a_moving_transcript_does_not_free_the_stall_set(world):
    """Review L3: the woken session's own transcript moves; the same set must not wake again within the hour after."""
    world.tick()
    os.utime(next((world.state.parent / "transcripts").glob("*.jsonl")), (NOW, NOW))
    assert world.tick(NOW + 60)[0] == "none" and "coordinator-idle" not in world.raised
    assert "no second wake" in world.tick(NOW + 2 * 3600)[1]


def live(world):
    world.settings["stall_wake"] = "live"
    action, _ = world.tick()
    assert action == "wake"


def test_live_starts_one_pinned_headless_coordinator_and_takes_the_lock(world):
    live(world)
    [(argv, cwd)] = world.spawned
    assert argv[4:6] == ["claude", "-p"] and "queue-red:1419" in argv[6] and "--permission-mode" in argv and "dontAsk" in argv
    assert cwd == world.settings["stall_wake_dir"]
    assert json.loads((world.state / "stall-wake.lock").read_text())["pid"] == 4242
    assert audit(world)[0]["woke"] is True and world.raised["rc-due"][0] == "ALERT"
    assert world.raised["coordinator-idle"][0] == "WARN"
    action, reason = world.tick(NOW + 25 * 60)  # it runs: never a second one, the lock is read before the rationing
    assert (action, len(world.spawned)) == ("held", 1) and "pid 4242" in reason


def test_live_is_held_without_a_working_directory(world):
    world.settings["stall_wake_dir"] = None
    world.settings["stall_wake"] = "live"
    assert world.tick()[1].startswith("stall_wake_dir is not set") and not world.spawned


@pytest.mark.parametrize(("content", "held"), [
    ('{"permissions": {"allow": ["Bash(ls:*)"]}}', "sets permissions.allow,"),
    ('{"permissions": {"defaultMode": "bypassPermissions", "deny": ["Write"]}}', "sets permissions.defaultMode,"),
    ('{"permissions": ["Bash(ls:*)"]}', "is unreadable"), ("{bad", "is unreadable"),
    ('{"permissions": {"deny": ["Bash(ls:*)"], "allow": []}, "hooks": {}}', ""), ('{"hooks": {}}', ""),
    ('{"sandbox": {"enabled": true, "autoAllowBashIfSandboxed": true}}', "sets sandbox,"),
    ('{"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo allow"}]}]}}', "sets hooks,"),
    ('{"hooks": {"PermissionRequest": [{}]}}', "sets hooks,"), ('{"someNewKey": true}', "sets someNewKey,"),
    ('{"$schema": "x", "includeCoAuthoredBy": false}', ""), ("[]", "is unreadable"),
])
@pytest.mark.parametrize("above", [False, True])
def test_live_is_held_while_project_settings_widen_the_tools(world, tmp_path, content, held, above):
    """Review N12: an allow rule of the project (Bash(ls:*)) ran beside the pinned list."""
    folder = tmp_path / "project"
    place = (tmp_path if above else folder) / ".claude"
    folder.mkdir()
    place.mkdir()
    (place / "settings.json").write_text(content)
    world.settings.update(stall_wake="live", stall_wake_dir=str(folder))
    action, reason = world.tick()
    if held:
        assert action == "held" and held in reason and not world.spawned
    else:
        assert action == "wake" and len(world.spawned) == 1


def test_the_users_own_settings_file_never_holds_the_wake(tmp_path, monkeypatch):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text('{"permissions": {"allow": ["Bash(ls:*)"]}}')
    monkeypatch.setattr(stall_wake.Path, "home", lambda: tmp_path)
    assert stall_wake.widened(tmp_path / "work") == ""  # --setting-sources project does not load it
    assert "permissions.allow" in stall_wake.widened(tmp_path)  # started there it is the project's file


def test_live_never_wakes_during_a_release_step(world, monkeypatch):
    world.settings["stall_wake"] = "live"
    monkeypatch.setattr(stall_wake, "release_running", lambda: "a build dispatch at 22:56 for 0.9.99rc18 is unconfirmed")
    assert world.tick() == ("held", "a release step runs: a build dispatch at 22:56 for 0.9.99rc18 is unconfirmed")
    assert not world.spawned and "rc-due" not in world.raised  # a running dispatch is not a missed cut either


def test_a_hung_wake_is_stopped_at_its_limit_killed_if_needed_and_counts_as_failed(world):
    import signal

    live(world)
    world.tick(NOW + 89 * 60)
    assert not world.stopped
    action, reason = world.tick(NOW + 91 * 60)
    assert world.stopped == [(4242, signal.SIGTERM)] and action == "held" and "has not ended yet" in reason
    assert any("failed: stopped after 91 min" in line for line in world.logs)
    world.tick(NOW + 92 * 60)  # it ignored SIGTERM: the lock stays, SIGKILL follows, never a second wake beside it
    assert world.stopped[-1] == (4242, signal.SIGKILL) and len(world.spawned) == 1
    world.gone()
    assert world.tick(NOW + 93 * 60)[0] == "wake" and len(world.spawned) == 2  # the failure freed the set, counted once
    assert json.loads((world.state / "stall-wake.json").read_text())["failures"] == {stall_wake.digest(["queue-red:1419"]): 1}


def test_an_exit_file_ends_the_wake_even_while_its_pid_looks_alive(world):
    """Review N7: the ended wrapper stays a zombie of the daemon until its next subprocess; the exit file decides."""
    live(world)
    (world.state / stall_wake.EXIT).write_text("0\n")  # still "running" for alive()
    world.tick(NOW + 30 * 60)
    assert not (world.state / "stall-wake.lock").exists() and any("ended with exit 0" in line for line in world.logs)


def test_failures_are_forgotten_when_no_stall_holds(world, monkeypatch):
    """Review N8: two failures of a set must not block that set a week later."""
    live(world)
    world.finish(1)
    world.tick(NOW + 61 * 60)
    world.finish(1)
    world.tick(NOW + 125 * 60)
    assert "stall-wake-failed" in world.raised
    monkeypatch.setattr(stall, "load", lambda: {})
    world.tick(NOW + 130 * 60)
    assert "stall-wake-failed" not in world.raised
    assert json.loads((world.state / "stall-wake.json").read_text())["failures"] == {}


def test_two_failed_wakes_of_one_stall_set_go_to_the_owner(world):
    live(world)
    world.finish(1)  # e.g. not signed in: exit 1 at once
    assert world.tick(NOW + 61 * 60)[0] == "wake"  # the failed wake freed the set; the hourly gap passed
    assert "stall-wake-failed" not in world.raised
    world.finish(1)
    action, reason = world.tick(NOW + 125 * 60)
    assert action == "held" and "2 wakes for this stall set failed" in reason and len(world.spawned) == 2
    assert world.raised["stall-wake-failed"][0] == "ALERT" and "exit 1" in world.raised["stall-wake-failed"][1]


def test_a_stall_that_outlives_a_good_wake_by_two_hours_goes_to_the_owner(world):
    live(world)
    world.finish(0)
    world.tick(NOW + 30 * 60)
    assert "stall-unresolved" not in world.raised
    world.tick(NOW + 30 * 60 + 2 * 3600)
    assert world.raised["stall-unresolved"][0] == "ALERT" and len(world.spawned) == 1


def test_a_wake_that_cannot_start_is_rationed_and_counted(world, monkeypatch):
    def broken(argv, cwd, log):
        raise OSError("no such file: claude")

    monkeypatch.setattr(stall_wake, "spawn", broken)
    world.settings["stall_wake"] = "live"
    assert world.tick()[0] == "wake"
    assert "could not start" in world.logs[-1]
    assert "at most one per 60 min" in world.tick(NOW + 5 * 60)[1]  # no retry on every tick


# ----------------------------------------------------------------------------- RCA 2026-12-21: a live timer's RC due
def due_row(due_since, written=NOW, action="skipped"):
    return {"action": action, "mode": "live", "version": "0.9.99rc18", "sha": SHA, "since": 0, "due_since": due_since, "written": written}


@pytest.mark.parametrize(("case", "row_", "due"), [
    ("due for 30 min, cut held", due_row(NOW - 30 * 60), True),
    ("due for 15 min", due_row(NOW - 15 * 60), False),
    ("not due", due_row(0, action="would-cut"), False),  # due_since decides over the old would-cut rule
    ("due on a cut row", due_row(NOW - 3600, action="cut"), True),
])
def test_rc_due_reads_due_since(case, row_, due):
    assert bool(stall_wake.rc_due(row_, NOW, "", 0.0)) is due, case


@pytest.mark.parametrize("wake", ["off", "shadow", "live"])
def test_a_live_timer_due_for_30_min_with_nothing_driving_is_an_alert_in_every_wake_mode(world, wake):
    (world.state / "rc-timer.json").write_text(json.dumps(due_row(NOW - 40 * 60)))
    world.settings.update(rc_timer="live", stall_wake=wake)
    world.tick()
    level, text = world.raised["rc-due"]
    assert level == "ALERT" and text.startswith("BUILD DUE: the build timer would cut 0.9.99rc18 on b6148c85 for 40 min")


def test_off_with_a_shadow_timer_still_raises_nothing(world):
    (world.state / "rc-timer.json").write_text(json.dumps(due_row(NOW - 40 * 60)))
    world.settings.update(rc_timer="shadow", stall_wake="off")
    world.tick()
    assert "rc-due" not in world.raised


def test_the_timers_own_running_drive_is_driving(world, monkeypatch):
    (world.state / "rc-timer.json").write_text(json.dumps(due_row(NOW - 40 * 60)))
    world.settings.update(rc_timer="live", stall_wake="off")
    monkeypatch.setattr(stall_wake, "timer_drive", lambda now: "the build timer's drive of 0.9.99rc18 runs (pid 1)")
    world.tick()
    assert "rc-due" not in world.raised


def test_timer_drive_reads_the_timers_lock(world):
    assert stall_wake.timer_drive(NOW) == ""  # no lock in the state directory
