"""The self-hosted runners of the Core repository and their jobs (`sm status --runners`). Read-only and lock-free.

From the GitHub API: the repository's self-hosted runners; the repository variable SELF_HOSTED_MAC; the jobs running now
on the VM labels (`heinzel-mac` for release jobs, `heinzel-mac-ci` for CI jobs, plus a host label such as `mini-pro`);
the macOS jobs of the last 24 hours, self-hosted and hosted, with duration, wait and runner; the hosted macOS queue now;
and over 7 days the waits for a runner and, for the green jobs whose name ran on both sides, the median duration and
wait. Each `--host NAME` adds one VM host over one read-only call of the supervisor's `runner-status --host-json` (over
SSH; `localhost` runs it on this machine): VMs, free disk, supervisor state and the tail of its job ledger.

The jobs of a finished run never change, so they are kept in the state directory (status-runner-jobs.json) and only
new or unfinished runs are read again; the first read of 7 days costs about one GitHub call per run.

The `--format json` shape is a contract (the heinzel-sm plugin reads it); docs/status-runners.md has the example.
Keep the field names stable; add fields, never rename them."""

from __future__ import annotations

import json
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from steuermaschine.models import Model

LABEL = "heinzel-mac"  # the shared label of every VM host; Core's runs-on asks for it
CI_LABEL = "heinzel-mac-ci"  # Core's CI jobs ask for it; every VM host registers it, the CI-only MacBook Air too
SELF_HOSTED = (LABEL, CI_LABEL, "mini-pro", "mini", "air")  # then host labels: a job that asked for one host
RUNNER_NAME = re.compile(r"^ghr-(?P<host>.+)-\d+-\d{8}-\d{6}$")  # ghr-HOST-SLOT-YYYYmmdd-HHMMSS
HOSTED = "macos-latest"
GATE = "SELF_HOSTED_MAC"
STATUS_SCRIPT = '"$HOME/Library/Application Support/gh-vm-runner/bin/runner-status" --host-json'
FREE_KB = "df -k / | awk 'NR==2 {print $4}'"
HOST_COMMAND = f"{STATUS_SCRIPT} && {FREE_KB}"
LOCAL = ("localhost", "local")
MAX_HOSTS = 4
DAY = 86400
WEEK = 7 * DAY
PAGES = 10  # GitHub lists at most 1000 runs per filter, so 7 days are read one day at a time
TIMEOUT = 20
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


class Host(Model):
    name: str = ""
    vms: list[HostVm] = []
    disk_gb: float | None = None  # free on the host's system volume
    vm_disk_gb: float | None = None  # used by the VMs and their images
    supervisor: str = ""  # up | down; "" when not read
    ledger_tail: list[dict[str, Any]] = []
    error: str = ""  # the host could not be read: why


class RunnersView(Model):
    runners: list[Runner] = []
    self_hosted_mac: str | None = None  # the repository variable SELF_HOSTED_MAC; None when not read
    jobs_now: list[JobNow] = []
    jobs_24h: Jobs24h = Jobs24h()
    hosted_macos: HostedMacos = HostedMacos()
    waits: Waits = Waits()
    speed_7d: Speed7d = Speed7d()
    host: Host | None = None  # the first --host (kept for readers of the first contract)
    hosts: list[Host] | None = None  # every --host
    unread: list[str] = []  # what GitHub did not answer; the counts above are partial then
    markdown: bool = Field(False, exclude=True)

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        data = super().model_dump(**kwargs)
        if self.host is None:
            data.pop("host", None)
            data.pop("hosts", None)
        return data

    def render(self) -> list[str]:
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
        out.append(f"Runners: {online} of {len(self.runners)} online, {busy} busy; {GATE}={self.self_hosted_mac or 'unread'}")
        table("Self-hosted runners", ["NAME", "HOST", "STATUS", "BUSY", "LABELS"],
              [[r.name, r.host or "-", r.status, "busy" if r.busy else "idle", ",".join(r.labels)] for r in self.runners], "none registered")
        table(f"Running now on {LABEL}", ["RUN", "HOST", "WORKFLOW", "JOB", "PR/BRANCH", "ACTOR", "ELAPSED"],
              [[str(j.run), j.host or "-", j.workflow, j.job, f"#{j.pr}" if j.pr else j.branch, j.actor, f"{j.elapsed_minutes:.0f}m"]
               for j in self.jobs_now], "nothing")
        d = self.jobs_24h
        table(f"Last 24 h on {LABEL}: {d.total} jobs, {d.succeeded} succeeded, {d.failed} failed, {d.cancelled} cancelled",
              ["STARTED", "RUNNER", "MIN", "WAIT", "RESULT", "WORKFLOW", "JOB"],
              [[j.started, j.runner or "-", f"{j.minutes:.1f}", "-" if j.wait_minutes is None else f"{j.wait_minutes:.1f}", j.conclusion,
                j.workflow, j.job] for j in d.jobs], "no jobs")
        h = self.hosted_macos
        wait = "no hosted macOS job started" if h.wait_minutes_median is None else f"median {h.wait_minutes_median:.1f}m, max {h.wait_minutes_max:.1f}m"
        out.append(f"Hosted macOS now: {h.queued} queued; queue wait over 24 h: {wait}")
        out.extend(f"Wait for a runner, 7 days, {side}: {_wait(w)}" for side, w in (("self-hosted", self.waits.self_hosted), ("hosted", self.waits.hosted)))
        out.extend(f"Same jobs, 7 days, {side}: {_speed(s)}" for side, s in (("self-hosted", self.speed_7d.self_hosted), ("hosted", self.speed_7d.hosted)))
        for host in self.hosts or ([self.host] if self.host else []):
            if host.error:
                out.append(f"Host {host.name}: not read: {host.error}")
                continue
            disk = "unknown" if host.disk_gb is None else f"{host.disk_gb:.1f} GB"
            out.append(f"Host {host.name}: supervisor {host.supervisor}, free disk {disk}")
            table("VMs", ["NAME", "AGE", "JOB"], [[v.name, f"{v.age_minutes}m", v.job or "idle"] for v in host.vms], "none running")
            out.extend(f"  ledger: {json.dumps(line, separators=(',', ':'))}" for line in host.ledger_tail)
        out.extend(f"unread: {why}" for why in self.unread)
        return out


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


def label_of(job: dict[str, Any]) -> str:
    """The self-hosted label a job asked for, else its hosted macOS label, else ""."""
    labels = [str(x) for x in job.get("labels") or []]
    if found := next((x for x in SELF_HOSTED if x in labels), ""):
        return found
    if "self-hosted" in labels:
        return ""
    return next((x for x in labels if x.lower().startswith("macos")), "")


def is_hosted(label: str) -> bool:
    return bool(label) and label not in SELF_HOSTED


def host_of(runner_name: str | None) -> str:
    found = RUNNER_NAME.match(runner_name or "")
    return found["host"] if found else ""


def p90(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.9 * (len(ordered) - 1)))]


# ----------------------------------------------------------------------------- GitHub reads
RUN_KEYS = ("id", "name", "head_branch", "created_at", "status")
JOB_KEYS = ("name", "labels", "status", "conclusion", "created_at", "started_at", "completed_at", "runner_name")


def compact_run(run: dict[str, Any]) -> dict[str, Any]:
    out = {k: run.get(k) for k in RUN_KEYS}
    prs = run.get("pull_requests") or []
    out["pr"] = int(prs[0]["number"]) if prs and prs[0].get("number") else None
    out["actor"] = str((run.get("triggering_actor") or run.get("actor") or {}).get("login") or "")
    return out


def compact_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: j.get(k) for k in JOB_KEYS} for j in jobs if label_of(j)]  # only the macOS jobs are kept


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


def fetch_jobs(gh: Any, repo: str, run: dict[str, Any], refresh: bool) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    """The run's macOS jobs (None when GitHub did not answer); REFRESH also reads the run itself again."""
    if refresh:
        data, why = gh.try_json(["api", f"repos/{repo}/actions/runs/{run['id']}"], timeout=TIMEOUT, retry=False)
        if why:
            return run, None
        run = compact_run(data or {}) if (data or {}).get("id") else run
    data, why = gh.try_json(["api", f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100&filter=latest"], timeout=TIMEOUT, retry=False)
    return run, (None if why else compact_jobs((data or {}).get("jobs") or []))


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


def read_runs(gh: Any, repo: str, now: float, cache: Path | None, unread: list[str]) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Every run of the last 7 days (and any still open) with its macOS jobs; finished runs come from CACHE."""
    kept = load(cache)
    known: dict[str, dict[str, Any]] = {k: v for k, v in kept["runs"].items() if (epoch(v["run"].get("created_at")) or 0) >= now - WEEK
                                         or not v.get("done")} if kept else {}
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
        answers = list(pool.map(lambda item: fetch_jobs(gh, repo, *item), todo))
    if failed := sum(1 for _, jobs in answers if jobs is None):
        unread.append(f"jobs of {failed} of {len(todo)} runs")
    for run, jobs in answers:
        if jobs is not None:
            done = run.get("status") == "completed" and all(j.get("status") == "completed" for j in jobs)
            known[str(run["id"])] = {"run": run, "jobs": jobs, "done": done}
    if not any(why.startswith("workflow runs") for why in unread):
        save(cache, {"listed_until": now, "runs": known})
    return [(v["run"], v["jobs"]) for v in known.values()]


def collect(gh: Any, repo: str, now: float, cache: Path | None = None) -> RunnersView:
    """Every field from the GitHub API: the runner list, the gate variable, then the jobs of the runs of 7 days."""
    unread: list[str] = []
    data, why = gh.try_json(["api", f"repos/{repo}/actions/runners?per_page=100"], timeout=TIMEOUT, retry=False)
    if why:
        unread.append(f"runners: {why} (listing runners needs admin rights on the repository)")
    runners = [Runner(name=str(r.get("name") or ""), labels=[str(x.get("name")) for x in r.get("labels") or []],
                      status="online" if r.get("status") == "online" else "offline", busy=bool(r.get("busy")),
                      host=host_of(r.get("name")))
               for r in (data or {}).get("runners") or []]
    gate, why = gh.try_json(["api", f"repos/{repo}/actions/variables/{GATE}"], timeout=TIMEOUT, retry=False)
    if why:
        unread.append(f"{GATE}: {why}")
    view = RunnersView(runners=runners, self_hosted_mac=None if why else str((gate or {}).get("value") or ""), unread=unread)
    runs = read_runs(gh, repo, now, cache, unread)
    day: list[JobDone] = []
    waits: dict[bool, list[float]] = {True: [], False: []}
    green: list[tuple[str, bool, float, float | None]] = []  # name, hosted, minutes, wait of a green job of 7 days
    queue_waits: list[float] = []
    for run, jobs in runs:
        for job in jobs:
            label = label_of(job)
            hosted = is_hosted(label)
            status, started = str(job.get("status") or ""), job.get("started_at")
            if status == "queued" and hosted:
                view.hosted_macos.queued += 1
            if status == "in_progress" and not hosted:
                view.jobs_now.append(JobNow(run=int(run["id"]), job=str(job.get("name") or ""), repo=repo, label=label, started=str(started or ""),
                                            workflow=str(run.get("name") or ""), branch=str(run.get("head_branch") or ""), pr=run.get("pr"),
                                            actor=str(run.get("actor") or ""), elapsed_minutes=minutes(started, iso(now)),
                                            runner=str(job.get("runner_name") or ""), host=host_of(job.get("runner_name"))))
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
def read_host(sh: Any, name: str, ssh_host: str) -> Host:
    """One read-only call of the supervisor's `runner-status --host-json` and `df`: over SSH, or here for `localhost`."""
    argv = ["/bin/sh", "-c", HOST_COMMAND] if ssh_host in LOCAL else ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh_host, HOST_COMMAND]
    try:
        lines = [line for line in sh(argv, timeout=30).splitlines() if line.strip()]
        data = json.loads(lines[0])
        free = float(lines[1]) / 1048576 if len(lines) > 1 and lines[1].strip().isdigit() else None
        return Host(name=name, vms=[HostVm(**v) for v in data.get("vms") or []], disk_gb=None if free is None else round(free, 1),
                    vm_disk_gb=data.get("disk_gb"), supervisor="up" if data.get("supervisor") == "up" else "down",
                    ledger_tail=list(data.get("ledger_tail") or [])[-10:])
    except (RuntimeError, ValueError, TypeError, AttributeError, IndexError) as error:
        return Host(name=name, error=str(error)[:200])
