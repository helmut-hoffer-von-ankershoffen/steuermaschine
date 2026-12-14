"""`sm queue add` right after a push: GitHub may report the old head for a while (owner 2026-12-09). The add reads the
head again for a bounded time, and `--expected-head` takes a short SHA of exactly the PR's head."""

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

OLD, NEW = "a" * 40, "b1c2d3e4" + "f" * 32


@pytest.fixture
def world(tmp_path, monkeypatch, real_settle):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    clock = {"now": 1000.0, "heads": [OLD, OLD, OLD, NEW], "commits": [OLD, NEW], "slept": 0}

    def head(repo, number):
        return clock["heads"].pop(0) if len(clock["heads"]) > 1 else clock["heads"][0]

    def sleep(seconds):
        clock["slept"] += seconds
        clock["now"] += seconds

    def ghj(*args, default=None):
        if args[:2] == ("pr", "view") and "headRefOid,commits" in args:
            return {"headRefOid": head("", ""), "commits": [{"oid": oid} for oid in clock["commits"]]}
        return default

    monkeypatch.setattr(qd.time, "time", lambda: clock["now"])
    monkeypatch.setattr(hzlib, "sleep", sleep)
    monkeypatch.setattr(hzlib, "ghj", ghj)
    monkeypatch.setattr(hzlib, "note", lambda text: None)
    monkeypatch.setattr(qd, "pr_head", head)
    monkeypatch.setattr(qd, "pr_open_state", lambda repo, number: "OPEN")
    monkeypatch.setattr(qd, "guard_findings", lambda repo, number: ([], "PASS"))
    monkeypatch.setattr(qd, "guard_base", lambda repo, number: "c" * 40)
    return clock


def add(*words):
    return qd.main(["add", *words, "steuermaschine", "5"])


def test_a_just_pushed_head_is_read_again_until_github_shows_it(world, capsys):
    assert add("--expected-head", NEW) == 0
    assert qd.load()["items"][0]["guarded_head"] == NEW and 0 < world["slept"] <= hzlib.HEAD_SETTLE_SECONDS


def test_the_wait_is_bounded_and_then_refuses(world, capsys):
    world["heads"] = [OLD]
    assert add("--expected-head", NEW) == 1
    assert "read again for 60 s" in capsys.readouterr().err and world["slept"] <= hzlib.HEAD_SETTLE_SECONDS + 5


def test_a_short_sha_of_the_head_is_resolved(world):
    world["heads"] = [NEW]
    assert add("--expected-head", NEW[:8]) == 0
    row = qd.load()["items"][0]
    assert row["guarded_head"] == NEW and "expected_head" not in row  # a clean plain PR: the guarded head is its pin


def test_the_ship_pin_stays_where_an_operator_decision_is_bound_to_the_head(world):
    world["heads"] = [NEW]
    assert add("--expected-head", NEW, "--authorize-guard", "operator triage") == 0
    row = qd.load()["items"][0]
    assert row["expected_head"] == NEW and row["guard_authorization"]["head"] == NEW


@pytest.mark.parametrize("commits, prefix, said", [
    ([OLD, NEW, "b1c2d3e4" + "0" * 32], NEW[:8], "ambiguous"),
    ([OLD, NEW], OLD[:8], "is not the head of the PR"),
])
def test_a_short_sha_that_is_ambiguous_or_not_the_head_is_refused(world, capsys, commits, prefix, said):
    world["heads"], world["commits"] = [NEW], commits
    assert add("--expected-head", prefix) == 1
    assert said in capsys.readouterr().err and ("items" not in qd.load() or not qd.load()["items"])
