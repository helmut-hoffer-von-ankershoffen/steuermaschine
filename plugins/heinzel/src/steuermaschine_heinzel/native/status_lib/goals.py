"""The two goals of `sm status --metrics`, with their samples (due 2026-12-15 15:30 Europe/Berlin).

G1  request to RC published: from the driver request (stable releases use the release pull request's opening) to the LATEST of the GitHub release, the PyPI upload and the
    end of the TestFlight step (the iOS receipt's `delivered`, ios.delivered_at: VALID, in the internal group, What to Test set; a candidate's own receipt ios/vX.Y.ZrcN.json).
    An RC counts as signed for Mac and iOS only when all three happened: the published release is the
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
from collections.abc import Callable, Collection
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from steuermaschine.models import Model

from ..release_lib import rc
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
    accepted: str = ""  # G1: when TestFlight accepted the upload ("" when unknown)


class HostUse(Model):
    host: str  # a host name, or `total`
    up_minutes: float = 0.0  # VM-minutes up in the window (working hours only)
    job_minutes: float = 0.0  # VM-minutes in a job
    utilization: float | None = None  # job / up, 0..100 percent; None: no VM was up
    idle_core_minutes: float = 0.0
    offered_minutes: float = 0.0  # VM-minutes the host offered (a slot counts while its runner service is up and no gate holds it); `utilization` is job / this
    raw_minutes: float = 0.0  # VM-minutes of all its slots, offered or not
    utilization_raw: float | None = None  # job / raw_minutes, 0..100 percent; None: no slots known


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
    met: bool | None = None  # latest RC for G1, otherwise the relevant window; None: no sample
    stretch_met: bool | None = None
    due: str = DUE
    due_at: str = DUE_AT
    medians: dict[str, float | None] = {}  # median minutes of the complete samples that ended within 7, 30 and 90 days (as far as the kept history reaches)
    samples: list[Sample] = []  # the last 10, newest first
    notes: list[str] = []
    window_24h: list[HostUse] = []  # G3: per host, then `total`
    window_1h: list[HostUse] = []

    def raw_line(self) -> str:
        """G3's second line: the same job minutes over all slots, offered or not."""
        total, hour = (self.window_24h or [HostUse(host="total")])[-1], (self.window_1h or [HostUse(host="total")])[-1]
        day, last = ("-" if v is None else f"{v:.1f}" for v in (total.utilization_raw, hour.utilization_raw))
        return f"{self.label} raw, all slots (offered or not): last 24 h {day}%, last 1 h {last}%"

    def line(self) -> str:
        def show(v: float | None) -> str:
            return "-" if v is None else f"{v:.1f}"

        mark = {True: "MET", False: "NOT MET", None: "NO DATA"}[self.met]
        if self.key == "g3":
            total, hour = (self.window_24h or [HostUse(host="total")])[-1], (self.window_1h or [HostUse(host="total")])[-1]
            return (f"{self.label} {self.title}: last 24 h {show(total.utilization)}%, last 1 h {show(hour.utilization)}%, hourly median of last 5 {show(self.median5)}%, "
                    f"of last 10 {show(self.median10)}%  idle {total.idle_core_minutes:.0f} core-min offered (24 h)  target >= {self.target:g}%  {mark}   due {self.due}")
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


def _verified_start(row: dict[str, Any]) -> str:
    start, published = str(row.get("request_start") or ""), str(row.get("published") or "")
    return start if minutes_between(start, published) is not None else ""


def retain_requests(store: dict[str, dict[str, Any]], requests: list[dict[str, Any]], tags: list[tuple[str, str]], plain: Collection[str] = ()) -> None:
    """Keep the request window for each tag even if the driver journal is unavailable or the invocation log rotated."""
    current = []
    for tag, published in tags:
        if not rc.is_candidate(tag, plain):
            continue
        entry = store.setdefault(tag, {})
        rows, after = rc.publication_requests(requests, tag, published, entry)
        if after:
            entry["request_after"] = after
        # G1 refreshes only the last few releases including stable cuts. Older retained RCs must not keep a stale start.
        entry.update(published=published, order=published)
        entry.pop("start", None)
        entry.pop("request_start", None)
        bound = [r for r in rows if r.get("version")]
        current.extend(bound)
        if start := rc.requested_at([r for r in bound if not r.get("estimated")], parse(published), tag):
            entry.update(request_start=start, start=start)
    requests[:] = current


def g1(core: list[dict[str, Any]], releases: list[activity.Release], store: dict[str, dict[str, Any]], pypi: Callable[[str, str], str],
       testflight: Callable[[str], str], find: Callable[[list[dict[str, Any]], str], dict[str, Any] | None], limit: int, now: float = 0.0,
       accepted: Callable[[str], str] | None = None, started: Callable[[str, str], str] | None = None,
       view: rc.RcView | None = None) -> Goal:
    """G1 over RELEASES (full releases and release candidates). ACCEPTED(version): when TestFlight accepted the upload; STARTED(tag, published_at):
    the version-specific start of a release candidate. The newest RC must pass the same five stages as the RC detail view."""
    for rel in releases[:limit]:
        entry = store.setdefault(rel.tag, {})
        if rel.candidate and not rc.is_rc(rel.tag):
            entry["candidate"] = True  # a plain number: kept, for the list may no longer reach it
        candidate = rc.is_rc(rel.tag) or bool(entry.get("candidate"))
        # A newly read publication cannot validate an orphaned request in the old cache.
        if entry.get("published") != rel.published_at:
            entry.pop("request_start", None)
        entry.update(published=rel.published_at, order=rel.published_at)
        if candidate:
            observed = started(rel.tag, rel.published_at) if started else ""
            entry["start"] = observed or _verified_start(entry)
        elif (node := find(core, rel.tag)) is not None and not entry.get("start"):
            entry["start"] = str(node.get("createdAt") or "")
        version = rel.tag.removeprefix("v")
        if accepted is not None and not entry.get("accepted"):
            entry["accepted"] = accepted(version)
        if not entry.get("pypi") and not entry.get("candidate"):  # a plain number reaches PyPI only with its promotion
            entry["pypi"] = pypi(CORE_PACKAGE, version)
        if not entry.get("testflight"):
            entry["testflight"] = testflight(version)
    samples = []
    for tag, e in sorted(store.items(), key=lambda kv: str(kv[1].get("order") or ""), reverse=True):
        wanted = [("TestFlight", "testflight")] if e.get("candidate") else [("PyPI", "pypi"), ("TestFlight", "testflight")]
        ends = [t for t in (e.get("published"), *(e.get(k) for _, k in wanted)) if t]
        end = max(ends, key=lambda t: parse(t) or 0) if ends else ""
        missing = [n for n, k in wanted if not e.get(k)]
        done = bool(e.get("published")) and not missing
        start = str(e.get("start") or "")
        elapsed = minutes_between(start, end)
        note = "waiting for " + " and ".join(missing) if missing else ""
        if rc.is_rc(tag) or e.get("candidate"):
            if view and view.tried == tag and not view.newest:
                done, elapsed, note = False, None, "build stages unread"
            elif view and view.newest and tag == view.newest.tag:
                item = view.newest
                if item.minutes is not None:
                    start = item.start
                end, elapsed = item.end, item.minutes
                done = item.published and elapsed is not None
                note = "" if done else "build stages incomplete or request unknown"
            elif not start or not done:
                done, elapsed = False, None
                if not start:
                    note = "request unknown"
        samples.append(Sample(id=tag, start=start, end=end, minutes=elapsed, complete=done, note=note, accepted=str(e.get("accepted") or "")))
    goal = summarize("g1", "G1", "request to published build (build in the TestFlight internal group)", G1_TARGET, G1_STRETCH, samples,
                     ["clock: release driver request (old runs: first driver receipt if the invocation expired), release PR opening for finals; "
                      "second line: upload accepted by TestFlight"], now)
    if samples and (rc.is_rc(samples[0].id) or store[samples[0].id].get("candidate")):
        # The headline judges the same candidate as the RC row, never an older median or an unfinished tail.
        goal.latest = samples[0].minutes if samples[0].complete else None
        goal.met = None if goal.latest is None else goal.latest <= G1_TARGET
        goal.stretch_met = None if goal.latest is None else goal.latest <= G1_STRETCH
    return goal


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


def offered_of(host: dict[str, Any], start: float, end: float, now: float, segments: list[tuple[float, float]]) -> tuple[float, float] | None:
    """(offered, raw) VM-minutes of one host in [START, END] inside the working hours: from its 15-minute history points
    (`available` open slots and all `slots`). Time without a point counts as offered at the host's slots, unless a reason is
    logged for it: the host's supervisor is down or it could not be read now (the stretch after its newest point). None:
    no slot count known (the host was not read), the caller keeps its VMs' up-minutes."""
    end = min(end, now)
    slots = host.get("slots")
    stamped = [(parse(str(p.get("at") or "")), p) for p in host.get("history") or []]
    points = sorted(((a, p) for a, p in stamped if a is not None), key=lambda ap: ap[0])
    if slots is None and not points:
        return None
    base = float(slots if slots is not None else points[-1][1].get("slots") or 0)
    held = bool(host.get("reasons")) and host.get("availability") == "offline"
    offered = raw = 0.0
    covered = start
    for a, p in points:
        b = a + 900
        if b <= start or a >= end:
            continue
        gap = clipped(covered, max(covered, min(a, end)), segments)  # no sample before this point: no reason logged, so offered
        offered, raw = offered + gap * base, raw + gap * base
        m = clipped(max(a, start), min(b, end), segments)
        offered, raw = offered + m * float(p.get("available") or 0), raw + m * float(p.get("slots") or 0)
        covered = max(covered, min(b, end))
    tail = clipped(covered, end, segments) if end > covered else 0.0
    offered, raw = offered + (0.0 if held else tail * base), raw + tail * base
    return offered, raw


def utilization(vms: list[tuple[str, float, float, list[tuple[float, float]]]], start: float, end: float, cores: int,
                hosts: list[dict[str, Any]] | None = None, now: float | None = None) -> list[HostUse]:
    """Per host and in total: VM-minutes in a job over the VM-minutes the host OFFERED (and over all its slots), inside [START, END]
    and the working hours. A host that was not read offers what its VMs were up."""
    segments = working_segments(start, end)
    per: dict[str, list[float]] = {}
    for host, a, b, jobs in vms:
        cell = per.setdefault(host, [0.0, 0.0])
        cell[0] += clipped(a, b, segments)
        cell[1] += sum(clipped(x, y, segments) for x, y in jobs)
    known: dict[str, tuple[float, float]] = {}
    for entry in hosts or []:
        label = str(entry.get("label") or entry.get("name") or "")
        found = offered_of(entry, start, end, now if now is not None else end, segments) if label else None
        if found is not None:
            known[label] = found
            per.setdefault(label, [0.0, 0.0])
    rows = []
    for name, (u, j) in sorted(per.items()):
        offered, raw = known.get(name, (u, u))
        offered = max(offered, j)  # a job ran: the slot was offered
        raw = max(raw, offered)
        rows.append(HostUse(host=name, up_minutes=round(u, 1), job_minutes=round(j, 1), offered_minutes=round(offered, 1), raw_minutes=round(raw, 1),
                            utilization=round(100 * j / offered, 1) if offered > 0 else None,
                            utilization_raw=round(100 * j / raw, 1) if raw > 0 else None, idle_core_minutes=round(max(0.0, offered - j) * cores, 1)))
    up, job, off, raw = (sum(getattr(r, f) for r in rows) for f in ("up_minutes", "job_minutes", "offered_minutes", "raw_minutes"))
    return [*rows, HostUse(host="total", up_minutes=round(up, 1), job_minutes=round(job, 1), offered_minutes=round(off, 1), raw_minutes=round(raw, 1),
                           utilization=round(100 * job / off, 1) if off > 0 else None, utilization_raw=round(100 * job / raw, 1) if raw > 0 else None,
                           idle_core_minutes=round(sum(r.idle_core_minutes for r in rows), 1))]


def g3(runners: dict[str, Any] | None, now: float, cores: int, store: dict[str, dict[str, Any]]) -> Goal:
    """VM utilization (G3): the runners view's jobs and runners; the finished working hours are kept as hourly samples."""
    notes = [f"working hours 07:00-23:00 Europe/Berlin only; idle core-minutes at {cores} cores per VM (setting status_vm_cores); "
             "a slot is offered while its host's runner service is up and no gate (AC, idle, memory, drain, offline) holds it, and counts as offered "
             "where no reason is logged; raw = all slots; a VM is up from its runner's creation to its last job's end"]
    if runners is None:
        return summarize("g3", "G3", "VM utilization (VM-minutes in a job / VM-minutes offered)", G3_TARGET, None, [], [*notes, "the runners view could not be read"])
    vms = vm_intervals(runners, now)
    hosts = list(runners.get("hosts") or [])
    hour = int(now // 3600) * 3600
    for k in range(1, 25):  # the last 24 finished hours: recorded once, never replaced
        start = hour - k * 3600
        total = utilization(vms, start, start + 3600, cores, hosts, now)[-1]
        if total.utilization is not None and total.offered_minutes > 0:
            store.setdefault(stamp(start), {"order": stamp(start), "up": total.offered_minutes, "job": total.job_minutes,
                                            "value": total.utilization, "raw": total.utilization_raw})
    samples = [Sample(id=f"hour {datetime.fromtimestamp(parse(k) or 0, BERLIN):%a %H:00}", start=k, end=stamp((parse(k) or 0) + 3600), minutes=e.get("up"), value=e.get("value"),
                      complete=True, note=f"{e.get('job')} of {e.get('up')} VM-minutes in a job" + (f"; raw {e['raw']}%" if e.get("raw") is not None else ""))
               for k, e in sorted(store.items(), key=lambda kv: str(kv[1].get("order") or ""), reverse=True)]
    day, last = utilization(vms, now - 86400, now, cores, hosts, now), utilization(vms, now - 3600, now, cores, hosts, now)
    values = [s.value for s in samples if s.value is not None]
    total = day[-1]
    goal = Goal(key="g3", label="G3", title="VM utilization (VM-minutes in a job / VM-minutes offered)", unit="%", target=G3_TARGET, latest=total.utilization,
                median5=statistics.median(values[:5]) if values else None, median10=statistics.median(values[:10]) if values else None, n=len(values[:10]),
                met=None if total.utilization is None else total.utilization >= G3_TARGET, samples=samples[:SHOWN],
                notes=[*notes, "latest is the last 24 h; the medians are of the finished working hours"], window_24h=day, window_1h=last)
    return goal


# ----------------------------------------------------------------------------- job wait for a runner
WAIT_TARGET = 1.0


class RunnerWait(Model):
    """Job wait for a runner: created/queued to started of the self-hosted VM jobs that started in the window (the runners view's finished jobs)."""

    target: float = WAIT_TARGET
    hour: dict[str, float | int | None] = {}  # n, median, p90 (minutes) of the last 1 h
    day: dict[str, float | int | None] = {}  # the same, last 24 h

    def line(self) -> str:
        def show(w: dict[str, float | int | None], key: str) -> str:
            v = w.get(key)
            return "-" if v is None else f"{v:.1f}"

        medians = [float(m) for w in (self.hour, self.day) if (m := w.get("median")) is not None]
        mark = {True: "MET", False: "NOT MET", None: "NO DATA"}[None if not medians else all(m <= self.target for m in medians)]
        return (f"job wait for a runner (self-hosted VM jobs, created to started): last 1 h median {show(self.hour, 'median')}, p90 {show(self.hour, 'p90')} min (n={self.hour.get('n', 0)}); "
                f"last 24 h median {show(self.day, 'median')}, p90 {show(self.day, 'p90')} min (n={self.day.get('n', 0)})  target median <= {self.target:g} min  {mark}")


def quantile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(share * (len(ordered) - 1)))]


def runner_wait(runners: dict[str, Any] | None, now: float) -> RunnerWait | None:
    """From the runners view's finished jobs of 24 h (`wait_minutes`: already read for G3; no GitHub call of its own). None: view unread."""
    if runners is None:
        return None
    rows = [(a, float(j["wait_minutes"])) for j in (runners.get("jobs_24h") or {}).get("jobs") or []
            if not j.get("hosted") and j.get("wait_minutes") is not None and (a := parse(str(j.get("started") or ""))) is not None and a >= now - 86400]

    def window(since: float) -> dict[str, float | int | None]:
        values = [w for a, w in rows if a >= since]
        return {"n": len(values), "median": round(statistics.median(values), 1) if values else None, "p90": round(quantile(values, 0.9), 1) if values else None}

    return RunnerWait(hour=window(now - 3600), day=window(now - 86400))
