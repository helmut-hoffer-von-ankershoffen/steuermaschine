"""The RC timer (shadow only): the decision rules, the slot schedule, the state row and the refusal of live. GitHub is `FakeGh`;
nothing is ever dispatched."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from test_native_release_ci import make

from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.native import using
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import queue as queue_cmd
from steuermaschine_heinzel.native import rc_timer as t

REPO = "helmut-hoffer-von-ankershoffen/heinzel"
A, B, C = "a" * 40, "b" * 40, "c" * 40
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


def facts_for(gh, runs, subjects=("fix: a bug (#1)",), tags=("v0.9.98", "v0.9.99rc3"), pinned=None, load=1.0):
    gh.on("run list", runs)
    gh.on("git/matching-refs/tags/v", "".join(f"refs/tags/{x}\n" for x in tags))
    gh.on("/compare/", {"commits": [{"commit": {"message": s + "\n\nbody"}} for s in subjects]})
    g = Gh(gh, repo=REPO)
    return t.gather(g, None, REPO, "ci.yml", pinned or {}, load)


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
    f = facts_for(gh, [run(5, B), run(3, A)] + [lane(4, A, "failure")])
    assert f.sha == "" and t.decide("shadow", f)[0] == "skipped" and "macOS lane" in t.decide("shadow", f)[1]


def test_only_non_user_facing_or_nothing_new_skips(gh):
    f = facts_for(gh, [run(3, A), lane(4, A)], ["ci: x (#1)", "docs: y (#2)", "chore(deps): z (#3)", "test: w (#4)"])
    assert t.decide("shadow", f)[:2] == ("skipped", "only ci/docs/test/chore since v0.9.99rc3 (4 commits)")
    f = facts_for(gh, [run(3, A), lane(4, A)], [])
    assert "nothing new" in t.decide("shadow", f)[1]


def test_perf_and_breaking_feat_count_as_user_facing():
    assert t.user_facing(["perf(core): faster", "feat!: drop", "fix(a)!: b", "refactor: c", "feature: d"]) == ["perf(core): faster", "feat!: drop", "fix(a)!: b"]


@pytest.mark.parametrize("field,value,needle", [
    ("frozen", "scope release", "merge freeze"), ("drive", "a release command is running", "release command"),
    ("previous", "the previous RC 0.9.99rc3 failed and is unresolved", "failed and is unresolved"), ("load", 25.5, "load 25.5 is above 25"),
    ("unreadable", "the tags (boom)", "fails closed")])
def test_each_skip_rule_names_its_reason(field, value, needle):
    f = t.Facts(sha=A, since="v1", subjects=["fix: x"], tags=["v0.9.99rc3"], **{field: value})
    action, reason, _, _ = t.decide("shadow", f)
    assert action == "skipped" and needle in reason


def test_a_busy_machine_or_a_freeze_reads_no_github(gh):
    g = Gh(gh, repo=REPO)
    assert t.gather(g, None, REPO, "ci.yml", {}, 40.0).load == 40.0 and gh.calls == []


def test_off_decides_nothing_and_live_is_refused_with_the_owner_decision():
    assert t.decide("off", t.Facts(sha=A, subjects=["fix: x"]))[0] == "off"
    action, reason, version, _ = t.decide("live", t.Facts(sha=A, subjects=["fix: x"]))
    assert action == "refused" and not version and "owner decision" in reason and "release-branch RCs" in reason


def test_the_setting_defaults_to_shadow_and_rejects_unknown_values():
    assert t.RcTimerSettings().rc_timer == "shadow"
    with pytest.raises(ValueError):
        t.RcTimerSettings(rc_timer="auto")


def test_slots_cover_seven_to_twenty_three_berlin():
    assert t.slot_of(NOW) == "2026-12-20 15:15"
    assert t.slot_of(at(7)) == "2026-12-20 07:00" and t.slot_of(at(6, 59, 59)) is None
    assert t.slot_of(at(22, 59, 59)) == "2026-12-20 22:45" and t.slot_of(at(23)) is None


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
    assert t.slot(rt, at(6, 59), {}, "ci.yml", logs.append, notes.append) is None  # before 07:00
    assert gh.writes() == []


def test_live_in_the_setting_logs_the_refusal_and_reads_no_github(rt, gh, tmp_path, monkeypatch):
    monkeypatch.setattr(t.statedir, "path", lambda name: tmp_path / name)
    monkeypatch.setenv("SM_HEINZEL__RC_TIMER", "live")
    live = make(tmp_path, monkeypatch, gh)
    assert live.settings.get("rc_timer") == "live"
    logs = []
    got = t.slot(live, NOW, {}, "ci.yml", logs.append, lambda text: None)
    assert got.action == "refused" and "owner decision" in logs[0] and gh.calls == []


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


def test_main_reading_edge_cases(gh):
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
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.98\n")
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
