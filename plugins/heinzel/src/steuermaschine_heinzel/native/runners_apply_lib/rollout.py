"""The plan and the rollout of `sm self runners apply`.

Plan (read-only): per host, the files that differ between origin/main and the installed `bin`, the host.env lines
against config.sh's values for that host, the supervisor, the drain and the runner VMs; and the Core runs in flight.

Rollout (`--apply`), fail closed, one host at a time, in the hosts file's order:
- before any write, every selected host must be readable, run its supervisor, have no host.env that differs from git
  and no drain of someone else; an offline host is skipped and said (named with --host: refused);
- before each host: no Core run on main and no release run in flight (else Wait, exit 75; GitHub unreadable: refuse);
- stage the files in `bin.new` and prove them (sha256); drain, switch, prove `bin`; then wait for the supervisor's own
  restart (running jobs finish first; nothing is cancelled). A host still draining at the end of --wait stops the
  rollout (Wait): the next host starts only after it restarted. A proof that fails, or a supervisor that does not come
  back once its VMs are gone, rolls the host back to `bin.prev`;
- a receipt per host (the state store, and `applied.json` on the host)."""

from __future__ import annotations

import re
from typing import Any

from steuermaschine.engine import Refuse, Wait
from steuermaschine.github.client import Gh
from steuermaschine.models import Model
from steuermaschine.runners import HostEntry, is_this_mac

from . import host as remote
from .source import Source

POLL = 20  # seconds between two probes while a host drains
GRACE = 300  # a host without runner VMs whose supervisor is not back after this long is rolled back
RECEIPTS = "runners-apply"
ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")
RELEASE_EVENTS = ("workflow_dispatch", "release", "workflow_run", "repository_dispatch")
VERSION_TAG = re.compile(r"^v?[0-9]+\.[0-9]+\.[0-9]+")


class HostPlan(Model):
    name: str
    destination: str
    hostname: str = ""
    reachable: bool = True
    error: str = ""
    supervisor: str = ""
    pid: str = ""
    drain: bool = False
    vms: int | None = None
    changed: list[str] = []  # "~ path" differs, "+ path" new, "- path" only on the host (kept in bin.prev)
    host_env: list[str] = []
    env_drift: bool = False
    fold: bool = False  # host.env only repeats git: apply moves it to host.env.prev
    outcome: str = ""  # after --apply: installed | unchanged | skipped | waiting | rolled-back | failed
    receipt: str = ""

    @property
    def work(self) -> bool:
        return bool(self.changed) or self.fold

    def render(self) -> list[str]:
        head = f"{self.name} ({self.destination})"
        if not self.reachable:
            return [f"{head}: offline, {self.error}; skipped, nothing changed there"]
        vms = "?" if self.vms is None else str(self.vms)
        lines = [f"{head}: {self.hostname}, supervisor {self.supervisor or '?'}{' pid ' + self.pid if self.pid else ''}, "
                 f"{vms} runner VM(s) up, drain {'yes' if self.drain else 'no'}"]
        lines.append("  files: " + (", ".join(self.changed) if self.changed else "same as origin/main"))
        if self.host_env:
            lines.append("  host.env: " + "; ".join(self.host_env) + (" -> moved to host.env.prev (folded into git)" if self.fold else ""))
        if self.env_drift and not self.error:
            lines.append("  host.env differs from git: --apply refuses this host until config.sh holds these values (or host.env goes)")
        if self.error:
            lines.append(f"  refused: {self.error}")
        if self.outcome:
            lines.append(f"  result: {self.outcome}{' (receipt ' + self.receipt + ')' if self.receipt else ''}")
        return lines


class RunnersApply(Model):
    """`sm self runners apply`: the source, what is in flight, and each host's plan or result."""

    sha: str
    files: int
    applied: bool = False
    in_flight: list[str] = []
    in_flight_error: str = ""
    hosts: list[HostPlan] = []

    def render(self) -> list[str]:
        flight = (self.in_flight_error and f"unknown ({self.in_flight_error})") or ", ".join(self.in_flight) or "none"
        lines = [f"Source: management origin/main {self.sha} ({self.files} runner files)", f"Core main CI or release in flight: {flight}"]
        for plan in self.hosts:
            lines += plan.render()
        if not self.applied:
            todo = [p.name for p in self.hosts if p.reachable and p.work]
            lines.append(f"DRY RUN: nothing changed. {'To install on ' + ', '.join(todo) + ': sm self runners apply --apply' if todo else 'Nothing to install.'}")
        return lines


def destination(entry: HostEntry, here: str) -> str:
    return "localhost" if is_this_mac(entry, here) else entry.ssh


def diff(wanted: dict[str, str], have: dict[str, str]) -> list[str]:
    out = [f"~ {p}" for p in sorted(wanted) if p in have and have[p] != wanted[p]]
    out += [f"+ {p}" for p in sorted(wanted) if p not in have]
    return out + [f"- {p}" for p in sorted(have) if p not in wanted]


def plan_of(src: Source, entry: HostEntry, where: str, probe: remote.Probe) -> HostPlan:
    plan = HostPlan(name=entry.name, destination=where)
    if probe.offline:
        plan.reachable, plan.error = False, probe.error
        return plan
    plan.hostname, plan.supervisor, plan.pid, plan.drain, plan.vms = probe.hostname, probe.supervisor, probe.pid, probe.drain, probe.vms
    plan.changed = diff(src.manifest(), probe.files) if probe.installed else [f"+ {p}" for p in sorted(src.files)]
    if probe.host_env is not None:
        pairs, values = remote.env_lines(probe.host_env), src.host_values(probe.hostname)
        if pairs is None:
            plan.env_drift, plan.host_env = True, ["a line that is not KEY=VALUE: cannot be compared"]
        else:
            for key, value in pairs.items():
                same = values.get(key) == value
                plan.env_drift |= not same
                plan.host_env.append(f"{key}={value} {'= git' if same else '!= git ' + repr(values.get(key, 'unset'))}")
        plan.fold = not plan.env_drift
    return plan


def blockers(plan: HostPlan, others_draining: list[str]) -> str:
    """Why this host may not be rolled now; "" when it may."""
    if plan.env_drift:
        return (f"host.env on {plan.hostname} differs from config.sh's values for it: fold the value into config.sh's block for "
                "this host through review first, so apply does not change the host's real gate")
    if plan.supervisor != "up":
        return "its supervisor is not running: apply restarts a running supervisor through its drain only; start it first"
    if plan.vms is None:
        return "its runner VMs could not be counted, so a drain cannot be watched"
    if plan.drain and plan.changed:
        return "it is draining for another restart already; run the same command again after it restarted"
    if others_draining:
        return f"{', '.join(others_draining)} drain(s) now: one host at a time"
    return ""


def in_flight(gh: Gh) -> tuple[list[str], str]:
    """Core runs not yet finished that a drain could slow: on main, on a release/* branch or a version tag, or started by
    hand, a release or another run (how release workflows start). A pull request's own run does not count."""
    found: list[str] = []
    for status in ("in_progress", "queued"):
        rows, why, _ = gh.pages("actions/runs", {"status": status}, key="workflow_runs")
        if why:
            return [], why
        for run in rows:
            branch, name = str(run.get("head_branch") or ""), str(run.get("name") or "")
            release = branch.startswith("release/") or VERSION_TAG.match(branch) or run.get("event") in RELEASE_EVENTS
            if run.get("status") in ACTIVE and (branch == "main" or release):
                found.append(f"{name or 'run'} {run.get('id')} on {branch} ({run.get('status')})")
    return sorted(set(found)), ""


class Rollout:
    """The --apply part; `say` reports each step on stderr."""

    def __init__(self, commands: Any, clock: Any, store: Any, gh: Gh, say: Any, src: Source, wait: int):
        self.commands, self.clock, self.store, self.gh, self.say, self.src, self.wait = commands, clock, store, gh, say, src, wait

    def probe(self, plan: HostPlan) -> remote.Probe:
        return remote.probe(self.commands, plan.destination, self.src.keys)

    def receipt(self, plan: HostPlan, outcome: str, **more: Any) -> None:
        plan.outcome = outcome
        key = f"{plan.name}-{int(self.clock.now())}-{outcome}"
        self.store.put_receipt(RECEIPTS, key, {"host": plan.name, "hostname": plan.hostname, "sha": self.src.sha, "outcome": outcome,
                                               "changed": plan.changed, "folded_host_env": plan.fold, "at": self.clock.now(), **more})
        plan.receipt = key

    def guard_flight(self, done: list[str]) -> None:
        runs, why = in_flight(self.gh)
        if why:
            raise Refuse(f"cannot tell whether Core's main CI or a release run is in flight ({why}); {self.so_far(done)}")
        if runs:
            raise Wait(f"Core runs are in flight ({'; '.join(runs[:3])}): no runner host drains now. {self.so_far(done)}",
                       "main CI or a release run", next_cmd="sm self runners apply --apply")

    @staticmethod
    def so_far(done: list[str]) -> str:
        return f"done: {', '.join(done)}" if done else "nothing was changed"

    def host(self, plan: HostPlan, done: list[str]) -> None:
        if not plan.work and not plan.drain:
            plan.outcome = "unchanged"
            return
        old_pid = plan.pid
        if plan.work:
            self.guard_flight(done)
            self.install(plan)
        self.say(f"{plan.name}: draining; running jobs finish, then the supervisor restarts")
        self.restart(plan, old_pid, done)

    def install(self, plan: HostPlan) -> None:
        cmd, where = self.commands, plan.destination
        ok, out, why = remote.write(cmd, where, remote.stage_script(self.src.archive()))
        staged = remote.parse("hostname=-\n" + out).files if ok else {}
        if not ok or staged != self.src.manifest():
            remote.write(cmd, where, remote.cleanup_script())
            self.receipt(plan, "failed", error=why or "staged files differ from origin/main")
            raise Refuse(f"{plan.name}: staging failed ({why or 'the staged files differ from origin/main'}); bin.new removed, nothing else changed")
        ok, _, why = remote.write(cmd, where, remote.switch_script(plan.fold, {"sha": self.src.sha, "at": self.clock.now(), "by": "sm self runners apply"}))
        after = self.probe(plan)
        if not ok or after.files != self.src.manifest():
            self.rollback(plan, why or "the installed files differ from origin/main")
        self.say(f"{plan.name}: installed {self.src.sha[:12]}")

    def rollback(self, plan: HostPlan, why: str) -> None:
        ok, _, failed = remote.write(self.commands, plan.destination, remote.rollback_script())
        state = "the old bin is back (bin.prev), the supervisor restarts on it after its drain" if ok else f"rollback failed too ({failed}): bin.prev holds the old scripts"
        self.receipt(plan, "rolled-back" if ok else "failed", error=why)
        raise Refuse(f"{plan.name}: {why}; {state}", f"sm self runners apply --host {plan.name}")

    def restart(self, plan: HostPlan, old_pid: str, done: list[str]) -> None:
        start, idle_since = self.clock.now(), None
        while True:
            now = self.probe(plan)
            t = self.clock.now()
            if now.supervisor == "up" and now.pid and now.pid != old_pid and not now.drain:
                plan.pid, plan.drain, plan.vms = now.pid, False, now.vms
                self.receipt(plan, "installed" if plan.work else "restarted", old_pid=old_pid, new_pid=now.pid)
                done.append(plan.name)
                return
            idle_since = (idle_since or t) if now.vms == 0 else None
            if idle_since is not None and t - idle_since >= GRACE:
                self.rollback(plan, f"the supervisor did not come back within {GRACE} s after its last VM")
            if t - start >= self.wait and idle_since is None:
                self.receipt(plan, "waiting", vms=now.vms)
                raise Wait(f"{plan.name} drains: {'?' if now.vms is None else now.vms} runner VM(s) finish their jobs (none is cancelled); "
                           f"origin/main {self.src.sha[:12]} is installed and starts with the restart. The next host waits for it. {self.so_far(done)}",
                           f"{plan.name}'s drain", next_cmd="sm self runners apply --apply")
            self.clock.sleep(POLL)


def selected(src: Source, names: list[str] | None) -> list[HostEntry]:
    if not names:
        return list(src.hosts)
    known = {h.name: h for h in src.hosts}
    unknown = [n for n in names if n not in known]
    if unknown:
        raise Refuse(f"no runner host {', '.join(unknown)} in the hosts file; known: {', '.join(known) or 'none'}", "sm self runners apply", code=2)
    return [known[n] for n in dict.fromkeys(names)]


def run(commands: Any, clock: Any, store: Any, gh: Gh, say: Any, src: Source, names: list[str] | None, here: str, apply: bool, wait: int) -> RunnersApply:
    """Every runner host of the hosts file is read (a drain anywhere holds the others back); the selected ones are planned
    and, with `apply`, rolled: a host that drains already first, then the others in the file's order."""
    entries = selected(src, names)
    probes = {e.name: (w, remote.probe(commands, w, src.keys)) for e in src.hosts for w in [destination(e, here)]}
    plans = [plan_of(src, e, *probes[e.name]) for e in entries]
    view = RunnersApply(sha=src.sha, files=len(src.files), hosts=plans)
    view.in_flight, view.in_flight_error = in_flight(gh)
    if not apply:
        return view
    view.applied = True
    if names and (offline := [p for p in plans if not p.reachable]):
        raise Refuse("; ".join(f"{p.name} is offline ({p.error})" for p in offline) + "; nothing was changed", "sm self runners apply")
    chosen = {p.name for p in plans}
    outside = [name for name, (_, probe) in probes.items() if name not in chosen and probe.drain and not probe.offline]
    reachable = [p for p in plans if p.reachable]
    for plan in reachable:
        if plan.work or plan.drain:
            plan.error = blockers(plan, outside)
    refused = [p for p in reachable if p.error]
    if refused:
        raise Refuse("; ".join(f"{p.name}: {p.error}" for p in refused) + "; nothing was changed", "sm self runners apply")
    for plan in plans:
        if not plan.reachable:
            plan.outcome = "skipped (offline)"
    rollout, done = Rollout(commands, clock, store, gh, say, src, wait), list[str]()
    for plan in sorted(reachable, key=lambda p: not p.drain):  # stable: a draining host first, then the file's order
        rollout.host(plan, done)
    return view
