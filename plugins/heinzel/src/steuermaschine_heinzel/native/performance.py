"""`sm performance measure` and `sm status --performance`: how fast hz is on every host, and how much processor and memory
its services use, as a trend. What one sample measures: performance_lib/probe.py.

The queue loop on the controller starts `sm performance measure --due` detached, at most once per
`performance_interval_minutes` (default 30), so a slow or sleeping host never holds the loop. All hosts of
config/hosts.toml are measured at once: this one directly, the others over ssh. A host that does not answer gets no
sample, so its line in a chart has a gap. The controller holds the history; `sm status --performance` on another host
reads the controller's over ssh. Contract: docs/status-performance.md.

The same history is the leak watch of the long-running hz processes (performance_lib/leaks.py; it replaces the sampler
`sm mini leakwatch sample`, which ran on one Mac only and stopped unseen): after each measurement on the controller, a process
that keeps growing raises the ALERT memory-leak:HOST:SERVICE, and it clears when that no longer holds.
"""

from __future__ import annotations

import importlib
import json
import socket
import sys
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine.config import child_environment
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import Group, native, runtime

from .. import state as statedir
from . import driver
from .mini_lib import host as fleet
from .performance_lib import history, leaks, probe

KIND, KEY, LOCK = "heinzel.performance", "measure", "performance-measure"
SHOWN_DAYS = 30
LEAKS_KEY = "leaks"  # the store record of the alarms held: {key: {"process", "misses", "held", "text", "cls"}}
MISSES = 3  # judgements in a row without the finding before an alarm clears
SILENT_STARTS = 4  # measurements started in a row that added no sample at all: the memory watch is blind
LEAK_SOURCE, WATCH_SOURCE, WATCH_KEY = "performance", "performance-watch", "memory-watch-blind"
READ_SECONDS = 30  # another host's answer to `sm status --performance`
ON_CONTROLLER = "HZ_SM_PERFORMANCE_LOCAL"  # set for the controller's sm: it answers from its own file and asks nobody
DETACH = "import os, sys\ntry:\n    os.setsid()\nexcept OSError:\n    pass\nos.execv(sys.argv[1], sys.argv[1:])"

PERFORMANCE = Group("performance", H(
    "performance: hz response times, processor and memory use on every host, measured over time.",
    "Use when hz feels slow, or to compare two versions.",
    "`measure` appends one sample per host to the history file on this host.",
    "sm performance measure", "sm status --performance"))


class PerformanceSettings(BaseModel):
    """Settings of the performance samples (mixin of the plugin's settings table)."""

    performance_interval_minutes: int = Field(30, ge=0, description="Minutes between two performance samples of a host that the queue loop starts (at least 10); 0: the loop starts none.")
    performance_keep_days: int = Field(90, ge=31, description="Days a performance sample is kept.")
    performance_high_load: float = Field(1.0, gt=0, description="A performance sample is marked `high_load` when the 1-minute load per core was at least this before it was taken.")


class Sample(Model):
    """One measurement of one host. A figure that could not be read is null, with the reason in `missing`."""

    time: str
    host: str
    hz_version: str = ""
    channel: str = ""  # dev | beta | stable (`channels.current`)
    load_1m: float | None = None
    cores: int | None = None
    high_load: bool | None = None
    cli_start_ms: float | None = None
    cli_start_cpu_ms: float | None = None
    cli_op_ms: float | None = None
    api_p50_ms: float | None = None
    api_p95_ms: float | None = None
    web_rss_mb: float | None = None
    daemon_rss_mb: float | None = None
    web_footprint_mb: float | None = None
    daemon_footprint_mb: float | None = None
    web_cpu_pct: float | None = None
    daemon_cpu_pct: float | None = None
    missing: dict[str, str] = {}

    def line(self) -> str:
        def shown(key: str, unit: str) -> str:
            value = getattr(self, key)
            return "?" if value is None else f"{value:g} {unit}"

        load = "" if self.load_1m is None else f", load {self.load_1m:g} on {self.cores or '?'} cores" + (" (HIGH LOAD)" if self.high_load else "")
        return (f"{self.host}  hz {self.hz_version or '?'} ({self.channel}): start {shown('cli_start_ms', 'ms')} (CPU {shown('cli_start_cpu_ms', 'ms')}), "
                f"operation {shown('cli_op_ms', 'ms')}, API p50 {shown('api_p50_ms', 'ms')} p95 {shown('api_p95_ms', 'ms')}, "
                f"web {shown('web_rss_mb', 'MB')} (footprint {shown('web_footprint_mb', 'MB')}) {shown('web_cpu_pct', '% CPU')}, "
                f"daemon {shown('daemon_rss_mb', 'MB')} (footprint {shown('daemon_footprint_mb', 'MB')}) {shown('daemon_cpu_pct', '% CPU')}{load}")


class HostState(Model):
    """A host and the last try to measure it."""

    host: str
    attempted_at: str = ""
    error: str = ""  # why the last try gave no sample; "" when it did


class Leak(Model):
    """A process whose memory keeps growing within one life (same start, same hz version)."""

    host: str
    service: str  # web | daemon
    hz_version: str = ""
    measure: str = ""  # footprint | resident memory
    mb_per_hour: float
    since: str  # the first sample of the growth
    hours: float  # measured hours of growth; gaps and high load are not in them
    from_mb: float
    to_mb: float

    def line(self) -> str:
        return (f"MEMORY LEAK {self.host} hz {self.service}: +{self.mb_per_hour:g} MB per hour since {self.since[:16]}Z ({self.from_mb:g} to "
                f"{self.to_mb:g} MB {self.measure}, {self.hours:g} h measured, hz {self.hz_version or '?'}, no restart)")


class Performance(Model):
    """The samples of the last days, oldest first, and each host's last try."""

    read_at: str
    source: str = ""  # the host that holds the history
    interval_minutes: int = 0  # 0: no samples are taken by themselves
    days: int = SHOWN_DAYS
    hosts: list[HostState] = []
    samples: list[Sample] = []
    leaks: list[Leak] = []
    problem: str = ""  # why there is no history to show
    read_only: bool = True

    def render(self) -> list[str]:
        lines = ([f"PROBLEM  {self.problem}"] if self.problem else []) + [leak.line() for leak in self.leaks]
        for host in self.hosts:
            own = [s for s in self.samples if s.host == host.host]
            lines.append((own[-1].line() + f"  [{own[-1].time}, {len(own)} samples in {self.days} days]") if own else f"{host.host}  no sample in {self.days} days")
            if host.error:
                lines.append(f"  last try {host.attempted_at}: {host.error}")
        return lines or ["no performance samples yet"]


class Measured(Model):
    """What one `sm performance measure` added."""

    samples: list[Sample] = []
    hosts: list[HostState] = []
    leaks: list[Leak] = []
    alarm_error: str = ""  # why the leak alarm could not be recorded
    skipped: list[str] = Field(default=[], description="Hosts whose last try is younger than the interval (`--due`).")

    def render(self) -> list[str]:
        lines = [s.line() for s in self.samples] + [f"{h.host}  no sample: {h.error}" for h in self.hosts if h.error]
        lines += [leak.line() for leak in self.leaks] + ([f"the leak alarm was not recorded: {self.alarm_error}"] if self.alarm_error else [])
        return lines + [f"{name}  not due yet" for name in self.skipped] or ["no host to measure"]


def _settings() -> dict[str, Any]:
    return dict(runtime().settings or {})


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds")


def _interval(s: dict[str, Any]) -> int:
    """The minutes between two samples; 0 is off, and nothing under ten minutes: a sample costs some 15 CPU seconds."""
    given = s.get("performance_interval_minutes")
    minutes = 30 if given is None else int(given)
    return max(10, minutes) if minutes else 0


def _path(s: dict[str, Any]) -> Path:
    return Path(statedir.dashboard_dir(s)) / history.FILE


def _hosts(s: dict[str, Any]) -> list[tuple[str, str]]:
    """(name, ssh destination; "" for this host) of every host of the hosts file; without a file this host alone."""
    here = socket.gethostname().split(".")[0].lower()
    path = driver.hosts_file(s)
    try:
        listed = tomllib.loads(path.read_text()).get("host") or [] if path else []
    except (OSError, ValueError):
        listed = []
    found = [(str(h["name"]), "" if str(h.get("hostname") or h.get("host") or "").split(".")[0].lower() == here else str(h.get("ssh") or h["name"]))
             for h in listed if isinstance(h, dict) and h.get("name")]
    return found or [("this host", "")]


def _leaks(rows: list[dict[str, Any]], now: float, s: dict[str, Any]) -> list[Leak]:
    return [Leak.model_validate({k: v for k, v in found.items() if k != "process"} | {"since": _iso(found["since"])}) for found in leaks.find(rows, now, _interval(s) or 30)]


def _alarm(alarms: list[dict[str, str]], source: str, now: float) -> None:
    """Record the alarms that hold; those of this source that no longer hold are cleared. An acknowledged one is never pushed
    again. The queue's alarm state is loaded by name, as the queue does it: an import would put the queue into the review
    digest of `sm status`."""
    stall = importlib.import_module("steuermaschine_heinzel.native.queue_lib.stall")
    acks = runtime().providers.store.load("alarms", "acks") or {}
    quiet = {f"ALERT {alarm['text']}" for alarm in alarms if alarm["key"] in acks}
    stall.process(alarms, source, now, notify=lambda text: text in quiet or stall.push(text), complete=True)


def _unack(key: str) -> None:
    """A new incident under an old key: an acknowledgement of the earlier one does not cover it."""
    store = runtime().providers.store
    if key in (store.load("alarms", "acks") or {}):
        with store.lock("alarms.acks"):
            data = store.load("alarms", "acks") or {}
            data.pop(key, None)
            store.save("alarms", "acks", data)


def _judge(rows: list[dict[str, Any]], now: float, s: dict[str, Any], sampled: set[str]) -> None:
    """Hold, raise and clear the alarms of the leak watch from the history. An alarm clears after MISSES judgements in a row
    without its finding, counted only when its host gave a new sample, and at once when another process or version runs. A leak
    that comes back in the same process is the same incident and keeps its acknowledgement; one in a new process does not."""
    interval, store = _interval(s) or 30, runtime().providers.store
    before: dict[str, Any] = dict((store.load(KIND, LEAKS_KEY) or {}).get("alarms") or {})
    found: dict[str, dict[str, Any]] = {}
    for raw, leak in zip(leaks.find(rows, now, interval), _leaks(rows, now, s), strict=True):
        found[f"memory-leak:{leak.host}:{leak.service}"] = {"cls": "ALERT", "host": leak.host, "service": leak.service, "process": raw["process"],
            "text": f"{leak.line()}; file a bug with these figures before any restart: sm status --performance"}
    for host, why in leaks.blind(rows, now, [name for name, _ in _hosts(s)], interval).items():
        found[f"{WATCH_KEY}:{host}"] = {"cls": "WARN", "host": host, "service": "", "process": "",
            "text": f"MEMORY WATCH BLIND {host}: {why}, so a memory leak there would not be seen; sm status --performance"}
    after: dict[str, Any] = {}
    for key, item in found.items():
        old = before.get(key)
        if old is None or old["process"] != item["process"]:
            _unack(key)
        after[key] = {**item, "misses": 0, "held": True}
    for key, old in before.items():
        if key in found:
            continue
        runs = leaks.process(leaks.of_host(rows, old["host"], now), old["service"]) if old["service"] else ""
        misses = old["misses"] + (old["host"] in sampled)
        if old["held"] and misses < MISSES and (not runs or runs == old["process"]):
            after[key] = {**old, "misses": misses}
        elif old["service"]:  # remembered, so the same process keeps its acknowledgement when the leak shows again
            after[key] = {**old, "held": False}
    store.save(KIND, LEAKS_KEY, {"alarms": after})
    _alarm([{"cls": item["cls"], "key": key, "text": item["text"]} for key, item in after.items() if item["held"]], LEAK_SOURCE, now)


def _line(s: dict[str, Any]) -> str:
    owner = str(s.get("repo") or "").split("/")[0]
    label = str(s.get("leakwatch_daemon_label") or f"io.github.{owner}.heinzel.daemon")
    return probe.command(label, label.removesuffix(".daemon") + ".web")


@native("performance measure", writes=True, help=H(
    "Measure hz on every host now: command start, one operation, API response, memory and CPU of its services.",
    "Use after an update, to add a sample by hand; the queue loop adds one every 30 minutes.",
    "appends one sample per host to performance.jsonl in the state directory of this host; on the controller records or clears the "
    "ALERT memory-leak:HOST:SERVICE of a process that keeps growing. On the hosts it only reads.",
    "sm performance measure --host NAME", "sm status --performance"))
def performance_measure(
    host: str | None = typer.Option(None, "--host", metavar="NAME", help="Only this host of config/hosts.toml."),
    due: bool = typer.Option(False, "--due", help="Only hosts whose last try is older than performance_interval_minutes (the queue loop uses this)."),
) -> Measured:
    s, rt = _settings(), runtime()
    hosts = _hosts(s)
    if host:
        hosts = [h for h in hosts if h[0] == host]
        if not hosts:
            raise Refuse(f"--host {host}: not one of {', '.join(name for name, _ in _hosts(s))}", "sm performance measure", code=2)
    store, clock = rt.providers.store, rt.providers.clock
    with store.lock(LOCK):  # one measurement at a time: two would slow each other down and share a CPU baseline
        tried: dict[str, Any] = dict((store.load(KIND, KEY) or {}).get("hosts") or {})
        wait = _interval(s) * 60 - 60  # the loop's own minutes: a sample at 30:00 must not skip the round at 29:59
        out = Measured()
        if due:
            out.skipped = [name for name, _ in hosts if clock.now() - float((tried.get(name) or {}).get("at") or 0) < wait]
            hosts = [h for h in hosts if h[0] not in out.skipped]
        if not hosts:
            return out
        path, line = _path(s), _line(s)
        known = history.read(path, clock.now() - 2 * history.DAY)

        def ask(target: tuple[str, str]) -> Any:
            return rt.providers.commands.run(probe.argv(line, target[1]), timeout=probe.HOST_SECONDS)

        with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
            answers = list(pool.map(ask, hosts))
        now, rows = clock.now(), []
        for (name, _), answer in zip(hosts, answers, strict=True):
            error = "" if answer.rc == 0 and "@@end" in answer.out else probe.said(answer)
            if not error:
                sample = probe.parse(name, answer.out, _iso(now), float(s.get("performance_high_load") or 1.0))
                probe.cpu_since(sample, history.newest(known, name))
                rows.append(sample)
                out.samples.append(Sample.model_validate({k: v for k, v in sample.items() if k != "processes"}))
            tried[name] = {"at": now, "error": error}
            out.hosts.append(HostState(host=name, attempted_at=_iso(now), error=error))
        if rows:
            history.append(path, rows, now, int(s.get("performance_keep_days") or 90))
            week = history.read(path, now - leaks.KEPT_DAYS * history.DAY)
            out.leaks = _leaks(week, now, s)
            if driver.current().drives:  # another host's own file is no watch, and its alarm state nobody reads
                try:
                    _judge(week, now, s, {row["host"] for row in rows})
                except Exception as error:  # the sample is kept whatever the alarm state says
                    out.alarm_error = f"{type(error).__name__}: {error}"
        store.save(KIND, KEY, {**(store.load(KIND, KEY) or {}), "hosts": tried})
    return out


def start_due(log: Callable[[str], None], program_words: int) -> None:
    """From the queue loop, on the controller only: start one detached `sm performance measure --due` per interval and
    return at once. The start is recorded first, so a measurement that fails is not started again before the next one."""
    s, rt = _settings(), runtime()
    interval = _interval(s)
    if not interval:
        return
    now = rt.providers.clock.now()
    saved = dict(rt.providers.store.load(KIND, "start") or {})
    if now - float(saved.get("at") or 0) < interval * 60:
        return
    newest = max((history.at(row) for row in history.read(_path(s), now - history.DAY)), default=0.0)
    silent = int(saved.get("silent") or 0) + 1 if saved and newest < float(saved.get("at") or 0) else 0
    rt.providers.store.save(KIND, "start", {"at": now, "silent": silent})
    if silent == SILENT_STARTS:
        _unack(WATCH_KEY)
    output = _path(s).with_name("performance.log")
    child = [sys.executable, *sys.argv[:program_words], "performance", "measure", "--due"]
    done = rt.providers.commands.run(["sh", "-c", 'nohup "$@" >"$0" 2>&1 </dev/null &', str(output), sys.executable, "-c", DETACH, *child], timeout=10)
    log("performance: measurement started detached" if done.rc == 0 else f"performance: could not start the measurement (exit {done.rc})")
    _alarm([{"cls": "ALERT", "key": WATCH_KEY, "text": f"MEMORY WATCH BLIND: the last {silent} performance measurements added no sample of any host, "
             "so no memory leak would be seen; sm performance measure says why"}] if silent >= SILENT_STARTS else [], WATCH_SOURCE, now)


def _from_controller(found: driver.Driver, s: dict[str, Any]) -> Performance:
    """The controller's own answer, over ssh; why there is none otherwise."""
    rt = runtime()
    none = Performance(read_at=_iso(rt.providers.clock.now()), source=found.driver)
    destination = driver.read(driver.hosts_file(s), _hostname_of(found.driver, s)).ssh or found.driver
    words = ["env", f"{ON_CONTROLLER}=1", "sm", "--format", "json", "status", "--performance"]
    done = rt.providers.commands.run(fleet.argv(destination, words), timeout=READ_SECONDS)
    try:
        data = json.loads(done.out)
        if done.rc == 0:
            return Performance.model_validate(data)
    except ValueError:
        pass
    old = "no such option" in (done.out + done.err).lower()
    why = "its sm is too old for performance samples" if old else "it is not reachable over ssh" if done.rc == 255 else f"no answer (exit {done.rc})"
    return none.model_copy(update={"problem": f"the controller {found.driver} holds the history: {why}"})


def _hostname_of(name: str, s: dict[str, Any]) -> str:
    path = driver.hosts_file(s)
    listed = tomllib.loads(path.read_text()).get("host") or [] if path else []
    return next((str(h.get("hostname") or h.get("host") or "") for h in listed if h.get("name") == name), "") or "-"


def collect() -> Performance:
    """`sm status --performance`: reads one file, here or on the controller. No GitHub read, no measurement."""
    s, rt = _settings(), runtime()
    found = driver.current()
    if not found.drives and child_environment().get(ON_CONTROLLER) != "1":
        return _from_controller(found, s)
    now = rt.providers.clock.now()
    tried = (rt.providers.store.load(KIND, KEY) or {}).get("hosts") or {}
    rows = history.read(_path(s), now - SHOWN_DAYS * history.DAY)
    names = list(dict.fromkeys([name for name, _ in _hosts(s)] + [r["host"] for r in rows]))
    hosts = [HostState(host=n, attempted_at=_iso(tried[n]["at"]) if n in tried else "", error=str((tried.get(n) or {}).get("error") or "")) for n in names]
    return Performance(read_at=_iso(now), leaks=_leaks(rows, now, s), source=found.this or found.hostname, interval_minutes=_interval(s), hosts=hosts,
                       samples=[Sample.model_validate({k: v for k, v in r.items() if k != "processes"}) for r in rows],
                       problem="" if rows else "no performance sample yet: the queue loop on the controller takes them")
