"""The load a start bar reads (7is8): `raw` is the machine's 1-minute load average; `attributed` is the CPU of our own
process trees only, so an indexer (Spotlight) or a sync client (Drive) does not hold every full run for hours.

Attributed load = the sum of `ps` %cpu / 100 over every process whose command line names a path under the code root
(setting `lock_load_root`, for example `~/Code`: worktrees, their virtualenvs, node_modules) and all its descendants;
unset, the start bars read the raw load.
A process table that cannot be read falls back to the raw load (never a lower number than the machine shows).
Tuning against live Mini measurements is not done yet; `raw` restores the former behaviour.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

PS = ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pcpu=", "-o", "args="]


class LockLoadSettings(BaseModel):
    """Settings of the start bars' load, a mixin of the plugin's table."""

    lock_load_source: Literal["raw", "attributed"] = Field("attributed", description="What the start bars read: raw = the 1-minute load average; "
                                                           "attributed = the CPU of process trees under lock_load_root only (indexers and sync clients do not count).")
    lock_load_root: str | None = Field(None, description="With lock_load_source = attributed: a process whose command line names a path under this "
                                       "directory (for example ~/Code), and all its descendants, count as our load; unset: the raw load.")


def raw_load() -> float:
    return os.getloadavg()[0]


def attributed(commands: Any, root: str) -> float | None:
    """The CPU (in cores) of the process trees under `root`; None when the process table cannot be read."""
    done = commands.run(PS, timeout=10)
    if done.rc != 0:
        return None
    rows: dict[int, tuple[int, float, str]] = {}
    for line in done.out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        try:
            rows[int(parts[0])] = (int(parts[1]), float(parts[2]), parts[3] if len(parts) > 3 else "")
        except ValueError:
            continue
    if not rows:
        return None
    base = str(Path(root).expanduser()).rstrip("/") + "/"
    ours: dict[int, bool] = {}

    def mine(pid: int, depth: int = 0) -> bool:
        if pid in ours:
            return ours[pid]
        row = rows.get(pid)
        found = row is not None and depth < 64 and (base in row[2] or (row[0] != pid and mine(row[0], depth + 1)))
        ours[pid] = found
        return found

    return round(sum(cpu for pid, (_, cpu, _) in rows.items() if mine(pid)) / 100, 2)


def start_load(settings: Mapping[str, Any], commands: Any, raw: Callable[[], float] | None = None) -> float:
    """The load every start bar compares with its threshold: the run lock, check slots, refill and builder briefs."""
    raw = raw or (lambda: raw_load())  # looked up at call time, so a test replaces the machine's load in one place
    source = settings.get("lock_load_source") or LockLoadSettings.model_fields["lock_load_source"].default
    if source == "raw":
        return raw()
    root = settings.get("lock_load_root")
    if not root:  # no machine path as a default: without the setting the bars read the raw load, as before
        return raw()
    found = attributed(commands, str(root))
    return raw() if found is None else found
