"""needs-work rows of PRs that are not open are dropped; nothing else is, and nothing on an unreadable list."""

from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import closed_rows, hzlib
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
def test_only_closed_needs_work_rows_go(monkeypatch, view, left):
    qd.save({"items": [row("1", "needs work"), row("3", "queued"), row("4", "merged")]})
    cleared = []
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: view)
    closed_rows.tick(SimpleNamespace(**vars(qd) | {"edge": SimpleNamespace(clear_alarm=cleared.append)}))
    assert [i["key"] for i in qd.load()["items"]] == left
    assert cleared == (["queue-red:1", "queue-green:1"] if "1" not in left else [])
