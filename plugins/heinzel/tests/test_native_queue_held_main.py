"""The one rerun of the red main run that holds a green queued PR, and what the green-wait alarm says to do."""

from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import auto_arm, core_facts, held_main, hzlib
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

SHA = "a" * 40


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: {"review"})


def item(**kw):
    return {"key": "5", "repo": hzlib.CORE, "pr": "5", "status": "queued", "guarded_head": SHA, "detail": held_main.HELD + "; only a fix"} | kw


class Hub:
    def __init__(self, monkeypatch):
        self.sent, self.lines, self.release = [], [], ""
        self.view = {"state": "OPEN", "headRefOid": SHA, "statusCheckRollup": [{"name": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
        self.rows = [{"status": "completed", "conclusion": "failure", "databaseId": 9, "headSha": SHA, "attempt": 1,
                      "displayTitle": "CI macOS main " + SHA}]
        self.jobs = [{"id": 1, "name": "e2e", "status": "completed", "conclusion": "failure", "head_sha": SHA},
                     {"id": 2, "name": core_facts.aggregate(), "status": "completed", "conclusion": "failure", "head_sha": SHA}]
        monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: self.view if a[:2] == ("pr", "view") else self.rows)
        monkeypatch.setattr(hzlib, "gh", lambda *a: (self.sent.append(a), (0, ""))[1])
        monkeypatch.setattr(hzlib, "note", lambda text: None)

    def q(self):
        return SimpleNamespace(**vars(qd) | {"release_active": lambda: self.release, "attempt_jobs": lambda run, attempt: self.jobs,
                                             "failed_tests": lambda job: ["tests/e2e/a_test.py::test_a"], "log": self.lines.append})


@pytest.fixture
def hub(monkeypatch):
    qd.save({"items": [item()]})
    return Hub(monkeypatch)


def test_the_red_main_run_is_rerun_once_and_its_tests_are_logged(hub):
    held_main.tick(hub.q())
    held_main.tick(hub.q())
    assert hub.sent == [("run", "rerun", "9", "--failed", "-R", hzlib.CORE)]
    assert "holds green #5; failed: e2e [tests/e2e/a_test.py::test_a]; requested" in hub.lines[0]


def second_attempt(hub):
    hub.rows[0]["attempt"] = 2


def release(hub):
    hub.release = "merge freeze is on"


def cancelled(hub):
    hub.rows[0]["conclusion"] = "cancelled"


def newer_run(hub):
    hub.rows.insert(0, hub.rows[0] | {"status": "in_progress", "conclusion": "", "databaseId": 10})


def focused(hub):
    hub.jobs[0]["name"] = "Focused tests (python)"


def red_pr(hub):
    hub.view["statusCheckRollup"][0]["conclusion"] = "FAILURE"


def not_held(hub):
    qd.save({"items": [item(detail="auto-merge armed")]})


@pytest.mark.parametrize("change", [second_attempt, release, cancelled, newer_run, focused, red_pr, not_held])
def test_nothing_is_rerun(hub, change):
    change(hub)
    held_main.tick(hub.q())
    assert hub.sent == []


@pytest.mark.parametrize(("row", "command"), [
    (item(), "gh run rerun 9 --failed"),
    (item(status="needs work", detail="merge rule: #5: no verdict: changed protected paths tests/conftest.py"),
     f'sm queue add 5 --expected-head {SHA} --authorize-guard "REASON"'),
    (item(status="needs work", detail="merge rule: #5 is diverged against main x"), "sm pr update 5"),
    (item(detail=auto_arm.HELD), "sm queue why"),
    (item(detail="not armed: #7 is armed; one Core PR at a time"), "sm why 7"),
    (item(detail=auto_arm.ARMED), "sm why 5"),
])
def test_the_alarm_names_the_command_for_the_reason(hub, row, command):
    qd.save({"items": [row | {"green_waiting_since": 1}]})
    raised = {}
    edge = SimpleNamespace(raise_alarm=lambda key, level, text: raised.__setitem__(key, text), clear_alarm=raised.pop)
    q = SimpleNamespace(**vars(qd) | {"edge": edge, "freeze_holder": lambda: "x"})
    auto_arm.watch_green(q, row, hub.view, 100 * 60)
    assert "clear it: " in raised["queue-green:5"] and command in raised["queue-green:5"] and row["detail"] in raised["queue-green:5"]


def test_a_pr_the_merge_rule_took_out_is_watched_until_its_head_moves(hub):
    row = item(status="needs work", detail="merge rule: x", green_waiting_since=1)
    qd.save({"items": [row]})
    cleared = []
    q = SimpleNamespace(**vars(qd) | {"edge": SimpleNamespace(clear_alarm=cleared.append)})
    auto_arm.watch_green(q, row, hub.view | {"headRefOid": "b" * 40}, 100 * 60)
    assert cleared == ["queue-green:5"]
