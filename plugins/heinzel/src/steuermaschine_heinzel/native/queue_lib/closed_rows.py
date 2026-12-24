"""Drop `needs work` rows whose PR is not open any more: they are not work, and the views kept reporting them. And drop the
alarms about a pull request that is no open row any more: 22 of them stood for up to twelve days (24 Dec 2026).

GitHub must say CLOSED or MERGED for the row's own PR: anything unreadable drops nothing. `merged` rows are the queue's
history and queued rows are judged by the arm; neither is touched.

`q` is the queue module (state, log, wire).
"""

from __future__ import annotations

from typing import Any

from . import hzlib, stall

PER_ROW = ("queue-red", "queue-green", "queue-update")  # alarms about one row: KEY after the colon


def outlived(q: Any) -> list[str]:
    """The alarms of PER_ROW whose pull request is no open row: merged, dropped or never queued again."""
    rows = {str(i["key"]) for i in q.load()["items"] if i.get("status") != "merged"}
    return sorted(k for k in stall.load() if k.partition(":")[0] in PER_ROW and k.partition(":")[2] not in rows)


def tick(q: Any) -> None:
    drop(q)
    for key in outlived(q):
        q.wire.clear_alarm(key)


def drop(q: Any) -> None:
    gone: set[str] = set()
    for item in q.load()["items"]:
        if item.get("status") != "needs work" or (item.get("batch_members") and not item.get("batch_done")):
            continue  # an open batch row is settled by batch_queue (merged: its members merged with it), never dropped here
        view = hzlib.ghj("pr", "view", item["pr"], "-R", item["repo"], "--json", "state", default=None)
        if isinstance(view, dict) and view.get("state") in ("CLOSED", "MERGED"):
            gone.add(item["key"])
    if not gone:
        return
    with q.state_lock():
        data = q.load()
        data["items"] = [i for i in data["items"] if i["key"] not in gone or i.get("status") != "needs work"]
        q.save(data)
    q.log(f"dropped needs-work rows of PRs that are not open: {', '.join(sorted(gone))}")
