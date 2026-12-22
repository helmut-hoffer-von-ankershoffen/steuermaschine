"""Drop `needs work` rows whose PR is not open any more: they are not work, and the views kept reporting them.

GitHub must say CLOSED or MERGED for the row's own PR: anything unreadable drops nothing. `merged` rows are the queue's
history and queued rows are judged by the arm; neither is touched.

`q` is the queue module (state, log, wire).
"""

from __future__ import annotations

from typing import Any

from . import hzlib


def tick(q: Any) -> None:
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
    for key in sorted(gone):
        q.wire.clear_alarm(f"queue-red:{key}")
        q.wire.clear_alarm(f"queue-green:{key}")
    q.log(f"dropped needs-work rows of PRs that are not open: {', '.join(sorted(gone))}")
