"""`sm flow`: where every change stands, from the first word about it to the release, and where the time goes.

It reads files of this machine only (`flow_lib/facts.py`): the flow record, the copy of the tracker, the queue's state, what the last
`sm status --runners` read. The steps are written where they happen (`flow_lib/record.py`); docs/flow.md has the format."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .. import state as statedir
from .coord_lib.base import tracker_dir
from .flow_lib import record

DAYS = 14  # how far back --backfill goes


class Filled(Model):
    """What `--backfill` added to the record."""

    added: int
    steps: dict[str, int] = {}
    days: int

    def render(self) -> list[str]:
        if not self.added:
            return [f"The record already has every step of the last {self.days} days."]
        return [f"{self.added} steps of the last {self.days} days added: " + ", ".join(f"{count} {step}" for step, count in self.steps.items())]


@native("flow", writes=False, help=H(
    "Where every change stands: asked, building, review, checks, merge queue, main, release candidate, released.",
    "Use when you want to see what is held up and why, who works on what, what a release candidate holds and which station is the slowest.",
    "nothing (read-only); --backfill adds the lines the flow record in the state directory lacks, none twice, and no other command acts on them.",
    "sm flow",
    "sm why PR",
    "It reads only this machine and waits for nothing, neither GitHub nor the tracker. What it cannot know is named under\n"
    "`Not known` and is empty in the JSON, never a guess. `--format json` is a stable contract: docs/flow.md."))
def flow(hours: float = typer.Option(24, "--hours", min=1, max=336, metavar="HOURS", help="The window for times, counts and finished changes."),
         backfill: bool = typer.Option(False, "--backfill", help=f"Fill the record from the queue, git and the releases of the last {DAYS} days, and print what was added.")
         ) -> Model:
    from .flow_lib import catch_up, facts, picture  # here, not above: every sm command, the guard of each agent too, loads this file

    rt: Any = runtime()
    if backfill:
        new = catch_up.fill(rt, DAYS)
        return Filled(added=len(new), steps={step: count for step in record.STEPS if (count := sum(row["step"] == step for row in new))}, days=DAYS)
    try:
        root = str(tracker_dir(rt.settings))
    except Refuse:  # no tracker is named in the settings: the pull requests are shown all the same
        root = ""
    return picture.draw(facts.load(Path(statedir.root()), rt.settings, root, float(rt.providers.clock.now()), hours))
