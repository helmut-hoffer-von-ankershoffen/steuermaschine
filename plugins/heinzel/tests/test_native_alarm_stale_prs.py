"""24huq: open pull requests older than 48h without green CI raise ONE recorded STALE alarm that bare `sm` shows and
`sm alarm ack prs:stale` acknowledges; a pull request that turns stale after the ack raises it again."""

import pytest
from test_native_alarm_owner_asks import NOW, alerts, iso, runtime

from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.native.alarm_lib import stale
from steuermaschine_heinzel.native.queue_lib import queue_daemon
from steuermaschine_heinzel.native.status_lib import prtable

HOUR = 3600


def node(number, created, conclusion="SUCCESS", status="COMPLETED"):
    checks = [{"__typename": "CheckRun", "name": "CI", "status": status, "conclusion": conclusion}] if conclusion is not None else []
    return {"number": number, "title": f"pr {number}", "isDraft": False, "mergeStateStatus": "BLOCKED", "createdAt": iso(created), "author": {"login": "a"},
            "reviewThreads": {"nodes": []}, "commits": {"nodes": [{"commit": {"oid": "c" * 40, "statusCheckRollup": {"contexts": {"nodes": checks}}}}]}}


class Gh:
    def __init__(self, repos):
        self.repos, self.calls = repos, []

    def try_json(self, args, timeout=None):
        repo = next(a.split("=", 1)[1] for a in args if a.startswith("repo="))
        self.calls.append(repo)
        if repo not in self.repos:
            return None, "HTTP 502"
        return {"data": {"repository": {"pullRequests": {"nodes": self.repos[repo]}}}}, ""


def rows(nodes, repo="heinzel"):
    return [prtable.row(repo, n, prtable.datetime.fromtimestamp(NOW).astimezone()) for n in nodes]


def test_the_rule_takes_old_prs_without_green_ci_and_keeps_young_or_green_ones():
    found = stale.stale(rows([node(1, NOW - 49 * HOUR, "FAILURE"), node(2, NOW - 49 * HOUR), node(3, NOW - 47 * HOUR, "FAILURE"),
                              node(4, NOW - 72 * HOUR, None), node(5, NOW - 50 * HOUR, "", "IN_PROGRESS")]), NOW)
    assert [(r.number, r.ci) for r in found] == [(1, "FAIL 1"), (4, "none"), (5, "running 1")]
    text = stale.build(found)["text"]
    assert text.startswith("STALE 3 open PRs older than 48h without green CI: heinzel#1 (FAIL 1, ") and "sm status --prs" in text
    assert stale.build([]) is None
    draft = rows([node(7, NOW - 99 * HOUR, "FAILURE")])[0].model_copy(update={"state": "DRAFT"})
    assert stale.stale([draft], NOW) == []  # review F3: a draft is not ready by intent
    unreadable = rows([node(6, NOW - 99 * HOUR, "FAILURE")])[0].model_copy(update={"created": "not a time"})
    assert stale.stale([unreadable], NOW) == []


@pytest.fixture
def rt(tmp_path, monkeypatch):
    rt, _ = runtime(tmp_path, [])
    monkeypatch.setenv("SM_HEINZEL__ALARM_STATE_FILE", str(tmp_path / "state" / "alarm.json"))  # the alarm file outside a command
    monkeypatch.setenv("HZ_ALARM_NOTIFY", "off")  # not a test of delivery: no "alarms are not delivered" row beside the one under test
    return rt


def test_one_alarm_is_recorded_shown_by_bare_sm_acknowledged_and_raised_again_by_a_newly_stale_pr(rt):
    store = rt.providers.store
    gh = Gh({"heinzel": [node(1, NOW - 60 * HOUR, "FAILURE")], "steuermaschine": [node(7, NOW - 50 * HOUR, None), node(8, NOW - HOUR, "FAILURE")]})
    found = stale.record(gh, store, "o", ["heinzel", "steuermaschine"], NOW)
    assert found is not None and "STALE 2 open PRs" in found["text"] and "heinzel#1" in found["text"] and "steuermaschine#7" in found["text"]
    shown = alerts(rt)
    assert len(shown) == 1 and "sm alarm ack prs:stale" in shown[0] and "#8" not in shown[0]
    assert invoke(rt, ["alarm", "ack", stale.KEY]).exit_code == 0
    assert alerts(rt) == []
    assert stale.record(gh, store, "o", ["heinzel", "steuermaschine"], NOW + 60) is not None and alerts(rt) == []  # nothing new: still acknowledged
    later = NOW + 48 * HOUR  # #8 is stale now, after the ack
    assert "STALE 3" in stale.record(gh, store, "o", ["heinzel", "steuermaschine"], later)["text"]
    assert stale.KEY not in (store.load("alarms", "acks") or {}) and len(alerts(rt)) == 1


def test_the_alarm_goes_when_nothing_is_stale_and_stays_when_a_repository_cannot_be_read(rt):
    store = rt.providers.store
    stale.record(Gh({"heinzel": [node(1, NOW - 60 * HOUR, "FAILURE")]}), store, "o", ["heinzel"], NOW)
    with pytest.raises(RuntimeError, match="could not list steuermaschine"):
        stale.record(Gh({"heinzel": []}), store, "o", ["heinzel", "steuermaschine"], NOW)
    assert len(alerts(rt)) == 1  # unknown is not "none stale": the recorded alarm stays
    assert stale.record(Gh({"heinzel": [node(1, NOW - 60 * HOUR)]}), store, "o", ["heinzel"], NOW) is None
    assert alerts(rt) == []


def test_the_queue_tick_reads_at_most_every_half_hour_and_never_fails_on_the_alarm(monkeypatch):
    seen, logged = [], []
    monkeypatch.setattr(queue_daemon, "_stale_read", 0.0)
    monkeypatch.setattr(queue_daemon, "log", logged.append)
    monkeypatch.setattr(stale, "record", lambda gh, store, owner, repos, now: seen.append((owner, repos, now)) or None)

    class Rt:
        settings = {"repo": "o/heinzel", "status_pr_repos": ["heinzel", "steuermaschine"]}
        providers = fake_providers()

    monkeypatch.setattr("steuermaschine.native.runtime", lambda: Rt)
    queue_daemon.record_stale(NOW)
    queue_daemon.record_stale(NOW + 60)  # inside STALE_EVERY: no second read
    assert seen == [("o", ["heinzel", "steuermaschine"], NOW)]
    monkeypatch.setattr(stale, "record", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    queue_daemon.record_stale(NOW + queue_daemon.STALE_EVERY)
    assert logged and "stale alarm failed" in logged[0]


def test_the_tick_reads_the_stale_alarm_after_the_merges_with_a_short_timeout(monkeypatch):
    """Review F2: a slow GitHub read for the alarm never delays auto_arm.tick. And a slow tracker (`bd exited 124` after a minute,
    23 December 2026) delays neither the merges nor the build timer."""
    order = []
    monkeypatch.setattr(queue_daemon, "_main_rerun", lambda auto: None)
    monkeypatch.setattr(queue_daemon, "renew_beads", lambda: order.append("export"))
    monkeypatch.setattr(queue_daemon, "record_asks", lambda now: order.append("asks"))
    monkeypatch.setattr(queue_daemon, "record_beadlint", lambda now: order.append("beadlint"))
    monkeypatch.setattr(queue_daemon, "record_stale", lambda now: order.append("stale"))
    monkeypatch.setattr(queue_daemon, "record_rc_timer", lambda now: order.append("timer"))
    from steuermaschine_heinzel.native.queue_lib import auto_arm

    monkeypatch.setattr(auto_arm, "tick", lambda module: order.append("merges"))
    queue_daemon.tick(NOW)
    assert order == ["merges", "stale", "timer", "export", "asks", "beadlint"]
    assert queue_daemon.STALE_TIMEOUT <= 10
