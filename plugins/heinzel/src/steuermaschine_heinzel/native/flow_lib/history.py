"""How the numbers of `sm flow` were on each day, or in each hour of the last one: the same functions as for now, over other frames.

A day is one of Europe/Berlin, as every measurement counts days. The last value is now, the one `sm flow` shows. What the
record does not reach back to is empty and never a zero."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, cast

from ..measure_lib.sources import bounds, day_of
from . import at_work, model
from .changes import ORDER
from .facts import DAY, LOOK_BACK, Facts
from .picture import TITLES, Figure, Frame, Picture, middle, stamp

HOUR = 3600.0
KEPT = {"agents_busy": "agents", "vms_busy": "vms"}  # measures of a moment: `at_work` keeps them
NOTHING: Figure = (None, None)


def slots(now: float, days: int) -> list[Frame]:
    """The time from one point to the next: the last DAYS whole days, or for one day its hours; then what leads up to NOW."""
    if days == 1:
        oldest = (now - DAY) // HOUR * HOUR + HOUR
        marks = [oldest + HOUR * n for n in range(24) if oldest + HOUR * n < now]
        return [*((mark - HOUR, mark) for mark in marks), (marks[-1], now)]
    today = date.fromisoformat(day_of(now))
    return [*(bounds((today - timedelta(days=n)).isoformat()) for n in range(days, 0, -1)), (now - DAY, now)]


def first(times: Iterable[float | None]) -> float | None:
    return min((at for at in times if at is not None), default=None)


class Past:
    """The facts, looked at once for every point."""

    def __init__(self, facts: Facts, days: int) -> None:
        self.f, self.days, self.slots = facts, days, slots(facts.now, days)
        # an hour is too short for a median of changes: its point says what the card said then, of the 24 hours before it
        self.frames = [(until - DAY, until) if days == 1 else (since, until) for since, until in self.slots]
        self.whole = Picture(facts)
        recent = [row for row in facts.lines if float(row["at"]) >= facts.now - LOOK_BACK]
        self.today = self.whole if len(recent) == len(facts.lines) else Picture(replace(facts, lines=recent))  # what `sm flow` sees
        self.begin = float(facts.lines[0]["at"]) if facts.lines else None
        # the record can be older than its first candidate: until then nobody knows when one was made, or what waited for one
        self.candidates = first(version.began for version in self.whole.versions if version.candidate and version.repo == "core")

    def since(self, name: str) -> float | None:
        """From when on there are records for the measure NAME."""
        issues = self.whole.collection.by_bead.values()
        if name in KEPT:
            return first(float(row["at"]) for row in self.f.at_work if row[KEPT[name]] is not None)
        if name == "first_try_green":
            return first(bounds(str(row["day"]))[0] for row in self.f.tries)
        if name == "bugs_open":
            return first(c.asked for c in issues)
        if name == "bugs_found_by_owner":  # an issue did not always say who asked
            return first(c.asked for c in issues if c.asked_by)
        return self.candidates if name == "candidates_per_hour" else self.candidates or self.begin  # with none at all a release is the first to install

    def figure(self, name: str, index: int, since: float) -> Figure:
        if name in KEPT:
            return at_work.average(self.f.at_work, KEPT[name], *self.slots[index]), None
        if self.frames[index][0] < since or (name == "first_try_green" and self.days == 1):  # that is counted by the day
            return NOTHING
        return self.whole.figure(name, self.frames[index])

    def measures(self) -> dict[str, model.Series]:
        out = {}
        for name, card in self.today.measures():
            if name == "reruns_per_merge":  # nothing counts them
                continue
            since, before = self.since(name), range(len(self.slots) - 1)
            found = [NOTHING if since is None else self.figure(name, index, since) for index in before]
            out[name] = model.Series(unit=card.unit, target=card.target, since=None if since is None else stamp(since),
                                     values=[*(value for value, _ in found), card.now], cases=[*(cases for _, cases in found), card.cases])
        return out

    def stations(self) -> list[model.StationHistory]:
        there, cards, out = self.whole.there(self.slots), {card.id: card for card in self.today.stations()}, []
        for name in ORDER:
            card = cards[cast(Any, name)]
            row = model.StationHistory(id=card.id, title=TITLES[name])
            begin = self.candidates or self.begin if name in {"main", "candidate"} else self.begin
            for index, frame in enumerate(self.frames[:-1]):
                known = card.count is not None and begin is not None and frame[0] >= begin
                spent = self.whole.spent(name, *frame) if known else []
                usual = middle(spent)
                row.counts.append(None if not known else self.whole.released(frame) if name == "released" else round(there[name][index], 1))
                row.minutes.append(None if usual is None else round(usual))
                row.left.append(len(spent) if known else None)
            row.counts.append(card.count)
            row.minutes.append(card.median_minutes)
            row.left.append(len(self.today.spent(name, self.f.since, self.f.now)) if card.count is not None else None)
            out.append(row)
        return out


def draw(facts: Facts, days: int) -> model.History:
    """FACTS reach back far enough for DAYS (`facts.load`)."""
    past = Past(facts, days)
    return model.History(as_of=stamp(facts.now), days=days, bucket="hour" if days == 1 else "day", since=None if past.begin is None else stamp(past.begin),
                         slots=[model.Slot(since=stamp(since), until=stamp(until)) for since, until in past.slots], measures=past.measures(), stations=past.stations())
