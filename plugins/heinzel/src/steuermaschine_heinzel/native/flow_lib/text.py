"""`sm flow` for a person: one line per station, then what is held up, who works, the candidates, the slowest station and the gaps."""

from __future__ import annotations

from datetime import datetime

from . import model
from .words import span

LISTED = 8  # held-up changes named; the rest is a number


def when(text: str) -> str:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone().strftime("%H:%M")


def minutes(since: str, until: str) -> float:
    begin, end = (datetime.fromisoformat(text.replace("Z", "+00:00")) for text in (since, until))
    return (end - begin).total_seconds() / 60


def name(item: model.Item) -> str:
    return item.bead or item.key.partition(":")[2]


def page(flow: model.Flow) -> list[str]:
    hours = round(minutes(flow.since, flow.as_of) / 60)
    out = [f"Work under way at {when(flow.as_of)}; times of the last {hours} hours"]
    for station in flow.stations:
        parts = [f"{station.title:<18}{'?' if station.count is None else station.count:>4}"]
        if station.median_minutes is not None:
            parts.append(f"usually {span(station.median_minutes)}" + (f" (before {span(station.median_before)})" if station.median_before is not None else ""))
        if station.id != "released" and station.oldest_minutes is not None:
            parts.append(f"oldest {span(station.oldest_minutes)}")
        if station.left:
            parts.append(f"{station.left} went on")
        out.append("   ".join(parts))
    held = [item for item in flow.items if item.stuck]
    if held:
        out += ["", f"Held up ({len(held)}):"]
        out += [f"  {name(item)}  {item.title[:70]}: {item.stuck}, for {span(minutes(item.since, flow.as_of))}" for item in held[:LISTED]]
        if len(held) > LISTED:
            out.append(f"  and {len(held) - LISTED} more (sm flow --format json lists all)")
    busy = [w for w in flow.workers if w.state == "busy" and w.doing]
    if busy:
        titles = {item.key: name(item) for item in flow.items}
        out += ["", "At work:"]
        out += [f"  {w.title}{f' ({w.place})' if w.place else ''}: {titles.get(w.doing or '', (w.doing or '').partition(':')[2])}{f', {w.note}' if w.note else ''}" for w in busy[:LISTED]]
    if flow.candidates:
        newest = flow.candidates[0]
        state = "being tested since" if newest.state == "published" else f"{newest.state} at"
        out += ["", f"Newest release candidate: {newest.version}, {state} {when(newest.at)}, with {len(newest.holds)} change{'s' * (len(newest.holds) != 1)}"]
    if flow.slowest:
        title = next(s.title for s in flow.stations if s.id == flow.slowest.station)
        out.append(f"Slowest: {title}, {round(flow.slowest.share * 100)} % of the usual time")
    if flow.gaps:
        out += ["", "Not known:", *(f"  {gap}" for gap in flow.gaps)]
    return out
