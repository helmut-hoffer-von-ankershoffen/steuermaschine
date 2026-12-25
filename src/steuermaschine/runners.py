"""A repository's self-hosted runners, their jobs and their VM hosts: a library for a plugin's status view (such
as `sm status --runners`). Read-only and lock-free.

Generic: which labels count as self-hosted, the repository variable that switches them on and where the host scripts
live are a `Profile`, from the calling plugin's settings. Nothing here names a project, a repository or a machine.

From the GitHub API: the repository's self-hosted runners; the gate variable; the jobs running now on the self-hosted
labels; the macOS jobs of the last 24 hours, self-hosted and hosted, with duration, wait and runner; the hosted macOS
queue now; and over 7 days the waits for a runner and, for the green jobs whose name ran on both sides, the median
duration and wait. Each host adds one read-only call of the supervisor's `runner-status --host-json` and its gate
functions (over SSH; `localhost` runs it on this machine): VMs, free disk, supervisor state, the tail of its job ledger,
its gates (memory, AC power, idle, drain, softnet), slots and label, and from those its availability.

The jobs of a finished run never change, so they are kept in a cache file and only new or unfinished runs are read
again; the first read of 7 days costs about one GitHub call per run.

The `--format json` shape is a contract (menu-bar plugins read it); docs/status-runners.md has the example.
Keep the field names stable; add fields, never rename them."""

from __future__ import annotations

import json
import re
import statistics
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from steuermaschine.models import Model

RUNNER_NAME = re.compile(r"^ghr-(?P<host>.+)-\d+-\d{8}-\d{6}$")  # ghr-HOST-SLOT-YYYYmmdd-HHMMSS
FREE_KB = "df -k / | awk 'NR==2 {print $4}'"
GATE_TEMPLATE = (  # the supervisor's own gate functions from its config, read-only: one `gate KEY=VALUE...` line (none on an older host)
    '( . "{dir}/bin/config.sh" >/dev/null 2>&1 || exit 0; '
    "mem=ok; memory_ok || mem=low; ac=; idle=; "
    'pressure=; swap_mb=; avail_mb=; if [ "$mem" = low ]; then '
    'pressure=$(sysctl -n kern.memorystatus_vm_pressure_level 2>/dev/null) || pressure=; '
    """swap_mb=$(sysctl -n vm.swapusage 2>/dev/null | awk '{for (i=1;i<=NF;i++) if ($i=="used" && $(i+2) ~ /^[0-9]+([.][0-9]+)?M$/) print int($(i+2))}') || swap_mb=; """
    # the sum memory_ok compares with its floor: what is empty or was not used lately
    """avail_mb=$(vm_stat 2>/dev/null | awk -v p="$(sysctl -n hw.pagesize 2>/dev/null)" """
    """'/Pages (free|inactive|speculative|purgeable)/ {n+=$NF} END {if (n && p) print int(n*p/1048576)}') || avail_mb=; fi; """
    'if [ "$POWER_GATE" = 1 ]; then ac=no; pmset -g batt | head -1 | grep -q "AC Power" && ac=yes; '
    "idle=$(ioreg -c IOHIDSystem | awk '/HIDIdleTime/ {print int($NF/1000000000); exit}'); fi; "
    'p=$(readlink -f /opt/homebrew/bin/softnet 2>/dev/null); if [ -z "$p" ]; then sn=absent; '
    'elif [ -u "$p" ] && [ "$(stat -f %u "$p")" = 0 ]; then sn=ok; else sn=not-setuid; fi; '
    'dr=no; [ -f "$DRAIN" ] && dr=yes; '
    'echo "gate memory=$mem power_gate=$POWER_GATE ac=$ac idle=$idle idle_min=$IDLE_MIN_SECONDS softnet=$sn drain=$dr '
    'pressure=$pressure swap_mb=$swap_mb avail_mb=$avail_mb swap_limit_mb=${MAX_SWAP_USED_MB:-} min_available_mb=${MIN_AVAILABLE_MB:-} '
    'slots=$SLOTS label=$HOST_LABEL release=$RELEASE_HOST golden=$GOLDEN_VERSION" )'
)
RUNNER_ROLES = ("runner-ci", "runner-release")
HOST_DIR = "$HOME/Library/Application Support/gh-vm-runner"


class Profile(Model):
    """What a project's runners are; nothing in this library names a project."""

    labels: tuple[str, ...] = Field(default=(), description="Self-hosted labels that count, the shared one first (job labels and host labels).")
    gate_variable: str = Field(default="", description="A repository variable that switches the self-hosted runners on; empty: none is read.")
    host_dir: str = Field(default=HOST_DIR, description="The VM host scripts' folder on each host (bin/runner-status, bin/config.sh).")

    @property
    def shown(self) -> str:
        return self.labels[0] if self.labels else "self-hosted"


def host_command(profile: Profile) -> str:
    """The one read-only command per host: its status JSON, its free disk and its gate line."""
    gate = GATE_TEMPLATE.replace("{dir}", profile.host_dir)
    return f'SAMPLE_TAIL={SAMPLES} "{profile.host_dir}/bin/runner-status" --host-json && {FREE_KB} && {{ {gate} || true; }}'


SAMPLES = 1500  # one sample a minute: a little over the 24 h of the history
BUCKET = 900  # seconds of one history point
LOCAL = ("localhost", "local")
MAX_HOSTS = 4
DAY = 86400
WEEK = 7 * DAY
PAGES = 10  # GitHub lists at most 1000 runs per filter, so 7 days are read one day at a time
TIMEOUT = 20
LOW_BUDGET = 0.10  # below this share of the hourly limit a Mac that is not the driver stops refreshing
WORKERS = 16  # one gh process per run


class Runner(Model):
    name: str
    labels: list[str] = []
    status: str = "offline"  # online | offline
    busy: bool = False
    host: str = ""  # the VM host from the runner name (ghr-HOST-...), "" for another runner


class JobNow(Model):
    run: int
    job: str
    repo: str
    label: str
    started: str = ""  # ISO 8601 UTC
    workflow: str = ""
    branch: str = ""
    pr: int | None = None
    actor: str = ""
    elapsed_minutes: float = 0.0
    runner: str = ""
    host: str = ""


class JobDone(Model):
    job: str
    repo: str
    label: str
    conclusion: str = ""
    started: str = ""
    minutes: float = 0.0
    wait_minutes: float | None = None  # created to started
    runner: str = ""
    hosted: bool = False  # a GitHub-hosted macOS runner
    run: int = 0
    workflow: str = ""
    branch: str = ""
    host: str = ""


class Jobs24h(Model):
    total: int = 0  # the counts are of self-hosted jobs; `jobs` also lists the hosted macOS ones
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    jobs: list[JobDone] = []


class HostedMacos(Model):
    queued: int = 0
    wait_minutes_median: float | None = None
    wait_minutes_max: float | None = None


class Wait(Model):
    median_minutes: float | None = None
    p90_minutes: float | None = None
    jobs: int = 0


class Waits(Model):
    hosted: Wait = Wait()
    self_hosted: Wait = Wait()


class Speed(Model):
    wait_median_minutes: float | None = None
    run_median_minutes: float | None = None  # a green job whose name also ran green on the other side: like against like
    runs: int = 0  # those green jobs


class Speed7d(Model):
    hosted: Speed = Speed()
    self_hosted: Speed = Speed()


class HostVm(Model):
    name: str
    age_minutes: int = 0
    job: str = ""
    golden: int | None = None  # the image version this VM was cloned from; None: the host does not say
    image: str = ""  # the fill of the caches it was cloned from (vN@YYYYmmddTHHMMZ); "": the host does not say


class HostGate(Model):
    """The supervisor's gates before it starts a VM, as its own functions answer them on the host."""

    memory: str = ""  # ok | low (the VM's memory plus the host's reserve is not available, or swap is high)
    pressure: int | None = Field(default=None, exclude=True)
    swap_mb: int | None = Field(default=None, exclude=True)
    swap_limit_mb: int | None = Field(default=None, exclude=True)
    min_available_mb: int | None = Field(default=None, exclude=True)
    avail_mb: int | None = Field(default=None, exclude=True)
    power_gate: bool = False  # the host starts VMs only on AC power with an idle user (the Air)
    ac_power: bool | None = None
    idle_seconds: int | None = None  # since the last input; with power_gate only
    idle_min_seconds: int = 0
    softnet: str = ""  # ok | absent | not-setuid (new VMs fall back to NAT)
    drain: bool = False  # the supervisor drains for a restart: no new VM

    def memory_reason(self) -> str:
        """Show the low gate's current measurements. The supervisor alone decides whether to start a VM."""
        details: list[str] = []
        if self.pressure is not None:
            details.append(f"pressure level {self.pressure}")
        if self.swap_mb is not None:
            limit = f" (limit {self.swap_limit_mb} MB)" if self.swap_limit_mb is not None else ""
            details.append(f"swap used {self.swap_mb} MB{limit}")
        if self.min_available_mb:
            details.append(f"available memory floor {self.min_available_mb} MB" if self.avail_mb is None
                           else f"available memory {self.avail_mb} MB (floor {self.min_available_mb} MB)")
        return "memory: " + (", ".join(details) or "supervisor gate closed, measurements unavailable")


class HostPoint(Model):
    """A quarter hour of a host's VM slots, the mean of the supervisor's samples in it; no point: no sample."""

    at: str  # its start
    slots: float = 0.0  # VMs the host runs at once
    available: float = 0.0  # of those, open for a job: all while no gate holds, else the ones already up
    used: float = 0.0  # VMs up
    busy: float = 0.0  # VMs running a job
    cpu_busy: float | None = None  # the host's CPU busy %, mean of the samples; None: no sample records it
    cpu_from: str = ""  # idle (the sampler's CPU idle %) | load (1-minute load per core, capped at 100, from older samples)
    pressure_warn: float | None = None  # share of the samples (0 to 1) at macOS memory pressure warn; None: not recorded
    pressure_critical: float | None = None  # share at critical; the rest is normal


class HostUsage(Model):
    """The host itself over the window of its history, from every sample in it (not the quarter-hour means)."""

    samples: int = 0
    slots_open: float = 0.0  # mean VM slots open for a job
    vms_up: float = 0.0
    vms_busy: float = 0.0  # mean VMs in a job
    cpu_busy_avg: float | None = None  # CPU busy %, mean; None: no sample records CPU
    cpu_busy_p95: float | None = None
    cpu_from: str = ""  # idle | load | mixed (load before the sampler recorded idle)
    pressure_normal: float | None = None  # shares of the samples, 0 to 1; None: no sample records the pressure level
    pressure_warn: float | None = None
    pressure_critical: float | None = None

    def line(self) -> str:
        """`24 h: 2.0 slots open, ...; CPU busy avg 23 %, p95 61 %; memory pressure normal 48 %, warn 52 %, critical 0 %`."""
        out = f"24 h: {self.slots_open:.1f} slots open, {self.vms_up:.1f} VMs up, {self.vms_busy:.1f} in a job"
        if self.cpu_busy_avg is not None:
            source = {"load": " (from load)", "mixed": " (partly from load)"}.get(self.cpu_from, "")
            out += f"; CPU busy{source} avg {self.cpu_busy_avg:.0f} %, p95 {self.cpu_busy_p95:.0f} %"
        if self.pressure_normal is not None:
            out += "; memory pressure " + ", ".join(f"{word} {(share or 0) * 100:.0f} %" for word, share in
                                                   (("normal", self.pressure_normal), ("warn", self.pressure_warn), ("critical", self.pressure_critical)))
        return out


class Host(Model):
    name: str = ""
    vms: list[HostVm] = []
    disk_gb: float | None = None  # free on the host's system volume
    vm_disk_gb: float | None = None  # used by the VMs and their images
    supervisor: str = ""  # up | down; "" when not read
    ledger_tail: list[dict[str, Any]] = []
    error: str = ""  # the host could not be read: why
    label: str = ""  # the host's runner label (mini, mini-pro, air); "" from a host without the gate line
    roles: list[str] = []  # from the hosts file
    slots: int | None = None  # VMs it runs at once
    golden: int | None = None  # the image version the host clones new VMs from; None: not read
    image: str = ""  # the fill of that image's caches (vN@YYYYmmddTHHMMZ, refreshed daily); "": not stamped or not read
    release_host: bool | None = None  # the host takes release jobs too (RELEASE_HOST=1), not only CI jobs
    gate: HostGate | None = None
    availability: str = ""  # offline | gated | busy | idle | online (up, gates unknown)
    reasons: list[str] = []  # why offline or gated
    warnings: list[str] = []  # e.g. softnet without setuid root: VMs still run, over NAT
    busy_slots: int = 0
    runners_online: int = 0  # its runners GitHub lists online
    jobs_24h: int = 0  # its self-hosted jobs of the last 24 h
    failed_24h: int = 0
    minutes_24h: float = 0.0
    cores: int | None = None  # the host's cores, from its newest sample; None: it records none
    mem_gb: float | None = None  # its memory
    vm_cpu: int | None = None  # cores of one VM
    vm_mem_gb: float | None = None  # memory of one VM
    history: list[HostPoint] = []  # the last 24 h, oldest first
    usage: HostUsage | None = None  # the same 24 h in numbers: slots, CPU busy, memory pressure; None without samples


class RateLimit(Model):
    """The core REST budget of the signed-in GitHub account (one account is shared by every Mac)."""

    remaining: int
    limit: int
    reset: str = ""  # ISO 8601 UTC

    def low(self) -> bool:
        return self.remaining < self.limit * LOW_BUDGET

    def line(self) -> str:
        return f"GitHub API budget: {self.remaining} of {self.limit} left" + (f", resets {self.reset[11:16]} UTC" if self.reset else "")


def rate_limit(gh: Any) -> RateLimit | None:
    """The budget, from `gh api rate_limit` (reading it costs nothing); None when GitHub did not answer."""
    data, why = gh.try_json(["api", "rate_limit"], timeout=TIMEOUT, retry=False)
    core = ((data or {}).get("resources") or {}).get("core") if not why else None
    if not isinstance(core, dict) or "remaining" not in core:
        return None
    return RateLimit(remaining=int(core["remaining"]), limit=int(core.get("limit") or 5000), reset=iso(float(core["reset"])) if core.get("reset") else "")


class HostEntry(Model):
    """One [[host]] of the hosts file."""

    name: str
    ssh: str
    hostname: str = ""
    roles: list[str] = []


class RunnersView(Model):
    runners: list[Runner] = []
    self_hosted_mac: str | None = None  # the repository variable SELF_HOSTED_MAC; None when not read
    jobs_now: list[JobNow] = []
    jobs_waiting: list[JobNow] = []  # queued for a runner of ours, the oldest first: not `started`, `elapsed_minutes` is the wait so far
    jobs_24h: Jobs24h = Jobs24h()
    hosted_macos: HostedMacos = HostedMacos()
    waits: Waits = Waits()
    speed_7d: Speed7d = Speed7d()
    host: Host | None = None  # the first --host (kept for readers of the first contract)
    hosts: list[Host] | None = None  # every --host
    golden_latest: int | None = None  # GOLDEN_VERSION of the checked-in host config; None: not read
    unread: list[str] = []  # what GitHub did not answer; the counts above are partial then
    rate_limit: RateLimit | None = None  # the account's remaining GitHub budget when this was read
    markdown: bool = Field(default=False, exclude=True)
    jobs: bool = Field(default=False, exclude=True)  # --jobs: the full job tables
    profile: Profile = Field(default_factory=Profile, exclude=True)

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        data = super().model_dump(**kwargs)
        if self.host is None:
            data.pop("host", None)
            data.pop("hosts", None)
        return data

    def render(self) -> list[str]:
        if self.hosts and not self.markdown and not self.jobs:
            return self.render_hosts()
        return self.render_full()

    def render_hosts(self) -> list[str]:
        """Host first: one line per Mac, what runs now, the last 24 h in a line, the 7-day waits and speed; the tables with --jobs."""
        out: list[str] = []
        hosts = self.hosts or []
        names = {key: h.name for h in hosts for key in (h.name, h.label) if key}
        width = max(len(h.name) for h in hosts)
        for host in hosts:
            roles = "+".join(w for w, r in (("CI", "runner-ci"), ("release", "runner-release")) if r in host.roles) or "no role"
            roles = f"{roles} only" if roles == "CI" else roles
            slots = f"{host.slots} slots" if host.slots is not None else "? slots"
            state = host_state(host, [j for j in self.jobs_now if names.get(j.host) == host.name])
            vms = f", VMs {' '.join(shown_image(v.golden, v.image, short=True) for v in host.vms)}" if host.vms else ""
            out.append(f"{host.name:<{width}}  {roles:<11}  {slots}  {state} · image {shown_image(host.golden, host.image)}{vms}")
            if host.usage is not None:
                out.append(f"{'':<{width}}  {host.usage.line()}")
        out.append(f"Latest VM image: {shown_image(self.golden_latest, latest_fill(hosts, self.golden_latest))}")
        out.append("")
        out.append("Running now:" + ("" if self.jobs_now else " nothing"))
        out.extend(f"  {names.get(j.host) or j.host or '-'}: {j.job} ({'#' + str(j.pr) if j.pr else j.branch or j.workflow}) {j.elapsed_minutes:.0f} min"
                   for j in self.jobs_now)
        d = self.jobs_24h
        waits = sorted(j.wait_minutes for j in d.jobs if j.wait_minutes is not None and not j.hosted)
        wait = "no wait measured" if not waits else f"wait median {statistics.median(waits):.1f}m, p90 {p90(waits):.1f}m"
        out.append(f"Last 24 h: {d.total} jobs, {d.failed} failed, {d.cancelled} cancelled; {wait}")
        out.extend(f"7 days, wait for a runner, {side}: {_wait(w)}" for side, w in (("self-hosted", self.waits.self_hosted), ("hosted", self.waits.hosted)))
        out.extend(f"7 days, same jobs, {side}: {_speed(s)}" for side, s in (("self-hosted", self.speed_7d.self_hosted), ("hosted", self.speed_7d.hosted)))
        out.extend(f"unread: {why}" for why in self.unread)
        if self.rate_limit is not None:
            out.append(self.rate_limit.line())
        out.append("The job tables, VMs and ledgers: sm status --runners --jobs")
        return out

    def render_full(self) -> list[str]:
        md = self.markdown
        out: list[str] = []

        def table(title: str, head: list[str], rows: list[list[str]], empty: str) -> None:
            out.append(f"### {title}" if md else f"{title}:")
            if not rows:
                out.append(f"  {empty}" if not md else empty)
                return
            if md:
                out.extend(["| " + " | ".join(head) + " |", "|" + "---|" * len(head), *("| " + " | ".join(r) + " |" for r in rows)])
            else:
                widths = [max(len(c) for c in col) for col in zip(head, *rows, strict=True)]
                out.extend("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in [head, *rows])

        online = sum(r.status == "online" for r in self.runners)
        busy = sum(r.busy for r in self.runners)
        gate = f"; {self.profile.gate_variable}={self.self_hosted_mac or 'unread'}" if self.profile.gate_variable else ""
        out.append(f"Runners: {online} of {len(self.runners)} online, {busy} busy{gate}")
        table("Self-hosted runners", ["NAME", "HOST", "STATUS", "BUSY", "LABELS"],
              [[r.name, r.host or "-", r.status, "busy" if r.busy else "idle", ",".join(r.labels)] for r in self.runners], "none registered")
        table(f"Running now on {self.profile.shown}", ["RUN", "HOST", "WORKFLOW", "JOB", "PR/BRANCH", "ACTOR", "ELAPSED"],
              [[str(j.run), j.host or "-", j.workflow, j.job, f"#{j.pr}" if j.pr else j.branch, j.actor, f"{j.elapsed_minutes:.0f}m"]
               for j in self.jobs_now], "nothing")
        d = self.jobs_24h
        table(f"Last 24 h on {self.profile.shown}: {d.total} jobs, {d.succeeded} succeeded, {d.failed} failed, {d.cancelled} cancelled",
              ["STARTED", "RUNNER", "MIN", "WAIT", "RESULT", "WORKFLOW", "JOB"],
              [[j.started, j.runner or "-", f"{j.minutes:.1f}", "-" if j.wait_minutes is None else f"{j.wait_minutes:.1f}", j.conclusion,
                j.workflow, j.job] for j in d.jobs], "no jobs")
        h = self.hosted_macos
        wait = "no hosted macOS job started" if h.wait_minutes_median is None else f"median {h.wait_minutes_median:.1f}m, max {h.wait_minutes_max:.1f}m"
        out.append(f"Hosted macOS now: {h.queued} queued; queue wait over 24 h: {wait}")
        out.extend(f"Wait for a runner, 7 days, {side}: {_wait(w)}" for side, w in (("self-hosted", self.waits.self_hosted), ("hosted", self.waits.hosted)))
        out.extend(f"Same jobs, 7 days, {side}: {_speed(s)}" for side, s in (("self-hosted", self.speed_7d.self_hosted), ("hosted", self.speed_7d.hosted)))
        hosts = self.hosts or ([self.host] if self.host else [])
        latest = shown_image(self.golden_latest, latest_fill(hosts, self.golden_latest))
        for host in hosts:
            if host.error:
                out.append(f"Host {host.name}: offline: not read: {host.error}")
                continue
            disk = "unknown" if host.disk_gb is None else f"{host.disk_gb:.1f} GB"
            out.append(availability_line(host))
            out.extend(f"  {'gated' if host.availability == 'gated' else 'note'}: {why}" for why in host.reasons)
            out.extend(f"  warning: {why}" for why in host.warnings)
            out.append(f"  supervisor {host.supervisor}, free disk {disk}; 24 h: {host.jobs_24h} jobs, {host.failed_24h} failed, "
                       f"{host.minutes_24h:.0f} min")
            out.append(f"  image {shown_image(host.golden, host.image)}, latest {latest}")
            table("VMs", ["NAME", "AGE", "IMAGE", "JOB"],
                  [[v.name, f"{v.age_minutes}m", shown_image(v.golden, v.image), v.job or "idle"] for v in host.vms], "none running")
            out.extend(f"  ledger: {json.dumps(line, separators=(',', ':'))}" for line in host.ledger_tail)
        out.extend(f"unread: {why}" for why in self.unread)
        if self.rate_limit is not None:
            out.append(self.rate_limit.line())
        return out


def host_state(host: Host, jobs: list[JobNow]) -> str:
    """`waiting: memory ...`, `busy 2/2: job (#PR) 4 min, ...`, `idle`, `offline (reason)`."""
    if host.error or host.availability == "offline":
        return f"offline ({'; '.join(host.reasons) or host.error or 'not read'})"
    note = "".join(f" · {why}" for why in host.warnings)
    if host.availability == "gated":
        return "waiting: " + " · ".join(host.reasons) + note
    if host.availability == "busy":
        running = ", ".join([*(f"{j.job} ({'#' + str(j.pr) if j.pr else j.branch}) {j.elapsed_minutes:.0f} min" for j in jobs), *elsewhere(host, jobs)])
        return f"busy {host.busy_slots}/{host.slots}" + (f": {running}" if running else "") + note
    return ("idle" if host.availability == "idle" else "online (gates unknown)") + note


def elsewhere(host: Host, jobs: list[JobNow]) -> list[str]:
    """The jobs a VM of HOST names itself that are not among JOBS: another of our repositories has the slot."""
    known = {str(j.run) for j in jobs}
    return [f"{v.job.split('  ')[0]} (another repository)" for v in host.vms if (run := re.search(r"  run (\d+)$", v.job)) and run[1] not in known]


def _wait(w: Wait) -> str:
    return "no job" if w.median_minutes is None else f"median {w.median_minutes:.1f}m, p90 {w.p90_minutes:.1f}m over {w.jobs} jobs"


def _speed(s: Speed) -> str:
    run = "-" if s.run_median_minutes is None else f"{s.run_median_minutes:.1f}m"
    wait = "-" if s.wait_median_minutes is None else f"{s.wait_median_minutes:.1f}m"
    return f"median run {run}, median wait {wait} over {s.runs} green jobs"


def iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def minutes(start: str | None, end: str | None) -> float:
    a, b = epoch(start), epoch(end)
    return round((b - a) / 60, 1) if a is not None and b is not None and b >= a else 0.0


def wait_of(job: dict[str, Any]) -> float | None:
    c, s = epoch(job.get("created_at")), epoch(job.get("started_at"))
    return round((s - c) / 60, 1) if c is not None and s is not None and s >= c else None


def label_of(job: dict[str, Any], own: tuple[str, ...]) -> str:
    """The self-hosted label a job asked for, else its hosted macOS label, else ""."""
    labels = [str(x) for x in job.get("labels") or []]
    if found := next((x for x in own if x in labels), ""):
        return found
    if "self-hosted" in labels:
        return ""
    return next((x for x in labels if x.lower().startswith("macos")), "")


def is_hosted(label: str, own: tuple[str, ...]) -> bool:
    return bool(label) and label not in own


def host_of(runner_name: str | None) -> str:
    found = RUNNER_NAME.match(runner_name or "")
    return found["host"] if found else ""


def p90(values: list[float]) -> float:
    return quantile(values, 0.9)


def quantile(values: list[float], share: float) -> float:
    """Nearest rank: the value at round(share * (n - 1)) of the sorted values."""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(share * (len(ordered) - 1)))]


# ----------------------------------------------------------------------------- GitHub reads
RUN_KEYS = ("id", "name", "head_branch", "created_at", "status")
JOB_KEYS = ("name", "labels", "status", "conclusion", "created_at", "started_at", "completed_at", "runner_name")


def compact_run(run: dict[str, Any]) -> dict[str, Any]:
    out = {k: run.get(k) for k in RUN_KEYS}
    prs = run.get("pull_requests") or []
    out["pr"] = int(prs[0]["number"]) if prs and prs[0].get("number") else None
    out["actor"] = str((run.get("triggering_actor") or run.get("actor") or {}).get("login") or "")
    return out


def compact_jobs(jobs: list[dict[str, Any]], own: tuple[str, ...]) -> list[dict[str, Any]]:
    return [{k: j.get(k) for k in JOB_KEYS} for j in jobs if label_of(j, own)]  # only the jobs on a counted label or a hosted macOS image are kept


def list_runs(gh: Any, repo: str, since: float, now: float, unread: list[str]) -> list[dict[str, Any]]:
    """Runs created from SINCE to now, one day at a time (GitHub lists at most 1000 per filter)."""
    runs: dict[int, dict[str, Any]] = {}
    start = since
    while start < now:
        end = min(start + DAY, now + 60)
        for page in range(1, PAGES + 1):
            data, why = gh.try_json(["api", f"repos/{repo}/actions/runs?per_page=100&page={page}&created={iso(start)}..{iso(end)}"],
                                    timeout=TIMEOUT, retry=False)
            if why:
                unread.append(f"workflow runs: {why}")
                return list(runs.values())
            got = (data or {}).get("workflow_runs") or []
            runs.update({int(r["id"]): compact_run(r) for r in got if r.get("id")})
            if len(got) < 100:
                break
        start = end
    return list(runs.values())


MEMO: dict[str, dict[str, Any]] = {}
"""url -> {etag, body} of the conditional reads of this process; saved in the jobs cache, so a later sm asks with If-None-Match."""
STATS = {"calls": 0, "not_modified": 0}


def conditional(gh: Any, url: str) -> tuple[Any, str]:
    """`gh api URL` as a conditional request: with the ETag of the last answer a 304 comes back, which GitHub does not count
    against the rate limit, and the kept body is used. (body, "") or (None, why)."""
    known = MEMO.get(url)
    args = ["api", url, "-i", *(["-H", f"If-None-Match: {known['etag']}"] if known else [])]
    res = gh.run(args, TIMEOUT, retry=False)
    STATS["calls"] += 1
    text = res.out.replace("\r\n", "\n")
    head, _, body = text.partition("\n\n")
    status = head.split("\n", 1)[0].split()
    if len(status) < 2 or not status[0].startswith("HTTP/"):  # no header block (a fake, or an old gh): the whole output is the body
        if res.rc:
            return None, gh.why(res)
        try:
            return (json.loads(text) if text.strip() else None), ""
        except ValueError:
            return None, f"gh printed no JSON: {text.strip()[:120]!r}"
    if status[1] == "304" and known:
        STATS["not_modified"] += 1
        return known["body"], ""
    if not status[1].startswith("2"):
        return None, gh.why(res) if res.rc else f"HTTP {status[1]}"
    try:
        data = json.loads(body) if body.strip() else None
    except ValueError:
        return None, f"gh printed no JSON: {body.strip()[:120]!r}"
    etag = next((line.split(":", 1)[1].strip() for line in head.split("\n")[1:] if line.lower().startswith("etag:")), "")
    if etag:
        MEMO[url] = {"etag": etag, "body": data}
    return data, ""


def kept_etags(known: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The ETags worth keeping: every read but the jobs of a run that is done (those are never asked again)."""
    def open_run(url: str) -> bool:
        match = re.search(r"/actions/runs/(\d+)/jobs", url)
        return match is None or not known.get(match[1], {}).get("done")

    return {url: memo for url, memo in MEMO.items() if open_run(url)}


def fetch_jobs(gh: Any, repo: str, run: dict[str, Any], refresh: bool, own: tuple[str, ...] = ()) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    """The run's macOS jobs (None when GitHub did not answer); REFRESH also reads the run itself again."""
    if refresh:
        data, why = gh.try_json(["api", f"repos/{repo}/actions/runs/{run['id']}"], timeout=TIMEOUT, retry=False)
        if why:
            return run, None
        run = compact_run(data or {}) if (data or {}).get("id") else run
    data, why = conditional(gh, f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100&filter=latest")
    return run, (None if why else compact_jobs((data or {}).get("jobs") or [], own))


def load(path: Path | None) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text()) if path else {}
        return data if isinstance(data.get("runs"), dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def save(path: Path | None, data: dict[str, Any]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f"{path.name}.{time.time_ns()}.partial")
        partial.write_text(json.dumps(data, separators=(",", ":")))
        partial.replace(path)
    except OSError:
        pass


def read_runs(gh: Any, repo: str, now: float, cache: Path | None, unread: list[str], own: tuple[str, ...] = (), refresh: bool = True) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Every run of the last 7 days (and any still open) with its macOS jobs; finished runs come from CACHE."""
    kept = load(cache)
    known: dict[str, dict[str, Any]] = {k: v for k, v in kept["runs"].items() if (epoch(v["run"].get("created_at")) or 0) >= now - WEEK
                                         or not v.get("done")} if kept else {}
    if not refresh:  # a low budget: what the cache has, said so
        unread.append("jobs: GitHub budget low, showing the cached jobs without refreshing them")
        return [(v["run"], v["jobs"]) for v in known.values()]
    since = max(now - WEEK, float(kept.get("listed_until") or 0) - 3600) if kept else now - WEEK
    listed = list_runs(gh, repo, since, now, unread)
    todo: list[tuple[dict[str, Any], bool]] = []
    for run in listed:
        entry = known.get(str(run["id"]))
        if entry is None or not entry.get("done"):
            todo.append((run, False))
    seen = {str(r["id"]) for r in listed}
    todo += [(v["run"], True) for k, v in known.items() if not v.get("done") and k not in seen]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        answers = list(pool.map(lambda item: fetch_jobs(gh, repo, item[0], item[1], own), todo))
    if failed := sum(1 for _, jobs in answers if jobs is None):
        unread.append(f"jobs of {failed} of {len(todo)} runs")
    for run, jobs in answers:
        if jobs is not None:
            done = run.get("status") == "completed" and all(j.get("status") == "completed" for j in jobs)
            known[str(run["id"])] = {"run": run, "jobs": jobs, "done": done}
    if not any(why.startswith("workflow runs") for why in unread):
        save(cache, {"listed_until": now, "runs": known, "etags": kept_etags(known)})
    return [(v["run"], v["jobs"]) for v in known.values()]


def collect(gh: Any, repo: str, now: float, cache: Path | None = None, profile: Profile | None = None, refresh: bool = True) -> RunnersView:
    """Every field from the GitHub API: the runner list, the gate variable, then the jobs of the runs of 7 days."""
    profile = profile or Profile()
    unread: list[str] = []
    MEMO.clear()
    MEMO.update(load(cache).get("etags") or {})
    data, why = conditional(gh, f"repos/{repo}/actions/runners?per_page=100")
    if why:
        unread.append(f"runners: {why} (listing runners needs admin rights on the repository)")
    runners = [Runner(name=str(r.get("name") or ""), labels=[str(x.get("name")) for x in r.get("labels") or []],
                      status="online" if r.get("status") == "online" else "offline", busy=bool(r.get("busy")),
                      host=host_of(r.get("name")))
               for r in (data or {}).get("runners") or []]
    value: str | None = None
    if profile.gate_variable:
        gate, why = conditional(gh, f"repos/{repo}/actions/variables/{profile.gate_variable}")
        if why:
            unread.append(f"{profile.gate_variable}: {why}")
        value = None if why else str((gate or {}).get("value") or "")
    view = RunnersView(runners=runners, self_hosted_mac=value, unread=unread, profile=profile)
    runs = read_runs(gh, repo, now, cache, unread, profile.labels, refresh)
    view.unread = unread  # read_runs adds to it: the view holds a copy made before
    day: list[JobDone] = []
    waits: dict[bool, list[float]] = {True: [], False: []}
    green: list[tuple[str, bool, float, float | None]] = []  # name, hosted, minutes, wait of a green job of 7 days
    queue_waits: list[float] = []
    waiting: list[tuple[str, JobNow]] = []  # since when, the job
    for run, jobs in runs:
        for job in jobs:
            label = label_of(job, profile.labels)
            hosted = is_hosted(label, profile.labels)
            status, started = str(job.get("status") or ""), job.get("started_at")
            if status == "queued" and hosted:
                view.hosted_macos.queued += 1
            if status in ("in_progress", "queued") and not hosted:
                runs_now, since = status == "in_progress", started if status == "in_progress" else job.get("created_at") or started
                open_job = JobNow(run=int(run["id"]), job=str(job.get("name") or ""), repo=repo, label=label, started=str(started or "") if runs_now else "",
                                  workflow=str(run.get("name") or ""), branch=str(run.get("head_branch") or ""), pr=run.get("pr"),
                                  actor=str(run.get("actor") or ""), elapsed_minutes=minutes(since, iso(now)),
                                  runner=str(job.get("runner_name") or ""), host=host_of(job.get("runner_name")))
                if runs_now:
                    view.jobs_now.append(open_job)
                else:
                    waiting.append((str(since or ""), open_job))
            if job.get("conclusion") == "skipped":  # it never ran: not a job, and its zero wait would pull the medians down
                continue
            s = epoch(started)
            if s is None or s < now - WEEK:
                continue
            wait = wait_of(job)
            if wait is not None:
                waits[hosted].append(wait)
                if hosted and s >= now - DAY:
                    queue_waits.append(wait)
            if status != "completed":
                continue
            if job.get("conclusion") == "success":
                green.append((str(job.get("name") or ""), hosted, minutes(started, job.get("completed_at")), wait))
            if s >= now - DAY:
                day.append(JobDone(job=str(job.get("name") or ""), repo=repo, label=label, conclusion=str(job.get("conclusion") or ""),
                                   started=str(started), minutes=minutes(started, job.get("completed_at")), wait_minutes=wait,
                                   runner=str(job.get("runner_name") or ""), hosted=hosted, run=int(run["id"]),
                                   workflow=str(run.get("name") or ""), branch=str(run.get("head_branch") or ""), host=host_of(job.get("runner_name"))))
    view.jobs_now.sort(key=lambda j: j.started)
    view.jobs_waiting = [job for _, job in sorted(waiting, key=lambda pair: pair[0])]
    done = sorted(day, key=lambda j: j.started, reverse=True)
    own = [j for j in done if not j.hosted]
    view.jobs_24h = Jobs24h(total=len(own), succeeded=sum(j.conclusion == "success" for j in own), failed=sum(j.conclusion == "failure" for j in own),
                            cancelled=sum(j.conclusion == "cancelled" for j in own), jobs=done)
    if queue_waits:
        view.hosted_macos.wait_minutes_median = round(statistics.median(queue_waits), 1)
        view.hosted_macos.wait_minutes_max = round(max(queue_waits), 1)
    both = {name for name, hosted, _, _ in green if hosted} & {name for name, hosted, _, _ in green if not hosted}
    for hosted, side in ((True, "hosted"), (False, "self_hosted")):
        w = waits[hosted]
        setattr(view.waits, side, Wait(median_minutes=round(statistics.median(w), 1) if w else None, p90_minutes=round(p90(w), 1) if w else None,
                                       jobs=len(w)))
        same = [(m, wait) for name, h, m, wait in green if h == hosted and name in both]
        ran, waited = [m for m, _ in same], [wait for _, wait in same if wait is not None]
        setattr(view.speed_7d, side, Speed(wait_median_minutes=round(statistics.median(waited), 1) if waited else None,
                                           run_median_minutes=round(statistics.median(ran), 1) if ran else None, runs=len(same)))
    return view


# ----------------------------------------------------------------------------- VM hosts
def read_host(sh: Any, name: str, ssh_host: str, profile: Profile | None = None, now: float | None = None) -> Host:
    """One read-only call of the supervisor's `runner-status --host-json` and `df`: over SSH, or here for `localhost`."""
    command = host_command(profile or Profile())
    argv = ["/bin/sh", "-c", command] if ssh_host in LOCAL else ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh_host, command]
    try:
        lines = [line for line in sh(argv, timeout=30).splitlines() if line.strip()]
        data = json.loads(lines[0])
        # Optional stamp metadata cannot make a readable host or VM disappear.
        for item in [data, *(data.get("vms") or [])]:
            if isinstance(item, dict) and not isinstance(item.get("image"), str):
                item.pop("image", None)
        free = float(lines[1]) / 1048576 if len(lines) > 1 and lines[1].strip().isdigit() else None
        host = Host(name=name, vms=[HostVm(**v) for v in data.get("vms") or []], disk_gb=None if free is None else round(free, 1),
                    vm_disk_gb=data.get("disk_gb"), supervisor="up" if data.get("supervisor") == "up" else "down",
                    ledger_tail=list(data.get("ledger_tail") or [])[-10:], image=data.get("image") or "")
        sizes_and_history(host, list(data.get("samples") or []), now)
        if found := next((line for line in lines[1:] if line.startswith("gate ")), None):
            gates(host, found)
        return host
    except (RuntimeError, ValueError, TypeError, AttributeError, IndexError) as error:
        return Host(name=name, error=str(error)[:200])


STALE_SAMPLE = 900  # seconds: a newest sample older than this means the host's sampler stopped


def sizes_and_history(host: Host, samples: list[dict[str, Any]], now: float | None = None) -> None:
    """The host's sizes from its newest sample, and its VM slots over the 24 h before it, in quarter hours."""
    timed = sorted(((at, s) for s in samples if (at := epoch(s.get("ts"))) is not None), key=lambda pair: pair[0])
    if not timed:
        return
    end, newest = timed[-1]
    host.cores, host.vm_cpu = newest.get("cores"), newest.get("vm_cpu")
    host.mem_gb = None if newest.get("mem_mb") is None else round(newest["mem_mb"] / 1024, 1)
    host.vm_mem_gb = None if newest.get("vm_mem_mb") is None else round(newest["vm_mem_mb"] / 1024, 1)
    points: dict[int, list[tuple[float, float, float, float]]] = {}
    loads: dict[int, list[dict[str, Any]]] = {}
    for at, s in timed:
        if at <= end - DAY:
            continue
        slots, used = s.get("slots") or 0, s.get("vms") or 0
        row = (slots, slots if s.get("gate", "open") == "open" else min(used, slots), used, s.get("busy") or 0)
        points.setdefault(int(at) // BUCKET * BUCKET, []).append(row)
        loads.setdefault(int(at) // BUCKET * BUCKET, []).append(s)
    for start, rows in sorted(points.items()):
        slots, available, used, busy = (round(sum(column) / len(rows), 2) for column in zip(*rows, strict=True))
        cpu, source = cpu_of(loads[start])
        warn, critical = pressure_of(loads[start])
        host.history.append(HostPoint(at=iso(start), slots=slots, available=available, used=used, busy=busy,
                                      cpu_busy=None if cpu is None else round(statistics.fmean(cpu), 1), cpu_from=source,
                                      pressure_warn=warn, pressure_critical=critical))
    age = (time.time() if now is None else now) - end
    if age > STALE_SAMPLE:  # old numbers must not read as the last 24 h
        host.warnings.append(f"sampler: newest sample {age / 60:.0f} min old; no 24 h figures")
        return
    host.usage = usage_of([s for at, s in timed if at > end - DAY])


def cpu_busy(sample: dict[str, Any]) -> tuple[float | None, str]:
    """One sample's CPU busy %: 100 - its idle %, or (older samples) its 1-minute load per core, capped at 100."""
    idle, load, cores = sample.get("cpu_idle"), sample.get("load1"), sample.get("cores")
    if isinstance(idle, int | float):
        return max(0.0, min(100.0, 100.0 - idle)), "idle"
    if isinstance(load, int | float) and isinstance(cores, int) and cores > 0:
        return min(100.0, 100.0 * load / cores), "load"
    return None, ""


def cpu_of(samples: list[dict[str, Any]]) -> tuple[list[float] | None, str]:
    """The CPU busy % of the samples that record it and where it came from: idle, load or mixed; None: none records it."""
    read = [(value, source) for value, source in map(cpu_busy, samples) if value is not None]
    if not read:
        return None, ""
    sources = {source for _, source in read}
    return [value for value, _ in read], sources.pop() if len(sources) == 1 else "mixed"


PRESSURE_WARN, PRESSURE_CRITICAL = 2, 4  # kern.memorystatus_vm_pressure_level: 1 normal, 2 warn, 4 critical


def pressure_of(samples: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    """Shares (0 to 1) of the samples at memory pressure warn and at critical; None: no sample records the level."""
    levels = [s["pressure"] for s in samples if isinstance(s.get("pressure"), int)]
    if not levels:
        return None, None
    return (round(sum(1 for v in levels if PRESSURE_WARN <= v < PRESSURE_CRITICAL) / len(levels), 3),
            round(sum(1 for v in levels if v >= PRESSURE_CRITICAL) / len(levels), 3))


def usage_of(samples: list[dict[str, Any]]) -> HostUsage | None:
    """The window's slots, CPU busy (mean and p95) and memory pressure shares, over every sample in it."""
    if not samples:
        return None
    slots = [(s.get("slots") or 0, s.get("vms") or 0) for s in samples]
    usage = HostUsage(samples=len(samples), slots_open=round(statistics.fmean(n if s.get("gate", "open") == "open" else min(u, n)
                                                                              for s, (n, u) in zip(samples, slots, strict=True)), 2),
                      vms_up=round(statistics.fmean(u for _, u in slots), 2), vms_busy=round(statistics.fmean(s.get("busy") or 0 for s in samples), 2))
    cpu, usage.cpu_from = cpu_of(samples)
    if cpu:
        usage.cpu_busy_avg, usage.cpu_busy_p95 = round(statistics.fmean(cpu), 1), round(quantile(cpu, 0.95), 1)
    warn, critical = pressure_of(samples)
    if warn is not None and critical is not None:
        usage.pressure_warn, usage.pressure_critical, usage.pressure_normal = warn, critical, max(0.0, round(1 - warn - critical, 3))
    return usage


def _int(text: str) -> int | None:
    return int(text) if text.isdigit() else None


def gates(host: Host, line: str) -> None:
    """The `gate KEY=VALUE...` line of GATE_SCRIPT into the host's gate, slots, label and release role."""
    pairs = dict(word.split("=", 1) for word in line.split()[1:] if "=" in word)
    host.gate = HostGate(pressure=_int(pairs.get("pressure", "")), swap_mb=_int(pairs.get("swap_mb", "")),
                         swap_limit_mb=_int(pairs.get("swap_limit_mb", "")), min_available_mb=_int(pairs.get("min_available_mb", "")),
                         avail_mb=_int(pairs.get("avail_mb", "")),
                         memory=pairs.get("memory", ""), power_gate=pairs.get("power_gate") == "1",
                         ac_power={"yes": True, "no": False}.get(pairs.get("ac", "")), idle_seconds=_int(pairs.get("idle", "")),
                         idle_min_seconds=_int(pairs.get("idle_min", "")) or 0, softnet=pairs.get("softnet", ""), drain=pairs.get("drain") == "yes")
    host.slots, host.label = _int(pairs.get("slots", "")), pairs.get("label", "")
    host.release_host = {"1": True, "0": False}.get(pairs.get("release", ""))
    host.golden = _int(pairs.get("golden", ""))


def golden_of(path: object) -> int | None:
    """GOLDEN_VERSION of a host config script (the checked-in one); None without the file or the line."""
    if not path:
        return None
    try:
        text = Path(str(path)).expanduser().read_text()
    except (OSError, ValueError):
        return None
    found = re.search(r"^GOLDEN_VERSION=(\d+)\b", text, re.MULTILINE)
    return int(found[1]) if found else None


def shown_golden(version: int | None) -> str:
    return "?" if version is None else f"v{version}"


STAMP = re.compile(r"v(?P<version>[0-9]+)@(?P<at>[0-9]{8}T[0-9]{4}Z)")  # one fill of an image's caches, UTC
STALE_HOURS = 48  # GOLDEN_STALE_HOURS in the host config: the daily refresh has missed two days


def fill_time(version: int | None, stamp: str) -> datetime | None:
    """An invalid stamp or one for a different version cannot date this image."""
    found = STAMP.fullmatch(stamp)
    if not found or found["version"] != str(version):
        return None
    try:
        return datetime.strptime(found["at"], "%Y%m%dT%H%MZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def shown_image(version: int | None, stamp: str, *, short: bool = False, now: float | None = None) -> str:
    """Show the image version with the UTC cache fill time when known, marking a stale fill."""
    at = fill_time(version, stamp)
    if at is None:
        return shown_golden(version)
    text = f"v{version}@{at:%m-%d}" if short else f"v{version}@{at:%m-%d %H:%M}"
    stale = (time.time() if now is None else now) - at.timestamp() >= STALE_HOURS * 3600
    return f"{text} stale" if stale else text


def latest_fill(hosts: list[Host], version: int | None) -> str:
    """Newest reported cache fill for the configured image version. Fixed-width UTC stamps sort by time."""
    return max((h.image for h in hosts if h.golden == version and fill_time(version, h.image) is not None), default="")


def listed_hosts(path: object) -> list[HostEntry]:
    """The [[host]] entries of a hosts file (TOML); none without it, or when it does not parse."""
    if not path:
        return []
    try:
        data = tomllib.loads(Path(str(path)).expanduser().read_text())
        return [HostEntry(**entry) for entry in data.get("host") or []]
    except (OSError, ValueError, TypeError):
        return []


def is_this_mac(entry: HostEntry, here: str) -> bool:
    return bool(entry.hostname) and entry.hostname.lower() == here.split(".")[0].lower()


def availability(host: Host, view: RunnersView) -> Host:
    """Offline, gated (and why), busy or idle, from the host's answer, its runners on GitHub and its jobs of 24 h."""
    host.reasons, host.warnings = [], []
    own = [j for j in view.jobs_24h.jobs if not j.hosted and host.label and j.host == host.label]
    host.jobs_24h, host.failed_24h = len(own), sum(j.conclusion == "failure" for j in own)
    host.minutes_24h = round(sum(j.minutes for j in own), 1)
    host.runners_online = sum(r.status == "online" for r in view.runners if host.label and r.host == host.label)
    taken = {j.runner for j in view.jobs_now}  # a VM names its job a moment after GitHub does
    host.busy_slots = sum(bool(v.job) or v.name in taken for v in host.vms)
    if host.error or host.supervisor != "up":
        host.availability = "offline"
        host.reasons = [f"not read: {host.error}" if host.error else "supervisor down"]
        return host
    gate = host.gate
    if gate is not None:
        if gate.memory == "low" and (host.slots is None or len(host.vms) < host.slots):  # with every VM up no other one starts
            host.reasons.append(gate.memory_reason())
        if gate.power_gate and gate.ac_power is False:
            host.reasons.append("AC: on battery")
        if gate.power_gate and gate.idle_seconds is not None and gate.idle_seconds < gate.idle_min_seconds:
            host.reasons.append(f"idle: in use (idle {gate.idle_seconds // 60} of {gate.idle_min_seconds // 60} min)")
        if gate.drain:
            host.reasons.append("drain: the supervisor finishes its jobs for a restart")
        if gate.softnet and gate.softnet != "ok":
            host.warnings.append(f"softnet {gate.softnet}: new VMs fall back to NAT")
    waiting = len(host.vms) - host.busy_slots
    full = host.slots is not None and host.busy_slots >= host.slots
    if host.busy_slots and (full or not waiting):
        host.availability = "busy"
    elif host.reasons and not waiting:
        host.availability = "gated"
    elif host.busy_slots:
        host.availability = "busy"
    else:
        host.availability = "idle" if gate is not None else "online"
    return host


def availability_line(host: Host) -> str:
    """`Host NAME (LABEL): STATE, N of M slots busy, K runners online; ROLES`."""
    label = f" ({host.label})" if host.label and host.label != host.name else ""
    slots = f", {host.busy_slots} of {host.slots} slots busy" if host.slots is not None else ""
    roles = f"; {', '.join(host.roles)}" if host.roles else ""
    return f"Host {host.name}{label}: {host.availability or 'unknown'}{slots}, {host.runners_online} runners online{roles}"


def gather(gh: Any, sh: Any, repo: str, now: float, *, cache: Path | None, profile: Profile, hosts_file: object = None,
           hosts: list[str] | None = None, destinations: dict[str, str] | None = None, here: str = "", spare: bool = False,
           golden_config: object = None) -> RunnersView:
    """The whole view: GitHub, then every host at once, each with its availability.

    Hosts: `hosts` (an override, by name), else every runner host of `hosts_file`. A host's ssh destination: from
    `destinations`, else the file's `ssh` alias, else its name; `localhost` when the file's `hostname` is this Mac (`here`)."""
    budget = rate_limit(gh)
    view = collect(gh, repo, now, cache, profile, refresh=not (spare and budget is not None and budget.low()))
    view.rate_limit = budget
    view.golden_latest = golden_of(golden_config)
    listed = {entry.name: entry for entry in listed_hosts(hosts_file)}
    where = destinations or {}

    def destination(name: str) -> str:
        if name in where:
            return where[name]
        entry = listed.get(name)
        return name if entry is None else ("localhost" if is_this_mac(entry, here) else entry.ssh)

    names = hosts or [name for name, entry in listed.items() if set(entry.roles) & set(RUNNER_ROLES)]
    if names:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            view.hosts = list(pool.map(lambda name: read_host(sh, name, destination(name), profile, now), names))
        for host in view.hosts:
            host.roles = list(listed[host.name].roles) if host.name in listed else []
            availability(host, view)
        view.host = view.hosts[0]
    return view
