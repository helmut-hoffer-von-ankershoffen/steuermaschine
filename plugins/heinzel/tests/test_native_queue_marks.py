"""A PR that is queued again keeps what the command does not name: `--fixes-main` and the operator's guard authorization in
both orders, and what a new head ends (queue_lib/marks.py)."""

from __future__ import annotations

import json
import shlex

import pytest

from steuermaschine_heinzel.native.queue_lib import auto_arm, hzlib, main_plan, sonar_main
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

HEAD, NEXT, BASE = "a" * 40, "b" * 40, "c" * 40
FINDING = [["tests/x.py", 1, "skip"]]
AUTHORIZED = ["--expected-head", HEAD, "--authorize-guard", "diff read"]
RED = {"databaseId": 7, "headSha": "d" * 40}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A queue whose Core PR 812 stands at `head`; the diff guard reads `found` there."""
    now = {"head": HEAD, "found": FINDING}
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(hzlib, "ghj", lambda *args, default=None: {"title": "fix: x", "body": "one fix"} if "title,body" in args else default)
    monkeypatch.setattr(hzlib, "note", lambda text: None)
    monkeypatch.setattr(main_plan, "queue_gap", lambda pr, head: "")
    monkeypatch.setattr(qd, "pr_head", lambda repo, number: now["head"])
    monkeypatch.setattr(qd, "pr_open_state", lambda repo, number: "OPEN")
    monkeypatch.setattr(qd, "guard_findings", lambda repo, number: (now["found"], "FLAG skip" if now["found"] else "PASS"))
    monkeypatch.setattr(qd, "guard_base", lambda repo, number: BASE)
    monkeypatch.setattr(qd, "own_diff_digest", lambda repo, head: "own")
    return now


def add(*words):
    return qd.main(["add", *words, "812"])


def row():
    (item,) = qd.load()["items"]
    return item


def test_the_repair_that_is_authorized_later_stays_the_repair(world, capsys):
    world["found"] = []  # a repair with protected paths: nothing to refuse, the merge asks for the authorization
    assert add("--fixes-main", "--bead", "abc", "--after", "811") == 0
    assert add(*AUTHORIZED) == 0
    item = row()
    assert item["fixes_main"] and item["guard_authorization"]["reason"] == "diff read" and item["expected_head"] == HEAD
    assert (item["after"], item["bead"]) == (["811"], "abc")
    assert "812 keeps what it was queued with: --fixes-main, --after 811, --bead abc" in capsys.readouterr().out


@pytest.mark.parametrize("found", [FINDING, []])
def test_the_authorized_pr_that_becomes_the_repair_stays_authorized(world, capsys, found):
    world["found"] = found
    assert add(*AUTHORIZED) == 0
    before = row()["guard_authorization"]
    assert add("--fixes-main") == 0
    item = row()
    assert item["fixes_main"] and item["guard_authorization"] == before and item["expected_head"] == HEAD
    assert "812 keeps what it was queued with: --authorize-guard" in capsys.readouterr().out


def test_what_the_command_names_replaces_what_was_there(world):
    assert add(*AUTHORIZED, "--after", "811", "--bead", "abc") == 0
    assert add("--expected-head", HEAD, "--authorize-guard", "read again", "--after", "810", "--bead", "def") == 0
    item = row()
    assert (item["guard_authorization"]["reason"], item["after"], item["bead"]) == ("read again", ["810"], "def")


def test_other_findings_at_the_same_head_end_the_authorization(world, capsys):
    """Main moved, and the guard reads the diff against another base: the operator has not seen this."""
    assert add(*AUTHORIZED, "--fixes-main") == 0
    world["found"] = [*FINDING, ["tests/y.py", 2, "skip"]]
    assert add("--fixes-main") == 1
    assert row()["guard_authorization"] and row()["guard_digest"] == qd.findings_digest(FINDING)  # refused: the row stays as it was
    assert f'sm queue add 812 --fixes-main --expected-head {HEAD} --authorize-guard "REASON"' in capsys.readouterr().err
    world["found"] = []
    assert add("--fixes-main") == 0
    assert "guard_authorization" not in row() and "the diff guard reads other findings now" in capsys.readouterr().err


@pytest.mark.parametrize(("state", "repair"), [
    ({"main_failure": RED}, True), ({sonar_main.STATE: {"alarm": True, "sha": "d" * 40, "run": 9}}, True), ({"main_failure": {}}, False)])
def test_a_new_head_loses_the_authorization_and_is_the_repair_only_while_main_is_red(world, tmp_path, capsys, state, repair):
    world["found"] = []
    assert add(*AUTHORIZED, "--fixes-main", "--after", "811") == 0
    qd.update(**state)
    world["head"] = NEXT
    assert add("--expected-head", NEXT) == 0
    item, said = row(), capsys.readouterr()
    assert item["fixes_main"] is repair and item["guarded_head"] == NEXT
    assert "guard_authorization" not in item and "expected_head" not in item and item["after"] == []
    flag = " --fixes-main" if repair else ""
    assert f'it was given for {HEAD[:12]}, not for {NEXT[:12]}; read the diff, then: sm queue add 812{flag} --expected-head {NEXT} --authorize-guard "REASON"' in said.err
    assert ("no longer queued as the repair of main" in said.err) is not repair
    assert ("812 keeps what it was queued with: --fixes-main\n" in said.out) is repair


def test_a_new_head_with_findings_is_refused_under_the_old_authorization(world, capsys):
    assert add(*AUTHORIZED) == 0
    world["head"] = NEXT
    assert add("--fixes-main") == 1
    assert row()["guarded_head"] == HEAD and "refused 812" in capsys.readouterr().err


def test_an_override_stays_at_its_head_and_ends_with_it(world, capsys):
    world["found"] = []
    assert add("--expected-head", HEAD, "--override", "merge-freeze", "--reason", "the fix of the freeze") == 0
    record = row()["override"]
    assert add("--fixes-main") == 0
    assert row()["override"] == record and row()["expected_head"] == HEAD
    world["head"] = NEXT
    assert add("--expected-head", NEXT) == 0
    assert "override" not in row() and "the override of merge-freeze is dropped" in capsys.readouterr().err


def test_a_dropped_pr_and_a_merged_one_give_nothing_on(world):
    world["found"] = []
    assert add(*AUTHORIZED, "--fixes-main") == 0
    assert qd.main(["drop", "812"]) == 0
    assert add("--expected-head", HEAD) == 0
    assert not row()["fixes_main"] and "guard_authorization" not in row()
    assert add(*AUTHORIZED, "--fixes-main") == 0
    qd.save({**qd.load(), "items": [{**row(), "status": "merged"}]})
    assert add("--expected-head", HEAD) == 0
    assert not row()["fixes_main"] and "guard_authorization" not in row()


def test_a_main_failure_lane_takes_the_place_of_the_repair(world):
    assert add("--fixes-main", *AUTHORIZED) == 0
    assert add("--diagnostics-main", "log more", "--reviewed", "review: R", "--diagnostic-head", HEAD) == 0
    assert row()["diagnostics_main"] == "log more" and not row()["fixes_main"] and row()["guard_authorization"]


def test_the_printed_command_can_be_typed_for_every_repository(world, tmp_path):
    """`plugins #38` is the key of a row; `sm queue add` takes `plugins 38`."""
    command = auto_arm.authorize_command({"key": "plugins #38", "pr": "38", "guarded_head": HEAD})
    words = shlex.split(command)[3:]
    assert words[:2] == ["plugins", "38"]
    assert qd.main(["add", *words]) == 0
    assert json.loads((tmp_path / "queue.json").read_text())["items"][0]["guard_authorization"]["head"] == HEAD
