"""The two goals of `sm status --metrics`, with their samples (due 2026-12-15 15:30 Europe/Berlin).

G1  request to RC published: from the release pull request's opening (the ticket's creation time is not recorded for a
    release, so the request time is not measured yet) to the LATEST of the GitHub release, the PyPI upload and the
    TestFlight upload. An RC counts as signed for Mac and iOS only when all three happened: the published release is the
    signed Mac build, the iOS receipt says TestFlight has the build. Hard target 30 minutes, stretch 20.
G2  plugin merge to installable: a merged pull request of the plugins repository whose title names a plugin and its
    release (`fix(sm): ... (0.4.2)`) to the upload of that wheel on PyPI (`upload_time_iso_8601`). Target 10 minutes.

Samples are kept in a small state file (status-metrics-samples.json) so the history is longer than the 7-day search and
survives restarts; a sample that is not complete is read again next time. Pure except `pypi_upload` and `load`/`save`."""

from __future__ import annotations

import json
import re
import statistics
import urllib.request
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from steuermaschine.models import Model

from . import activity, prstats

DUE = "2026-12-15 15:30"
DUE_AT = "2026-12-15T15:30:00+01:00"  # Europe/Berlin
SHOWN = 10
KEPT = 60
G1_TARGET, G1_STRETCH, G2_TARGET, G2_STRETCH, G3_TARGET = 30.0, 20.0, 10.0, 5.0, 70.0
RANGES = ((7, "7d"), (30, "30d"), (90, "90d"))
BERLIN = ZoneInfo("Europe/Berlin")
WORK_FROM, WORK_TO = time(7), time(23)  # working hours, Europe/Berlin
RUNNER_NAME = re.compile(r"^ghr-(?P<host>.+)-\d+-(?P<day>\d{8})-(?P<clock>\d{6})$")  # the host's local (Berlin) clock
CORE_PACKAGE = "heinzel"
PLUGIN_TITLE = re.compile(r"^[a-z]+\(([a-z0-9-]+)\):.*\((\d+\.\d+\.\d+)\)\s*$")


class Sample(Model):
    id: str
    start: str = ""
    end: str = ""
    minutes: float | None = None  # G1, G2: elapsed minutes; G3: VM-minutes up in that hour
    value: float | None = None  # G3: utilization in percent
    complete: bool = False
    note: str = ""


class HostUse(Model):
    host: str  # a host name, or `total`
    up_minutes: float = 0.0  # VM-minutes up in the window (working hours only)
    job_minutes: float = 0.0  # VM-minutes in a job
    utilization: float | None = None  # job / up, 0..100 percent; None: no VM was up
    idle_core_minutes: float = 0.0


class Goal(Model):
    key: str  # g1 | g2
    label: str  # G1 | G2
    title: str
    unit: str = "min"
    target: float
    stretch: float | None = None
    latest: float | None = None  # the newest sample ("today's value")
    median5: float | None = None
    median10: float | None = None
    n: int = 0  # samples behind the medians
    met: bool | None = None  # median of the last 5 against the target; None: no sample
    stretch_met: bool | None = None
    due: str = DUE
    due_at: str = DUE_AT
    medians: dict[str, float | None] = {}  # median minutes of the complete samples that ended within 7, 30 and 90 days (as far as the kept history reaches)
    samples: list[Sample] = []  # the last 10, newest first
    notes: list[str] = []
    window_24h: list[HostUse] = []  # G3: per host, then `total`
    window_1h: list[HostUse] = []

    def line(self) -> str:
        def show(v: float | None) -> str:
            return "-" if v is None else f"{v:.1f}"

        mark = {True: "MET", False: "NOT MET", None: "NO DATA"}[self.met]
        if self.key == "g3":
            total, hour = (self.window_24h or [HostUse(host="total")])[-1], (self.window_1h or [HostUse(host="total")])[-1]
            return (f"{self.label} {self.title}: last 24 h {show(total.utilization)}%, last 1 h {show(hour.utilization)}%, hourly median of last 5 {show(self.median5)}%, "
                    f"of last 10 {show(self.median10)}%  idle {total.idle_core_minutes:.0f} core-min (24 h)  target >= {self.target:g}%  {mark}   due {self.due}")
        stretch = f" (stretch <= {self.stretch:g}: {'met' if self.stretch_met else 'not met'})" if self.stretch is not None and self.met is not None else ""
        return (f"{self.label} {self.title}: latest {show(self.latest)}, median of last 5 {show(self.median5)}, of last 10 {show(self.median10)} min "
                f"(n={self.n})  target <= {self.target:g}{stretch}  {mark}   due {self.due}")


def parse(stamp: str) -> float | None:
    return prstats.epoch(stamp)


def stamp(seconds: float) -> str:
    return activity.utc(seconds)


def pypi_upload(name: str, version: str) -> str:
    """The latest upload time of NAME VERSION on PyPI (UTC, ISO), "" when it is not there (yet) or PyPI did not answer."""
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=15) as reply:
            files = json.load(reply).get("urls") or []
        times = [str(f.get("upload_time_iso_8601") or "") for f in files]
        return max((t for t in times if t), default="").replace("+00:00", "Z")
    except (OSError, ValueError, AttributeError):
        return ""


def load(path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    try:
        data = json.loads(path.read_text())
        return {k: dict(data.get(k) or {}) for k in ("g1", "g2", "g3")}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"g1": {}, "g2": {}, "g3": {}}


def save(path: Path, store: dict[str, dict[str, dict[str, Any]]]) -> None:
    kept = {k: dict(sorted(v.items(), key=lambda kv: str(kv[1].get("order") or ""), reverse=True)[:KEPT]) for k, v in store.items()}
    activity._write(path, kept)


def minutes_between(start: str, end: str) -> float | None:
    a, b = parse(start), parse(end)
    return None if a is None or b is None or b < a else (b - a) / 60


def summarize(key: str, label: str, title: str, target: float, stretch: float | None, samples: list[Sample], notes: list[str], now: float = 0.0) -> Goal:
    """The goal over SAMPLES (newest first). Complete samples count; with none, the incomplete ones with a time stand in and the note says so."""
    counted = [s for s in samples if s.complete and s.minutes is not None]
    if not counted:
        counted = [s for s in samples if s.minutes is not None]
        if counted:
            notes = [*notes, "no sample is complete yet: the figures are of incomplete samples"]
    values = [s.minutes for s in counted if s.minutes is not None]
    m5 = statistics.median(values[:5]) if values else None
    m10 = statistics.median(values[:10]) if values else None
    medians = {name: statistics.median(v) if (v := [s.minutes for s in counted if s.minutes is not None and (e := parse(s.end)) is not None and e >= now - days * 86400]) else None
               for days, name in RANGES} if now else {}
    return Goal(key=key, label=label, title=title, target=target, stretch=stretch, latest=values[0] if values else None, median5=m5, median10=m10, n=len(values[:10]), medians=medians,
                met=None if m5 is None else m5 <= target, stretch_met=None if m5 is None or stretch is None else m5 <= stretch, samples=samples[:SHOWN], notes=notes)


def g1(core: list[dict[str, Any]], releases: list[activity.Release], store: dict[str, dict[str, Any]], pypi: Callable[[str, str], str],
       testflight: Callable[[str], str], find: Callable[[list[dict[str, Any]], str], dict[str, Any] | None], limit: int, now: float = 0.0) -> Goal:
    for rel in releases[:limit]:
        entry = store.setdefault(rel.tag, {})
        entry.update(published=rel.published_at, order=rel.published_at)
        node = find(core, rel.tag)
        if node is not None and not entry.get("start"):
            entry["start"] = str(node.get("createdAt") or "")
        version = rel.tag.removeprefix("v")
        if not entry.get("pypi"):
            entry["pypi"] = pypi(CORE_PACKAGE, version)
        if not entry.get("testflight"):
            entry["testflight"] = testflight(version)
    samples = []
    for tag, e in sorted(store.items(), key=lambda kv: str(kv[1].get("order") or ""), reverse=True):
        ends = [t for t in (e.get("published"), e.get("pypi"), e.get("testflight")) if t]
        end = max(ends, key=lambda t: parse(t) or 0) if ends else ""
        done = bool(e.get("published") and e.get("pypi") and e.get("testflight"))
        missing = [n for n, k in (("PyPI", "pypi"), ("TestFlight", "testflight")) if not e.get(k)]
        samples.append(Sample(id=tag, start=str(e.get("start") or ""), end=end, minutes=minutes_between(str(e.get("start") or ""), end), complete=done,
                              note="" if done else ("waiting for " + " and ".join(missing) if missing else "")))
    return summarize("g1", "G1", "request to RC published (signed for Mac and iOS TestFlight)", G1_TARGET, G1_STRETCH, samples,
                     ["request time not measured yet: the clock starts when the release pull request opens, not when the ticket is created"], now)


def g2(plugin_prs: list[dict[str, Any]], store: dict[str, dict[str, Any]], pypi: Callable[[str, str], str], now: float = 0.0) -> Goal:
    for node in plugin_prs:
        found = PLUGIN_TITLE.match(str(node.get("title") or ""))
        merged = str(node.get("mergedAt") or "")
        if not found or not merged:
            continue
        package, version = f"heinzel-{found.group(1)}", found.group(2)
        entry = store.setdefault(f"{package} {version}", {})
        entry.update(start=merged, order=merged, pr=node.get("number"))
        if not entry.get("pypi"):
            entry["pypi"] = pypi(package, version)
    samples = []
    for sid, e in sorted(store.items(), key=lambda kv: str(kv[1].get("order") or ""), reverse=True):
        end = str(e.get("pypi") or "")
        samples.append(Sample(id=f"{sid} (#{e.get('pr')})", start=str(e.get("start") or ""), end=end, minutes=minutes_between(str(e.get("start") or ""), end),
                              complete=bool(end), note="" if end else "not on PyPI yet"))
    return summarize("g2", "G2", "plugin merge to installable (wheel on PyPI)", G2_TARGET, G2_STRETCH, samples,
                     ["a plugin pull request is one whose title names the plugin and its release, like `fix(sm): ... (0.4.2)`"], now)


# ----------------------------------------------------------------------------- G3: VM utilization
def runner_start(name: str) -> tuple[str, float | None]:
    """(host, when the VM's runner was created, epoch) out of `ghr-HOST-SLOT-YYYYmmdd-HHMMSS`."""
    found = RUNNER_NAME.match(name)
    if not found:
        return "", None
    try:
        at = datetime.strptime(found["day"] + found["clock"], "%Y%m%d%H%M%S").replace(tzinfo=BERLIN)
    except ValueError:
        return found["host"], None
    return found["host"], at.timestamp()


def working_segments(start: float, end: float) -> list[tuple[float, float]]:
    """The parts of [START, END] inside 07:00-23:00 Berlin time."""
    day = datetime.fromtimestamp(start, BERLIN).date() - timedelta(days=1)
    out = []
    while datetime.combine(day, time(0), BERLIN).timestamp() <= end:
        a, b = (datetime.combine(day, t, BERLIN).timestamp() for t in (WORK_FROM, WORK_TO))
        if min(b, end) > max(a, start):
            out.append((max(a, start), min(b, end)))
        day += timedelta(days=1)
    return out


def clipped(a: float, b: float, segments: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in segments) / 60


def vm_intervals(runners: dict[str, Any], now: float) -> list[tuple[str, float, float, list[tuple[float, float]]]]:
    """(host, up from, up to, job intervals) of every self-hosted VM the runners view names: its runner's creation to its last job's end
    (to now when the runner is online); a job running now counts up to now."""
    jobs: dict[str, list[tuple[float, float]]] = {}
    for j in (runners.get("jobs_24h") or {}).get("jobs") or []:
        a = parse(str(j.get("started") or ""))
        if j.get("hosted") or a is None or not j.get("runner") or j.get("minutes") is None:
            continue
        jobs.setdefault(str(j["runner"]), []).append((a, a + float(j["minutes"]) * 60))
    for j in runners.get("jobs_now") or []:
        if j.get("runner") and j.get("elapsed_minutes") is not None:
            jobs.setdefault(str(j["runner"]), []).append((now - float(j["elapsed_minutes"]) * 60, now))
    online = {str(r.get("name")) for r in runners.get("runners") or [] if r.get("status") == "online"}
    out = []
    for name in sorted(set(jobs) | online):
        host, began = runner_start(name)
        if began is None:
            continue
        ended = now if name in online else max((b for _, b in jobs.get(name, [])), default=began)
        out.append((host, began, max(ended, began), jobs.get(name, [])))
    return out


def utilization(vms: list[tuple[str, float, float, list[tuple[float, float]]]], start: float, end: float, cores: int) -> list[HostUse]:
    """Per host and in total: VM-minutes in a job over VM-minutes up, inside [START, END] and the working hours."""
    segments = working_segments(start, end)
    per: dict[str, list[float]] = {}
    for host, a, b, jobs in vms:
        cell = per.setdefault(host, [0.0, 0.0])
        cell[0] += clipped(a, b, segments)
        cell[1] += sum(clipped(x, y, segments) for x, y in jobs)
    rows = [HostUse(host=h, up_minutes=round(u, 1), job_minutes=round(j, 1), utilization=round(100 * j / u, 1) if u > 0 else None,
                    idle_core_minutes=round(max(0.0, u - j) * cores, 1)) for h, (u, j) in sorted(per.items())]
    up, job = sum(r.up_minutes for r in rows), sum(r.job_minutes for r in rows)
    return [*rows, HostUse(host="total", up_minutes=round(up, 1), job_minutes=round(job, 1), utilization=round(100 * job / up, 1) if up > 0 else None,
                           idle_core_minutes=round(sum(r.idle_core_minutes for r in rows), 1))]


def g3(runners: dict[str, Any] | None, now: float, cores: int, store: dict[str, dict[str, Any]]) -> Goal:
    """VM utilization (G3): the runners view's jobs and runners; the finished working hours are kept as hourly samples."""
    notes = [f"working hours 07:00-23:00 Europe/Berlin only; idle core-minutes at {cores} cores per VM (setting status_vm_cores); a VM is up from its runner's creation to its last job's end"]
    if runners is None:
        return summarize("g3", "G3", "VM utilization (VM-minutes in a job / VM-minutes up)", G3_TARGET, None, [], [*notes, "the runners view could not be read"])
    vms = vm_intervals(runners, now)
    hour = int(now // 3600) * 3600
    for k in range(1, 25):  # the last 24 finished hours: recorded once, never replaced
        start = hour - k * 3600
        total = utilization(vms, start, start + 3600, cores)[-1]
        if total.utilization is not None and total.up_minutes > 0:
            store.setdefault(stamp(start), {"order": stamp(start), "up": total.up_minutes, "job": total.job_minutes, "value": total.utilization})
    samples = [Sample(id=f"hour {datetime.fromtimestamp(parse(k) or 0, BERLIN):%a %H:00}", start=k, end=stamp((parse(k) or 0) + 3600), minutes=e.get("up"), value=e.get("value"),
                      complete=True, note=f"{e.get('job')} of {e.get('up')} VM-minutes in a job")
               for k, e in sorted(store.items(), key=lambda kv: str(kv[1].get("order") or ""), reverse=True)]
    day, last = utilization(vms, now - 86400, now, cores), utilization(vms, now - 3600, now, cores)
    values = [s.value for s in samples if s.value is not None]
    total = day[-1]
    goal = Goal(key="g3", label="G3", title="VM utilization (VM-minutes in a job / VM-minutes up)", unit="%", target=G3_TARGET, latest=total.utilization,
                median5=statistics.median(values[:5]) if values else None, median10=statistics.median(values[:10]) if values else None, n=len(values[:10]),
                met=None if total.utilization is None else total.utilization >= G3_TARGET, samples=samples[:SHOWN],
                notes=[*notes, "latest is the last 24 h; the medians are of the finished working hours"], window_24h=day, window_1h=last)
    return goal
