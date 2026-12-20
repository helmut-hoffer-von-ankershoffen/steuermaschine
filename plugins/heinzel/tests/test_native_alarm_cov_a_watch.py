"""alarm_lib.watch.collect: every check's reading, blind-check warnings and the slot sizes, on a scripted world.
The pure rules are replaced by markers, so these tests pin what watch feeds them and how it survives a failing read."""

import datetime
import json
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.alarm_lib import rules, watch

NOW = 1_800_000_000.0
REPO = "o/r"


class Gh:
    def __init__(self, answers):
        self.answers = answers  # (first words) -> data, or an Exception text
        self.runs = []

    def try_json(self, args, timeout=0):
        for prefix, value in self.answers.items():
            if " ".join(args).startswith(prefix):
                return (None, value) if isinstance(value, str) else (value, None)
        return None, "no answer"

    def run(self, args, timeout=0, retry=True):
        if args[:2] == ["release", "download"]:
            return SimpleNamespace(rc=0, out=json.dumps(self.answers.get("__marker", {})), err="")
        self.runs.append(args)
        return self.answers["__ref"]


def world(tmp_path, answers, ps=(), rehearsal=None):
    def processes():
        if isinstance(ps, Exception):
            raise ps
        return list(ps)

    return SimpleNamespace(repo=REPO, state_dir=tmp_path, gh=Gh(answers), processes=processes, rehearsal=rehearsal if rehearsal is not None else {})


@pytest.fixture(autouse=True)
def markers(monkeypatch):
    monkeypatch.setattr(rules, "required_contexts", lambda data: ["CI OK"])
    monkeypatch.setattr(rules, "stall_alarm", lambda key, state, rollup, required, since, now, block: rules.alarm("WARN", f"stall:{key}", f"{state} {[c['name'] for c in rollup]} {since} {block}"))
    monkeypatch.setattr(rules, "main_red_alarm", lambda run, jobs: rules.alarm("ALERT", "main-red", f"red {run['databaseId']} {jobs}"))
    monkeypatch.setattr(rules, "candidate_alarms", lambda runs, jobs_of, now, dropped: [])
    monkeypatch.setattr(rules, "admission_alarms", lambda runs, covered, now, waiting: [])
    monkeypatch.setattr(rules, "slot_alarm", lambda sizes: rules.alarm("WARN", "registry-slots", json.dumps(sizes, sort_keys=True)))
    monkeypatch.setattr(rules, "release_alarm", lambda data, changed, active, now: rules.alarm("INFO", "release", f"{data} {active}"))


QUIET = {
    "api repos/o/r/releases/latest": {"tag_name": "v0.9.40"},  # no accepted marker: nothing to expect on TestFlight
    "run list -R o/r --workflow": [],
    "run list -R o/r -L 100": [],
    "api repos/o/r/actions/variables": {"variables": [{"name": "FOCUSED_CI_PLANS", "value": "xx"}]},
}


def keys(found):
    return {a["key"]: a for a in found}


def test_a_quiet_world_yields_only_the_slot_line(tmp_path):
    found = watch.collect(world(tmp_path, dict(QUIET)), NOW)
    assert list(keys(found)) == ["registry-slots"] and keys(found)["registry-slots"]["text"] == '{"FOCUSED_CI_PLANS": 2}'


def test_queue_stalls_read_each_queued_pr(tmp_path):
    (tmp_path / "queue.json").write_text(json.dumps({"blocked": "freeze", "items": [
        {"pr": 5, "key": "5", "status": "queued", "repo": REPO, "added": 100.0},
        {"pr": 6, "key": "6", "status": "queued", "repo": REPO},
        {"pr": 7, "key": "7", "status": "merged", "repo": REPO},
        {"pr": 8, "key": "8", "status": "queued", "repo": "other/x"}]}))
    answers = {**QUIET, "api repos/o/r/rules/branches/main": [],
               "pr view 5": {"state": "OPEN", "mergeStateStatus": "BLOCKED", "statusCheckRollup": [{"name": "CI OK", "completedAt": "2026-11-13T10:00:00Z"}, {"name": "Focused x"}]},
               "pr view 6": {"state": "CLOSED"}}
    found = keys(watch.collect(world(tmp_path, answers), NOW))
    assert "stall:6" not in found
    text = found["stall:5"]["text"]
    assert text.startswith("BLOCKED ['CI OK']") and text.endswith("freeze")
    answers["pr view 6"] = {"state": "OPEN", "statusCheckRollup": None, "mergeStateStatus": "CLEAN"}
    answers["api repos/o/r/rules"] = None
    assert "stall:6" in keys(watch.collect(world(tmp_path, answers), NOW))
    del answers["pr view 6"]
    blind = keys(watch.collect(world(tmp_path, answers), NOW))
    assert blind["blind:queue-stall"]["text"] == "ALARM CHECK queue-stall unavailable: PR 6 unreadable" and blind["blind:queue-stall"]["cls"] == "WARN"


def test_queue_with_nothing_queued_is_quiet(tmp_path):
    (tmp_path / "queue.json").write_text(json.dumps({"items": [{"pr": 7, "status": "merged"}]}))
    assert "blind:queue-stall" not in keys(watch.collect(world(tmp_path, dict(QUIET)), NOW))


def test_main_red_reads_jobs_and_flags_unreadable_runs(tmp_path):
    ok = {**QUIET, "run list -R o/r --workflow": [{"databaseId": 3, "conclusion": "failure"}], "api repos/o/r/actions/runs/3/jobs": {"jobs": [{"name": "j", "conclusion": "failure", "status": "completed", "x": 1}]}}  # noqa: E501
    found = keys(watch.collect(world(tmp_path, ok), NOW))
    assert found["main-red"]["text"] == "red 3 [{'name': 'j', 'conclusion': 'failure', 'status': 'completed'}]"
    ok["api repos/o/r/actions/runs/3/jobs"] = None
    assert keys(watch.collect(world(tmp_path, ok), NOW))["main-red"]["text"] == "red 3 []"
    ok["run list -R o/r --workflow"] = [{"databaseId": 3, "conclusion": "SUCCESS"}]
    assert "main-red" not in keys(watch.collect(world(tmp_path, ok), NOW))
    ok["run list -R o/r --workflow"] = []
    assert "main-red" not in keys(watch.collect(world(tmp_path, ok), NOW))
    ok["run list -R o/r --workflow"] = "boom"
    assert "blind:main-red" in keys(watch.collect(world(tmp_path, ok), NOW))


def _by_event(push, schedule):
    """A Gh that answers the newest completed run of main per trigger event."""
    answers = {**QUIET, "api repos/o/r/actions/runs/9/jobs": {"jobs": []}, "api repos/o/r/actions/runs/4/jobs": {"jobs": []}}
    gh = Gh(answers)
    plain = gh.try_json

    def try_json(args, timeout=0):
        text = " ".join(args)
        if text.startswith("run list -R o/r --workflow"):
            assert "--branch main" in text and "--status completed" in text
            return (push if "--event push" in text else schedule if "--event schedule" in text else []), None
        return plain(args, timeout)

    gh.try_json = try_json
    return gh


def _mains(tmp_path, push, schedule):
    w = world(tmp_path, dict(QUIET))
    w.gh = _by_event(push, schedule)
    return [a["text"] for a in watch.collect(w, NOW) if a["key"] == "main-red"]


def test_a_red_scheduled_run_of_main_raises_although_the_latest_push_run_is_green(tmp_path):
    green = [{"databaseId": 4, "conclusion": "success"}]
    red_nightly = [{"databaseId": 9, "conclusion": "failure"}]
    assert _mains(tmp_path, green, red_nightly) == ["red 9 []"]  # the nightly alone
    assert _mains(tmp_path, [{"databaseId": 4, "conclusion": "failure"}], red_nightly) == ["red 4 []", "red 9 []"]  # both are named
    assert _mains(tmp_path, green, green) == [] and _mains(tmp_path, green, []) == []  # no nightly yet: only the push run counts
    assert _mains(tmp_path, [{"databaseId": 9, "conclusion": "failure"}], red_nightly) == ["red 9 []"]  # one run is not named twice


def test_an_unreadable_scheduled_read_blinds_the_main_check(tmp_path):
    w = world(tmp_path, dict(QUIET))
    w.gh = _by_event([{"databaseId": 4, "conclusion": "success"}], "boom")
    assert "blind:main-red" in keys(watch.collect(w, NOW))


def test_recent_runs_unreadable_blinds_candidate_and_admission(tmp_path, monkeypatch):
    bad = {**QUIET, "run list -R o/r -L 100": "boom"}
    found = keys(watch.collect(world(tmp_path, bad), NOW))
    assert "blind:candidate" in found and "blind:admission" in found


def test_candidate_dropped_branch_and_admission_waiting_and_covered(tmp_path, monkeypatch):
    seen = {}

    def candidate(runs, jobs_of, now, dropped):
        seen["dropped"] = [dropped("release/v1")]
        seen["jobs"] = jobs_of(8)
        return [rules.alarm("INFO", "cand", "c")]

    def admission(runs, covered, now, waiting):
        seen["covered"], seen["waiting"] = covered, waiting
        return [rules.alarm("INFO", "adm", "a")]

    monkeypatch.setattr(rules, "candidate_alarms", candidate)
    monkeypatch.setattr(rules, "admission_alarms", admission)
    (tmp_path / "focused-admission-receipts").mkdir()
    (tmp_path / "focused-admission-receipts" / f"head-{'a' * 40}-1.json").write_text("{}")
    answers = {**QUIET, "pr list -R o/r --head release/v1": [{"number": 1, "state": "MERGED"}, {"number": 2, "state": "CLOSED"}],
               "api repos/o/r/actions/runs/8/jobs": {"jobs": [{"name": "n", "conclusion": None, "status": "queued"}]},
               "__ref": SimpleNamespace(rc=1, out="gh: HTTP 404", err="")}
    ps = [(7, "00:05", "/usr/bin/python3 -I tool prepare /abs/packet.json")]
    keys(watch.collect(world(tmp_path, answers, ps=ps), NOW))
    assert seen["dropped"] == [True] and seen["jobs"] == [{"name": "n", "conclusion": None, "status": "queued"}] and seen["covered"] == {"a" * 40}
    # branch still there, an unreadable answer, open pulls and no pulls are never "dropped"
    for ref in (SimpleNamespace(rc=0, out="", err=""), SimpleNamespace(rc=1, out="gh: HTTP 500", err="")):
        answers["__ref"] = ref
        keys(watch.collect(world(tmp_path, answers), NOW))
        assert seen["dropped"] == [False]
    answers["__ref"] = SimpleNamespace(rc=1, out="", err="HTTP 404")
    for pulls in ([{"number": 1, "state": "OPEN"}], [], "boom"):
        answers["pr list -R o/r --head release/v1"] = pulls
        keys(watch.collect(world(tmp_path, answers), NOW))
        assert seen["dropped"] == [False]


def test_waiting_ignores_unreadable_process_list_and_missing_receipts(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(rules, "admission_alarms", lambda runs, covered, now, waiting: seen.append((covered, waiting)) or [])
    watch.collect(world(tmp_path, dict(QUIET), ps=RuntimeError("ps failed")), NOW)
    assert seen == [(set(), False)]
    watch.collect(world(tmp_path, dict(QUIET), ps=[(1, "01:00", "/sbin/launchd")]), NOW)
    assert seen[-1] == (set(), False)


def test_slots_unreadable_and_slot_sizes(tmp_path):
    found = keys(watch.collect(world(tmp_path, {**QUIET, "api repos/o/r/actions/variables": "boom"}), NOW))
    assert found["blind:registry-slots"]["text"].endswith("registry variables unreadable")
    w = world(tmp_path, {"api repos/o/r/actions/variables": {"variables": [{"name": "FOCUSED_CI_PLANS_V2_0", "value": "é"}, {"name": "OTHER", "value": "x"}, {"name": "FOCUSED_CI_PLANS_V2_1"}]}})
    assert watch.slot_sizes(w) == {"FOCUSED_CI_PLANS_V2_0": 2, "FOCUSED_CI_PLANS_V2_1": 0}
    assert watch.slot_sizes(world(tmp_path, {"api repos/o/r/actions/variables": {"variables": "x"}})) is None
    assert watch.slot_sizes(world(tmp_path, {"api repos/o/r/actions/variables": None, })) is None


def test_release_receipt_variants(tmp_path):
    answers = {**QUIET, "run list -R o/r -L 100": [{"headBranch": "release/v1", "status": "queued"}, {"headBranch": "main", "status": "queued"}, {"headBranch": "release/v2", "status": "completed"}]}
    assert "release" not in keys(watch.collect(world(tmp_path, answers), NOW))
    (tmp_path / "release.json").write_text("{bad")
    assert "release" not in keys(watch.collect(world(tmp_path, answers), NOW))
    (tmp_path / "release.json").write_text(json.dumps({"version": "1"}))
    assert keys(watch.collect(world(tmp_path, answers), NOW))["release"]["text"] == "{'version': '1'} 1"




def test_recorded_rows():
    rows = watch.recorded_rows({"b": {"cls": "ALERT", "text": "t", "first": 1, "acked": 1}, "a": {}, "c": "x"})
    assert rows == [{"cls": "WARN", "key": "a", "text": "", "first": None, "acked": False, "new": False},
                    {"cls": "ALERT", "key": "b", "text": "t", "first": 1, "acked": True, "new": False}]


def accepted(minutes_ago):
    """A world whose Latest release is accepted, its acceptance.json uploaded MINUTES_AGO before NOW."""
    at = datetime.datetime.fromtimestamp(NOW - minutes_ago * 60, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {**QUIET, "__marker": {"schema": 1, "project": "heinzel", "version": "0.9.40", "accepted": True, "acceptance_run": 7},
            "api repos/o/r/releases/tags/v0.9.40": {"assets": [{"name": "other", "updated_at": "2020-01-01T00:00:00Z"},
                                                               {"name": "acceptance.json", "updated_at": at}]}}


def ios_receipt(tmp_path, version, **fields):
    (tmp_path / "ios").mkdir(exist_ok=True)
    (tmp_path / "ios" / f"v{version}.json").write_text(json.dumps({"version": version, **fields}))


@pytest.mark.parametrize(("age", "raised"), [(29, False), (31, True)])
def test_an_accepted_release_whose_testflight_never_started_alarms_after_30_minutes(tmp_path, age, raised):
    ios_receipt(tmp_path, "0.9.39", clean=True)  # the older release's receipt says nothing about this one
    found = keys(watch.collect(world(tmp_path, accepted(age)), NOW))
    assert ("ios:0.9.40:missing" in found) is raised and "blind:ios-missing" not in found
    if raised:
        assert found["ios:0.9.40:missing"]["cls"] == "ALERT" and found["ios:0.9.40:missing"]["text"].endswith("sm release ios 0.9.40")


@pytest.mark.parametrize("fields", [{"clean": True}, {"clean": False, "running": True, "at": "2099-01-01T00:00:00+00:00"}])
def test_a_clean_or_running_testflight_step_is_not_missing(tmp_path, fields):
    ios_receipt(tmp_path, "0.9.40", **fields)
    assert not [k for k in keys(watch.collect(world(tmp_path, accepted(90)), NOW)) if k.startswith("ios")]


def test_a_not_clean_step_alarms_once_even_below_a_newer_receipt(tmp_path):
    ios_receipt(tmp_path, "0.9.40", clean=False, reason="x")
    found = keys(watch.collect(world(tmp_path, accepted(90)), NOW))
    assert [k for k in found if k.startswith("ios")] == ["ios:0.9.40"]
    ios_receipt(tmp_path, "0.9.41", clean=True)
    found = keys(watch.collect(world(tmp_path, accepted(90)), NOW))
    assert [k for k in found if k.startswith("ios")] == ["ios:0.9.40:missing"]


def test_an_unaccepted_latest_is_quiet_and_an_unreadable_one_is_a_blind_check(tmp_path):
    assert "blind:ios-missing" not in keys(watch.collect(world(tmp_path, dict(QUIET)), NOW))
    assert "blind:ios-missing" in keys(watch.collect(world(tmp_path, {**QUIET, "api repos/o/r/releases/latest": "boom"}), NOW))
    no_time = {**accepted(90), "api repos/o/r/releases/tags/v0.9.40": {"assets": []}}
    assert "blind:ios-missing" in keys(watch.collect(world(tmp_path, no_time), NOW))


def tagged(root, version, age=31, **fields):
    target = root / "release" / f"v{version}.json"
    target.parent.mkdir(exist_ok=True)
    time = datetime.datetime.fromtimestamp(NOW - age * 60, datetime.UTC).isoformat()
    target.write_text(json.dumps({"version": version, "freeze_lifted_at": time, **fields}))
    return target


def test_newest_tagged_rc_alarms_from_handoff_at_30_minutes_without_extra_github_reads(tmp_path, monkeypatch):
    queries = []
    def counted(method):
        def read(self, args, *rest, **kwargs):
            queries.append((method.__name__, args))
            return method(self, args, *rest, **kwargs)
        return read

    monkeypatch.setattr(Gh, "try_json", counted(Gh.try_json))
    monkeypatch.setattr(Gh, "run", counted(Gh.run))
    watch.collect(world(tmp_path, accepted(1)), NOW)
    usual = queries.copy()
    tagged(tmp_path, "0.9.41rc9", age=90, finished=True, accepted=True)
    tagged(tmp_path, "0.9.41rc10", age=30)
    (tmp_path / "release.json").write_text(json.dumps({"version": "0.9.41rc11"}))  # next cut is pre-tag
    ios_receipt(tmp_path, "0.9.41rc9", clean=True)
    for seconds in (-1, 0):
        queries.clear()
        found = keys(watch.collect(world(tmp_path, accepted(1)), NOW + seconds))
        assert queries == usual
        alarms = [key for key in found if key.startswith("ios:")]
        assert alarms == ([] if seconds < 0 else ["ios:0.9.41rc10:missing"])
        if alarms:
            assert found[alarms[0]]["cls"] == "ALERT" and "sm why 0.9.41rc10" in found[alarms[0]]["text"]


@pytest.mark.parametrize("evidence", ["running", "clean", "failed", "submission", "newer-ios", "final-tag",
                                      "accepted-stable", "absorbed", "rejected", "pre-tag"])
def test_candidate_start_alarm_requires_a_current_tag_without_start_evidence(tmp_path, evidence):
    version = "0.9.40rc1" if evidence == "accepted-stable" else "0.9.41rc1"
    if evidence == "pre-tag":
        (tmp_path / "release.json").write_text(json.dumps({"version": version, "release_pr_opened": True}))
    else:
        tagged(tmp_path, version, finished=evidence in {"absorbed", "rejected"}, absorbed_by="next" if evidence == "absorbed" else "")
    if evidence in {"running", "clean", "failed"}:
        ios_receipt(tmp_path, version, clean=evidence == "clean", running=evidence == "running")
    elif evidence == "submission":
        path = tmp_path / "ios" / "submissions" / f"v{version}.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"version": version, "status": "submitting", "build": "3"}))
    elif evidence == "newer-ios":
        ios_receipt(tmp_path, "0.9.41rc2", clean=True)
    elif evidence == "final-tag":
        tagged(tmp_path, "0.9.41")
    found = keys(watch.collect(world(tmp_path, accepted(1)), NOW))
    assert f"ios:{version}:missing" not in found and "blind:ios-rc-missing" not in found


@pytest.mark.parametrize("broken", ["tag-time", "tag-version", "ios-file", "ios-state", "submission-version", "submission-state"])
def test_unreadable_candidate_evidence_is_a_blind_check_not_a_missing_start(tmp_path, broken):
    version = "0.9.41rc1"
    tail = tagged(tmp_path, version)
    if broken == "tag-time":
        tagged(tmp_path, version, freeze_lifted_at="unknown")
    elif broken == "tag-version":
        tail.write_text(json.dumps({"version": "0.9.41rc2"}))
    elif broken == "ios-file":
        (tmp_path / "ios").mkdir()
        (tmp_path / "ios" / tail.name).write_text("{")
    elif broken == "ios-state":
        ios_receipt(tmp_path, version)
    else:
        directory = tmp_path / "ios" / "submissions"
        directory.mkdir(parents=True)
        (directory / tail.name).write_text(json.dumps({"version": version if broken == "submission-state" else "0.9.41rc2"}))
    found = keys(watch.collect(world(tmp_path, accepted(90)), NOW))
    assert f"ios:{version}:missing" not in found and found["blind:ios-rc-missing"]["cls"] == "WARN"
    assert found["ios:0.9.40:missing"]["cls"] == "ALERT"  # the independent Stable check still ran
