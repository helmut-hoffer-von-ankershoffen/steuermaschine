"""`sm status --metrics`: is development accelerating? Historical metrics with values, 7-day references and targets.

1. Stable Core release PR open to GitHub publication, median for matching PRs among the last 10 stable releases.
   The reference uses all matched stable publications in the last 7 days.
1b. Core PR merge to the next stable release published on GitHub, median of the merges of the last 24 hours.
2. pull request open to merge, median of the merges of the last 24 hours.
3. green to merged: the CI aggregate check's completion to `mergedAt`, median of the last 24 hours.
4. CI runs per merged pull request: the CI workflow's check suites on the merged head, mean of the last 24 hours.
5. merged pull requests per 24 hours.
5b. GitHub publications of stable Core releases and RCs per working hour (rolling hour of working time, 07:00-23:00
   Europe/Berlin; the 24-hour count stays as `per_day`).
5c. Core PR runs green at the first try, percent of the last 24 hours' UTC day, with the causes of the others
   (flakes_lib/first_try.py); beside it the most frequent flaky tests of the local suite.
6. G1 of the newest RC, from its recorded request through all its publication stages.

Built only from what sm reads already: one search of the pull requests merged in 7 days (the same search `--stats`
runs, with the check completion times and check suites added to its document) and the published releases of
`--activity` (cached and shared with it). The answer is kept for status_metrics_cache_seconds. This module is pure: the
reads are in `status.py`.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from steuermaschine.models import Model

from ..flakes_lib.first_try import FirstTryDay, headline
from ..flakes_lib.ledger import FlakyTest
from ..measure_lib.model import BUILDS_PER_HOUR
from ..release_lib import stage
from ..release_lib.rc import RcView
from . import activity, goals, prstats
from .goals import Goal, RunnerWait

DAY, WEEK = 86400, 7 * 86400
LAST_RELEASES = 10
CI_WORKFLOW = "CI"
FLAT = 0.05  # a change below 5 % is "flat"
OUTSIDE_STABLE_CLOCK = ["request (ticket creation) to the release PR", "PyPI upload", "TestFlight upload"]

# targets (the owner's, 13 Dec 2026; RC rate per working hour 23 Dec 2026): minutes, minutes, minutes, runs, per day, per working hour
TARGETS = {"rc_g1": goals.G1_TARGET, "lead": 20.0, "open_to_merge": 15.0, "green_to_merged": 2.0, "ci_runs": 1.3, "release_lead": 60.0, "merged_per_day": 30.0,
           "rcs_per_hour": BUILDS_PER_HOUR, "first_try": 90.0}

CONTEXTS = """commits(last: 1) { nodes { commit { oid checkSuites(first: 30) { nodes { workflowRun { workflow { name } } } }
  statusCheckRollup { contexts(first: 100) { nodes { __typename ... on CheckRun { name conclusion completedAt } } } } } } }"""
DOC = (f"query($q: String!, $after: String) {{ search(query: $q, type: ISSUE, first: {prstats.PAGE}, after: $after) {{ pageInfo {{ hasNextPage endCursor }} "
       f"nodes {{ ... on PullRequest {{ number title createdAt mergedAt repository {{ nameWithOwner }} {CONTEXTS} }} }} }} }}")


class Stage(Model):
    name: str
    minutes: float | None = None  # median over the measured releases


class Metric(Model):
    key: str
    label: str  # 1 ... 5, and 5b
    title: str
    unit: str  # min | runs | per day | per working hour
    better: str  # lower | higher
    value: float | None = None  # None: not computable (n == 0)
    week: float | None = None  # the same over 7 days (metric 1: the releases published in 7 days); the reference of the trend
    target: float
    n: int = 0  # samples behind value
    met: bool | None = None
    trend: str = "unknown"  # better | worse | flat | unknown: value against week
    stages: list[Stage] = []
    not_measured: list[str] = []
    note: str = ""
    per_day: float | None = None  # second figure of metric 5b: the count of the last 24 h

    def line(self) -> str:
        shown = "-" if self.value is None else f"{self.value:.1f}"
        week = "-" if self.week is None else f"{self.week:.1f}"
        sign = "<=" if self.better == "lower" else ">="
        mark = {True: "MET", False: "not met", None: "?"}[self.met]
        return f"{self.title}: {shown} {self.unit} (n={self.n})  7d {week}  trend {self.trend}  target {sign} {self.target:g}  {mark}" + ("" if self.per_day is None else f"  (24 h: {self.per_day:g})")


class Lead(Model):
    tag: str
    pr: int
    published_at: str
    total_minutes: float | None = None
    stages: list[Stage] = []


class Metrics(Model):
    due: str = f"due {goals.DUE} Europe/Berlin"
    goals: list[Goal] = []  # G1 and G2, G3: the objectives, with their samples
    metrics: list[Metric] = []
    releases: list[Lead] = []  # the releases behind metric 1, newest first
    runner_wait: RunnerWait | None = None  # job wait for a runner, next to G3
    first_try: list[FirstTryDay] = []  # Core PR runs green at the first try, per UTC day, newest first
    flaky: list[FlakyTest] = []  # the most frequent flaky tests of the local suite, 14 days
    rc: RcView | None = None  # the release candidates: the newest with its stages and G1, or what is missing for the first
    read_at: str = ""
    merged_7d: int = 0
    unknown: list[str] = []

    def render(self) -> list[str]:
        out = [f"GOALS  {self.due}"]
        for g in self.goals:
            out.append(g.line())
            if g.key == "g3":
                out.append(g.raw_line())
            out += [f"     {n}" for n in g.notes]
            for s in g.samples:
                if g.key == "g3":
                    out.append(f"     {'-' if s.value is None else f'{s.value:.0f}':>6} %    {s.start[:16] or '-':<16} -> {s.end[:16] or '-':<16}  {s.id}  ({s.note})")
                    continue
                out.append(f"     {'-' if s.minutes is None else f'{s.minutes:.1f}':>7} min  {s.start[:16] or '-':<16} -> {s.end[:16] or '-':<16}  {s.id}" + (f"  ({s.note})" if s.note else ""))
                if g.key == "g1":
                    took = goals.minutes_between(s.start, s.accepted)
                    out.append(f"     {'-' if took is None else f'{took:.1f}':>7} min  {s.start[:16] or '-':<16} -> {s.accepted[:16] or '-':<16}  {s.id}  (upload accepted)")
            if g.key == "g3":
                for u in g.window_24h:
                    pct = "-" if u.utilization is None else f"{u.utilization:.0f}"
                    raw = "-" if u.utilization_raw is None else f"{u.utilization_raw:.0f}"
                    out.append(f"     {u.host:<10} 24 h: {pct}% of {u.offered_minutes:.0f} VM-min offered (raw {raw}% of {u.raw_minutes:.0f} all slots; {u.up_minutes:.0f} up), "
                               f"idle {u.idle_core_minutes:.0f} core-min")
        if self.runner_wait is not None:
            out.append(self.runner_wait.line())
        out.append("METRICS")
        for m in self.metrics:
            out.append(f"{m.label}. {m.line()}")
            if m.stages:
                out.append("     stages (median min): " + ", ".join(f"{s.name} {'-' if s.minutes is None else f'{s.minutes:.1f}'}" for s in m.stages))
            if m.not_measured:
                out.append("     outside this clock: " + "; ".join(m.not_measured))
            if m.note:
                out.append(f"     {m.note}")
        out += [f"     {day.line()}" for day in self.first_try]
        out += [f"FLAKY  {test.line()}" for test in self.flaky]
        out += self.rc.render() if self.rc is not None else []
        return out + [f"UNKNOWN  {u}" for u in self.unknown]


def rc_metric(view: RcView) -> Metric:
    """The RC view as one metric row, so every reader of `metrics` (the hz plugin's Acceleration tile) shows it."""
    newest = view.newest
    stages = [Stage(name=s.name, minutes=round(m, 1) if (m := goals.minutes_between(newest.start, s.at)) is not None else None)
              for s in newest.stages] if newest else []
    value = newest.minutes if newest else None
    return make("rc_g1", "build: request to published (G1, newest build)", "min", "lower", value, None, 1 if value is not None else 0,
                stages=stages, note=view.headline())


def first_try_metric(days: list[FirstTryDay], flaky: list[FlakyTest]) -> Metric:
    """The first-try rate as one metric row, so every reader of `metrics` (the hz plugin's Acceleration tile) shows it with its causes."""
    def rate(rows: list[FirstTryDay]) -> float | None:
        runs = sum(d.runs for d in rows)
        return 100 * sum(d.green for d in rows) / runs if runs else None

    note = headline(days) + (f". Flaky here: {'; '.join(t.line() for t in flaky[:3])}" if flaky else "")
    return make("first_try", "PR checks green at the first try (newest day)", "%", "higher", rate(days[:1]), rate(days), days[0].runs if days else 0, note=note)


def minutes(seconds: float | None) -> float | None:
    return None if seconds is None else seconds / 60


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def head(node: dict[str, Any]) -> dict[str, Any]:
    return (((node.get("commits") or {}).get("nodes") or [{}])[0] or {}).get("commit") or {}


def green_at(node: dict[str, Any], gate: str) -> float | None:
    """When the head's CI aggregate check completed successfully (the latest, when the name occurs twice)."""
    rollup = ((head(node).get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or []
    stamps = [prstats.epoch(str(c.get("completedAt") or "")) for c in rollup
              if c.get("__typename") == "CheckRun" and c.get("name") == gate and str(c.get("conclusion") or "").upper() == "SUCCESS"]
    return max((s for s in stamps if s is not None), default=None)


def ci_runs(node: dict[str, Any]) -> int | None:
    """The CI workflow's check suites on the merged head: one per run, a rerun that opens a new suite counts again. None: no CI suite seen."""
    suites = (head(node).get("checkSuites") or {}).get("nodes") or []
    count = sum(1 for s in suites if (((s or {}).get("workflowRun") or {}).get("workflow") or {}).get("name") == CI_WORKFLOW)
    return count or None


def trend(value: float | None, week: float | None, better: str) -> str:
    if value is None or week is None or week == 0:
        return "unknown"
    change = (value - week) / week
    if abs(change) <= FLAT:
        return "flat"
    return "better" if (change < 0) == (better == "lower") else "worse"


WORK_OPEN, WORK_CLOSE, WORK_HOURS = 7, 23, 16  # the working day, Europe/Berlin


def working_start(now: float, seconds: float = 3600) -> float:
    """The instant SECONDS of working time (07:00-23:00 Berlin) before NOW: the start of the rolling working hour."""
    t, need = now, float(seconds)
    while need > 0:
        dt = datetime.fromtimestamp(t, goals.BERLIN)
        opens = dt.replace(hour=WORK_OPEN, minute=0, second=0, microsecond=0)
        closes = dt.replace(hour=WORK_CLOSE, minute=0, second=0, microsecond=0)
        if dt > closes:
            t = closes.timestamp()
        elif dt <= opens:
            t = (closes - timedelta(days=1)).timestamp()
        else:
            step = min(need, (dt - opens).total_seconds())
            t, need = t - step, need - step
    return t


def met(value: float | None, target: float, better: str) -> bool | None:
    return None if value is None else (value <= target if better == "lower" else value >= target)


LABELS = {"rc_g1": "6", "lead": "1", "release_lead": "1b", "open_to_merge": "2", "green_to_merged": "3", "ci_runs": "4", "merged_per_day": "5", "rcs_per_hour": "5b", "first_try": "5c"}


def make(key: str, title: str, unit: str, better: str, value: float | None, week: float | None, n: int, **more: Any) -> Metric:
    target = TARGETS[key]
    return Metric(key=key, label=LABELS[key], title=title, unit=unit, better=better, value=value, week=week, target=target, n=n, met=met(value, target, better),
                  trend=trend(value, week, better), **more)


def version_of(tag: str) -> str:
    return tag.removeprefix("v")


def release_pr(nodes: list[dict[str, Any]], tag: str) -> dict[str, Any] | None:
    """The merged release pull request of TAG: its title names the version (`chore(release): v0.9.89`)."""
    pattern = re.compile(rf"release.*(?<![\w.-])v?{re.escape(version_of(tag))}(?![\w.+-])", re.IGNORECASE)
    return next((n for n in nodes if pattern.search(str(n.get("title") or ""))), None)


def leads(core: list[dict[str, Any]], releases: list[activity.Release], gate: str) -> list[Lead]:
    """The supplied Core releases with a merged release pull request in the nodes, in publication order."""
    found: list[Lead] = []
    for rel in releases:
        node = release_pr(core, rel.tag)
        published = prstats.epoch(rel.published_at)
        opened, merged = (prstats.epoch(str(node.get(k) or "")) for k in ("createdAt", "mergedAt")) if node else (None, None)
        if node is None or published is None or opened is None or merged is None:
            continue
        ok = green_at(node, gate)
        stages = [Stage(name="CI", minutes=minutes(ok - opened) if ok is not None else None),
                  Stage(name="wait for merge", minutes=minutes(merged - ok) if ok is not None else None),
                  Stage(name="merge to published", minutes=minutes(published - merged))]
        found.append(Lead(tag=rel.tag, pr=int(node["number"]), published_at=rel.published_at, total_minutes=minutes(published - opened), stages=stages))
    return found


def no_testflight(version: str) -> str:
    return ""


def build(nodes: list[dict[str, Any]], releases: list[activity.Release], core_repo: str, now: float, unknown: list[str] | None = None, *, gate: str,
          plugins_repo: str = "", runners: dict[str, Any] | None = None, cores: int = 4, store: dict[str, dict[str, dict[str, Any]]] | None = None,
          pypi: Callable[[str, str], str] = goals.pypi_upload, testflight: Callable[[str], str] = no_testflight, rc: RcView | None = None,
          accepted: Callable[[str], str] | None = None, started: Callable[[str, str], str] | None = None,
          first_try: list[FirstTryDay] | None = None, flaky: list[FlakyTest] | None = None) -> Metrics:
    """NODES: pull requests merged in the last 7 days (this module's search document); RELEASES: published
    releases of every repository (the core repository's are used); CORE_REPO, PLUGINS_REPO: OWNER/NAME; GATE: the name of the CI aggregate
    check; RUNNERS: the `sm status --runners` answer as data (None: unread); STORE: the kept goal samples (changed in place);
    PYPI(name, version) and TESTFLIGHT(version) give an upload time or ""; RC: the RC view (None: not read)."""
    merged = [(n, at, began) for n in nodes
              if (at := prstats.epoch(str(n.get("mergedAt") or ""))) is not None and now - WEEK <= at <= now
              and (began := prstats.epoch(str(n.get("createdAt") or ""))) is not None]
    day = [m for m in merged if m[1] >= now - DAY]

    def spans(rows: list[tuple[dict[str, Any], float, float]]) -> list[float]:
        return [(at - began) / 60 for _, at, began in rows]

    def waits(rows: list[tuple[dict[str, Any], float, float]]) -> list[float]:
        return [(at - g) / 60 for n, at, _ in rows if (g := green_at(n, gate)) is not None and g <= at]

    def runs(rows: list[tuple[dict[str, Any], float, float]]) -> list[float]:
        return [float(r) for n, _, _ in rows if (r := ci_runs(n)) is not None]

    def mean(values: list[float]) -> float | None:
        return statistics.fmean(values) if values else None

    def released(rows: list[tuple[dict[str, Any], float, float]]) -> list[float]:
        times = sorted(at for _, at in stable)
        return [(next(t for t in times if t >= at) - at) / 60 for n, at, _ in rows if str((n.get("repository") or {}).get("nameWithOwner") or "").lower() == core_repo.lower()
                and any(t >= at for t in times)]

    core = [n for n in nodes if str((n.get("repository") or {}).get("nameWithOwner") or "").lower() == core_repo.lower()]
    published = [(r, at) for r in releases if r.repo.lower() == core_repo.lower()
                 and (at := prstats.epoch(r.published_at)) is not None and at <= now]
    # by the stage, never by the number: a candidate may carry X.Y.Z, and it counts as stable from its promotion on
    stable = sorted(((r, at) for r, _ in published if r.kind == stage.RELEASE and (at := prstats.epoch(r.released_at)) is not None),
                    key=lambda found: found[1], reverse=True)
    mine = [r for r, _ in stable]
    cut = [(r, at) for r, at in published if r.kind in (stage.RELEASE, stage.CANDIDATE)]
    found = leads(core, mine[:LAST_RELEASES], gate)
    totals = [lead.total_minutes for lead in found if lead.total_minutes is not None]
    stable_week = [r for r, at in stable if at >= now - WEEK]
    recent = [lead.total_minutes for lead in leads(core, stable_week, gate) if lead.total_minutes is not None]
    stage_names = [s.name for s in found[0].stages] if found else []
    stages = [Stage(name=name, minutes=median([s.minutes for lead in found for s in lead.stages if s.name == name and s.minutes is not None])) for name in stage_names]
    note = (f"{len(found)} of the last {min(len(mine), LAST_RELEASES)} stable releases have a matched PR; "
            f"7-day reference: {len(recent)} of {len(stable_week)} stable releases have a matched PR"
            if mine else "no published stable Core release in the answer")
    published_day = sum(1 for _, at in cut if at >= now - DAY)
    published_week = sum(1 for _, at in cut if at >= now - WEEK)
    hour_start = working_start(now)
    published_hour = sum(1 for _, at in cut if at >= hour_start)
    out = [make("lead", "stable Core release PR open to GitHub publication (last 10 median)", "min", "lower", median(totals), median(recent), len(totals),
                stages=stages, not_measured=OUTSIDE_STABLE_CLOCK, note=note),
           make("release_lead", "merge to stable release (24 h median)", "min", "lower", median(released(day)), median(released(merged)), len(released(day)),
                note="a Core pull request's merge to the next stable GitHub publication; merges still waiting for a stable release are left out"),
           make("open_to_merge", "PR open to merge (24 h median)", "min", "lower", median(spans(day)), median(spans(merged)), len(day)),
           make("green_to_merged", "green to merged (24 h median)", "min", "lower", median(waits(day)), median(waits(merged)), len(waits(day))),
           make("ci_runs", "CI runs per merged PR (24 h mean)", "runs", "lower", mean(runs(day)), mean(runs(merged)), len(runs(day)),
                note="counts the CI check suites of the merged head; a rerun inside one suite is not visible to the GraphQL read, so this is a lower bound"),
           make("merged_per_day", "merged PRs per 24 h", "per day", "higher", float(len(day)), len(merged) / 7, len(day)),
           make("rcs_per_hour", "stable Core releases and builds published on GitHub per working hour (rolling)", "per working hour", "higher",
                float(published_hour), published_week / (7 * WORK_HOURS), published_hour, per_day=float(published_day),
                note="counts Core's stable versions X.Y.Z and builds X.Y.ZrcN by GitHub publication time in the last 60 minutes of working time "
                     "(07:00-23:00 Europe/Berlin); 7d is the week's count over its 112 working hours; per_day is the count of the last 24 h"),
           *([first_try_metric(first_try, flaky or [])] if first_try else []),
           *([rc_metric(rc)] if rc is not None else [])]
    store = store if store is not None else {"g1": {}, "g2": {}}
    plugins = [n for n in nodes if plugins_repo and str((n.get("repository") or {}).get("nameWithOwner") or "").lower() == plugins_repo.lower()]
    header = [goals.g1(core, [r for r, _ in cut], store.setdefault("g1", {}), pypi, testflight, release_pr, LAST_RELEASES, now, accepted, started, rc),
              goals.g2(plugins, store.setdefault("g2", {}), pypi, now),
              goals.g3(runners, now, cores, store.setdefault("g3", {}))]
    return Metrics(goals=header, metrics=out, releases=found, read_at=activity.utc(now), merged_7d=len(merged), unknown=unknown or [], rc=rc, first_try=first_try or [], flaky=flaky or [],
                   runner_wait=goals.runner_wait(runners, now))
