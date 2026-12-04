"""The one alarm for a queued PR with failed checks: GitHub is scripted at hzlib, the alarm file at the queue's edge."""

from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import core_facts, hzlib, red_alarm, unacquired
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

SHA = "a" * 40


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: {"review"})


def check(name, conclusion="FAILURE", job=1, status="COMPLETED"):
    return {"name": name, "status": status, "conclusion": conclusion,
            "detailsUrl": f"https://github.com/{hzlib.CORE}/actions/runs/9/job/{job}"}


class Hub:
    def __init__(self, monkeypatch):
        self.view = {"state": "OPEN", "headRefOid": SHA, "statusCheckRollup": [
            check("unit", job=1), check("e2e", job=2), check(core_facts.aggregate(), job=3), check("lint", "SUCCESS", 4)]}
        failed = "".join(f"2026-01-01T00:00:00.0Z FAILED tests/a_test.py::test_{n} - boom\n" for n in "abc")
        self.logs = {1: failed, 2: "##[error]Process completed with exit code 1.\n"}
        self.alarms, self.cleared, self.read = {}, [], []
        monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: self.view)
        monkeypatch.setattr(hzlib, "gh", self.gh)
        monkeypatch.setattr(unacquired, "holds", lambda *a: False)

    def gh(self, *args):
        number = int(args[2].split("/")[-2])
        self.read.append(number)
        return (0, self.logs[number]) if number in self.logs else (1, "")

    def q(self):
        edge = SimpleNamespace(raise_alarm=lambda key, level, text: self.alarms.__setitem__(key, text),
                               clear_alarm=lambda key: (self.cleared.append(key), self.alarms.pop(key, None)))
        return SimpleNamespace(**vars(qd) | {"edge": edge})


@pytest.fixture
def hub(monkeypatch):
    qd.save({"items": [{"key": "5", "repo": hzlib.CORE, "pr": "5", "status": "queued", "guarded_head": SHA}]})
    return Hub(monkeypatch)


def row():
    return qd.load()["items"][0]


def test_one_line_names_every_failed_job_and_its_first_tests_once(hub):
    red_alarm.tick(hub.q())
    text = hub.alarms["queue-red:5"]
    assert text == (f"RED #5 at {SHA[:8]}, 2 failed: e2e [no failing test in the log]; "
                    "unit [tests/a_test.py::test_a, tests/a_test.py::test_b +1 more]; sm why 5")
    red_alarm.tick(hub.q())
    assert hub.read == [2, 1] and hub.alarms["queue-red:5"] == text and hub.cleared == ["queue-red:5"]


def test_it_stays_through_needs_work_and_a_running_new_head_until_green(hub):
    red_alarm.tick(hub.q())
    qd.update("5", status="needs work", detail="checks unit, e2e")
    hub.view["statusCheckRollup"] = [check("unit", "", 7, "IN_PROGRESS")]
    red_alarm.tick(hub.q())
    assert "queue-red:5" in hub.alarms
    hub.view["statusCheckRollup"] = [check("unit", "CANCELLED", 7)]
    red_alarm.tick(hub.q())
    assert "queue-red:5" in hub.alarms
    hub.view["statusCheckRollup"] = [check("unit", "SUCCESS", 7)]
    red_alarm.tick(hub.q())
    assert hub.alarms == {} and row()["red_checks"] is None


def test_a_closed_pr_clears_it_and_an_unreadable_one_keeps_it(hub):
    red_alarm.tick(hub.q())
    view, hub.view = hub.view, None
    red_alarm.tick(hub.q())
    assert "queue-red:5" in hub.alarms
    hub.view = view | {"state": "CLOSED"}
    red_alarm.tick(hub.q())
    assert hub.alarms == {}


def test_an_unreadable_log_is_read_again_and_a_rerun_under_way_is_silent(hub, monkeypatch):
    monkeypatch.setattr(unacquired, "holds", lambda *a: True)
    red_alarm.tick(hub.q())
    assert hub.alarms == {}
    monkeypatch.setattr(unacquired, "holds", lambda *a: False)
    del hub.logs[1]
    red_alarm.tick(hub.q())
    assert "unit [log not readable]" in hub.alarms["queue-red:5"] and not row()["red_checks"]["final"]
    hub.logs[1] = "FAILED tests/b_test.py::test_b\n"
    red_alarm.tick(hub.q())
    assert "unit [tests/b_test.py::test_b]" in hub.alarms["queue-red:5"]
