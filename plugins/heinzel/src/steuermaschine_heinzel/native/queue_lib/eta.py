"""The merge queue's expected time until each queued PR, and all of them, are merged, plus its stats. Read-only.

An estimate from measured history only, never a promise, and from local files only (no GitHub call):
- the queue's log (`queue.log`): when each PR merged, so merges per 24 h and 7 days, the merge cadence (the median
  gap between two merges of one repository, gaps over three hours left out as idle) and the median time from queued
  to merged;
- the runner jobs cache `sm status --runners` keeps (`status-runner-jobs.json`): the median duration of a PR run's
  macOS lane and of main's macOS lane over 7 days, and how many CI runs the self-hosted runners took at once.

The serial merge rule: each merge diverges every other queued PR of that repository, so the next one is updated and
tested again, and it merges only once main is green again. One merge cycle per PR is, per lane (repository), the
lane's own measured time from first "checks pending" to armed plus armed to merged (queue log, at least 5 merged PRs);
with fewer samples the macOS CI model (the PR's CI and main's CI one after the other, or the longer of the two when the
runners take two runs at once), else a default. The merge cadence is shown but is not a floor: gaps between merges
are mostly an empty queue. Repositories merge independently of each other. Display only: nothing here decides
arming or merging. While a blocker holds
(merge freeze, queue hold, red main, a queue-level wait) the estimate counts from the moment it clears.
"""

from __future__ import annotations

import re
import statistics
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field
from steuermaschine.models import Model

DAY = 86400
WEEK = 7 * DAY
IDLE_GAP = 3 * 3600
"""A gap between two merges longer than this is an empty queue, not the cadence."""
LOG_TAIL_BYTES = 8 * 1024 * 1024
MERGED = re.compile(r"^(?P<at>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (?P<key>.+?): merged\b")
EVENT = re.compile(
    r"^(?P<at>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (?P<key>\S+(?: #\d+)?): "
    r"(?P<what>not ready: checks pending|auto-merge armed|merged\b|behind main|needs work)"
)
MIN_SAMPLES = 5
"""Merged PRs of a lane needed before its own timings replace the model."""
DEFAULT_CYCLE_MINUTES = 15.0
"""A lane with too few samples and no CI model: a plain default, said so in the text."""
CI_LABELS = ("heinzel-mac", "heinzel-mac-release", "heinzel-mac-ci", "mini-pro", "mini", "air")
"""Self-hosted labels; a job on one of them counts for the runner capacity."""


class EtaItem(Model):
    key: str
    repo: str = ""
    position: int = Field(description="Place in its repository's serial lane, 1 = merges next.")
    minutes: float = Field(description="Expected minutes from now (or from when the blockers clear) until it merges.")
    at: str = Field(default="", description="The expected merge time, ISO 8601 UTC; empty while a blocker holds.")
    how: str = Field(default="", description="One short clause: how this lane's minutes per PR were derived.")


class QueueEta(Model):
    """An estimate, based on 7 days of history; `basis` says what it is based on."""

    estimate: bool = True
    basis: str = ""
    window_days: int = 7
    pr_ci_minutes: float | None = Field(default=None, description="Median duration of a PR run's macOS lane (created to last job done).")
    pr_ci_runs: int = 0
    main_ci_minutes: float | None = Field(default=None, description="Median duration of main's macOS lane.")
    main_ci_runs: int = 0
    merge_cadence_minutes: float | None = Field(default=None, description="Median gap between two merges of one repository, idle gaps left out.")
    cadence_gaps: int = 0
    parallel_runs: int | None = Field(default=None, description="CI runs the self-hosted runners took at once (most jobs at once / jobs per run).")
    cycle_minutes: float | None = Field(default=None, description="Minutes per merge in one repository's serial lane.")
    total_minutes: float | None = Field(default=None, description="Minutes until every queued PR is merged; None without history.")
    done_at: str = Field(default="", description="When the whole queue is expected to be merged, ISO 8601 UTC; empty while a blocker holds.")
    after_blockers: bool = Field(default=False, description="A blocker holds: the minutes count from when it clears.")
    items: list[EtaItem] = Field(default=[])


class QueueStats(Model):
    queued: int = 0
    needs_work: int = 0
    merged_24h: int = 0
    merged_7d: int = 0
    queued_to_merged_median_minutes: float | None = None
    blockers: list[str] = Field(default=[])


# ----------------------------------------------------------------------------- reading
def merges(lines: Iterable[str]) -> list[tuple[float, str]]:
    """(epoch, key) of each `KEY: merged` line of the queue log; its times are local."""
    found = []
    for line in lines:
        if match := MERGED.match(line):
            try:
                found.append((time.mktime(time.strptime(match["at"], "%Y-%m-%d %H:%M:%S")), match["key"]))
            except ValueError:
                continue
    return found


def lane_of(key: str) -> str:
    """The lane (repository) a queue log key belongs to: `sm #217` is `sm`, a bare Core number is `` (Core)."""
    return key.split(" #")[0] if " #" in key else ""


def lane_samples(lines: Iterable[str], now: float) -> dict[str, list[tuple[float | None, float]]]:
    """Per lane, one (minutes first "checks pending" to armed or None, minutes armed to merged) per PR merged in the last
    7 days, from the queue log. A "behind main" or "needs work" line starts that PR's count again."""
    pending: dict[str, float] = {}
    armed: dict[str, float] = {}
    found: dict[str, list[tuple[float | None, float]]] = {}
    for line in lines:
        match = EVENT.match(line)
        if not match:
            continue
        try:
            at = time.mktime(time.strptime(match["at"], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        key, what = match["key"], match["what"]
        if what.startswith("not ready"):
            pending.setdefault(key, at)
        elif what.startswith("auto-merge"):
            armed[key] = at
        elif what.startswith("merged"):
            start, arm = pending.pop(key, None), armed.pop(key, None)
            if arm is not None and now - WEEK <= at <= now and 0 < at - arm <= IDLE_GAP:
                wait = (arm - start) / 60 if start is not None and 0 <= arm - start <= IDLE_GAP else None
                found.setdefault(lane_of(key), []).append((wait, (at - arm) / 60))
        else:
            pending.pop(key, None)
            armed.pop(key, None)
    return found


def lane_cycle(samples: list[tuple[float | None, float]]) -> tuple[float, str] | None:
    """The lane's minutes per PR and the clause saying how, or None below MIN_SAMPLES merged PRs."""
    if len(samples) < MIN_SAMPLES:
        return None
    arm = _median([w for w, _ in samples if w is not None]) or 0.0
    merge = _median([m for _, m in samples]) or 0.0
    return round(arm + merge, 1), f"own last {len(samples)} PRs: {duration(arm)} to armed + {duration(merge)} to merged"


def log_lines(path: Path) -> list[str]:
    """The tail of the queue log, or nothing."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - LOG_TAIL_BYTES))
            return handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def _epoch(text: object) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _ran(job: dict[str, Any]) -> bool:
    return job.get("status") == "completed" and job.get("conclusion") not in {"skipped", "cancelled", None} and bool(job.get("runner_name"))


def lanes(runs: Iterable[dict[str, Any]], now: float) -> tuple[list[float], list[float], list[int], list[tuple[float, float]]]:
    """From the runner jobs cache: macOS lane minutes of PR runs and of main runs, jobs per run, and every self-hosted
    job's (start, end), all of the last 7 days."""
    pr: list[float] = []
    main: list[float] = []
    per_run: list[int] = []
    spans: list[tuple[float, float]] = []
    for entry in runs:
        run, jobs = entry.get("run") or {}, [j for j in entry.get("jobs") or [] if _ran(j)]
        created = _epoch(run.get("created_at"))
        if created is None or created < now - WEEK or not jobs:
            continue
        own = [j for j in jobs if any(label in CI_LABELS for label in j.get("labels") or [])]
        for job in own:
            start, end = _epoch(job.get("started_at")), _epoch(job.get("completed_at"))
            if start is not None and end is not None and end > start:
                spans.append((start, end))
        if not entry.get("done") or run.get("status") != "completed":
            continue
        ends = [e for e in (_epoch(j.get("completed_at")) for j in jobs) if e is not None]
        if not ends or max(ends) <= created:
            continue
        minutes = (max(ends) - created) / 60
        (main if run.get("head_branch") == "main" else pr).append(minutes)
        if own:
            per_run.append(len(own))
    return pr, main, per_run, spans


def most_at_once(spans: list[tuple[float, float]]) -> int:
    edges = sorted([(s, 1) for s, _ in spans] + [(e, -1) for _, e in spans])
    best = now = 0
    for _, step in edges:
        now += step
        best = max(best, now)
    return best


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------------------- the estimate
def estimate(
    items: list[dict[str, Any]],
    merged: list[tuple[float, str]],
    runs: Iterable[dict[str, Any]],
    blockers: list[str],
    now: float,
    cycles: dict[str, list[tuple[float | None, float]]] | None = None,
) -> tuple[QueueEta, QueueStats]:
    """The ETA and the stats from the queue's items, its merge log, the runner jobs cache and the blockers now."""
    repo_of = {str(i.get("key")): str(i.get("repo") or "") for i in items}
    week = sorted((t, k) for t, k in merged if now - WEEK <= t <= now)
    waited = []
    for at, key in week:
        added = [float(i["added"]) for i in items if str(i.get("key")) == key and isinstance(i.get("added"), int | float) and i["added"] <= at]
        if added:
            waited.append((at - max(added)) / 60)
    gaps: list[float] = []
    last: dict[str, float] = {}
    for at, key in week:
        repo = repo_of.get(key, "")
        if repo in last and 0 < at - last[repo] <= IDLE_GAP:
            gaps.append((at - last[repo]) / 60)
        last[repo] = at
    rows = list({(str(i.get("repo") or ""), str(i.get("pr") or i.get("key"))): i for i in items}.values())  # one row per PR
    queued = [i for i in rows if i.get("status") == "queued"]
    stats = QueueStats(
        queued=len(queued),
        needs_work=sum(i.get("status") == "needs work" for i in rows),
        merged_24h=sum(t >= now - DAY for t, _ in week),
        merged_7d=len(week),
        queued_to_merged_median_minutes=_median(waited),
        blockers=list(blockers),
    )
    pr, main, per_run, spans = lanes(runs, now)
    pr_ci, main_ci, cadence = _median(pr), _median(main), _median(gaps)
    parallel = max(1, most_at_once(spans) // max(1, round(statistics.median(per_run)))) if spans and per_run else None
    modeled = None
    if pr_ci is not None:
        both = main_ci or 0.0
        modeled = max(pr_ci, both) if (parallel or 1) >= 2 else pr_ci + both  # two runs at once
    cycles = cycles or {}
    held = bool(blockers)
    eta = QueueEta(
        pr_ci_minutes=pr_ci,
        pr_ci_runs=len(pr),
        main_ci_minutes=main_ci,
        main_ci_runs=len(main),
        merge_cadence_minutes=cadence,
        cadence_gaps=len(gaps),
        parallel_runs=parallel,
        after_blockers=held,
        basis=basis(pr_ci, len(pr), main_ci, len(main), cadence, len(gaps), parallel),
    )
    if not queued:
        eta.total_minutes = 0.0
        return eta, stats
    per_lane: dict[str, tuple[float, str]] = {}
    places: dict[str, int] = {}
    for item in queued:
        repo, lane = str(item.get("repo") or ""), lane_of(str(item["key"]))
        if lane not in per_lane:
            per_lane[lane] = lane_cycle(cycles.get(lane, [])) or (
                (modeled, f"{duration(modeled)} macOS CI model, too few samples of its own")
                if modeled is not None
                else (DEFAULT_CYCLE_MINUTES, f"default {duration(DEFAULT_CYCLE_MINUTES)}, too few samples")
            )
        minutes_per, how = per_lane[lane]
        places[repo] = places.get(repo, 0) + 1
        minutes = round(places[repo] * minutes_per, 1)
        eta.items.append(EtaItem(key=str(item["key"]), repo=repo, position=places[repo], minutes=minutes, how=how, at="" if held else _iso(now + minutes * 60)))
    eta.cycle_minutes = max(m for m, _ in per_lane.values())
    eta.total_minutes = max(item.minutes for item in eta.items)
    eta.done_at = "" if held else _iso(now + eta.total_minutes * 60)
    return eta, stats


def basis(pr_ci: float | None, pr_runs: int, main_ci: float | None, main_runs: int, cadence: float | None, gaps: int, parallel: int | None) -> str:
    parts = []
    if pr_ci is not None:
        parts.append(f"PR CI macOS lane median {duration(pr_ci)} over {pr_runs} runs")
    if main_ci is not None:
        parts.append(f"main CI macOS lane median {duration(main_ci)} over {main_runs} runs")
    if cadence is not None:
        parts.append(f"merge cadence median {duration(cadence)} over {gaps} gaps, not used for the lane's minutes")
    if parallel is not None:
        parts.append(f"{parallel} CI run{'s' if parallel != 1 else ''} at once on the self-hosted runners")
    if not parts:
        return "no CI runs or merges of the last 7 days in the local files: the default per PR applies"
    return "estimate from the last 7 days: " + "; ".join(parts) + "; minutes per PR from each lane's own pending-to-merged times"


def duration(minutes: float | None) -> str:
    if minutes is None:
        return "-"
    whole = round(minutes)
    return f"{whole}m" if whole < 60 else f"{whole // 60}h{whole % 60:02d}m"


def local(iso: str) -> str:
    stamp = _epoch(iso)
    return "" if stamp is None else datetime.fromtimestamp(stamp).astimezone().strftime("%H:%M")


def render(eta: QueueEta, stats: QueueStats) -> list[str]:
    """The text lines: the whole queue, each PR, what it is based on, and the stats."""
    when = " from when the blockers clear" if eta.after_blockers else (f" (about {local(eta.done_at)})" if eta.done_at else "")
    if eta.total_minutes is None:
        head = f"eta (estimate): none for {stats.queued} queued; {eta.basis}"
    else:
        head = f"eta (estimate): all {stats.queued} queued merged in ~{duration(eta.total_minutes)}{when}"
    out = [head]
    out += [
        f"eta {i.key}: #{i.position} in its lane, ~{duration(i.minutes)}" + (f" (about {local(i.at)})" if i.at else "") + (f" [{i.how}]" if i.how else "")
        for i in eta.items
    ]
    if eta.total_minutes is not None:
        out.append(f"eta based on: {eta.basis}")
    median = duration(stats.queued_to_merged_median_minutes)
    out.append(
        f"stats: queued {stats.queued}, needs work {stats.needs_work}, merged 24h {stats.merged_24h}, 7d {stats.merged_7d}, queued to merged median {median}"
    )
    out.append("blockers: " + ("; ".join(stats.blockers) if stats.blockers else "none"))
    return out
