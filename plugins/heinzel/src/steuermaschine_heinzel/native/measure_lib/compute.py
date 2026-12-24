"""The measurements from what `sources` read. Pure: every function takes rows and the time, and returns a `Measure`.

Words (docs/naming, research/sm-glossary): a build is every version cut from main; a release candidate has a plain number
and may become the release unchanged; a release is a promoted candidate. Until the first candidate under a plain number
exists, a release was itself cut from main, so it counts as a build too.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .model import BUILDS_PER_HOUR, SHOWN_CASES, Case, Channel, DayValue, Measure, TimePart
from .sources import BERLIN, DAY, bounds, day_of, epoch

NUMBERED = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:rc|-?\.?dev\.?)[0-9]+")
PLAIN = re.compile(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)")
RELEASE_PR = re.compile(r"^chore\(release\)")
RECORD = "promotion.json"  # Core's promotion puts it on the release: its upload is the time of the promotion
WORK_OPEN, WORK_CLOSE = 7, 23  # Europe/Berlin
TOLERANCE = 5.0  # seconds between GitHub's mergedAt and the merge commit's own time
FLAT = 0.05
SIDE = 3  # days with a value that each side of a trend needs
PRODUCT = frozenset({"core", "apple", "desktop", "plugin"})  # repo labels whose bugs a user of a release meets
PROCESS = frozenset({"ci", "queue", "flaky"})  # labels of bugs in the machinery, not in the product
WORSE = 0.10  # a build is marked when a figure is this much worse than the last release on the same host
TIMES = ("cli_start_ms", "cli_op_ms", "api_p95_ms")  # not judged from samples under high load
FIGURES = (*TIMES, "web_rss_mb", "daemon_rss_mb", "web_cpu_pct", "daemon_cpu_pct")


@dataclass(frozen=True)
class Version:
    tag: str
    kind: str  # build | candidate | release
    from_main: bool  # cut from main itself: it counts as a build
    base_at: float | None  # when the newest change it contains was merged
    released: float | None  # when it became the release: the promotion of a candidate, else its publication; None: neither known nor released
    withdrawn: bool  # set back to a draft: it was published and still counts as made, but nobody gets it any more
    created: float | None
    published: float
    assets_at: float | None
    url: str

    @property
    def version(self) -> str:
        return self.tag.removeprefix("v")


def versions(rows: Sequence[Mapping[str, Any]], candidates: set[str]) -> list[Version]:
    """The published versions, newest first. CANDIDATES: the plain tags seen as a pre-release at any time.

    A stamp (`chore(release)`) contains its parent's changes; a Dev build is tagged on the merge itself and contains that one."""
    found = []
    for row in rows:
        tag, published = str(row.get("tagName") or ""), epoch(row.get("publishedAt"))
        numbered = NUMBERED.fullmatch(tag) is not None
        if published is None or not (numbered or PLAIN.fullmatch(tag)):
            continue
        parents = ((row.get("tagCommit") or {}).get("parents") or {}).get("nodes") or []
        commit = row.get("tagCommit") or {}
        headline = str(commit.get("messageHeadline") or "")
        stamped = parents[0].get("committedDate") if len(parents) == 1 else None
        base = epoch(stamped if RELEASE_PR.match(headline) else commit.get("committedDate")) if headline else None
        files = (row.get("releaseAssets") or {}).get("nodes") or []
        promoted = next((epoch(a.get("createdAt")) for a in files if a.get("name") == RECORD), None)
        candidate = promoted is not None or tag in candidates
        assets = [t for a in files if (t := epoch(a.get("createdAt"))) is not None and t <= published]  # acceptance adds files later
        kind = "build" if numbered else "candidate" if row.get("isPrerelease") else "release"
        released = None if kind != "release" else promoted if candidate else published
        found.append(Version(tag, kind, numbered or (kind == "release" and not candidate), base, released, bool(row.get("isDraft")), epoch(row.get("createdAt")), published,
                             max(assets, default=None), str(row.get("url") or "")))
    return sorted(found, key=lambda v: v.published, reverse=True)


def releases(found: Sequence[Version]) -> list[Version]:
    """The releases people get, newest first by the time they became one; a withdrawn one is none."""
    return sorted((v for v in found if v.kind == "release" and not v.withdrawn), key=lambda v: v.released or v.published, reverse=True)


def became(v: Version) -> float | None:
    """When V became what it is now: a release by its promotion (None: not known), anything else by its publication."""
    return v.released if v.kind == "release" else v.published


def unread(m: Measure, why: str) -> Measure:
    """The measure without any value: what could not be read is a gap, never zero and never met."""
    return m.model_copy(update={"value": None, "slowest_tenth": None, "n": 0, "met": None, "trend": "unknown", "window": "", "note": "", "cases": [], "gap": why,
                                "days": [DayValue(date=d.date) for d in m.days]})


def median(values: Sequence[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def tenth(values: Sequence[float]) -> float | None:
    """The value nine of ten stay under; None below ten values, where it would be the slowest one."""
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, round(0.9 * (len(ordered) - 1)))], 1) if len(ordered) >= 10 else None


def trend(days: Sequence[DayValue], better: str) -> str:
    """The mean of the last 7 days with a value against the 7 before; unknown without SIDE values on each side."""
    recent, before = ([d.value for d in part if d.value is not None] for part in (days[-7:], days[-14:-7]))
    if len(recent) < SIDE or len(before) < SIDE:
        return "unknown"
    now, then = statistics.fmean(recent), statistics.fmean(before)
    if abs(now - then) <= FLAT * max(abs(then), 1e-9):
        return "flat"
    return "better" if (now < then) == (better == "lower") else "worse"


def finish(m: Measure) -> Measure:
    """MET and TREND from what is there; the cases newest first and bounded."""
    if m.target is not None and m.value is not None and m.met is None:
        m.met = m.value <= m.target if m.better == "lower" else m.value >= m.target
    m.trend = trend(m.days, m.better)
    m.cases = sorted(m.cases, key=lambda c: c.at, reverse=True)[:SHOWN_CASES]
    return m


def windowed(samples: Sequence[tuple[float, float]], now: float) -> tuple[list[float], str]:
    """The values of the last 24 h, or of 7 or 14 days when a shorter window is empty."""
    for span, name in ((DAY, "24 h"), (7 * DAY, "7 days"), (14 * DAY, "14 days")):
        if values := [v for at, v in samples if now - span <= at <= now]:
            return values, name
    return [], ""


def per_day(samples: Sequence[tuple[float, float]], days: Sequence[str], reduce: Callable[[Sequence[float]], float | None] = median, unread: Sequence[str] = ()) -> list[DayValue]:
    sorted_in: dict[str, list[float]] = {}
    for at, value in samples:
        sorted_in.setdefault(day_of(at), []).append(value)
    return [DayValue(date=d, value=None if d in unread or not sorted_in.get(d) else reduce(sorted_in[d]), n=0 if d in unread else len(sorted_in.get(d, []))) for d in days]


@dataclass(frozen=True)
class Merge:
    number: int
    title: str
    url: str
    opened: float
    merged: float
    green: float | None


def merges(rows: Sequence[Mapping[str, Any]], aggregate: str) -> list[Merge]:
    """The merged changes, without the release pull requests."""
    found = []
    for row in rows:
        opened, merged = epoch(row.get("createdAt")), epoch(row.get("mergedAt"))
        if opened is None or merged is None or RELEASE_PR.match(str(row.get("title") or "")):
            continue
        commit = (((row.get("commits") or {}).get("nodes") or [{}])[0] or {}).get("commit") or {}
        checks = ((commit.get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or []
        green = [t for c in checks if c.get("name") == aggregate and str(c.get("conclusion")).upper() == "SUCCESS" and (t := epoch(c.get("completedAt"))) is not None]
        found.append(Merge(int(row.get("number") or 0), str(row.get("title") or ""), str(row.get("url") or ""), opened, merged, max(green, default=None)))
    return found


def first_with(change: Merge, found: Sequence[Version]) -> Version | None:
    """The version that made CHANGE installable first."""
    return min((v for v in found if v.base_at is not None and v.base_at >= change.merged - TOLERANCE), key=lambda v: v.released or v.published, default=None)


def lead_time(changes: Sequence[Merge], found: Sequence[Version], days: Sequence[str], now: float, *, stable: bool, missing: Sequence[str]) -> Measure:
    """MISSING: the days whose merged changes could not be read."""
    pool = releases(found) if stable else [v for v in found if v.from_main]
    scale, waiting = (3600.0 if stable else 60.0), []
    samples, cases, undated = [], [], set()
    for change in changes:
        version = first_with(change, pool)
        if version is None:
            waiting.append(change)
            continue
        out = version.released if stable else version.published
        if out is None:
            undated.add(version.version)
            continue
        took = (out - change.merged) / scale
        samples.append((out, took))
        cases.append(Case(id=f"#{change.number}", title=change.title, url=change.url, at=_utc(out), value=round(took, 1), note=f"in {version.version}"))
    values, window = windowed(samples, now)
    m = Measure(key="lead_time_stable" if stable else "lead_time_dev", name="Lead time to Stable" if stable else "Lead time to Dev", unit="h" if stable else "min",
                target=48.0 if stable else 15.0, value=median(values), slowest_tenth=tenth(values), n=len(values), window=window, cases=cases, days=per_day(samples, days, unread=missing),
                gap="" if values else f"when {', '.join(sorted(undated))} was promoted is not known" if undated else "no release in the last 14 days" if stable else "no build in the last 14 days",
                next_step="promote a release candidate: every day without a release adds a day" if stable else "shorten the longest part in the bar below")
    if waiting:
        oldest = min(waiting, key=lambda c: c.merged)
        hours = (now - oldest.merged) / 3600
        m.note = f"{_changes(len(waiting))}, the oldest for {hours / 24:.1f} days" if stable else f"{_changes(len(waiting))}, the oldest for {hours * 60:.0f} min"
        if stable and hours > 48:
            m.met = False  # what waits longer than the target is late already
    if lost := [d for d in missing if stable or d in days[-2:]]:
        return unread(m, f"the changes merged on {', '.join(lost)} could not be read").model_copy(update={"days": m.days})
    return finish(m)


def working_hours(day: str, now: float) -> float:
    """The working hours of a Berlin day that are over."""
    start = bounds(day)[0]
    opens, closes = start + WORK_OPEN * 3600, start + WORK_CLOSE * 3600
    return max(0.0, min(now, closes) - opens) / 3600


def in_working_time(at: float) -> bool:
    return WORK_OPEN <= datetime.fromtimestamp(at, BERLIN).hour < WORK_CLOSE


def builds_per_hour(found: Sequence[Version], days: Sequence[str], now: float) -> Measure:
    builds = [v for v in found if v.from_main]
    values = []
    for day in days:
        hours, n = working_hours(day, now), sum(1 for v in builds if day_of(v.published) == day and in_working_time(v.published))
        values.append(DayValue(date=day, value=round(n / hours, 2) if hours >= 1 else None, n=n))
    today = values[-1]
    newest = next((d for d in reversed(values) if d.value is not None), today)
    return finish(Measure(key="builds_per_hour", name="Builds per hour", unit="per working hour", better="higher", target=BUILDS_PER_HOUR, window="today" if newest is today else "yesterday",
                          value=newest.value, n=newest.n,
                          days=values, cases=[Case(id=v.version, url=v.url, at=_utc(v.published)) for v in builds], gap="" if newest.value is not None else "the working day has just begun",
                          note="07:00 to 23:00, Europe/Berlin", next_step="cut sooner after each merge, and let builds overlap"))


def candidates_released(found: Sequence[Version], candidates: set[str], days: Sequence[str]) -> Measure:
    known = [v for v in found if v.tag in candidates]
    decided = [v for v in known if v.kind == "release" and not v.withdrawn]
    newer = max((v.published for v in decided), default=0.0)
    judged = [v for v in known if v.kind == "release" or v.withdrawn or v.published < newer]  # an older one that a later release passed by will not become one
    value = round(100 * len(decided) / len(judged), 0) if judged else None
    return finish(Measure(key="candidates_released", name="Candidates that became a release", unit="%", better="higher", window="14 days", value=value, n=len(judged),
                          days=[DayValue(date=d) for d in days], cases=[Case(id=v.version, url=v.url, at=_utc(v.published), note=f"{v.kind}, withdrawn" if v.withdrawn else v.kind) for v in known],
                          gap="" if judged else "no release candidate under a plain number yet", next_step="under half: the builds are too weak"))


def _labels(row: Mapping[str, Any]) -> set[str]:
    return {str(x) for x in row.get("labels") or []}


def _is_bug(row: Mapping[str, Any]) -> bool:
    return row.get("issue_type") == "bug" or "bug" in _labels(row)


def _priority(row: Mapping[str, Any]) -> int:
    value = row.get("priority")
    return value if type(value) is int else 9


def _found_in(row: Mapping[str, Any], metadata: Callable[[Mapping[str, Any]], Mapping[str, str]]) -> str:
    return str(metadata(row).get("found_in") or "").removeprefix("v")


def _changes(n: int) -> str:
    return "1 merged change waits" if n == 1 else f"{n} merged changes wait"


def _issue(row: Mapping[str, Any], at: float, value: float | None = None, note: str = "", unit: str = "") -> Case:
    return Case(id=str(row.get("id") or "").rsplit("-", 1)[-1], title=str(row.get("title") or ""), at=_utc(at), value=value, unit=unit if value is not None else "", note=note)


def _product(row: Mapping[str, Any]) -> bool:
    return _is_bug(row) and bool(_labels(row) & PRODUCT) and not _labels(row) & PROCESS


def bugs_on_stable(rows: Sequence[Mapping[str, Any]] | None, found: Sequence[Version], days: Sequence[str], now: float, metadata: Callable[[Any], Any]) -> list[Measure]:
    """P0 and P1 bugs of the product that a person met on a release, and the hours until a release had the fix. What an agent
    or a check finds carries the newest release as its version by default: it says nothing about Stable and does not count.
    Nor does what was met on a candidate while it was on Beta: finding it there is what Beta is for."""
    names = {"bugs_on_stable": "Bugs that reached Stable", "stable_fix_hours": "Hours until fixed on Stable"}
    if rows is None:
        return [Measure(key=k, name=n, gap="the issue tracker could not be read", days=[DayValue(date=d) for d in days], target=t) for (k, n), t in zip(names.items(), (0.0, 4.0), strict=True)]
    released = releases(found)[::-1]
    from_beta = {v.version: v.released if v.kind == "release" else math.inf for v in found if v.kind != "build" and not v.from_main}
    start = bounds(days[0])[0]
    hit, fixed, cases, open_ = [], [], [], 0
    for row in rows:
        at = epoch(row.get("created_at"))
        if at is None or at < start or _priority(row) > 1 or not _product(row) or metadata(row).get("via") != "owner" or PLAIN.fullmatch(_found_in(row, metadata)) is None:
            continue
        if at < (from_beta.get(_found_in(row, metadata)) or 0.0):
            continue  # it was a candidate then
        hit.append((at, 1.0))
        closed = epoch(row.get("closed_at")) if row.get("status") == "closed" else None
        repair = next((v for v in released if closed is not None and v.published >= closed), None)
        hours = (repair.released - at) / 3600 if repair is not None and repair.released is not None else None  # built after the fix; people have it from its promotion on
        if repair is not None and repair.released is not None and hours is not None:
            fixed.append((repair.released, hours))
        open_ += repair is None
        cases.append(_issue(row, at, None if hours is None else round(hours, 1), f"found on {_found_in(row, metadata)}, "
                            + (f"fixed in {repair.version}" if repair else "no release has the fix yet"), "h"))
    counts = per_day(hit, days, reduce=lambda v: float(len(v)))
    counts = [d if d.value is not None else DayValue(date=d.date, value=0.0) for d in counts]  # the tracker was read: a day without one is a zero
    week = [v for at, v in hit if now - 7 * DAY <= at <= now]
    values, window = windowed(fixed, now)
    first = finish(Measure(key="bugs_on_stable", name=names["bugs_on_stable"], unit="P0 or P1", target=0.0, window="7 days", value=float(len(week)), n=len(week), days=counts, cases=cases,
                           note="reported by a person", next_step="add the missing test to what a candidate must pass"))
    second = finish(Measure(key="stable_fix_hours", name=names["stable_fix_hours"], unit="h", target=4.0, window=window, value=median(values), n=len(values), days=per_day(fixed, days), cases=cases,
                            gap="" if values else "no release has fixed one in the last 14 days", note=f"{open_} still without a release that has the fix" if open_ else "",
                            next_step="release the fix: a merged fix helps nobody on Stable"))
    if open_ and second.value is None:
        second.met = False
    return [first, second]


def open_bugs(rows: Sequence[Mapping[str, Any]] | None, days: Sequence[str], now: float) -> Measure:
    m = Measure(key="open_bugs", name="Open bugs", unit="open", window="now", next_step="take the oldest P0 or P1 first")
    if rows is None:
        return m.model_copy(update={"gap": "the issue tracker could not be read", "days": [DayValue(date=d) for d in days]})
    bugs = [(epoch(r.get("created_at")), epoch(r.get("closed_at")) if r.get("status") == "closed" else None, r) for r in rows if _is_bug(r)]
    spans = [(a, c, r) for a, c, r in bugs if a is not None]
    for day in days:
        end = min(bounds(day)[1], now)
        m.days.append(DayValue(date=day, value=float(sum(1 for a, c, _ in spans if a < end and (c is None or c >= end))), n=sum(1 for a, _, _ in spans if day_of(a) == day)))
    today = bounds(days[-1])[0]
    current = [(a, r) for a, c, r in spans if c is None]
    urgent = sorted(((a, str(r.get("id")), r) for a, r in current if _priority(r) <= 1), key=lambda x: x[:2])
    m.value, m.n = float(len(current)), len(current)
    m.cases = [_issue(r, a, round((now - a) / DAY, 1), f"P{_priority(r)}", "days") for a, _, r in urgent]
    m.note = (f"today {sum(1 for a, _, _ in spans if a >= today)} new, {sum(1 for _, c, _ in spans if c is not None and c >= today)} closed"
              + (f"; oldest P0 or P1: {(now - urgent[0][0]) / DAY:.1f} days" if urgent else "; no P0 or P1 open"))
    m = finish(m)
    m.cases.sort(key=lambda c: -(c.value or 0))
    return m


def hz_performance(samples: Sequence[Mapping[str, Any]], found: Sequence[Version], days: Sequence[str]) -> Measure:
    """hz itself per version: the newest build against the last release, on the same host only."""
    published = {v.version: v for v in found}
    grouped: dict[tuple[str, str], dict[str, list[float]]] = {}
    for row in samples:
        version, host = str(row.get("hz_version") or ""), str(row.get("host") or "")
        if version and host:
            own = grouped.setdefault((version, host), {})
            for name in FIGURES:
                value = row.get(name)
                if isinstance(value, int | float) and not (name in TIMES and row.get("high_load")):
                    own.setdefault(name, []).append(float(value))
    figures = {k: {name: round(statistics.median(v), 1) for name, v in f.items()} for k, f in grouped.items()}
    release = next((v.version for v in releases(found)), "")
    cases, counted = [], {}
    for (version, host), values in figures.items():
        base = figures.get((release, host), {})
        worse = [] if version == release else [name for name, value in values.items() if base.get(name) and value > base[name] * (1 + WORSE)]
        at = published[version].published if version in published else 0.0
        counted[f"{version} on {host}"] = len(grouped[version, host].get("cli_start_ms", []))
        cases.append(Case(id=f"{version} on {host}", at=_utc(at) if at else "", figures=values, worse=worse,
                          note="the last release" if version == release else "" if base else f"{release or 'no release'} was not measured on {host}: nothing to compare with"))
    cases.sort(key=lambda c: c.at, reverse=True)
    newest = next((c for c in cases if c.figures.get("cli_start_ms") is not None and not c.note.startswith("the last release")), None) or next((c for c in cases if "cli_start_ms" in c.figures), None)
    starts = [(t, float(r["cli_start_ms"])) for r in samples if isinstance(r.get("cli_start_ms"), int | float) and not r.get("high_load") and (t := epoch(r.get("time"))) is not None]
    m = finish(Measure(key="hz_performance", name="hz itself: start time", unit="ms", window=newest.id if newest else "", value=newest.figures["cli_start_ms"] if newest else None,
                       n=counted[newest.id] if newest else 0,
                       days=per_day(starts, days), cases=cases, gap="" if newest else "no sample without high load yet",
                       next_step="look at the figures marked as worse before a candidate becomes the release"))
    if newest:
        m.note = f"worse than {release}: {', '.join(newest.worse)}" if newest.worse else newest.note
        m.met = False if newest.worse else None
    return m


def time_parts(found: Sequence[Version], changes: Sequence[Merge], receipts: Mapping[str, Mapping[str, Any]], now: float) -> list[TimePart]:
    """Where the time of the builds of the last 7 days goes, in order; medians, None where no build says it."""
    recent = [v for v in found if v.from_main and now - 7 * DAY <= v.published <= now]
    parts: dict[str, list[float]] = {name: [] for name in ("PR checks", "waiting for merge", "cut", "focused checks", "signing", "publishing")}

    def add(name: str, start: float | None, end: float | None) -> None:
        if start is not None and end is not None and end >= start:
            parts[name].append((end - start) / 60)

    for change in changes:
        if first_with(change, recent) is not None:
            add("PR checks", change.opened, change.green)
            add("waiting for merge", change.green, change.merged)
    for v in recent:
        ci = (receipts.get(v.version) or {}).get("candidate_ci") or {}
        began, ended = epoch(ci.get("created_at")), epoch(ci.get("updated_at"))
        add("cut", v.base_at, began)
        add("focused checks", began, ended)
        add("signing", ended, v.assets_at)
        add("publishing", v.assets_at, v.published)
    return [TimePart(name=name, minutes=median(values), n=len(values)) for name, values in parts.items()]


def tested_twice(rows: Sequence[Mapping[str, Any]], trees: Mapping[str, str], days: Sequence[str], now: float, missing: Sequence[str]) -> Measure:
    """Minutes of CI runs on a tree that an earlier run of the same kind had already passed. MISSING: the days whose runs
    could not be read; a run whose tree is not known makes its day unread too."""
    passed: set[tuple[str, str]] = set()
    blind = set(missing)
    samples, cases = [], []
    for row in sorted(rows, key=lambda r: str(r.get("startedAt") or r.get("createdAt") or "")):
        tree, start, end = trees.get(str(row.get("headSha") or ""), ""), epoch(row.get("startedAt") or row.get("createdAt")), epoch(row.get("updatedAt"))
        if start is None or end is None or row.get("status") != "completed" or row.get("conclusion") not in ("success", "failure"):
            continue
        if not tree:
            blind.add(day_of(start))
            continue
        kind = "macOS" if str(row.get("displayTitle") or "").startswith("CI macOS main") else "daily" if row.get("event") == "schedule" else "full"
        if (tree, kind) in passed:
            took = (end - start) / 60
            samples.append((start, took))
            cases.append(Case(id=str(row.get("databaseId")), title=str(row.get("displayTitle") or ""), at=_utc(start), value=round(took, 1), note=f"{row.get('event')} on {row.get('headBranch')}"))
        elif row.get("conclusion") == "success":
            passed.add((tree, kind))
    counts = per_day(samples, days, reduce=lambda v: round(sum(v), 1), unread=sorted(blind))
    counts = [d if d.value is not None or d.date in blind else DayValue(date=d.date, value=0.0) for d in counts]
    last = [v for at, v in samples if now - DAY <= at <= now]
    m = finish(Measure(key="tested_twice", name="Minutes testing the same tree twice", unit="min", target=0.0, window="24 h", value=round(sum(last), 1), n=len(last), days=counts, cases=cases,
                          note="wall time of CI runs; main after an up-to-date pull request, and full reruns", next_step="let main accept the pull request's proof of the same tree"))
    if blind & {day_of(now - DAY), day_of(now)}:
        return unread(m, "not every CI run of the last 24 h, or its files, could be read").model_copy(update={"days": m.days, "cases": m.cases})
    return m


def first_try(tries: Sequence[Any] | None, days: Sequence[str]) -> Measure:
    """PR checks green at the first try (flakes_lib/first_try.py), with the cause of each miss."""
    by = {d.day: d for d in tries or []}
    values = [DayValue(date=d, value=round(100 * by[d].green / by[d].runs, 1) if d in by and by[d].runs else None, n=by[d].runs if d in by else 0) for d in days]
    newest = next((d for d in reversed(values) if d.value is not None), None)
    missed = [c for d in tries or [] for c in d.cases]
    causes: dict[str, int] = {}
    for case in missed:
        causes[case.cause] = causes.get(case.cause, 0) + 1
    left = sum(d.suite_left_to_ci for d in tries or [])
    dated = {c.run_id: d.day for d in tries or [] for c in d.cases}
    return finish(Measure(key="first_try", name="PR checks green at the first try", unit="%", better="higher", target=90.0, window=newest.date if newest else "",
                          value=newest.value if newest else None,
                          n=newest.n if newest else 0, days=values, gap="" if newest else "the CI runs could not be read",
                          note="missed: " + ", ".join(f"{n} {name}" for name, n in sorted(causes.items(), key=lambda kv: -kv[1]))
                          + (f"; suite left to CI: {left}" if left else "") if causes or left else "",
                          cases=[Case(id=str(c.run_id), title=c.branch, at=f"{dated[c.run_id]}T00:00:00Z", note=f"{c.cause}: {', '.join(c.tests or c.jobs)[:200]}"
                                      + (f" (suite left to CI: {c.suite_left_to_ci})" if c.suite_left_to_ci else ""))
                                 for c in missed], next_step="own: run the full suite before the push; outside: give the service a second try before it counts"))


def flaky_tests(top: Sequence[Any], seen: Sequence[tuple[float, str]], tries: Sequence[Any] | None, days: Sequence[str], since: float | None) -> Measure:
    """Flaky tests of the local suite; no value for the days before the ledger began."""
    counts = [DayValue(date=d, value=None if since is None or bounds(d)[1] <= since else float(sum(1 for at, _ in seen if day_of(at) == d))) for d in days]
    reruns = sum(d.causes.get("flaky", 0) for d in tries or [])
    return finish(Measure(key="flaky_tests", name="Flaky tests", unit="tests", target=0.0, window="14 days", value=None if since is None else float(len({t for _, t in seen})),
                          n=len(seen), days=counts,
                          gap="" if since is not None else "the ledger of the local suite has not begun yet",
                          note=f"{reruns} PR check{'' if reruns == 1 else 's'} red for a flaky test" if reruns else "",
                          cases=[Case(id=t.issue or t.test, title=t.test, at=_utc(t.last_at), value=float(t.count), unit="failures", note=f"highest load {t.max_load:.0f}") for t in top],
                          next_step="fix the first one; its issue has the load and the message"))


def faults_before(rows: Sequence[Mapping[str, Any]] | None, tries: Sequence[Any] | None, refused: Sequence[tuple[float, str]], days: Sequence[str], metadata: Callable[[Any], Any],
                  missing: Sequence[str] = ()) -> Measure:
    """The share of faults stopped before a build: red PR checks by a mistake of the change and refused local suites, against product bugs found on a version or on main."""
    m = Measure(key="faults_before_build", name="Faults found before a build", unit="%", better="higher", window="14 days", days=[DayValue(date=d) for d in days],
                next_step="add the check that would have found the last one")
    if rows is None or tries is None:
        return m.model_copy(update={"gap": "the issue tracker or the CI runs could not be read"})
    before = {d.day: d.causes.get("own", 0) for d in tries}
    blind = {d.day for d in tries if d.causes.get("unread")} | set(missing)  # causes not known yet: no share, not a low one
    judged = [d for d in days if d not in blind]
    for at, _ in refused:
        before[day_of(at)] = before.get(day_of(at), 0) + 1
    after: dict[str, int] = {}
    for row in rows:
        made, where = epoch(row.get("created_at")), _found_in(row, metadata)
        if made is not None and _product(row) and (where.startswith("main") or NUMBERED.fullmatch(where) or PLAIN.fullmatch(where)):
            after[day_of(made)] = after.get(day_of(made), 0) + 1
            if day_of(made) in days:
                m.cases.append(_issue(row, made, note=f"found on {where}"))
    totals = {d: before.get(d, 0) + after.get(d, 0) for d in days}
    m.days = [DayValue(date=d, value=round(100 * before.get(d, 0) / totals[d], 0) if d in judged and totals[d] else None, n=totals[d]) for d in days]
    caught, missed = sum(before.get(d, 0) for d in judged), sum(after.get(d, 0) for d in judged)
    m.value, m.n = (round(100 * caught / (caught + missed), 0) if caught + missed else None), caught + missed
    m.gap = "" if m.value is not None else "no fault recorded, or the causes are not read yet"
    m.note = f"{caught} before, {missed} after; faults a reviewer found are not recorded yet"
    return finish(m)


def runner_wait(saved: Mapping[str, Any] | None, days: Sequence[str], read_at: float | None, now: float) -> Measure:
    """Waiting for a Mac runner and how busy each host is, from the last `sm status --metrics`, read at READ_AT: the value
    belongs to that day, and older than a day it says nothing about now."""
    m = Measure(key="runner_wait", name="Waiting for a Mac runner", unit="min", target=2.0, window="24 h", days=[DayValue(date=d) for d in days],
                next_step="offer more VMs, or move jobs that need no Mac")
    wait = (saved or {}).get("runner_wait") or {}
    day = wait.get("day") or {}
    if saved is not None and (read_at is None or not -60 <= now - read_at <= DAY):
        when = "at an unknown time" if read_at is None else f"on {datetime.fromtimestamp(read_at, BERLIN):%d %b %H:%M}"
        return m.model_copy(update={"gap": f"last read {when}: run sm status --metrics"})
    if day.get("median") is None or read_at is None:
        return m.model_copy(update={"gap": "no self-hosted job in 24 h, or the runners were not read"})
    m.target = float(wait.get("target") or 2.0)
    m.value, m.slowest_tenth, m.n = round(float(day["median"]), 1), None if day.get("p90") is None else round(float(day["p90"]), 1), int(day.get("n") or 0)
    use = next((g.get("window_24h") or [] for g in (saved or {}).get("goals") or [] if g.get("key") == "g3"), [])
    m.cases = [Case(id=str(u.get("host")), value=u.get("utilization"), unit="%", note="percent of the offered VM time in a job, 24 h") for u in use if u.get("utilization") is not None]
    m.days = [DayValue(date=d, value=m.value, n=m.n) if d == day_of(read_at) else DayValue(date=d) for d in days]  # the others come from the kept answers
    old = f"read at {datetime.fromtimestamp(read_at, BERLIN):%H:%M}" if now - read_at > 3600 else ""
    m.note = "; ".join(part for part in ("busy: " + ", ".join(f"{c.id} {c.value:.0f} %" for c in m.cases) if m.cases else "", old) if part)
    return finish(m)


def channels(found: Sequence[Version] | None, now: float) -> list[Channel]:
    """What each channel offers now; a withdrawn version is on none. FOUND None: GitHub did not list the releases."""
    if found is None:
        return [Channel(name=name, note="could not be read") for name in ("Dev", "Beta", "Stable")]
    # Beta offers the newest plain number that was a candidate: after its promotion the same files stay there until the next one comes
    pools = {"build": [v for v in found if v.from_main and not v.withdrawn], "release": releases(found),
             "candidate": [v for v in found if not v.from_main and v.kind != "build" and not v.withdrawn]}

    def of(name: str, kind: str, note: str) -> Channel:
        v = next(iter(pools[kind]), None)
        if v is None:
            return Channel(name=name, note=note)
        since = v.released if kind == "release" else v.published
        if kind == "candidate" and v.kind == "release":
            return Channel(name=name, version=v.version, published_at=_utc(v.published), age_hours=round((now - v.published) / 3600, 1), url=v.url, note="promoted: Stable has the same files")
        if since is None:
            return Channel(name=name, version=v.version, url=v.url, note="when it was promoted is not known")
        return Channel(name=name, version=v.version, published_at=_utc(since), age_hours=round((now - since) / 3600, 1), url=v.url)

    return [of("Dev", "build", "no build yet"), of("Beta", "candidate", "no release candidate under a plain number yet"), of("Stable", "release", "no release yet")]


def _utc(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
