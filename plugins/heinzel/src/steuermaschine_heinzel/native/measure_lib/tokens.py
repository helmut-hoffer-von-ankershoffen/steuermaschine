"""What the work costs in tokens: per closed issue, pull request, build and release, and where it goes. Approximate.

One figure for four kinds of tokens: each counts by its list price, so that the many cheap cache reads do not drown the
rest. One weighted token is the price of one new input token of Opus 5.6. Pure: runs, records and the time go in.

Two ways to divide. "All work divided by what came out" needs no attribution and misses nothing; the headline numbers use it. "The work on one
issue" needs a name in the run's own metadata; what has none is shown as unattributed, never spread silently.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from .compute import FLAT, Merge, Version, _utc, finish
from .model import BeadCost, Case, DayValue, Measure, TokenUse, VersionCost
from .sources import DAY, day_of
from .token_records import Call, Run

PRICES: tuple[tuple[str, float, float, float], ...] = (  # model, then dollars per million: new input, cache read, output
    ("claude-fable-5-2", 8, 0.20, 40), ("claude-fable-5-1", 10, 0.25, 50), ("claude-fable-5", 10, 1, 50),
    ("claude-opus-5-6", 4, 0.20, 20), ("claude-opus-5-5", 4, 0.20, 20), ("claude-opus-5", 5, 0.50, 25),
    ("claude-sonnet-5-6", 2, 0.10, 10), ("claude-sonnet-5-5", 2, 0.10, 10), ("claude-sonnet-5", 2, 0.20, 10), ("claude-haiku-5-5", 0.10, 0.01, 0.50))
"""The list prices of 22 Dec 2026 (platform.claude.com, "Pricing"). A cache write costs 1.25 of the input price for 5 minutes and 2 for an hour."""
WRITE_5M, WRITE_1H, FAST, LONG_HAIKU, LONG_PROMPT = 1.25, 2.0, 2.0, 5.0, 100_000
UNIT = 4.0  # one new input token of Opus 5.6
OTHER_MODEL = ("", 4.0, 0.20, 20.0)  # a model without a price here counts like Opus 5.6, and is named
WEIGHTS = ("weighted by list price (22 Dec 2026): 1 = one new input token of Opus 5.6; there output counts 5, a cache write 1.25 (1 h: 2), a cache read 0.05; "
           "Fable 5.2 twice that input price, Sonnet 5.5 half, Haiku 5.5 a fortieth")
DEAR = 4.0  # an input price from which a cheaper model is worth a thought
FEW = 100  # calls: a day with fewer has hardly any record, other tools did its work
ENOUGH = 3  # closed issues or merged pull requests: a day with fewer counts in the week, but one of them says nothing about the day
STOPPED = 2 * 3600.0  # an unfinished run without a record for this long was stopped
WEEK = 7 * DAY
SHOWN = 10
SIZES = ("xs", "s", "m", "l", "xl")
MILLION = 1e6
CHORES = "hz-chore"  # old name kept: an agent type in Claude Code's records, no tool
BUILDER = "hz-builder"  # old name kept: the agent types that build begin with it
ROLES = ("building", "reviewing", "coordinating", "other")
REVIEW = re.compile(r"^(?:(?:independent|post-merge|design|security|adversarial|delta"
                    r"|gate|final|first|second|third|fourth|fifth|sixth|short|quick|fable|opus|sonnet|codex)\W+)*(?:re-?)?review\b|\bcritic\b", re.I)
RUNNING = re.compile(r"^(?:ship|publish|watch|monitor|wait|release)\b", re.I)
PULL = re.compile(r"\b(sm|steuermaschine|core|heinzel|plugins?) (?:PRs? )?#?(\d{2,5})\b(?!\.\d)|(?:\bPRs? #?|#)(\d{4,5})\b", re.I)  # without a repository only four digits are surely Core's
REPOS = {"sm": "steuermaschine", "steuermaschine": "steuermaschine", "plugin": "heinzel-plugins", "plugins": "heinzel-plugins"}
TOKEN = re.compile(r"[a-z0-9]{3,6}")


def price(model: str) -> tuple[str, float, float, float]:
    return next((row for row in PRICES if model == row[0] or model.startswith(f"{row[0]}-2")), OTHER_MODEL)  # with or without a date


def weight(call: Call) -> float:
    """The call in weighted tokens."""
    name, new, read, output = price(call.model)
    factor = (FAST if call.fast else 1.0) * (LONG_HAIKU if "haiku" in name and call.new + call.write_5m + call.write_1h + call.read > LONG_PROMPT else 1.0)
    return factor / UNIT * (new * (call.new + WRITE_5M * call.write_5m + WRITE_1H * call.write_1h) + read * call.read + output * call.output)


def role(run: Run) -> str:
    if not run.agent or run.kind == CHORES or RUNNING.search(run.title):
        return "coordinating"
    if REVIEW.search(run.title):
        return "reviewing"
    return "building" if run.kind.startswith(BUILDER) else "other"


@dataclass(frozen=True)
class Links:
    """What sm knows about issues and pull requests; a pull request is (repository, number)."""

    beads: Mapping[str, Mapping[str, object]]  # by short id
    pulls: Mapping[tuple[str, int], frozenset[str]] = field(default_factory=dict)  # the issues of a pull request


def named(text: str, beads: Iterable[str]) -> set[str]:
    """The issues TEXT names. An id without a digit could be a word: it counts only in brackets."""
    low = text.lower()
    return {t for t in TOKEN.findall(low) if t in beads and (any(c.isdigit() for c in t) or f"({t})" in low)}


@dataclass
class Work:
    """A run with what it worked on."""

    run: Run
    role: str
    beads: set[str]
    pulls: set[tuple[str, int]]
    spent: list[tuple[float, float]]  # (when, weighted tokens)


def attribute(runs: Sequence[Run], links: Links) -> list[Work]:
    """Best first: an issue the title names, then a folder that names one; then the pull request in the title."""
    ids = set(links.beads)
    of_bead: dict[str, set[tuple[str, int]]] = {}
    for pull, own in links.pulls.items():
        for bead in own:
            of_bead.setdefault(bead, set()).add(pull)
    out = []
    for run in runs:
        pulls = {(REPOS.get((m[1] or "").lower(), "heinzel"), int(m[2] or m[3])) for m in PULL.finditer(run.title)} if run.agent else set()
        beads: set[str] = set()
        if run.agent:
            beads = named(run.title, ids) or {b for f in run.folders for b in named(re.sub(r"[/_.-]+", " ", f), ids)}
            beads = beads or {b for p in pulls for b in links.pulls.get(p, ())}
            pulls = pulls or {p for b in beads for p in of_bead.get(b, ())}
        out.append(Work(run, role(run), beads, pulls, [(c.at, weight(c)) for c in run.calls]))
    return out


def total(works: Iterable[Work], start: float, end: float, roles: Sequence[str] = ROLES) -> float:
    return sum(w for work in works if work.role in roles for at, w in work.spent if start < at <= end)


def _millions(value: float) -> float:
    return round(value / MILLION, 2 if value < 10 * MILLION else 1)


def _measure(key: str, name: str, days: list[DayValue], value: float | None, *, n: int = 0, unit: str = "M tokens", better: str = "lower", window: str = "7 days",
             gap: str = "", note: str = "", cases: Sequence[Case] = (), next_step: str = "") -> Measure:
    m = finish(Measure(key=key, name=name, unit=unit, better=better, window=window if value is not None else "", value=value, n=n, days=days, note=note, gap="" if value is not None else gap,
                       next_step=next_step))
    return m.model_copy(update={"cases": list(cases)[:20]})  # in their own order, not by time


def ratio(key: str, name: str, works: Sequence[Work], out: Mapping[str, int | None], days: Sequence[str], thin: set[str], what: str, *,
          roles: Sequence[str], next_step: str, enough: int = 1) -> Measure:
    """The tokens of ROLES divided by what came out, per day and over the last 7 days. OUT: how many per day, None or absent: unread."""
    per: dict[str, float] = {}
    for work in works:
        if work.role in roles:
            for at, w in work.spent:
                per[day_of(at)] = per.get(day_of(at), 0.0) + w
    values = []
    for day in days:
        count = out.get(day)
        values.append(DayValue(date=day, value=_millions(per.get(day, 0.0) / count) if count and count >= enough and day not in thin else None, n=count or 0))

    def over(span: Sequence[str]) -> tuple[float | None, int, int]:
        read = [d for d in span if out.get(d) is not None and d not in thin]
        made = sum(out[d] or 0 for d in read)
        return (sum(per.get(d, 0.0) for d in read) / made if made else None), made, len(read)

    (week, made, seen), (before, _, seen_before) = over(days[-7:]), over(days[-14:-7])
    m = _measure(key, name, values, None if week is None else _millions(week), n=made, gap=f"no {what} in the last 7 days, or not read",
                    note=f"all work of the week except coordination, divided by {made} {what}" if "coordinating" not in roles else f"divided by {made} {what}", next_step=next_step)
    m.trend = "unknown"  # of the two weeks as a whole: a day with one closed issue must not decide it
    if week is not None and before and seen > 1 and seen_before > 1:
        m.trend = "flat" if abs(week - before) <= FLAT * before else "better" if week < before else "worse"
    return m


def share(works: Sequence[Work], days: Sequence[str], thin: set[str], now: float, part: Callable[[Work], bool]) -> tuple[list[DayValue], float | None]:
    """(per day, over 7 days): the percent of all weighted tokens that the runs of PART spent."""
    parts: dict[str, list[float]] = {}
    seven = [0.0, 0.0]
    for work in works:
        mine = part(work)
        for at, w in work.spent:
            hit = w if mine else 0.0
            row = parts.setdefault(day_of(at), [0.0, 0.0])
            row[0] += hit
            row[1] += w
            if at > now - WEEK:
                seven[0] += hit
                seven[1] += w
    values = [DayValue(date=d, value=round(100 * parts[d][0] / parts[d][1], 1) if d in parts and parts[d][1] and d not in thin else None) for d in days]
    return values, round(100 * seven[0] / seven[1], 1) if seven[1] else None


def versions_table(found: Sequence[Version], changes: Sequence[Merge], works: Sequence[Work], first: float, merged: Mapping[str, int | None]) -> list[VersionCost]:
    """Newest first: what cutting and publishing a version cost, and what the pull requests in it cost.

    Cutting: the coordination between the publication of the version before and its own, so the rows add up to all of it. Contents: every
    run that names one of its pull requests or their issues, whenever it worked, divided among the pull requests it names. A change no run names gets
    an estimate: the work of its day that names nothing, divided by the pull requests MERGED that day whose cost is not known either."""
    cost: dict[int, float] = {}
    for work in works:
        own = {n for repo, n in work.pulls if repo == "heinzel"}
        for number in own:
            cost[number] = cost.get(number, 0.0) + sum(w for _, w in work.spent) / len(work.pulls)
    nameless: dict[str, float] = {}
    for work in works:
        if work.role != "coordinating" and not work.beads and not work.pulls:
            for at, w in work.spent:
                nameless[day_of(at)] = nameless.get(day_of(at), 0.0) + w
    known_on: dict[str, int] = {}
    for change in changes:
        known_on[day_of(change.merged)] = known_on.get(day_of(change.merged), 0) + (change.number in cost)

    def estimate(change: Merge) -> float | None:
        day = day_of(change.merged)
        others = (merged.get(day) or 0) - known_on.get(day, 0)
        return nameless.get(day, 0.0) / others if others > 0 else None

    ordered = sorted(found, key=lambda v: v.published)
    out = []
    for before, version in pairwise(ordered):
        if before.published < first:
            continue  # the records begin in the middle of it
        inside = [c for c in changes if version.base_at is not None and before.base_at is not None and before.base_at + 5 < c.merged <= version.base_at + 5]
        known = [cost[c.number] for c in inside if c.number in cost]
        parts = [cost.get(c.number, estimate(c)) for c in inside]
        whole = None if None in parts else sum(p for p in parts if p is not None)
        dated = before.base_at is not None and version.base_at is not None
        out.append(VersionCost(version=version.version, kind=version.kind, url=version.url, published_at=_utc(version.published),
                               cutting=_millions(total(works, before.published, version.published, ("coordinating",))),
                               contents=_millions(whole) if whole is not None and dated else None,
                               changes=len(inside), changes_known=len(known)))
    return out[::-1]


def beads_table(works: Sequence[Work], links: Links, now: float) -> list[BeadCost]:
    """The issues that cost most in the last 7 days."""
    rows: dict[str, dict[str, float]] = {}
    for work in works:
        for bead in work.beads:
            row = rows.setdefault(bead, dict.fromkeys(ROLES, 0.0))
            row[work.role] += sum(w for at, w in work.spent if at > now - WEEK) / len(work.beads)
    top = sorted(rows.items(), key=lambda kv: -sum(kv[1].values()))[:SHOWN]
    return [BeadCost(id=bead, title=str(links.beads[bead].get("title") or ""), size=str(links.beads[bead].get("size") or ""), status=str(links.beads[bead].get("status") or ""),
                     tokens=_millions(sum(row.values())), building=_millions(row["building"]), reviewing=_millions(row["reviewing"]), other=_millions(row["other"] + row["coordinating"]))
            for bead, row in top if sum(row.values()) > 0]


def per_bead(works: Sequence[Work], links: Links, days: Sequence[str], now: float) -> Measure:
    """The median of the closed issues whose work is known, over their whole life, and by size."""
    cost: dict[str, float] = {}
    for work in works:
        for bead in work.beads:
            cost[bead] = cost.get(bead, 0.0) + sum(w for _, w in work.spent) / len(work.beads)
    done = {b: at for b, row in links.beads.items() if isinstance(at := row.get("closed"), float)}
    known = {b: cost[b] for b in done if b in cost}
    week = [b for b in known if done[b] > now - WEEK]
    closed = sum(1 for at in done.values() if at > now - WEEK)
    values = []
    for day in days:
        own = [known[b] for b in known if day_of(done[b]) == day]
        values.append(DayValue(date=day, value=_millions(statistics.median(own)) if own else None, n=len(own)))
    sizes = []
    for size in SIZES:
        own = [known[b] for b in week if links.beads[b].get("size") == size]
        if own:
            sizes.append(Case(id=f"size {size}", value=_millions(statistics.median(own)), note=f"median of {len(own)} closed issue{'' if len(own) == 1 else 's'}"))
    return _measure("tokens_bead_median", "Work on one closed issue", values, _millions(statistics.median([known[b] for b in week])) if week else None, n=len(week), cases=sizes,
                    gap="no issue closed in 7 days whose work is known", note=f"median; the work of {len(week)} of {closed} closed issues is known", next_step="split the sizes that cost most")


def reviews(works: Sequence[Work], days: Sequence[str], now: float) -> Measure:
    """The median of one review round, and how many rounds a reviewed pull request had."""
    rounds = [(work.spent[-1][0], sum(w for _, w in work.spent), work) for work in works if work.role == "reviewing" and work.spent]
    week = [(w, work) for at, w, work in rounds if at > now - WEEK]
    pulls = [p for _, work in week for p in work.pulls]
    values = []
    for day in days:
        own = [w for at, w, _ in rounds if day_of(at) == day]
        values.append(DayValue(date=day, value=_millions(statistics.median(own)) if own else None, n=len(own)))
    note = f"{len(pulls) / len(set(pulls)):.1f} rounds per reviewed pull request ({len(set(pulls))} named)" if pulls else ""
    return _measure("tokens_review_round", "One review round", values, _millions(statistics.median([w for w, _ in week])) if week else None, n=len(week),
                    gap="no review in 7 days",
                    note="; ".join(p for p in ("median", note, "blocking findings are not recorded as numbers") if p),
                    next_step="record each verdict's blocking findings: only then a review shows its worth")


def by_model(works: Sequence[Work], days: Sequence[str], thin: set[str], now: float) -> Measure:
    """The share of the dear models, and who used which."""
    rows: dict[tuple[str, str], list[float]] = {}
    per: dict[str, list[float]] = {}
    unpriced = set()
    for work in works:
        for call, (at, w) in zip(work.run.calls, work.spent, strict=True):
            known = price(call.model)
            if not known[0] and call.model != "<synthetic>":
                unpriced.add(call.model)
            day = per.setdefault(day_of(at), [0.0, 0.0])
            day[0] += w if known[1] >= DEAR else 0.0
            day[1] += w
            if at > now - WEEK:
                row = rows.setdefault((work.role, call.model.removeprefix("claude-")), [0.0, 0.0])
                row[0] += w
                row[1] += 1
    whole = sum(r[0] for r in rows.values())
    dear = sum(r[0] for (_, model), r in rows.items() if price(f"claude-{model}")[1] >= DEAR)
    cases = [Case(id=f"{who}: {model}", value=round(100 * r[0] / whole, 1), unit="%", note=f"{_millions(r[0]):g} M tokens in {int(r[1])} calls")
             for (who, model), r in sorted(rows.items(), key=lambda kv: -kv[1][0]) if whole and r[0] / whole >= 0.005]
    values = [DayValue(date=d, value=round(100 * per[d][0] / per[d][1], 1) if d in per and per[d][1] and d not in thin else None) for d in days]
    return _measure("tokens_dear_models", "Share of Opus and Fable", values, round(100 * dear / whole, 1) if whole else None, n=int(sum(r[1] for r in rows.values())),
                    unit="%", gap="no record in 7 days", cases=cases, next_step="give the largest row a cheaper model and compare its review rounds",
                    note=f"no list price here for {', '.join(sorted(unpriced))}: counted like Opus 5.6" if unpriced else "")


def lost(works: Sequence[Work], days: Sequence[str], thin: set[str], now: float) -> Measure:
    """Runs that were stopped, and runs that were started again under the same title."""
    latest: dict[str, float] = {}
    for work in works:
        if work.run.agent and work.spent:
            latest[work.run.title] = max(latest.get(work.run.title, 0.0), work.spent[-1][0])
    gone = {id(w) for w in works if w.run.agent and w.spent and ((not w.run.finished and now - w.spent[-1][0] > STOPPED) or (w.run.title and w.spent[-1][0] < latest[w.run.title]))}
    values, week = share(works, days, thin, now, lambda w: id(w) in gone)
    count = sum(1 for w in works if id(w) in gone and w.spent[-1][0] > now - WEEK)
    return _measure("tokens_lost", "Stopped or started again", values, week, n=count, unit="%", gap="no record in 7 days",
                    note="agents without an end, and earlier runs of the same title; an agent that only waited is not in the records")


def cache(works: Sequence[Work], days: Sequence[str], thin: set[str], now: float) -> Measure:
    """How much of what the models read came from the cache; in plain tokens."""
    per: dict[str, list[int]] = {}
    week = [0, 0]
    for work in works:
        for c in work.run.calls:
            row = per.setdefault(day_of(c.at), [0, 0])
            for target in (row, week) if c.at > now - WEEK else (row,):
                target[0] += c.read
                target[1] += c.read + c.new + c.write_5m + c.write_1h
    values = [DayValue(date=d, value=round(100 * per[d][0] / per[d][1], 1) if d in per and per[d][1] and d not in thin else None) for d in days]
    return _measure("tokens_cached", "Read from cache", values, round(100 * week[0] / week[1], 1) if week[1] else None, unit="%", better="higher",
                    gap="no record in 7 days", next_step="keep long sessions warm, start short ones for short work")


def release_cost(found: Sequence[Version], works: Sequence[Work], days: Sequence[str], first: float, kind: str, key: str, name: str, gap: str) -> Measure:
    """All work between two versions of one kind; only spans the records cover completely."""
    own = sorted((v for v in found if v.kind == kind), key=lambda v: v.published)
    spans = [(v, total(works, a.published, v.published)) for a, v in pairwise(own) if a.published >= first]
    values = []
    for day in days:
        there = [w for v, w in spans if day_of(v.published) == day]
        values.append(DayValue(date=day, value=_millions(statistics.fmean(there)) if there else None, n=len(there)))
    return _measure(key, name, values, _millions(statistics.median([w for _, w in spans])) if spans else None, n=len(spans), window="since the records begin", gap=gap,
                    note="median of all work since the one before, coordination included", cases=[Case(id=v.version, url=v.url, at=_utc(v.published), value=_millions(w)) for v, w in reversed(spans)])


def collect(runs: Sequence[Run] | None, links: Links | None, found: Sequence[Version] | None, changes: Sequence[Merge], merged: Mapping[str, int | None], days: Sequence[str], now: float,
            why: str = "") -> TokenUse:
    """The whole answer. RUNS None: no records here, WHY says it. FOUND None: GitHub did not list the releases."""
    if not runs:
        return TokenUse(gap=why or "no usage records on this Mac")
    links = links or Links({})
    works = attribute(runs, links)
    first = min(c.at for r in runs for c in r.calls)
    calls: dict[str, int] = {}
    kinds = {"new input": 0, "cache writes": 0, "cache reads": 0, "output": 0}
    for run in runs:
        for c in run.calls:
            calls[day_of(c.at)] = calls.get(day_of(c.at), 0) + 1
            if c.at > now - WEEK:
                for name, n in (("new input", c.new), ("cache writes", c.write_5m + c.write_1h), ("cache reads", c.read), ("output", c.output)):
                    kinds[name] += n
    thin = {d for d in days if calls.get(d, 0) < FEW}
    closed: dict[str, int | None] = {}
    if links.beads:
        closed = dict.fromkeys(days, 0)
        for row in links.beads.values():
            if isinstance(at := row.get("closed"), float) and day_of(at) in closed:
                closed[day_of(at)] = (closed[day_of(at)] or 0) + 1
    built: dict[str, int | None] = {} if found is None else {d: sum(1 for v in found if v.from_main and day_of(v.published) == d) for d in days}
    work = ("building", "reviewing", "other")
    whole = total(works, now - WEEK, now, work)
    placed = sum(w for x in works if x.role in work and (x.beads or x.pulls) for at, w in x.spent if at > now - WEEK)
    per_role = {r: total(works, now - WEEK, now, (r,)) for r in ROLES}
    everything = sum(per_role.values())
    no_candidate = "no release candidate under a plain number yet"
    versions = list(found or [])
    headline = [
        ratio("tokens_per_bead", "Tokens per closed issue", works, closed, days, thin, "closed issues", roles=work, enough=ENOUGH, next_step="see the ten most expensive issues"),
        ratio("coordination_per_build", "Coordination per build", works, built, days, thin, "builds", roles=("coordinating",), next_step="let sm do what the coordinator still does by hand"),
    ]
    more = [
        per_bead(works, links, days, now),
        ratio("tokens_per_pr", "Tokens per merged pull request", works, merged, days, thin, "merged pull requests", roles=work, enough=ENOUGH, next_step="fewer rounds per pull request"),
        ratio("tokens_per_build", "Tokens per build", works, built, days, thin, "builds", roles=ROLES, next_step="more builds from the same work, or less coordination"),
        release_cost(versions, works, days, first, "candidate", "tokens_per_candidate", "Tokens per release candidate", "GitHub did not list the releases" if found is None else no_candidate),
        release_cost(versions, works, days, first, "release", "tokens_per_release", "Tokens per release",
                     "GitHub did not list the releases" if found is None else "the records cover no complete span between two releases"),
        by_model(works, days, thin, now), reviews(works, days, now), lost(works, days, thin, now), cache(works, days, thin, now),
    ]
    return TokenUse(since=day_of(first), weights=WEIGHTS, headline=headline, measures=more, versions=versions_table(versions, changes, works, first, merged)[:30], beads=beads_table(works, links, now),
                    plain={name: _millions(n) for name, n in kinds.items()}, weighted=_millions(everything),
                    roles={r: round(100 * w / everything, 1) for r, w in per_role.items()} if everything else {},
                    unattributed=round(100 * (1 - placed / whole), 1) if whole else None)
