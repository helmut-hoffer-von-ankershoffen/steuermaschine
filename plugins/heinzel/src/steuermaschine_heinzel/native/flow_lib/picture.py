"""From the facts to the picture: where every change stands, who works on it, what a candidate holds and where the time goes."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from statistics import median
from typing import Any, cast

from ..measure_lib.sources import bounds, day_of
from ..status_lib import goals
from . import at_work, changes, model, names, words
from .at_work import BUSY, STALE_MACHINES
from .catch_up import epoch, station_of
from .changes import ORDER, Change
from .facts import DAY, Facts

MOST = 200
TITLES = {"asked": "Asked", "building": "Building", "review": "Review", "checks": "Checks", "queue": "Merge queue", "main": "On main",
          "candidate": "Release candidate", "released": "Released"}
# The time at a station counts only when the next stop is one of these: after a step nobody noted it would be the time of two.
NEXT = {"asked": {"building"}, "building": {"review", "checks"}, "review": {"building", "checks", "queue"}, "checks": {"building", "review", "queue", "main"},
        "queue": {"building", "review", "checks", "main"}, "main": {"candidate", "released"}, "candidate": {"main", "released"}, "released": set[str]()}
WEEK = 7 * DAY
ENOUGH_FOR_SLOWEST = 5  # changes that went on in the window: fewer do not make a station the slowest
IDLE = 3600.0  # an agent seen this recently has paused; seen longer ago it is gone
LATE, LEAST = 1.6, 30.0  # held up: longer here than this many times the usual, and at least so many minutes
LEFT_ALONE = DAY  # an issue in work at which no agent was seen for this long
STALE_ISSUES, STALE_QUEUE, QUIET = 900.0, 900.0, 1800.0
TARGETS = {"candidates_per_hour": 2.0, "first_try_green": 0.9}  # release candidates per working hour, as in `sm status --releases`
Span = tuple[str, float, float, str]  # station, from, to, the next station
Frame = tuple[float, float]  # from, to
Figure = tuple[float | None, int | None]  # a value and how many cases it is made of; None: not known, or no question of cases
# When the way of a change begins, for the two measures of how long it takes until it can be installed.
BEGINS: dict[str, Callable[[Change], float | None]] = {
    "lead_time": lambda c: c.reached("building") or c.reached("review") or c.reached("checks"),
    "ask_to_candidate": lambda c: c.asked,
}


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clock(at: float, now: float) -> str:
    """11:40 for today, else 23 Dec 11:40, in this machine's time."""
    then = datetime.fromtimestamp(at).astimezone()
    return f"{then:%H:%M}" if then.date() == datetime.fromtimestamp(now).astimezone().date() else f"{then.day} {then:%b %H:%M}"


def middle(values: Iterable[float]) -> float | None:
    found = list(values)
    return median(found) if found else None


def merged(change: Change) -> bool:
    return any(change.reached(name) is not None for name in ("main", "candidate", "released"))


def given_up(change: Change) -> float | None:
    """When its issue was closed without a merge, or its pull request ended: from then on it is no change any more."""
    return None if merged(change) else change.closed if change.bead else change.ended


class Picture:
    """One look at the facts."""

    def __init__(self, facts: Facts) -> None:
        self.f = facts
        self.versions = changes.versions(facts.lines)
        self.rows = {(str(r.get("repo")), int(r["pr"])): r for r in facts.queue if str(r.get("pr") or "").isdigit()}
        self.collection = found = self._collect(facts.lines)
        ways = [c for c in found.all() if self._goes_on(c)]
        self.changes = [c for c in ways if given_up(c) is None]
        self.past = [c for c in ways if given_up(c) is not None]  # they waited too, until then
        self.by_key = {c.key: c for c in self.changes}
        for row in facts.agents:  # what somebody works on is being built, also before an issue or a pull request names it
            if facts.now - float(row["seen"]) <= IDLE and self._worked_on(row) is None and (own := found.at_work(row)) is not None and self._goes_on(own):
                self.changes.append(own)
                self.by_key[own.key] = own
        self.current = self._current()
        self.by_key = {c.key: c for c in self.current}
        self.releasing = {v.repo for v in self.versions if "promoted" in v.steps or v.candidate}
        self.spans = [span for c in self.changes for span in self._spans(c)]
        self.usual = {name: middle(self.spent(name, facts.since, facts.now)) for name in ORDER}
        self.tended = {c.key for row in facts.agents if (c := self._worked_on(row)) is not None}  # an agent was there in the last day
        self.watched = any(row["step"] == "agent" and facts.now - float(row["at"]) >= LEFT_ALONE for row in facts.lines)
        self.workers = self._workers()
        available = self._available()
        self.ready = [(c, at) for c in self.changes if (at := available.get(c.key)) is not None]
        self.bugs = [c for c in found.by_bead.values() if c.kind == "bug" and c.asked is not None]

    def _collect(self, lines: list[dict[str, Any]], omit: frozenset[tuple[str, int]] = frozenset()) -> changes.Collection:
        found = changes.Collection(self.f.beads, lines)
        if omit:
            found.links.update(self.collection.links)
        for row in lines:
            found.take(row)
        for (repo, pr), row in self.rows.items():  # a queued pull request the record has not seen yet
            if (repo, pr) not in omit and station_of(row)[0] != "main" and (repo, pr) not in found.by_pr and (at := row.get("added")):
                found.take({"at": float(at), "step": "checks", "repo": repo, "pr": pr})
        for version in self.versions:
            found.ship(version)
        return found

    def _current(self) -> list[Change]:
        """Show what a bead still has in flight or delivered, while keeping the original trail for measurements."""
        found = self.collection
        delivered = found.merged | {pr for version in self.versions for pr in version.holds or []}
        closed = found.closed_prs - delivered
        omit = frozenset(pr for pr in closed if found.by_pr[pr].bead and found.by_pr[pr].prs - closed)
        if not omit:
            return self.changes
        affected = {found.by_pr[pr].key for pr in omit}
        lines = [row for row in self.f.lines if not row.get("pr") or (str(row.get("repo") or ""), int(row["pr"])) not in omit]
        replayed = self._collect(lines, omit)
        current = [c for c in replayed.by_bead.values() if c.key in affected and self._goes_on(c) and given_up(c) is None]
        return [*(c for c in self.changes if c.key not in affected), *current]

    def _goes_on(self, change: Change) -> bool:
        """Its way, when there is one. Not one that is put off (since when is not known), the number of a version, or a combined pull request."""
        change.trail = changes.way(change)
        combined = not change.bead and any(pr in self.collection.members for pr in change.prs)  # its members are the changes
        return bool(change.trail) and (merged(change) or not change.put_off) and not change.release and not combined

    # -- time
    def _spans(self, change: Change) -> list[Span]:
        return [
            (station, at, until, after)
            for (station, at), (after, until) in zip(change.trail, change.trail[1:], strict=False)
            if until not in change.inferred_ends and not any(at <= closed < until for closed in change.closed_stops)
        ]

    def spent(self, station: str, since: float, until: float) -> list[float]:
        """The known minutes at STATION of what left it between SINCE and UNTIL."""
        return [(end - at) / 60 for name, at, end, after in self.spans if name == station and since <= end <= until and after in NEXT[name]]

    def stays(self, change: Change) -> Iterator[tuple[str, float, float]]:
        """(station, from, to) as `stations` counts it: what is at its end stays in sight for one window, what was given up is gone.
        A stay that ended nobody knows when is left out."""
        gone = given_up(change)
        last = change.since + self.f.hours * 3600 if self.ended_here(change) else float("inf")
        for index, (station, at) in enumerate(change.trail):
            until = change.trail[index + 1][1] if index + 1 < len(change.trail) else last
            until = until if gone is None else min(until, gone)
            until = min((closed for closed in change.closed_stops if at <= closed < until), default=until)
            if until not in change.inferred_ends:
                yield station, at, until

    def there(self, slots: Sequence[Frame]) -> dict[str, list[float]]:
        """How many changes were at each station, on average over each of SLOTS, which follow each other."""
        ends, sums = [until for _, until in slots], {name: [0.0] * len(slots) for name in ORDER}
        for change in [*self.changes, *self.past]:
            for station, at, until in self.stays(change):
                for index in range(bisect_right(ends, at), len(slots)):
                    begin, end = slots[index]
                    if begin >= until:
                        break
                    sums[station][index] += max(0.0, min(end, until) - max(begin, at))
        return {name: [total / (end - begin) for total, (begin, end) in zip(totals, slots, strict=True)] for name, totals in sums.items()}

    def released(self, frame: Frame) -> int:
        return sum(1 for c in self.changes if any(step == "released" and frame[0] <= at < frame[1] for at, step in c.events))

    def ended_here(self, change: Change) -> bool:
        """Main is the last stop of a change that no release will hold."""
        return change.station == "released" or (change.station == "main" and (change.last or change.repo not in self.releasing))

    def _unread(self) -> set[str]:
        """The stations whose source could not be read: how many are there is not known, which is not 0."""
        out = {"asked", "building"} if self.f.beads_at is None else set[str]()
        if not self.f.lines:
            out |= {"review", "main", "candidate", "released"} | ({"checks", "queue"} if self.f.queue_at is None else set[str]())
        return out

    def stations(self) -> list[model.Station]:
        out, unread = [], self._unread()
        for name in ORDER:
            here = [c for c in self.current if name not in unread and c.station == name and (c.since >= self.f.since or not self.ended_here(c))]
            before = middle(self.spent(name, self.f.since - WEEK, self.f.since))
            usual = self.usual[name]
            out.append(model.Station(
                id=cast(Any, name), title=TITLES[name], count=None if name in unread else len(here), oldest_minutes=max((round((self.f.now - c.since) / 60) for c in here), default=None),
                median_minutes=None if usual is None else round(usual), median_before=None if before is None else round(before),
                left=None if name in unread else sum(1 for station, _, end, _ in self.spans if station == name and end >= self.f.since)))
        return out

    def slowest(self) -> model.Slowest | None:
        known = {name: value for name, value in self.usual.items() if value}
        ranked = [name for name in known if len(self.spent(name, self.f.since, self.f.now)) >= ENOUGH_FOR_SLOWEST]
        if not ranked:
            return None
        name = max(ranked, key=lambda key: known[key])
        return model.Slowest(station=cast(Any, name), share=round(known[name] / sum(known.values()), 2))

    # -- why it waits
    def stuck(self, change: Change) -> str | None:
        waited = (self.f.now - change.since) / 60
        late = waited > max(LEAST, LATE * (self.usual[change.station] or 0))
        if change.station in ("checks", "queue"):
            row = self.rows.get((change.repo, change.pr or 0), {})
            found = [words.plain(str(row.get(name) or "")) for name in ("detail", "wait_reason")]
            reason = next((text for text, hard in found if text and hard), "") or (next((text for text, _ in found if text), "") if late else "")
            if not reason and row.get("status") == "needs work":
                reason = "its checks are red"
            return reason or None
        if change.station == "review" and late and change.pr:
            return "nobody has put it into the merge queue"
        if change.station == "building" and waited * 60 > LEFT_ALONE and self.watched and change.key not in self.tended:
            return "no agent on this Mac works on it"
        if change.station == "main" and change.repo == "core" and late and self.f.timer.get("action") == "skipped":
            reason, _ = words.plain(str(self.f.timer.get("reason") or ""))
            return f"no release candidate is cut: {reason}" if reason else None
        return None

    # -- changes
    def items(self) -> tuple[list[model.Item], int]:
        """(the changes shown, how many more there are): in work first, then what moved in the window, then what waits, each the newest first."""
        def rank(c: Change) -> tuple[int, float]:
            moving = c.station in ("building", "review", "checks", "queue", "main") and not self.ended_here(c)
            return (0 if moving else 1 if c.since >= self.f.since else 2, -c.since)

        shown = sorted((c for c in self.current if c.since >= self.f.since or not self.ended_here(c)), key=rank)
        doing = {w.doing: w.key for w in reversed(self.workers) if w.doing}
        doing |= {w.doing: w.key for w in reversed(self.workers) if w.doing and w.kind == "agent"}
        return [self._item(c, doing.get(c.key)) for c in shown[:MOST]], max(0, len(shown) - MOST)

    def _item(self, c: Change, worker: str | None) -> model.Item:
        title = c.title or (f"Pull request {c.pr}" if c.pr else c.branch or c.key)
        says = c.says or (words.said(c.title) if c.asked_by == "owner" else "")  # the title of what the owner asked for is in his own words
        return model.Item(
            key=c.key, title=title[:400], says=says or None, kind=cast(Any, c.kind), priority=c.priority, repo=cast(Any, c.repo if c.repo in names.SHOWN else None),
            station=cast(Any, c.station), since=stamp(c.since), stuck=self.stuck(c), bead=c.bead or None, branch=c.branch[:120] or None, pr=c.pr,
            author_is_bot=self.f.pr_authors.get((c.pr_repository, c.pr)) if c.pr is not None else None,
            sha=c.sha if re.fullmatch(r"[0-9a-f]{7,64}", c.sha) else None, version=c.version or None, worker=worker, asked_by=cast(Any, c.asked_by),
            trail=[model.Stop(station=cast(Any, name), at=stamp(at)) for name, at in c.trail])

    # -- who works
    def _workers(self) -> list[model.Worker]:
        return [*self._agents(), *self._machines(), *self._loops()]

    def _worked_on(self, agent: dict[str, Any]) -> Change | None:
        """The change in the folder of an agent, by its branch or by the folder an issue names."""
        change = self.collection.branches.get(str(agent.get("branch") or "")) or self.collection.folders.get(str(agent.get("folder")))
        return self.by_key.get(change.key) if change is not None else None

    def _agents(self) -> list[model.Worker]:
        out = []
        for row in self.f.agents:
            quiet = self.f.now - float(row["seen"])
            if quiet > IDLE:
                continue
            branch, change = str(row.get("branch") or ""), self._worked_on(row)
            building = change is not None and ORDER[change.station] < ORDER["main"]
            title = "Coordinator" if self.f.home and row.get("folder") == self.f.home and not row.get("agent") else "Builder" if building else "Agent"
            out.append(model.Worker(key=f"a:{row['id']}", kind="agent", title=title, place=self.f.place or None, state="busy" if quiet <= BUSY else "idle",
                                    doing=change.key if change is not None and quiet <= BUSY else None, since=stamp(float(row["since"])),
                                    note=f"on {branch}"[:200] if branch and (change is None or quiet > BUSY) else None))
        return out

    def _read_machines(self) -> bool:
        return self.f.now - float(self.f.machines.get("at") or 0) <= STALE_MACHINES

    def _machines(self) -> list[model.Worker]:
        if not self._read_machines():
            return []
        out, by_label = [], {}
        jobs = [j for j in self.f.machines.get("jobs") or [] if isinstance(j, dict)]
        for host in self.f.machines.get("hosts") or []:
            name = str(host.get("name") or "").capitalize()
            by_label[str(host.get("label") or host.get("name"))] = name
            busy = any(j.get("host") == host.get("label") for j in jobs)
            off = host.get("availability") in ("offline", "")
            out.append(model.Worker(key=f"m:{host.get('name')}", kind="machine", title=name, place=name, state="off" if off else "busy" if busy else "idle",
                                    note=str(host.get("why") or "")[:200] or None, places=host.get("places") if isinstance(host.get("places"), int) else None))
        for number, job in enumerate(jobs, 1):
            pr = (str(job.get("repo")), int(job.get("pr") or 0))
            change = self.collection.by_pr.get(pr) or self.collection.branches.get(str(job.get("branch") or ""))
            out.append(model.Worker(key=f"vm:{job.get('runner') or number}", kind="vm", title=f"VM {number}", place=by_label.get(str(job.get("host"))) or None, state="busy",
                                    doing=change.key if change is not None and change.key in self.by_key else None,
                                    since=stamp(at) if (at := epoch(job.get("started"))) else None, note=str(job.get("job") or "")[:200] or None))
        return out

    def _loops(self) -> list[model.Worker]:
        out = []
        if self.f.queue_at is not None:
            out.append(model.Worker(key="l:queue", kind="loop", title="Merge queue", place=self.f.place or None, state="busy" if any(
                station_of(r)[0] != "main" for r in self.f.queue) else "idle"))
        if written := self.f.timer.get("written"):
            reason = words.plain(str(self.f.timer.get("reason") or ""))[0]
            out.append(model.Worker(key="l:candidates", kind="loop", title="Release candidate timer", place=self.f.place or None,
                                    state="off" if self.f.now - float(written) > STALE_QUEUE else "busy" if self.f.timer.get("busy") else "idle", note=reason or None))
        return out

    # -- versions
    def candidates(self) -> list[model.Candidate]:
        found = [v for v in reversed(self.versions) if v.candidate and v.repo == "core" and v.state()[1] >= self.f.since]
        return [model.Candidate(version=v.version, state=cast(Any, v.state()[0]), at=stamp(v.state()[1]), began=stamp(v.began),
                                published=stamp(v.steps["published"]) if "published" in v.steps else None,
                                holds=list(dict.fromkeys(self.collection.of(*pr).key for pr in v.holds or [] if self.collection.of(*pr).key in self.by_key)))
                for v in found[:MOST]]

    def published(self, since: float, until: float) -> list[float]:
        return [at for v in self.versions if v.candidate and v.repo == "core" and since <= (at := v.steps.get("published") or v.steps.get("accepted") or 0) <= until]

    # -- numbers
    def hours(self) -> list[model.Hour]:
        merged = [at for c in self.changes if (at := c.reached("main")) is not None]
        bugs = [c for c in self.collection.by_bead.values() if c.kind == "bug"]
        made = self.published(self.f.since // 3600 * 3600, self.f.now)
        out, at = [], self.f.since // 3600 * 3600
        while at < self.f.now:
            def inside(times: Iterable[float | None], start: float = at) -> int:
                return sum(1 for t in times if t is not None and start <= t < start + 3600)

            out.append(model.Hour(at=stamp(at), merged=inside(merged), candidates=inside(made),
                                  bugs_opened=inside(c.asked for c in bugs) if self.f.beads else None, bugs_closed=inside(c.closed for c in bugs) if self.f.beads else None))
            at += 3600
        return out

    def _available(self) -> dict[str, float]:
        """When each change could be installed first: published in a candidate, or released."""
        out: dict[str, float] = {}
        for version in self.versions:
            at = version.steps.get("promoted") or version.steps.get("published") or version.steps.get("accepted")
            for pr in (version.holds or []) if at and not version.rejected else []:
                if (change := self.collection.by_pr.get(pr)) is not None:
                    out[change.key] = min(at or 0, out.get(change.key, at or 0))
        return out

    def figure(self, name: str, frame: Frame) -> Figure:
        """The value of the measure NAME over FRAME (of the open bugs: at its end), the same way for now, for before and for the history."""
        since, until = frame
        if name in BEGINS:
            took = [(at - start) / 60 for c, at in self.ready if since <= at < until and (start := BEGINS[name](c)) is not None and start <= at]
            return round(median(took)) if took else None, len(took)
        if name == "candidates_per_hour":
            worked = sum(b - a for a, b in goals.working_segments(since, until)) / 3600
            made = [at for at in self.published(since, until) if goals.working_segments(at, at + 1)]
            known = bool(self.f.lines) and float(self.f.lines[0]["at"]) <= since
            return (round(len(made) / worked, 2), len(made)) if worked and known else (None, None)
        if name == "first_try_green":
            return self._green(since, until)
        if not self.f.beads:
            return None, None
        if name == "bugs_open":
            return sum(1 for c in self.bugs if (c.asked or 0) <= until and (c.closed is None or c.closed > until)), None
        return sum(1 for c in self.bugs if c.asked_by == "owner" and since <= (c.asked or 0) < until), None

    def measures(self) -> model.Measures:
        f, out = self.f, model.Measures()
        now, before = (f.since, f.now), (f.since - WEEK, f.since)
        for name in ("lead_time", "ask_to_candidate", "candidates_per_hour", "first_try_green", "bugs_open", "bugs_found_by_owner"):
            measure: model.Measure = getattr(out, name)
            measure.now, measure.cases = self.figure(name, now)
            measure.before = self.figure(name, (f.now - WEEK, f.now - WEEK) if name == "bugs_open" else before)[0]
            measure.target = TARGETS.get(name)
        if out.bugs_found_by_owner.before is not None:  # as many days as the window has
            out.bugs_found_by_owner.before = round(out.bugs_found_by_owner.before * f.hours * 3600 / WEEK, 1)
        out.agents_busy.now, out.vms_busy.now = at_work.agents(f.agents, f.now), at_work.vms(f.machines, f.now)
        return out

    def _green(self, since: float, until: float) -> Figure:
        """The share of pull requests whose checks were green at the first try, of the days that lie in the frame, and how many they were."""
        first, last = day_of(since), day_of(until - 1)
        days = [r for r in self.f.tries if first <= str(r.get("day")) <= last and (until >= self.f.now or bounds(str(r["day"]))[1] <= until)]
        runs = sum(int(r.get("runs") or 0) for r in days)
        return (round(sum(int(r.get("green") or 0) for r in days) / runs, 2), runs) if runs else (None, None)

    # -- what is missing
    def gaps(self) -> list[str]:
        f, out = self.f, []
        seen = max((float(a["seen"]) for a in f.agents), default=None)
        if seen is None:
            out.append("No agent has been seen yet: who works on what is not known.")
        elif f.now - seen > QUIET:
            out.append(f"No agent has reported since {clock(seen, f.now)}.")
        if f.beads_at is None:
            out.append("The issues could not be read: only pull requests are shown.")
        elif f.now - f.beads_at > STALE_ISSUES:
            out.append(f"The issues were last read at {clock(f.beads_at, f.now)}.")
        if f.queue_at is None:
            out.append("The merge queue could not be read.")
        at = float(f.machines.get("at") or 0)
        if not at:
            out.append("The machines have not been read yet.")
        elif f.now - at > STALE_MACHINES:
            out.append(f"The machines were last read at {clock(at, f.now)}.")
        if not f.lines:
            out.append("The record is empty: sm flow --backfill fills in the last 14 days.")
        elif float(f.lines[0]["at"]) > f.since:
            out.append(f"The record begins at {clock(float(f.lines[0]['at']), f.now)}.")
        unknown = [f"{v.plugin} {v.version}".strip() for v in self.versions if v.holds is None and v.state()[1] >= f.since]
        if unknown:
            out.append(f"What {', '.join(unknown[-3:])} holds is not known yet.")
        return out


def draw(facts: Facts) -> model.Flow:
    picture = Picture(facts)
    items, more = picture.items()
    return model.Flow(as_of=stamp(facts.now), since=stamp(facts.since), stations=picture.stations(), items=items, workers=picture.workers[:MOST],
                      candidates=picture.candidates(), hours=picture.hours(), measures=picture.measures(), slowest=picture.slowest(), unlisted=more, gaps=picture.gaps())
