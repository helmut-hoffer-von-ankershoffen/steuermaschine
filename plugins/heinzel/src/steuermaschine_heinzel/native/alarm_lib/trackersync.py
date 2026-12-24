"""The alarm of a tracker that stays on this Mac (`TrackerSync.stuck`): three pushes in a row failed, a conflict stops them, or a
write has waited an hour. One ALERT in plain words, with the reason and the fix; it goes away by itself with the next push.
The daemon's tick records it on every Mac, and the queue's tick on the driver, so that it also comes when the daemon stands still.
"""

from __future__ import annotations

from typing import Any

from .rules import alarm

SOURCE = "trackersync"
KEY = "tracker:push"


def record(rt: Any, now: float) -> str:
    """Record or drop the alarm; its text, or "" when all is well."""
    from ..queue_lib import stall
    from ..tasks_lib import sync

    found = sync.TrackerSync.of(rt).stuck()
    text = f"{found[0]}; fix: {found[1]}" if found else ""
    stall.process([alarm("ALERT", KEY, text)] if text else [], SOURCE, now, complete=True)
    return text
