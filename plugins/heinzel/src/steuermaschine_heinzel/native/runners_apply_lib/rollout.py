"""The plan and the rollout of `sm self runners apply`.

Plan (read-only): per host, the files that differ between origin/main and the installed `bin`, the SHA the host's
`applied.json` names, the host.env lines against config.sh's values for that host, the supervisor, the drain and the
runner VMs; and the Core runs in flight. The dry run prints the exact `--apply --sha SHA` command.

Rollout (`--apply --sha SHA`), fail closed, one host at a time:
- origin/main must still be SHA (what the dry run showed is what is installed);
- before any write, every selected host must be readable, run its supervisor, have no host.env that differs from git
  and no drain of a host outside the selection; an offline host is skipped and said (named with --host: refused);
- before each host with changes: while a Core run on main, on a release branch or tag, or started by hand or by another
  run is active, another runner host must be at work for it (else Wait, exit 75; GitHub unreadable or a listing cut
  short: refuse). A drain cancels nothing, so it costs such a run half the Mac slots for the length of one job; main is
  busy all day, and waiting for a quiet moment kept reviewed scripts off the hosts for hours (24 Dec 2026);
- stage the files in `bin.new` (an old `bin.prev` goes first) and prove them; drain, switch (marker `switched`),
  prove `bin`; wait for the supervisor's own restart (running jobs finish first; nothing is cancelled), proven by the
  same new pid on two probes; then the marker goes. A host still draining at the end of --wait stops the rollout
  (Wait): the next host starts only after it restarted. A failed proof, or a supervisor that does not come back once
  its VMs are gone, rolls back this run's switch only (the marker must name the SHA);
- a receipt per host (the state store, and `applied.json` on the host)."""

from __future__ import annotations

import posixpath
import re
from typing import Any

from steuermaschine.engine import Refuse, Wait
from steuermaschine.github.client import Gh
from steuermaschine.models import Model
from steuermaschine.native import writers_paused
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
    applied: str = ""  # the SHA the host's applied.json names
    switched: str = ""  # a switch whose restart is not proven yet
    changed: list[str] = []  # "~ path" differs, "+ path" new, "- path" only on the host (kept in bin.prev)
    not_restarted: list[str] = []  # changed long-running scripts the supervisor's restart does not restart
    host_env: list[str] = []
    env_drift: bool = False
    fold: bool = False  # host.env only repeats git: apply moves it to host.env.prev
    outcome: str = ""  # after --apply: installed | restarted | unchanged | skipped (offline)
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
                 f"{vms} runner VM(s) up, drain {'yes' if self.drain else 'no'}, applied {self.applied[:12] or 'unknown'}"]
        lines.append("  files: " + (", ".join(self.changed) if self.changed else "same as origin/main"))
        if self.not_restarted:
            lines.append(f"  not restarted by this verb: {', '.join(self.not_restarted)} (its agent keeps the old script until its own restart)")
        if self.switched:
            lines.append(f"  switch of {self.switched[:12]} waits for its restart proof")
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
    command: str = ""  # the exact --apply command for this SHA

    def render(self) -> list[str]:
        flight = (self.in_flight_error and f"unknown ({self.in_flight_error})") or ", ".join(self.in_flight) or "none"
        lines = [f"Source: management origin/main {self.sha} ({self.files} runner files)", f"Core runs that hold the last working host back: {flight}"]
        for plan in self.hosts:
            lines += plan.render()
        if not self.applied:
            todo = [p.name for p in self.hosts if p.reachable and (p.work or p.switched)]
            olds = sorted({p.applied for p in self.hosts if p.applied and p.applied != self.sha})
            if olds:
                lines.append("Content: " + "; ".join(f"git diff {old}..{self.sha} -- research/mini-pro-runner" for old in olds))
            lines.append(f"DRY RUN: nothing changed on a host. {'To install on ' + ', '.join(todo) + ': ' + self.command if todo else 'Nothing to install.'}")
        return lines


def destination(entry: HostEntry, here: str) -> str:
    if is_this_mac(entry, here):
        return "localhost"
    if not remote.valid_destination(entry.ssh):
        raise Refuse(f"hosts file: {entry.name}'s ssh destination {entry.ssh!r} is not a plain alias (letters, digits, . _ -); nothing was changed")
    return entry.ssh


def diff(wanted: dict[str, str], have: dict[str, str]) -> list[str]:
    out = [f"~ {p}" for p in sorted(wanted) if p in have and have[p] != wanted[p]]
    out += [f"+ {p}" for p in sorted(wanted) if p not in have]
    return out + [f"- {p}" for p in sorted(have) if p not in wanted]


def plan_of(src: Source, entry: HostEntry, where: str, probe: remote.Probe, keepalive: list[str]) -> HostPlan:
    plan = HostPlan(name=entry.name, destination=where)
    if probe.offline:
        plan.reachable, plan.error = False, probe.error
        return plan
    plan.hostname, plan.supervisor, plan.pid, plan.drain, plan.vms = probe.hostname, probe.supervisor, probe.pid, probe.drain, probe.vms
    plan.applied, plan.switched = probe.applied, probe.switched
    plan.changed = diff(src.manifest(), probe.files) if probe.installed else [f"+ {p}" for p in sorted(src.files)]
    plan.not_restarted = [c[2:] for c in plan.changed if c[0] in "~+" and posixpath.basename(c[2:]) in keepalive]
    if probe.host_env is not None:
        pairs, values = remote.env_lines(probe.host_env), src.host_values(probe.hostname)
        if pairs is None:
            plan.env_drift, plan.host_env = True, ["a line that is not KEY=VALUE: cannot be compared"]
        else:
            for key, value in pairs.items():
                same = values.get(key) == value
                plan.env_drift |= not same
                git = "= git" if same else "!= git " + repr(remote.shown(key, values.get(key, "unset")))
                plan.host_env.append(f"{key}={remote.shown(key, value)} {git}")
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
    hand, a release or another run (how release workflows start). A pull request's own run does not count. Core only:
    the other repositories the VMs serve are not read. A listing cut short is unknown."""
    found: list[str] = []
    for status in ACTIVE:
        rows, why, truncated = gh.pages("actions/runs", {"status": status}, key="workflow_runs")
        if why or truncated:
            return [], why or f"the {status} runs were cut short"
        for run in rows:
            branch, name = str(run.get("head_branch") or ""), str(run.get("name") or "")
            release = branch.startswith("release/") or VERSION_TAG.match(branch) or run.get("event") in RELEASE_EVENTS
            if run.get("status") in ACTIVE and (branch == "main" or release):
                found.append(f"{name or 'run'} {run.get('id')} on {branch} ({run.get('status')})")
    return sorted(set(found)), ""


class Rollout:
    """The --apply part; `say` reports each step on stderr."""

    def __init__(self, commands: Any, clock: Any, store: Any, gh: Gh, say: Any, src: Source, wait: int, command: str,
                 where: dict[str, str]):
        self.commands, self.clock, self.store, self.gh, self.say, self.src, self.wait = commands, clock, store, gh, say, src, wait
        self.command, self.where = command, where  # where: every runner host's ssh destination

    def probe(self, plan: HostPlan) -> remote.Probe:
        return remote.probe(self.commands, plan.destination, self.src.keys)

    def receipt(self, plan: HostPlan, outcome: str, **more: Any) -> None:
        plan.outcome = outcome
        key = f"{plan.name}-{int(self.clock.now())}-{outcome}"
        self.store.put_receipt(RECEIPTS, key, {"host": plan.name, "hostname": plan.hostname, "sha": self.src.sha, "outcome": outcome,
                                               "changed": plan.changed, "not_restarted": plan.not_restarted, "folded_host_env": plan.fold,
                                               "at": self.clock.now(), **more})
        plan.receipt = key

    def at_work_beside(self, plan: HostPlan, done: list[str]) -> str:
        """Another runner host that keeps taking jobs while this one drains: this rollout just restarted it, or it is up,
        does not drain and has a runner VM now (a Mac whose broker offers no VM does not count)."""
        for name, dest in self.where.items():
            if name == plan.name:
                continue
            now = remote.probe(self.commands, dest, self.src.keys)
            if not now.offline and now.supervisor == "up" and not now.drain and (now.vms or name in done):
                return name
        return ""

    def guard_flight(self, plan: HostPlan, done: list[str]) -> None:
        runs, why = in_flight(self.gh)
        if why:
            raise Refuse(f"cannot tell whether Core's main CI or a release run is in flight ({why}); {self.so_far(done)}")
        if not runs:
            return
        other = self.at_work_beside(plan, done)
        if not other:
            raise Wait(f"Core runs are in flight ({'; '.join(runs[:3])}) and no other runner host is at work: {plan.name} does not drain now. "
                       f"{self.so_far(done)}", "main CI or a release run", next_cmd=self.command)
        self.say(f"{plan.name}: {other} keeps working for the {len(runs)} Core run(s) in flight")

    @staticmethod
    def so_far(done: list[str]) -> str:
        return f"done: {', '.join(done)}" if done else "nothing was changed"

    def host(self, plan: HostPlan, done: list[str]) -> None:
        pending = plan.switched == self.src.sha
        if not plan.work and not plan.drain and not pending:
            plan.outcome = "unchanged"
            return
        # a switch of an earlier run whose supervisor restarted since (no drain left): any steady pid proves it
        old_pid = "" if pending and not plan.drain and not plan.work else plan.pid
        if plan.work:
            self.guard_flight(plan, done)
            self.install(plan)
        self.say(f"{plan.name}: draining; running jobs finish, then the supervisor restarts")
        self.restart(plan, old_pid, done, ours=plan.work or pending)

    def install(self, plan: HostPlan) -> None:
        cmd, where = self.commands, plan.destination
        rc, out, why = remote.write(cmd, where, remote.stage_script(self.src.archive()))
        staged = remote.parse("hostname=-\n" + out).files
        if rc or staged != self.src.manifest():
            remote.write(cmd, where, remote.cleanup_script())
            self.receipt(plan, "failed", error=why or "staged files differ from origin/main")
            raise Refuse(f"{plan.name}: staging failed ({why or 'the staged files differ from origin/main'}); bin.new removed, nothing else changed")
        receipt = {"sha": self.src.sha, "at": self.clock.now(), "by": "sm self runners apply"}
        rc, _, why = remote.write(cmd, where, remote.switch_script(self.src.sha, plan.fold, receipt))
        after = self.probe(plan)
        if rc or after.files != self.src.manifest():
            self.rollback(plan, f"switch failed ({why})" if rc else "the installed files differ from origin/main")
        self.say(f"{plan.name}: installed {self.src.sha[:12]}")

    def rollback(self, plan: HostPlan, why: str) -> None:
        """Undo this SHA's switch on the host; the script refuses (NOT_OURS) when the marker does not name it."""
        rc, _, failed = remote.write(self.commands, plan.destination, remote.rollback_script(self.src.sha))
        if rc == 0:
            state = "the old bin is back (bin.prev), the supervisor restarts on it after its drain"
        elif rc == remote.NOT_OURS:
            state = "missing matching switch marker or bin.prev, so nothing was rolled back"
        else:
            state = f"rollback failed too ({failed})"
        if rc:
            state += (f"; state unknown: rerun the dry run for {plan.name}, then if the plan still matches, rerun "
                      f"{apply_command(self.src.sha, [plan.name])}")
        self.receipt(plan, "rolled-back" if rc == 0 else "failed", error=why, rollback=state)
        raise Refuse(f"{plan.name}: {why}; {state}", f"sm self runners apply --host {plan.name}")

    def restart(self, plan: HostPlan, old_pid: str, done: list[str], ours: bool) -> None:
        """Wait for the supervisor's own restart: up, no drain, the same new pid on two probes POLL apart."""
        start, idle_since, candidate = self.clock.now(), None, ""
        while True:
            now = self.probe(plan)
            t = self.clock.now()
            fresh = now.supervisor == "up" and bool(now.pid) and now.pid != old_pid and not now.drain
            if fresh and now.pid == candidate:
                plan.pid, plan.drain, plan.vms = now.pid, False, now.vms
                if ours:
                    remote.write(self.commands, plan.destination, remote.finish_script(self.src.sha))
                self.receipt(plan, "installed" if plan.work else "restarted", old_pid=old_pid, new_pid=now.pid)
                done.append(plan.name)
                return
            candidate = now.pid if fresh else ""
            idle_since = (idle_since or t) if now.vms == 0 else None  # a crash loop (a new pid every probe) counts as idle
            if idle_since is not None and t - idle_since >= GRACE:
                why = f"the supervisor did not come back within {GRACE} s after its last VM"
                if ours:
                    self.rollback(plan, why)
                self.receipt(plan, "failed", error=why)
                raise Refuse(f"{plan.name}: {why}; this run switched nothing there, so nothing was rolled back", f"sm status --runners --host {plan.name}")
            if t - start >= self.wait and idle_since is None:
                self.receipt(plan, "waiting", vms=now.vms)
                raise Wait(f"{plan.name} drains: {'?' if now.vms is None else now.vms} runner VM(s) finish their jobs (none is cancelled); "
                           f"origin/main {self.src.sha[:12]} is installed and starts with the restart. The next host waits for it. {self.so_far(done)}",
                           f"{plan.name}'s drain", next_cmd=self.command)
            with writers_paused():  # a drain takes as long as the jobs that run: a switch of the live sm does not wait for it
                self.clock.sleep(POLL)


def selected(src: Source, names: list[str] | None) -> list[HostEntry]:
    if not names:
        return list(src.hosts)
    known = {h.name: h for h in src.hosts}
    unknown = [n for n in names if n not in known]
    if unknown:
        raise Refuse(f"no runner host {', '.join(unknown)} in the hosts file; known: {', '.join(known) or 'none'}", "sm self runners apply", code=2)
    return [known[n] for n in dict.fromkeys(names)]


def apply_command(sha: str, names: list[str] | None) -> str:
    return "sm self runners apply --apply --sha " + sha + "".join(f" --host {n}" for n in dict.fromkeys(names or []))


def run(commands: Any, clock: Any, store: Any, gh: Gh, say: Any, src: Source, names: list[str] | None, here: str, apply: bool, wait: int,
        sha: str = "", keepalive: list[str] | None = None) -> RunnersApply:
    """The dry run reads the selected hosts; --apply reads every runner host (a drain anywhere holds the others back),
    then rolls the selected ones: a host that drains already first, then the others in the file's order."""
    entries = selected(src, names)
    command = apply_command(src.sha, names)
    if apply and sha != src.sha:
        raise Refuse(f"--apply needs --sha {src.sha} (origin/main now) after reading its dry run" if not sha else
                     f"--sha {sha} is not origin/main any more (now {src.sha}): read the new dry run first; nothing was changed",
                     f"sm self runners apply{''.join(f' --host {n}' for n in dict.fromkeys(names or []))}", code=2 if not sha else 1)
    read = src.hosts if apply else entries
    where = {e.name: destination(e, here) for e in read}  # every destination checked before the first probe
    probes = {name: (dest, remote.probe(commands, dest, src.keys)) for name, dest in where.items()}
    plans = [plan_of(src, e, *probes[e.name], keepalive or []) for e in entries]
    view = RunnersApply(sha=src.sha, files=len(src.files), hosts=plans, command=command)
    view.in_flight, view.in_flight_error = in_flight(gh)
    if not apply:
        return view
    view.applied = True
    if names and (offline := [p for p in plans if not p.reachable]):
        raise Refuse("; ".join(f"{p.name} is offline ({p.error})" for p in offline) + "; nothing was changed", "sm self runners apply")
    chosen = {p.name for p in plans}
    outside = [name for name, (_, probe) in probes.items() if name not in chosen and probe.drain and not probe.offline]
    reachable = [p for p in plans if p.reachable]
    restarting = [p.name for p in reachable if p.drain and p.supervisor != "up"]
    if restarting:
        raise Wait(f"{', '.join(restarting)}: the supervisor is between its drain and its restart; nothing was changed", "a restart", next_cmd=command)
    for plan in reachable:
        if plan.work or plan.drain or plan.switched:
            plan.error = blockers(plan, outside)
    refused = [p for p in reachable if p.error]
    if refused:
        raise Refuse("; ".join(f"{p.name}: {p.error}" for p in refused) + "; nothing was changed", "sm self runners apply")
    for plan in plans:
        if not plan.reachable:
            plan.outcome = "skipped (offline)"
    rollout, done = Rollout(commands, clock, store, gh, say, src, wait, command, where), list[str]()
    for plan in sorted(reachable, key=lambda p: not p.drain):  # stable: a draining host first, then the file's order
        rollout.host(plan, done)
    return view
