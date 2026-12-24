"""needs-work rows of PRs that are not open are dropped; nothing else is, and nothing on an unreadable list."""

from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import closed_rows, hzlib, stall
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")


def row(key, status):
    return {"key": key, "repo": hzlib.CORE, "pr": key, "status": status}


@pytest.mark.parametrize(("view", "left"), [
    ({"state": "CLOSED"}, ["3", "4"]),
    ({"state": "MERGED"}, ["3", "4"]),
    ({"state": "OPEN"}, ["1", "3", "4"]),
    (None, ["1", "3", "4"]),
])
def test_only_closed_needs_work_rows_go_and_their_alarms(monkeypatch, tmp_path, view, left):
    qd.save({"items": [row("1", "needs work"), row("3", "queued"), row("4", "merged")]})
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: view)
    monkeypatch.setattr(stall, "state_path", lambda: tmp_path / "alarm.json")
    kinds = ("queue-red:", "queue-green:", "queue-update:")
    alarms = [f"{kind}{key}" for kind in kinds for key in ("1", "3", "4", "sm #279")]
    stall.process([{"cls": "ALERT", "key": k, "text": k} for k in [*alarms, "main-quiet"]], "queue", 1.0, notify=lambda _: False)
    closed_rows.tick(SimpleNamespace(**vars(qd)))
    assert [i["key"] for i in qd.load()["items"]] == left
    # an alarm stays as long as its pull request is an open row; "4" is merged, "sm #279" left the queue long ago
    assert set(stall.load()) == {"main-quiet", *(f"{kind}{key}" for kind in kinds for key in left if key != "4")}
