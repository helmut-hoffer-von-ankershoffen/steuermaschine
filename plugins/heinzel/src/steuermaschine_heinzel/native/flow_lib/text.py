"""`sm flow` for a person: one line per station, then what is held up, who works, the candidates, the slowest station and the gaps."""

from __future__ import annotations

from datetime import datetime

from . import model
from .words import span

LISTED = 8  # held-up changes named; the rest is a number
MEASURES = {"lead_time": "Work begun until it can be installed", "ask_to_candidate": "Asked for until it can be installed", "candidates_per_hour": "Release candidates",
            "first_try_green": "Checks green at the first try", "bugs_open": "Open bugs", "bugs_found_by_owner": "Bugs the owner found",
            "agents_busy": "Agents at work", "vms_busy": "Virtual machines at work"}
BARS = "▁▂▃▄▅▆▇█"
NO_RECORD = "·"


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


def amount(value: float | None, unit: str) -> str:
    if value is None:
        return "not known"
    return span(value) if unit == "min" else f"{round(value * 100)} %" if unit == "share" else f"{value:g} {unit}"


def bars(values: list[float | None]) -> str:
    """One bar per value, from nothing up to the largest; a dot where nothing is known."""
    most = max((value for value in values if value is not None), default=0) or 1
    return "".join(NO_RECORD if value is None else BARS[round(value / most * (len(BARS) - 1))] for value in values)


def past(found: model.History) -> list[str]:
    out = [f"The last {'24 hours, a bar an hour' if found.bucket == 'hour' else f'{found.days} days, a bar a day (Berlin)'}; the last bar is now, a dot is a time without a record"]

    def row(title: str, values: list[float | None], unit: str) -> str:
        known = [value for value in values[:-1] if value is not None]
        return f"  {title:<37}{bars(values)}   " + (f"{amount(known[0], unit)} at first, " if known else "") + f"{amount(values[-1], unit)} now"

    out += [row(MEASURES[name], series.values, series.unit) for name, series in found.measures.items()]
    out += ["", "How many changes were there:", *(row(s.title, s.counts, "changes") for s in found.stations)]
    out += ["", "How long they usually stayed:", *(row(s.title, s.minutes, "min") for s in found.stations if s.id != "released")]
    return out
