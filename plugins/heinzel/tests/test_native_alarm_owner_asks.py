"""qtz6 (b): open beads labelled owner-ask or heinzel-issues raise ONE recorded alarm, so bare `sm` shows it and `sm alarm ack`
works; the ack is a baseline and only newer beads raise it again."""

import json
from pathlib import Path

from test_native_go import scripted

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.native import go as go_mod
from steuermaschine_heinzel.native.alarm_lib import asks
from steuermaschine_heinzel.native.queue_lib import queue_daemon
from steuermaschine_heinzel.plugin import plugin

NOW = 1_800_000_000.0


def iso(epoch):
    import datetime

    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def bead(name, created, label="owner-ask"):
    return {"id": f"t-{name}", "status": "open", "labels": [label], "title": name, "created_at": iso(created)}


def runtime(tmp_path, beads, labels=None):
    state = tmp_path / "state"
    (state / "focused-admission-receipts").mkdir(parents=True, exist_ok=True)
    commands = scripted(tmp_path)
    commands.on(["bd", "list"], Result(0, json.dumps(beads)))
    table = {"legacy_state_dir": str(state), "core_repo_dir": "/core", "go_packet_globs": [str(tmp_path / "no/*.json")], "coord_tracker_dir": str(tmp_path), "alarm_state_file": str(state / "alarm.json"),
             "alarm_notify": "off",  # not a test of delivery: no "alarms are not delivered" row beside the one under test
             **({"alarm_ask_labels": labels} if labels else {})}
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": table}, Path("."))
    providers = fake_providers(commands=commands)
    providers.clock.t = NOW
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings, _providers=providers), commands


def tick(rt):
    """The queue tick's read of the ask beads: it records the one alarm."""
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        queue_daemon._asks_read = 0.0
        queue_daemon.record_asks(rt.providers.clock.now())


def alerts(rt):
    out = invoke(rt, ["--format", "json", "go"])  # bare `sm` is `go`: it lists the recorded, unacknowledged ALERTs
    assert out.exit_code == 0, out
    return [f"{a.text}  (silence: sm alarm ack {a.key})" for a in go_mod.Go.model_validate_json(out.stdout).alarms]


def test_one_combined_alarm_is_recorded_shown_by_bare_sm_and_acknowledged_as_a_baseline(tmp_path):
    beads = [bead(str(i), NOW - 5000 + i) for i in range(41)]  # the labels come from the setting's default, not the code
    rt, _ = runtime(tmp_path, [*beads, bead("other", NOW, "ui")])
    tick(rt)
    shown = alerts(rt)  # bare `sm` is `go`: it shows the recorded alarm, once for all 41 beads
    assert len(shown) == 1 and "41 open owner-ask/heinzel-issues beads, 41 new since the last ack" in shown[0] and "sm alarm ack asks:open" in shown[0]
    assert invoke(rt, ["alarm", "ack", asks.KEY]).exit_code == 0  # a recorded key: the ack is accepted
    assert alerts(rt) == []  # acknowledged: no ALERT, and it persists (the ack is in the store)
    assert rt.providers.store.load("alarms", "acks")[asks.KEY] == NOW
    tick(rt)  # the loop runs again with nothing new: still acknowledged
    assert alerts(rt) == []


def test_only_beads_created_after_the_ack_raise_it_again(tmp_path):
    rt, commands = runtime(tmp_path, [bead("old", NOW - 100)])
    tick(rt)
    invoke(rt, ["alarm", "ack", asks.KEY])
    commands.on(["bd", "list"], Result(0, json.dumps([bead("old", NOW - 100), bead("report", NOW + 60, "heinzel-issues")])))
    tick(rt)
    assert asks.KEY not in (rt.providers.store.load("alarms", "acks") or {})  # the ack was dropped
    (shown,) = alerts(rt)
    assert "2 open owner-ask/heinzel-issues beads, 1 new since the last ack" in shown


def test_the_alarm_goes_when_no_ask_bead_is_open_and_the_labels_are_a_setting(tmp_path):
    rt, commands = runtime(tmp_path, [bead("a", NOW - 10, "needs-human"), bead("b", NOW - 10)], labels=["needs-human"])
    tick(rt)
    assert "1 open needs-human beads" in alerts(rt)[0]
    commands.on(["bd", "list"], Result(0, "[]"))
    tick(rt)
    assert alerts(rt) == []


def test_an_unreadable_tracker_is_logged_and_records_nothing(tmp_path, monkeypatch):
    rt, commands = runtime(tmp_path, [])
    commands.on(["bd", "list"], Result(1, "", "boom"))
    said = []
    monkeypatch.setattr(queue_daemon, "log", said.append)
    tick(rt)
    assert "ask alarm failed" in said[0] and "boom" in said[0] and alerts(rt) == []


def test_an_old_bead_labelled_after_the_ack_raises_it_again(tmp_path):
    rt, commands = runtime(tmp_path, [bead("old", NOW - 100)])
    tick(rt)
    invoke(rt, ["alarm", "ack", asks.KEY])
    commands.on(["bd", "list"], Result(0, json.dumps([bead("old", NOW - 100), bead("relabelled", NOW - 9000)])))
    tick(rt)
    assert asks.KEY not in (rt.providers.store.load("alarms", "acks") or {})
    (shown,) = alerts(rt)
    assert "2 open owner-ask/heinzel-issues beads, 1 new since the last ack" in shown
    invoke(rt, ["alarm", "ack", asks.KEY])  # acknowledged again: both are now in the baseline
    tick(rt)
    assert alerts(rt) == []


def test_without_a_recorded_baseline_the_creation_time_decides():
    beads = [bead("old", NOW - 100), bead("new", NOW + 60)]
    assert asks.counts(beads, NOW) == (2, 1)
    assert asks.counts(beads, NOW, {"at": NOW + 1, "ids": []}) == (2, 1)  # recorded after the ack: not the baseline
    assert asks.counts(beads, NOW, {"at": NOW - 1, "ids": ["t-old", "t-new"]}) == (2, 0)


def test_beads_with_via_owner_count_too_and_each_bead_once(tmp_path):
    """The bead schema moves the owner-ask label to the metadata via=owner: both count, a bead with both once."""
    labelled, moved = bead("labelled", NOW - 100), {**bead("moved", NOW - 50), "labels": [], "metadata": {"via": "owner"}}
    rt, _ = runtime(tmp_path, [{**labelled, "metadata": {"via": "owner"}}, moved])
    tick(rt)
    assert "2 open owner-ask/heinzel-issues beads" in alerts(rt)[0]
