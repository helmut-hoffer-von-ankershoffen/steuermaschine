"""Everything `sm flow` looks at, read from files of this machine: no GitHub call, no tracker lock, no process."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import driver
from ..tasks_lib import export
from . import machines, names, record, seen
from .catch_up import _rows, read

DAY = 86400.0
LOOK_BACK = 31 * DAY  # how old a line may be to still tell where a change has been


@dataclass
class Facts:
    now: float
    hours: float = 24.0
    lines: list[dict[str, Any]] = field(default_factory=list)
    beads: list[dict[str, Any]] = field(default_factory=list)
    beads_at: float | None = None  # when the issues were read; None: there is no copy
    queue: list[dict[str, Any]] = field(default_factory=list)
    queue_at: float | None = None
    agents: list[dict[str, Any]] = field(default_factory=list)
    place: str = ""  # the name of this machine
    machines: dict[str, Any] = field(default_factory=dict)
    timer: dict[str, Any] = field(default_factory=dict)  # the last look of the build timer
    tries: list[dict[str, Any]] = field(default_factory=list)  # pull requests per day, and those green at the first try
    home: str = ""  # the folder the coordinator works in

    @property
    def since(self) -> float:
        return self.now - self.hours * 3600


def changed(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def load(state: Path, settings: Any, tracker_root: str, now: float, hours: float) -> Facts:
    found = export.load(tracker_root) if tracker_root else None
    metrics = read(state / "status-metrics.json").get("metrics") or {}
    queue = Path(str(settings.get("queue_state_file") or state / "queue.json")).expanduser()
    records = settings.get("queue_records_dir")
    return Facts(now=now, hours=hours, lines=record.lines(now - LOOK_BACK), beads=list(found.beads) if found else [], beads_at=found.taken_at if found else None,
                 queue=[{**row, "repo": names.word(str(row.get("repo")))} for row in _rows(read(queue).get("items"))], queue_at=changed(queue),
                 agents=seen.agents(now, DAY), place=driver.current().this.capitalize(), machines=read(record.folder() / machines.FILE),
                 timer=read(state / "rc-timer.json"), tries=_rows(metrics.get("first_try")), home=str(Path(str(records)).expanduser()) if records else "")
