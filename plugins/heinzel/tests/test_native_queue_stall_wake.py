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
    assert "would cut 0.9.99rc18 on b6148c85 for 30 min" in reason and "sm release rc" in reason


@pytest.mark.parametrize(("case", "args"), [
    ("one slot only", (row(NOW - 15 * 60), NOW, "", 0.0)),
    ("skipped", (row(NOW - 3600, action="skipped"), NOW, "", 0.0)),
    ("a release step runs", (row(NOW - 3600), NOW, "a release command is running", 0.0)),
    ("an RC was cut since", (row(NOW - 3600), NOW, "", NOW - 60)),
    ("the row is older than a night", (row(NOW - 10 * 3600, written=NOW - 10 * 3600), NOW, "", 0.0)),
    ("an old row without since", ({"action": "would-cut", "written": NOW}, NOW, "", 0.0)),
    ("no row", (None, NOW, "", 0.0)),
])
def test_rc_due_does_not_hold(case, args):
    assert stall_wake.rc_due(*args) == "", case


def test_rc_due_holds_over_the_night_on_the_last_slot():
    assert stall_wake.rc_due(row(at("2026-12-20 21:49"), written=at("2026-12-20 22:45")), at("2026-12-21 06:00"), "", 0.0)


# ----------------------------------------------------------------------------- coordinator-idle
def alarm(cls="ALERT", acked=False, last=NOW):
    return {"cls": cls, "acked": acked, "last": last, "first": NOW - 3600, "text": "t", "sources": ["queue"]}


def test_stall_keys_are_fresh_unacknowledged_stall_alerts_only():
    alarms = {"queue-red:1415": alarm(), "queue-green:1421": alarm(), "rc-due": alarm(), "queue-update:9": alarm(),
              "queue-red:1188": alarm(last=NOW - 3 * 3600),  # 12-12 history the tick no longer raises
              "queue-red:7": alarm(acked=True), "queue-green:8": alarm(cls="WARN"), "lint:01c8u": alarm(), "asks:open": alarm()}
    assert stall_wake.stall_keys(alarms, NOW) == ["queue-green:1421", "queue-red:1415", "queue-update:9", "rc-due"]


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


# ----------------------------------------------------------------------------- rationing and the lock
def wakes(*times, stall_set="other"):
    return {"digest": stall_set, "wakes": [{"at": t} for t in times]}


def test_rationing_one_per_hour_one_per_stall_set_four_per_night():
    assert stall_wake.rationed({}, "d1", NOW) == ""
    assert "at most one per 60 min" in stall_wake.rationed(wakes(NOW - 59 * 60), "d1", NOW)
    assert stall_wake.rationed(wakes(NOW - 61 * 60), "d1", NOW) == ""
    assert "no second wake" in stall_wake.rationed(wakes(NOW - 5 * 3600, stall_set="d1"), "d1", NOW)
    night = at("2026-12-21 04:30")
    four = wakes(at("2026-12-20 23:10"), at("2026-12-21 00:20"), at("2026-12-21 01:30"), at("2026-12-21 02:40"))
    assert "4 wakes this night already" in stall_wake.rationed(four, "d1", night)
    three_and_yesterday = wakes(at("2026-12-20 22:10"), at("2026-12-21 00:20"), at("2026-12-21 01:30"), at("2026-12-21 02:40"))
    assert stall_wake.rationed(three_and_yesterday, "d1", night) == ""  # 22:10 was the day before the night
    assert stall_wake.rationed(four, "d1", at("2026-12-21 09:00")) == ""  # by day only the hourly rule


def test_night_start():
    assert stall_wake.night_start(at("2026-12-21 12:00")) is None
    assert stall_wake.night_start(at("2026-12-20 23:30")) == at("2026-12-20 23:00")
    assert stall_wake.night_start(at("2026-12-21 06:59")) == at("2026-12-20 23:00")


def test_the_lock_holds_while_the_woken_pid_lives_and_at_most_four_hours():
    lock = {"pid": 4242, "at": NOW - 600}
    assert "pid 4242" in stall_wake.lock_holder(lock, NOW, lambda pid: True)
    assert stall_wake.lock_holder(lock, NOW, lambda pid: False) == ""
    assert stall_wake.lock_holder({"pid": 4242, "at": NOW - 5 * 3600}, NOW, lambda pid: True) == ""
    assert stall_wake.lock_holder(None, NOW, lambda pid: True) == ""
    assert stall_wake.lock_holder({"pid": "x", "at": NOW}, NOW, lambda pid: True) == ""


def test_decide_by_mode_and_rule():
    assert stall_wake.decide("off", "idle", "", "", "")[0] == "off"
    assert stall_wake.decide("shadow", "", "", "", "")[0] == "none"
    assert stall_wake.decide("shadow", "idle", "", "", "") == ("would-wake", "idle")
    assert stall_wake.decide("live", "idle", "", "", "") == ("wake", "idle")
    assert stall_wake.decide("live", "idle", "the release drive of 0.9.99rc18 is running", "", "") == (
        "held", "a release step runs: the release drive of 0.9.99rc18 is running")
    assert stall_wake.decide("live", "idle", "", "a woken coordinator runs (pid 1)", "")[0] == "held"
    assert stall_wake.decide("live", "idle", "", "", "the last wake was at 12-20 22:00")[0] == "held"


# ----------------------------------------------------------------------------- the tick: shadow vs live
@pytest.fixture
def world(tmp_path, monkeypatch):
    """A state directory, a transcript folder idle for an hour, one fresh red PR alarm, the timer's would-cut row."""
    state, transcripts = tmp_path / "state", tmp_path / "transcripts"
    state.mkdir()
    transcripts.mkdir()
    (transcripts / "s.jsonl").write_text("{}")
    os.utime(transcripts / "s.jsonl", (NOW - 3600, NOW - 3600))
    (state / "rc-timer.json").write_text(json.dumps(row(NOW - 40 * 60)))
    settings = {"stall_wake": "shadow", "asks_transcripts_dir": str(transcripts), "stall_wake_command": ["claude", "-p"],
                "stall_wake_dir": str(tmp_path)}
    raised: dict[str, str] = {}
    monkeypatch.setattr(stall_wake.statedir, "path", lambda name, under=None: state / name)
    monkeypatch.setattr(stall_wake.edge, "setting", settings.get)
    monkeypatch.setattr(stall_wake.edge, "raise_alarm", lambda key, level, text, source="queue": raised.__setitem__(key, text) or {})
    monkeypatch.setattr(stall_wake.edge, "clear_alarm", lambda key, source="queue": bool(raised.pop(key, None)))
    monkeypatch.setattr(stall, "load", lambda: {"queue-red:1419": alarm(), **({"rc-due": alarm()} if "rc-due" in raised else {})})
    monkeypatch.setattr(stall_wake, "release_running", lambda: "")
    spawned: list = []
    monkeypatch.setattr(stall_wake, "spawn", lambda argv, cwd, log: spawned.append((argv, cwd)) or 4242)
    monkeypatch.setattr(stall_wake, "alive", lambda pid: pid == 4242)
    logs: list[str] = []
    notes: list[str] = []

    def tick(now=NOW):
        return stall_wake.tick(logs.append, notes.append, now)

    return type("World", (), {"state": state, "settings": settings, "raised": raised, "spawned": spawned, "logs": logs,
                              "notes": notes, "tick": staticmethod(tick)})


def audit(world):
    path = world.state / "auto-actions.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_shadow_raises_both_alerts_and_logs_the_wake_it_would_start(world):
    action, reason = world.tick()
    assert action == "would-wake" and not world.spawned
    assert set(world.raised) == {"rc-due", "coordinator-idle"}
    assert world.raised["rc-due"].startswith("RC DUE: the RC timer would cut 0.9.99rc18")
    assert "queue-red:1419" in world.raised["coordinator-idle"] and "rc-due" in world.raised["coordinator-idle"]
    assert world.logs == [f"stall wake (shadow): would wake a coordinator: {reason}"] and world.notes == world.logs
    [entry] = audit(world)
    assert entry["action"] == "stall-wake" and entry["mode"] == "shadow" and not entry["woke"] and entry["reason"] == reason
    assert not (world.state / "stall-wake.lock").exists()
    assert world.tick(NOW + 300)[0] == "held"  # the shadow wake counts against the rationing as a live one would
    assert len(audit(world)) == 1


def test_live_starts_one_headless_coordinator_and_takes_the_lock(world):
    world.settings["stall_wake"] = "live"
    action, _ = world.tick()
    assert action == "wake"
    [(argv, cwd)] = world.spawned
    assert argv[:2] == ["claude", "-p"] and argv[2].startswith(stall_wake.PROMPT) and "queue-red:1419" in argv[2]
    assert "Run `sm`" in argv[2] and cwd == world.settings["stall_wake_dir"]
    assert json.loads((world.state / "stall-wake.lock").read_text())["pid"] == 4242
    assert audit(world)[0]["woke"] is True
    # the woken coordinator still runs: never a second one (the lock is read before the rationing)
    action, reason = world.tick(NOW + 25 * 60)
    assert (action, len(world.spawned)) == ("held", 1) and "pid 4242" in reason


def test_live_never_wakes_during_a_release_step(world, monkeypatch):
    world.settings["stall_wake"] = "live"
    monkeypatch.setattr(stall_wake, "release_running", lambda: "a release command is running")
    assert world.tick() == ("held", "a release step runs: a release command is running")
    assert not world.spawned and "rc-due" not in world.raised  # a running drive is not a missed cut either


def test_off_raises_the_alerts_and_wakes_nothing(world):
    world.settings["stall_wake"] = "off"
    assert world.tick()[0] == "off" and not world.spawned and not audit(world)
    assert "coordinator-idle" in world.raised


def test_a_moving_transcript_clears_coordinator_idle(world):
    world.tick()
    os.utime(next((world.state.parent / "transcripts").glob("*.jsonl")), (NOW, NOW))
    assert world.tick(NOW + 60)[0] == "none" and "coordinator-idle" not in world.raised
