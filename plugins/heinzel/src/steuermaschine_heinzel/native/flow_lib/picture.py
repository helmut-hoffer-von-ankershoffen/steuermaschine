"""From the facts to the picture: where every change stands, who works on it, what a candidate holds and where the time goes."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from statistics import median
from typing import Any, cast

from ..status_lib import goals
from . import changes, model, names, words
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
BUSY, IDLE = 600.0, 3600.0  # an agent seen this recently works, or has paused; seen longer ago it is gone
LATE, LEAST = 1.6, 30.0  # held up: longer here than this many times the usual, and at least so many minutes
LEFT_ALONE = DAY  # an issue in work at which no agent was seen for this long
STALE_ISSUES, STALE_MACHINES, STALE_QUEUE, QUIET = 900.0, 1200.0, 900.0, 1800.0
BUILDS_TARGET = 2.0  # release candidates per working hour, as in `sm status --releases`
FIRST_TRY_TARGET = 0.9
Span = tuple[str, float, float, str]  # station, from, to, the next station


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clock(at: float, now: float) -> str:
    """11:40 for today, else 23 Dec 11:40, in this machine's time."""
    then = datetime.fromtimestamp(at).astimezone()
    return f"{then:%H:%M}" if then.date() == datetime.fromtimestamp(now).astimezone().date() else f"{then.day} {then:%b %H:%M}"


def middle(values: Iterable[float]) -> float | None:
    found = list(values)
    return median(found) if found else None


class Picture:
    """One look at the facts."""

    def __init__(self, facts: Facts) -> None:
        self.f = facts
        self.versions = changes.versions(facts.lines)
        found = changes.Collection(facts.beads, facts.lines)
        for row in facts.lines:
            found.take(row)
        self.rows = {(str(r.get("repo")), int(r["pr"])): r for r in facts.queue if str(r.get("pr") or "").isdigit()}
        for (repo, pr), row in self.rows.items():  # a queued pull request the record has not seen yet
            if station_of(row)[0] != "main" and (repo, pr) not in found.by_pr and (at := row.get("added")):
                found.take({"at": float(at), "step": "checks", "repo": repo, "pr": pr})
        for version in self.versions:
            found.ship(version)
        self.collection = found
        self.changes = [c for c in found.all() if self._under_way(c)]
        self.by_key = {c.key: c for c in self.changes}
        self.releasing = {v.repo for v in self.versions if "promoted" in v.steps or v.candidate}
        self.spans = [span for c in self.changes for span in self._spans(c)]
        self.usual = {name: middle(self._spent(name, facts.since, facts.now)) for name in ORDER}
        self.tended = {c.key for row in facts.agents if (c := self._worked_on(row)) is not None}  # an agent was there in the last day
        self.watched = any(row["step"] == "agent" and facts.now - float(row["at"]) >= LEFT_ALONE for row in facts.lines)
        self.workers = self._workers()

    def _under_way(self, change: Change) -> bool:
        """Its way, when there is one: an issue closed without a pull request, or a pull request that ended, is no change any more."""
        change.trail = changes.way(change)
        merged = change.reached("main") is not None or change.reached("candidate") is not None or change.reached("released") is not None
        gone = change.ended if not change.bead else change.closed is not None
        combined = not change.bead and any(pr in self.collection.members for pr in change.prs)  # its members are the changes
        return bool(change.trail) and (merged or not (gone or change.put_off)) and not change.release and not combined

    # -- time
    def _spans(self, change: Change) -> list[Span]:
        return [(station, at, until, after) for (station, at), (after, until) in zip(change.trail, change.trail[1:], strict=False)]

    def _spent(self, station: str, since: float, until: float) -> list[float]:
        """The known minutes at STATION of what left it between SINCE and UNTIL."""
        return [(end - at) / 60 for name, at, end, after in self.spans if name == station and since <= end <= until and after in NEXT[name]]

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
            here = [c for c in self.changes if name not in unread and c.station == name and (c.since >= self.f.since or not self.ended_here(c))]
            before = middle(self._spent(name, self.f.since - WEEK, self.f.since))
            usual = self.usual[name]
            out.append(model.Station(
                id=cast(Any, name), title=TITLES[name], count=None if name in unread else len(here), oldest_minutes=max((round((self.f.now - c.since) / 60) for c in here), default=None),
                median_minutes=None if usual is None else round(usual), median_before=None if before is None else round(before),
                left=None if name in unread else sum(1 for station, _, end, _ in self.spans if station == name and end >= self.f.since)))
        return out

    def slowest(self) -> model.Slowest | None:
        known = {name: value for name, value in self.usual.items() if value}
        ranked = [name for name in known if len(self._spent(name, self.f.since, self.f.now)) >= ENOUGH_FOR_SLOWEST]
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

        shown = sorted((c for c in self.changes if c.since >= self.f.since or not self.ended_here(c)), key=rank)
        doing = {w.doing: w.key for w in reversed(self.workers) if w.doing}
        doing |= {w.doing: w.key for w in reversed(self.workers) if w.doing and w.kind == "agent"}
        return [self._item(c, doing.get(c.key)) for c in shown[:MOST]], max(0, len(shown) - MOST)

    def _item(self, c: Change, worker: str | None) -> model.Item:
        title = c.title or (f"Pull request {c.pr}" if c.pr else c.branch or c.key)
        return model.Item(
            key=c.key, title=title[:400], kind=cast(Any, c.kind), priority=c.priority, repo=cast(Any, c.repo if c.repo in names.SHOWN else None),
            station=cast(Any, c.station), since=stamp(c.since), stuck=self.stuck(c), bead=c.bead or None, branch=c.branch[:120] or None, pr=c.pr,
            sha=c.sha if re.fullmatch(r"[0-9a-f]{7,64}", c.sha) else None, version=c.version or None, worker=worker, asked_by=cast(Any, c.asked_by),
            trail=[model.Stop(station=cast(Any, name), at=stamp(at)) for name, at in c.trail])

    # -- who works
    def _workers(self) -> list[model.Worker]:
        return [*self._agents(), *self._machines(), *self._loops()]

    def _worked_on(self, agent: dict[str, Any]) -> Change | None:
        """The change in the folder of an agent, by its branch or by the folder an issue names."""
        change = self.collection.branches.get(str(agent.get("branch") or "")) or self.collection.folders.get(str(agent.get("folder")))
        return change if change is not None and change.key in self.by_key else None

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
                                    note=f"on {branch}"[:200] if change is None and branch else None))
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

    def measures(self) -> model.Measures:
        f = self.f
        now, before = (f.since, f.now), (f.since - WEEK, f.since)
        available = self._available()
        ready = [(c, at) for c in self.changes if (at := available.get(c.key)) is not None and at >= before[0]]

        def took(frame: tuple[float, float], begin: Callable[[Change], float | None]) -> float | None:
            value = middle((at - start) / 60 for c, at in ready if frame[0] <= at < frame[1] and (start := begin(c)) is not None and start <= at)
            return None if value is None else round(value)

        def rate(frame: tuple[float, float]) -> float | None:
            worked = sum(b - a for a, b in goals.working_segments(*frame)) / 3600
            known = bool(f.lines) and float(f.lines[0]["at"]) <= frame[0]
            made = [at for at in self.published(*frame) if goals.working_segments(at, at + 1)]
            return round(len(made) / worked, 2) if worked and known else None

        bugs = [c for c in self.collection.by_bead.values() if c.kind == "bug" and c.asked is not None]

        def open_at(at: float) -> int:
            return sum(1 for c in bugs if (c.asked or 0) <= at and (c.closed is None or c.closed > at))

        def owners(frame: tuple[float, float]) -> int:
            return sum(1 for c in bugs if c.asked_by == "owner" and frame[0] <= (c.asked or 0) < frame[1])

        out = model.Measures()
        begun: Callable[[Change], float | None] = lambda c: c.reached("building") or c.reached("review") or c.reached("checks")  # noqa: E731
        out.lead_time = model.Measure(now=took(now, begun), before=took(before, begun), unit="min")
        out.ask_to_candidate = model.Measure(now=took(now, lambda c: c.asked), before=took(before, lambda c: c.asked), unit="min")
        out.candidates_per_hour = model.Measure(now=rate(now), before=rate(before), target=BUILDS_TARGET, unit="per hour")
        out.first_try_green = model.Measure(now=self._green(*now), before=self._green(*before), target=FIRST_TRY_TARGET, unit="share")
        if f.beads:
            out.bugs_open = model.Measure(now=open_at(f.now), before=open_at(f.now - WEEK), unit="bugs")
            out.bugs_found_by_owner = model.Measure(now=owners(now), before=round(owners(before) * f.hours * 3600 / WEEK, 1), unit="bugs")
        if f.agents:
            out.agents_busy = model.Measure(now=self._busy("agent"), unit="agents")
        if self._read_machines():
            out.vms_busy = model.Measure(now=self._busy("vm"), unit="VMs")
        return out

    def _busy(self, kind: str) -> int:
        return sum(1 for w in self.workers if w.kind == kind and w.state == "busy")

    def _green(self, since: float, until: float) -> float | None:
        """The share of pull requests whose checks were green at the first try, of the days that lie in the frame."""
        first, last = (stamp(at)[:10] for at in (since, until - 1))
        days = [r for r in self.f.tries if first <= str(r.get("day")) <= last and (until >= self.f.now or str(r.get("day")) != last)]
        runs = sum(int(r.get("runs") or 0) for r in days)
        return round(sum(int(r.get("green") or 0) for r in days) / runs, 2) if runs else None

    # -- what is missing
    def gaps(self, more: int) -> list[str]:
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
        if more:
            out.append(f"{more} more changes are counted at their station but not listed.")
        return out


def draw(facts: Facts) -> model.Flow:
    picture = Picture(facts)
    items, more = picture.items()
    return model.Flow(as_of=stamp(facts.now), since=stamp(facts.since), stations=picture.stations(), items=items, workers=picture.workers[:MOST],
                      candidates=picture.candidates(), hours=picture.hours(), measures=picture.measures(), slowest=picture.slowest(), gaps=picture.gaps(more))
