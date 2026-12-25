"""`sm flow`: where every change stands, from the first word about it to the release, and where the time goes.

It reads files of this machine only (`flow_lib/facts.py`): the flow record, the copy of the tracker, the queue's state, what the last
`sm status --runners` read. Only --backfill asks GitHub, for the verdicts of release candidates. The steps are written where
they happen (`flow_lib/record.py`); docs/flow.md has the format."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.native import native, runtime

from .. import state as statedir
from .coord_lib.base import tracker_dir
from .flow_lib import record
from .flow_lib.model import Filled, Flow, History

DAYS = 14  # how far back --backfill goes
WEEK, MOST = 7, 90  # days of --history


@native("flow", writes=False, help=H(
    "Where every change stands: asked, building, review, checks, merge queue, main, release candidate, released.",
    "Use when you want to see what is held up and why, who works on what, what a release candidate holds and which station is the slowest.",
    "nothing (read-only); --backfill adds the lines the flow record in the state directory lacks, none twice, and no other command acts on them.",
    "sm flow",
    "sm why PR",
    "It reads only this machine and waits for nothing, neither GitHub nor the tracker (--backfill alone asks GitHub for verdicts). What it cannot know is named under\n"
    "`Not known` and is empty in the JSON, never a guess. `--history` shows the same numbers day by day, `--history --days 1` hour by hour; their last value is now.\n"
    "`--format json` is a stable contract: docs/flow.md."))
def flow(hours: float = typer.Option(24, "--hours", min=1, max=336, metavar="HOURS", help="The window for times, counts and finished changes."),
         backfill: bool = typer.Option(False, "--backfill", help=f"Fill the record from the queue, git, the releases and the verdicts of release candidates on GitHub "
                                                                      f"of the last {DAYS} days, and print what was added."),
         history: bool = typer.Option(False, "--history", help="Show how the numbers were on each day instead of where the changes stand."),
         days: int | None = typer.Option(None, "--days", min=1, max=MOST, metavar="DAYS", help=f"With --history: how many days back, 1 for the hours of the last day. Default {WEEK}.")
         ) -> Flow | Filled | History:
    from .flow_lib import catch_up, facts, picture  # here, not above: every sm command, the guard of each agent too, loads this file

    if days is not None and not history:
        raise Refuse("--days belongs to --history: sm flow --history --days 30")
    rt: Any = runtime()
    if backfill:
        new, _ = catch_up.fill(rt, DAYS)
        return Filled(added=len(new), steps={step: count for step in record.STEPS if (count := sum(row["step"] == step for row in new))}, days=DAYS)
    try:
        root = str(tracker_dir(rt.settings))
    except Refuse:  # no tracker is named in the settings: the pull requests are shown all the same
        root = ""
    state, now = Path(statedir.root()), float(rt.providers.clock.now())
    if history:
        from .flow_lib import history as over_time

        back = WEEK if days is None else days
        return over_time.draw(facts.load(state, rt.settings, root, now, 24, back), back)
    return picture.draw(facts.load(state, rt.settings, root, now, hours))
