"""Everything `sm flow` looks at, read from files of this machine: no GitHub call, no tracker lock, no process."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import driver
from ..flakes_lib import first_try
from ..measure_lib.sources import day_of
from ..tasks_lib import export
from . import at_work, machines, names, places, record, seen
from .catch_up import _rows, read

DAY = 86400.0
LOOK_BACK = 31 * DAY  # how old a line may be to still tell where a change has been
A_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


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
    pr_authors: dict[tuple[str, int], bool] = field(default_factory=dict)
    at_work: list[dict[str, Any]] = field(default_factory=list)  # how many agents and virtual machines were, only for the history

    @property
    def since(self) -> float:
        return self.now - self.hours * 3600


def changed(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def tries(state: Path, metrics: Any, since: float) -> list[dict[str, Any]]:
    """Per day the checks of pull requests and those green at the first try: the last week from `sm status --metrics`, older days from
    the runs `sm status --releases` keeps."""
    days = {str(row["day"]): row for row in _rows(metrics) if A_DAY.fullmatch(str(row.get("day")))}
    for path in (state / "measurements").glob("runs-*.json"):
        day = path.stem.removeprefix("runs-")
        if day not in days and A_DAY.fullmatch(day) and day >= day_of(since):
            ended = [green for run in _rows(read(path)) if run.get("event") == "pull_request" and (green := first_try.first_try(run)) is not None]
            days[day] = {"day": day, "runs": len(ended), "green": sum(ended)}
    return [days[day] for day in sorted(days)]


def pr_authors(state: Path) -> dict[tuple[str, int], bool]:
    """The bot flags from the existing activity cache, matched only to the same repository and PR number."""
    cached = read(state / "status-activity.json")
    activity = cached.get("activity") if isinstance(cached, dict) else None
    prs = activity.get("prs") if isinstance(activity, dict) else None
    if not isinstance(prs, dict):
        return {}
    known: dict[tuple[str, int], bool] = {}
    aliases = {names.word(full) for row in _rows(prs.get("repos"))
               if (full := str(row.get("repo") or "").lower()) not in names.ACTIVITY_REPOS}
    ambiguous: set[tuple[str, int]] = set()
    for row in [*_rows(prs.get("merged_list")), *_rows(prs.get("open_list"))]:
        full = str(row.get("repo") or "").lower()
        number, bot = row.get("number"), row.get("author_is_bot")
        if type(number) is not int or number <= 0:
            continue
        if (repo := names.ACTIVITY_REPOS.get(full)) is None:
            ambiguous.add((names.word(full), number))
        elif type(bot) is bool:
            known[full, number] = bot
    # Flow records retain the display name. A configured alias can collide with an older card even
    # when its PR is absent from the current lists. Old caches may report only the conflicting rows.
    return {key: bot for key, bot in known.items() if names.word(key[0]) not in aliases
            and (names.word(key[0]), key[1]) not in ambiguous}


def load(state: Path, settings: Any, tracker_root: str, now: float, hours: float, days: float = 0) -> Facts:
    """The facts for a window of HOURS, or for the history of DAYS."""
    found = export.load(tracker_root) if tracker_root else None
    metrics = read(state / "status-metrics.json").get("metrics") or {}
    queue = Path(str(settings.get("queue_state_file") or state / "queue.json")).expanduser()
    records = settings.get("queue_records_dir")
    return Facts(now=now, hours=hours, lines=record.lines(now - LOOK_BACK - days * DAY), beads=list(found.beads) if found else [], beads_at=found.taken_at if found else None,
                 queue=[{**row, "repo": names.word(str(row.get("repo")))} for row in _rows(read(queue).get("items"))], queue_at=changed(queue),
                 agents=[places.work(row) for row in seen.agents(now, DAY)], place=driver.current().this.capitalize(), machines=read(record.folder() / machines.FILE),
                 timer=read(state / "rc-timer.json"), pr_authors=pr_authors(state), tries=tries(state, metrics.get("first_try"), now - max(hours * 3600 + 7 * DAY, (days + 1) * DAY)),
                 home=str(Path(str(records)).expanduser()) if records else "", at_work=at_work.lines(now - (days + 1) * DAY) if days else [])
