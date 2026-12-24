"""The 0.9.59 learnings for the queue (L1, L2, L13): green PRs that wait are an ALERT, the release's own hold no longer
blocks the fix main needs before its candidate, every configured repository is queued, mergeStateStatus UNKNOWN is
asked again, no GitHub update-branch, and main red only by known flakes names its route. Also: the auto-revert's
record of handled runs survives the state file's load (it was dropped, so every tick handled the run again)."""

import json
import time

import pytest
from test_native_queue_commands import ARM, CORE, HEAD, MAIN_RUNS, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine.testing import invoke
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import queue as area
from steuermaschine_heinzel.native.queue_lib import auto_arm, hzlib, wire

SM = "helmut-hoffer-von-ankershoffen/steuermaschine"
RED_MAIN = [{**MAIN_RUNS[0], "conclusion": "failure", "databaseId": 501, "headSha": "2" * 40}]
TOKEN = "1" * 32


def tick(runtime):
    area.reset()
    return invoke(runtime, ["daemon", "queue"])


def merges(gh):  # noqa: F811
    return [line for line in gh.lines() if line.startswith("pr merge")]


@pytest.fixture
def alarms(monkeypatch):
    raised = []
    monkeypatch.setattr(wire, "raise_alarm", lambda key, level, text, source="queue": raised.append((key, level, text)) or {})
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": True)
    return raised


def release_hold(version="0.9.59", **receipt):
    holds = hzlib.release_holds()
    holds.mkdir(parents=True, exist_ok=True)
    (holds / TOKEN).write_text(version)
    statedir.path("release.json").write_text(json.dumps({"version": version, "freeze_token": TOKEN, **receipt}))


# --- L1: the release hold before the candidate, and the green-wait ALERT ------------------------------------------------

def test_a_main_fix_is_armed_while_the_release_hold_waits_for_a_green_main_before_its_candidate(rt, gh, monkeypatch):  # noqa: F811
    """#1012/#1013 (0.9.59): the hold was taken at 13:46, main was red, the release gate stopped, the fixes waited."""
    queue_one(rt, fixes_main=True)
    queue_one(rt, key="802", pr="802", fixes_main=False)
    gh.on("pr list", []).on("pr merge", "").on("pr view 802", {**PR, "headRefOid": HEAD}).on("run list", RED_MAIN)
    release_hold()
    assert hzlib.freeze_scope() == "release"
    assert tick(rt).exit_code == 0
    assert merges(gh) == [ARM]  # the fix only
    held = next(i for i in items(rt) if i["key"] == "802")
    assert held["detail"] == auto_arm.HELD


@pytest.mark.parametrize("receipt", [{"candidate_ci": {"run_id": 1}}, {"release_pr_opened": {"pr": 9}}, {"pypi": "2026-11-29T21:01:26Z"}])
def test_once_the_candidate_started_the_release_hold_holds_the_fix_too(rt, gh, receipt):  # noqa: F811
    queue_one(rt, fixes_main=True)
    gh.on("pr list", []).on("pr merge", "").on("run list", RED_MAIN)
    release_hold(**receipt)
    assert tick(rt).exit_code == 0
    assert not merges(gh) and items(rt)[-1]["detail"] == auto_arm.HELD


def test_a_green_main_keeps_the_pre_candidate_hold_on_every_pr(rt, gh):  # noqa: F811
    queue_one(rt, fixes_main=True)
    gh.on("pr list", []).on("pr merge", "")
    release_hold()
    assert tick(rt).exit_code == 0
    assert not merges(gh)


def test_a_green_pr_held_longer_than_15_minutes_raises_an_alert_naming_the_hold(rt, gh, monkeypatch, alarms):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", []).on("pr merge", "")
    release_hold()
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert row["green_waiting_since"] and not [a for a in alarms if a[0] == "queue-green:801"]
    data = json.loads(rt.state_file.read_text())
    monkeypatch.setattr(time, "time", lambda now=time.time(): now)  # it stands still: the minutes are exact
    data["items"][-1]["green_waiting_since"] = int(time.time()) - 16 * 60
    rt.state_file.write_text(json.dumps(data))
    assert tick(rt).exit_code == 0
    _key, level, text = next(a for a in alarms if a[0] == "queue-green:801")
    assert level == "ALERT" and "green checks and is not merged after 16 min" in text and "merge freeze" in text and "sm queue why" in text
    why = invoke(rt, ["queue", "why"]).stdout
    assert "item 801: green checks and unmerged for 16 min" in why


def test_a_pr_with_pending_checks_raises_no_green_wait_alert(rt, gh, alarms):  # noqa: F811
    pending = [{"name": "CI OK", "status": "IN_PROGRESS", "conclusion": ""}]
    queue_one(rt, green_waiting_since=1)
    gh.on("pr list", []).on("pr view 801", {**PR, "statusCheckRollup": pending})
    assert tick(rt).exit_code == 0
    assert not [a for a in alarms if a[0] == "queue-green:801"] and not items(rt)[-1].get("green_waiting_since")


def test_why_no_longer_reads_the_retired_trains_batch_as_a_stall(rt):  # noqa: F811
    data = json.loads(rt.state_file.read_text())
    data["last_batch"] = int(time.time()) - 9978 * 60
    rt.state_file.write_text(json.dumps(data))
    line = next(x for x in invoke(rt, ["queue", "why"]).stdout.splitlines() if "last batch" in x)
    assert "retired serial train" in line and "not a stall" in line


# --- L2: every configured repository, UNKNOWN asked again, no GitHub update-branch ------------------------------------

@pytest.mark.parametrize("words", [["sm", "109"], ["steuermaschine", "109"]])
def test_queue_add_takes_a_steuermaschine_pr(rt, gh, words):  # noqa: F811
    gh.on("pr view 109", {**PR}).on("pr diff 109", "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
    out = invoke(rt, ["queue", "add", *words])
    assert out.exit_code == 0 and out.stdout == "queued sm #109\n", out
    row = items(rt)[-1]
    assert (row["key"], row["repo"], row["pr"]) == ("sm #109", SM, "109")


def test_queue_add_does_not_know_the_word_of_an_update(rt, gh):  # noqa: F811
    """`sm pr update` says from which head it merged main; a person who could say it would carry marks over to any change."""
    out = invoke(rt, ["queue", "add", "801", "--expected-head", HEAD, "--updated-from", "b" * 40])
    assert out.exit_code == 2 and "No such option" in out.stderr and "--updated-from" in out.stderr, out
    assert "801" not in [row["key"] for row in items(rt)]


def test_a_repository_of_the_setting_status_pr_repos_is_known(rt):  # noqa: F811
    rt.settings.of("heinzel")["status_pr_repos"] = ["heinzel", "heinzel-extra"]
    out = invoke(rt, ["queue", "drop", "extra", "5"])
    assert out.exit_code == 0 and "not in the queue: extra #5" in out.stdout


def test_merge_state_unknown_is_asked_again_and_armed_once_clean(rt, gh):  # noqa: F811
    queue_one(rt, key="sm #109", pr="109", repo=SM)
    gh.on("pr list", []).on("pr merge", "").on("pr view 109", {**PR, "mergeStateStatus": "UNKNOWN"}, {**PR, "mergeStateStatus": "UNKNOWN"},
                                                               {**PR, "mergeStateStatus": "CLEAN"})
    assert tick(rt).exit_code == 0
    assert items(rt)[-1]["status"] == "queued" and not merges(gh)
    assert tick(rt).exit_code == 0
    assert merges(gh) == [f"pr merge 109 -R {SM} --squash --auto --match-head-commit {HEAD} --author-email {hzlib.OWNER_EMAIL}"]


def test_a_behind_pr_of_another_repository_is_never_updated_by_github(rt, gh):  # noqa: F811
    queue_one(rt, key="sm #109", pr="109", repo=SM)
    gh.on("pr list", []).on("pr view 109", {**PR, "mergeStateStatus": "BEHIND"})
    assert tick(rt).exit_code == 0
    assert not any("update-branch" in line for line in gh.lines())
    row = items(rt)[-1]
    assert row["status"] == "queued" and "sm pr update 109 --repo sm" in row["wait_reason"]


# --- L13: main red only by a known flake with an open bead -----------------------------------------------------------

FLAKY_JOBS = {"total_count": 2, "jobs": [{"name": "Known flaky web", "status": "completed", "conclusion": "failure", "id": 7},
                                         {"name": "CI OK", "status": "completed", "conclusion": "failure", "id": 8}]}


@pytest.fixture
def flaky(rt, gh):  # noqa: F811
    (rt.records / "research" / "known-failures.toml").write_text('[[known]]\nmatch = "known flaky"\nbead = "9kk"\nuntil = 2099-11-11\nnote = "x"\n')
    gh.on("run list", RED_MAIN).on("runs/501/attempts/1/jobs", FLAKY_JOBS).on("show 9kk", {"id": "9kk", "status": "open", "labels": ["flaky"]})
    return gh


def test_why_says_main_is_red_only_by_a_known_flake_and_names_the_fix_pr_route(rt, flaky):  # noqa: F811
    out = invoke(rt, ["queue", "why"]).stdout
    line = next(x for x in out.splitlines() if "known-flaky" in x)
    assert "main run 501" in line and "Known flaky web (bead 9kk, open)" in line and "fix PR" in line and "first-attempt" not in line
    assert "a rerun of the failed jobs whose latest attempt is green makes main green" in line
    assert "verdict: nothing queued; main is red only by known flakes" in out


def test_a_closed_bead_is_not_a_known_flake_route(rt, flaky):  # noqa: F811
    flaky.on("show 9kk", {"id": "9kk", "status": "closed"})
    assert "known-flaky" not in invoke(rt, ["queue", "why"]).stdout


def test_the_tick_raises_the_flaky_main_alert_for_bare_sm(rt, flaky, alarms):  # noqa: F811
    assert tick(rt).exit_code == 0
    key, level, text = next(a for a in alarms if a[0].startswith("main-flaky:"))
    assert key == "main-flaky:501" and level == "ALERT" and "fix PR" in text


# --- the auto-revert record -------------------------------------------------------------------------------------------

def test_the_auto_revert_record_survives_every_write_of_the_state_file(rt):  # noqa: F811
    """The live log repeated "the revert branch revert/pr-1009 has a PR already" every tick: load() dropped the record."""
    data = json.loads(rt.state_file.read_text())
    data["auto_reverts"] = {"46267947186": {"sha": "a" * 8, "branch": "revert/pr-1009"}}
    rt.state_file.write_text(json.dumps(data))
    assert invoke(rt, ["queue", "drop", data["items"][0]["key"]]).exit_code == 0
    assert json.loads(rt.state_file.read_text())["auto_reverts"] == data["auto_reverts"]
