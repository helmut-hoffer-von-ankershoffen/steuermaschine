"""`sm ci backfill`: idle self-hosted VMs run short validating work, and that work yields to real jobs.

The decisions are `backfill_lib/plan.py` (pure). This module reads the facts (runners, waiting jobs, the backfill runs in
flight, the API budget, this host's load), starts units through `sm ci one dispatch` (looked up in the registry, so its
own guards apply: SHA guard, focused cap, job ceiling, release candidate first) and cancels backfill runs while a real
job waits. Without --apply it only prints the plan. The daemon tick runs it with --apply when `daemon_loops` names
`backfill`, on the driver only.

Units, by priority: 1 flaky tests of `backfill_tests` repeated (rounds from the fail rate, capped per unit); 2 the e2e
lanes of main's tip, once per tip; 3 the e2e lanes of the head of each PR queued for merge, once per head
(`backfill_kinds` names which kinds run). Every unit runs on a validation branch: the first unit of a tip makes it
(`--throwaway`), later units reuse it by name, and a tick deletes the ones whose tip moved once no unit runs on them.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse, Wait
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import call, native, runtime
from steuermaschine.runners import rate_limit

from . import driver
from .backfill_lib import plan
from .dispatch_lib import rules

KIND, KEY = "heinzel.backfill", "state"
ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")
MADE = re.compile(r"validation branch (validation/\S+) @ ([0-9a-f]{8})")
KINDS = ("flaky", "main-lane", "candidate")
RETRY_SECONDS = 1800


class BackfillSettings(BaseModel):
    """Settings of `sm ci backfill` (mixin of the plugin's settings table)."""

    backfill_tests: list[str] = Field([], description="Flaky test ids to repeat on main's tip, each `ID` or `ID@RATE` (fail rate 1/3, 5%); "
                                                      "rounds per unit: `sm ci one repeats`, at most backfill_max_repeat.")
    backfill_kinds: list[str] = Field(["flaky", "main-lane"], description="Which units run: flaky, main-lane, candidate (lanes of PRs queued for merge).")
    backfill_lanes: list[str] = Field(list(rules.LANES), description="The e2e lanes of a main-lane or candidate unit, one unit each.")
    backfill_labels: list[str] = Field(["heinzel-mac-ci", "heinzel-mac", "heinzel-mac-release"], description="Runner labels whose queued jobs are real "
                                                                                                          "work backfill yields to; runners with the first one are the pool.")
    backfill_repos: list[str] = Field([], description="Repositories whose queued jobs count as real work (OWNER/NAME); empty: the core repository only.")
    backfill_idle_minutes: float = Field(5.0, ge=0, description="A VM counts as idle for backfill only after this many minutes without a job.")
    backfill_reserve: int = Field(1, ge=0, description="Idle VMs always left free for a real job.")
    backfill_max_in_flight: int = Field(3, ge=0, le=rules.MAX_FOCUSED, description="Backfill runs at once (focused runs: at most 5 in all).")
    backfill_api_floor: int = Field(1500, ge=0, description="No unit starts while the GitHub API budget is below this.")
    backfill_max_units_per_day: int = Field(120, ge=0, description="Units started per local day.")
    backfill_max_load_per_core: float = Field(1.5, gt=0, description="No unit starts while this host's 1-minute load per core is above this.")
    backfill_max_repeat: int = Field(20, ge=1, le=rules.MAX_REPEAT, description="Rounds of a flaky unit at most: a unit stays short.")
    backfill_flaky_cooldown_hours: float = Field(6.0, ge=0, description="Hours before the same flaky test is repeated again.")


class Started(Model):
    key: str
    run: int | None = None
    branch: str = ""
    refused: str = ""


class Backfill(Model):
    """One look (or one step with --apply) of the backfill."""

    applied: bool = False
    hold: str = ""
    idle: int = 0
    eligible: int = 0
    real_queued: int = 0
    in_flight: list[int] = []
    cancel: list[int] = []
    start: list[str] = []
    started: list[Started] = []
    deleted: list[str] = []
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


def _settings() -> dict[str, Any]:
    values = runtime().settings
    values = values.of("heinzel") if hasattr(values, "of") else values
    return values if isinstance(values, dict) else dict(values)


def _state(rt: Any) -> dict[str, Any]:
    data = rt.providers.store.load(KIND, KEY) or {}
    return {"in_flight": data.get("in_flight", []), "done": data.get("done", {}), "made": data.get("made", {}), "days": data.get("days", {}),
            "results": data.get("results", [])}


def _today(now: float) -> str:
    return datetime.fromtimestamp(now).strftime("%Y-%m-%d")


def flaky_units(entries: list[str], sha: str, cap: int, cooldown: float) -> list[plan.Unit]:
    units = []
    for entry in entries:
        test, _, rate = entry.partition("@")
        if not test or not rules.TOKEN.fullmatch(test) or ".." in test or "[" in test:  # a parametrized repeat needs a reviewed head
            continue
        try:
            rounds = rules.rounds_for(rules.parse_rate(rate) if rate else None)
        except (ValueError, ZeroDivisionError):
            rounds = rules.DEFAULT_REPEAT
        units.append(plan.Unit(key=f"flaky:{test}", kind="flaky", source="main", sha=sha, priority=1, tests=(test,), repeat=min(rounds, cap),
                               cooldown_hours=cooldown))
    return units


def lane_units(kind: str, source: str, sha: str, lanes: list[str], priority: int, tag: str) -> list[plan.Unit]:
    return [plan.Unit(key=f"{tag}:{lane}@{sha[:12]}", kind=kind, source=source, sha=sha, priority=priority, suite=lane)
            for lane in lanes if lane in rules.LANES]


def _registry(path: str) -> Any:
    found = next((c for c in runtime().commands() if getattr(c, "path", None) == path), None)
    if found is None:
        raise Refuse(f"sm {path} is not loaded", "sm self config")
    return found


def _queued_prs(gh: Gh) -> list[tuple[str, str]]:
    """(head branch, head sha) of the core PRs queued for merge."""
    try:
        listed = call(_registry("queue list"), active=True)
    except (Refuse, Wait):
        return []
    heads = []
    for entry in getattr(listed, "entries", []):
        if getattr(entry, "status", "") != "queued" or not str(getattr(entry, "pr", "")).isdigit():
            continue
        data, why = gh.api(f"pulls/{entry.pr}")
        if not why and isinstance(data, dict) and data.get("state") == "open":
            heads.append((data["head"]["ref"], data["head"]["sha"]))
    return heads


def _real_queued(gh: Gh, repos: list[str], labels: set[str], ours: set[int]) -> int:
    """Jobs queued for our labels in runs that are not backfill runs (queued runs, and queued jobs of running ones)."""
    count = 0
    for repo in repos:
        for status in ("queued", "in_progress"):
            data, why = gh.try_json(["api", f"repos/{repo}/actions/runs?status={status}&per_page=30"])
            for run in (data or {}).get("workflow_runs", []) if not why else []:
                if run.get("id") in ours:
                    continue
                jobs, why = gh.try_json(["api", f"repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100"])
                count += sum(1 for j in (jobs or {}).get("jobs", []) if not why and j.get("status") == "queued" and labels & set(j.get("labels") or []))
    return count


def _load_per_core() -> float:
    try:
        return os.getloadavg()[0] / max(1, os.cpu_count() or 1)
    except OSError:
        return 0.0


def _refresh(gh: Gh, state: dict[str, Any], now: float) -> list[plan.InFlight]:
    """The backfill runs still active; finished ones move to `done` (their key) and `results`."""
    active = []
    for row in state["in_flight"]:
        data, why = gh.api(f"actions/runs/{row['run']}")
        status = (data or {}).get("status", "") if not why else "unknown"
        if status in ACTIVE or status == "unknown":
            active.append(plan.InFlight(run=row["run"], key=row["key"], branch=row["branch"], status=status, at=row["at"]))
            continue
        state["done"][row["key"]] = now
        state["results"] = [*state["results"], {"run": row["run"], "key": row["key"], "conclusion": (data or {}).get("conclusion") or ""}][-50:]
    state["in_flight"] = [r for r in state["in_flight"] if any(a.run == r["run"] for a in active)]
    return active


def _cleanup(gh: Gh, state: dict[str, Any], wanted: set[str], active: list[plan.InFlight], out: Backfill) -> None:
    """Delete validation branches backfill made whose tip moved, once no backfill run uses them."""
    used = {a.branch for a in active}
    for branch, made in list(state["made"].items()):
        if branch in wanted or branch in used:
            continue
        ref, why = gh.api(f"git/ref/heads/{branch}")
        tip = ((ref or {}).get("object") or {}).get("sha", "") if not why else ""
        if tip and tip.startswith(made.get("sha8", "-")):
            _, gone = gh.api(f"git/refs/heads/{branch}", method="DELETE")
            if gone:
                out.lines.append(f"not deleted {branch}: {gone}")
                continue
            out.deleted.append(branch)
        state["made"].pop(branch)


def _start(unit: plan.Unit, made: dict[str, Any]) -> Started:
    branch = unit.validation_branch()
    reuse = branch in made
    kwargs: dict[str, Any] = {"branch": branch if reuse else unit.source, "throwaway": not reuse, "force": unit.source == "main" and not reuse}
    if unit.suite:
        kwargs["suite"] = unit.suite
    else:
        kwargs.update(test=list(unit.tests), repeat=unit.repeat)
    try:
        result = call(_registry("ci one dispatch"), **kwargs)
    except (Refuse, Wait) as error:
        return Started(key=unit.key, refused=str(error)[:300])
    for line in getattr(result, "lines", []):
        if found := MADE.search(line):
            made[found.group(1)] = {"sha8": found.group(2)}
            branch = found.group(1)
    return Started(key=unit.key, run=getattr(result, "run", None), branch=branch)


@native("ci backfill", writes=True, help=H(
    "Idle self-hosted VMs run short validating work (flaky repeats, main's e2e lanes, queued PR lanes) that yields to real jobs.",
    "Use when VMs idle and you want the plan; the daemon tick runs it with --apply when daemon_loops names backfill.",
    "without --apply nothing (GitHub reads only); with --apply starts focused runs through `sm ci one dispatch` (validation "
    "branches), cancels backfill runs while a real job waits, deletes the validation branches it made once their tip moved.",
    "sm ci backfill", "sm ci one status",
    "Holds while a real job waits, below backfill_api_floor, above backfill_max_load_per_core, at the daily cap, at\n"
    "backfill_max_in_flight, and while fewer than backfill_reserve + 1 VMs were idle for backfill_idle_minutes."))
def ci_backfill(apply: bool = typer.Option(False, "--apply", help="Start and cancel runs; without it only the plan is printed.")) -> Backfill:
    rt, s = runtime(), _settings()
    found = driver.current()
    if apply and not found.drives:
        return Backfill(hold=found.refusal("the backfill"), lines=[found.refusal("the backfill")])
    repo = str(s.get("repo") or "")
    gh = Gh(rt.providers.commands, repo=repo, clock=rt.providers.clock)
    now = rt.providers.clock.now()
    state = _state(rt)
    budget = rate_limit(gh)
    pool, labels = (s.get("backfill_labels") or ["heinzel-mac-ci"])[0], set(s.get("backfill_labels") or [])
    data, why = gh.api("actions/runners", {"per_page": 100})
    runners = tuple(plan.Runner(name=r["name"], online=r.get("status") == "online", busy=bool(r.get("busy")))
                    for r in (data or {}).get("runners", []) if not why and any(label.get("name") == pool for label in r.get("labels") or []))
    active = _refresh(gh, state, now)
    limits = plan.Limits(idle_minutes=float(s.get("backfill_idle_minutes", 5.0)), reserve=int(s.get("backfill_reserve", 1)),
                         max_in_flight=int(s.get("backfill_max_in_flight", 3)), api_floor=int(s.get("backfill_api_floor", 1500)),
                         max_units_per_day=int(s.get("backfill_max_units_per_day", 120)),
                         max_load_per_core=float(s.get("backfill_max_load_per_core", 1.5)))
    probe = plan.Facts(now=now, runners=runners, real_queued=0)
    _, room = plan.eligible(probe, limits)
    real = _real_queued(gh, list(s.get("backfill_repos") or [repo]), labels, {a.run for a in active}) if active or room else 0
    kinds = set(s.get("backfill_kinds") or [])
    lanes = list(s.get("backfill_lanes") or rules.LANES)
    candidates: list[plan.Unit] = []
    ref, why = gh.api("git/ref/heads/main")
    main_sha = ((ref or {}).get("object") or {}).get("sha", "") if not why else ""
    if main_sha and "flaky" in kinds:
        candidates += flaky_units(list(s.get("backfill_tests") or []), main_sha, int(s.get("backfill_max_repeat", 20)),
                                  float(s.get("backfill_flaky_cooldown_hours", 6.0)))
    if main_sha and "main-lane" in kinds:
        candidates += lane_units("main-lane", "main", main_sha, lanes, 2, "main")
    if "candidate" in kinds and room and not real:
        for branch, sha in _queued_prs(gh):
            candidates += lane_units("candidate", branch, sha, lanes, 3, f"pr:{branch}")
    facts = plan.Facts(now=now, runners=runners, real_queued=real, in_flight=tuple(active), api_remaining=budget.remaining if budget else None,
                       load_per_core=_load_per_core(), units_today=int(state["days"].get(_today(now), 0)), done=state["done"],
                       made=frozenset(state["made"]))
    decision = plan.decide(facts, candidates, limits)
    out = Backfill(applied=apply, hold=decision.hold, idle=decision.idle, eligible=decision.eligible, real_queued=real,
                   in_flight=[a.run for a in active], cancel=decision.cancel, start=[u.key for u in decision.start],
                   lines=[f"backfill: {len(runners)} VM runners, {real} real job(s) waiting, {len(active)} backfill run(s) in flight",
                          *decision.lines()])
    if not apply:
        out.lines.append("dry run: nothing started or cancelled (--apply)")
        return out
    for run in decision.cancel:
        _, failed = gh.api(f"actions/runs/{run}/cancel", method="POST")
        out.lines.append(f"cancelled {run}" if not failed else f"cancel {run} failed: {failed}")
    for unit in decision.start:
        started = _start(unit, state["made"])
        out.started.append(started)
        if started.run:
            state["in_flight"].append({"run": started.run, "key": unit.key, "branch": started.branch, "at": now})
            day = _today(now)
            state["days"] = {day: int(state["days"].get(day, 0)) + 1}
            out.lines.append(f"started {unit.key}: run {started.run} on {started.branch}")
        else:
            state["done"][unit.key] = now - unit.cooldown_hours * 3600 + RETRY_SECONDS  # a refused unit is tried again later, not every tick
            out.lines.append(f"not started {unit.key}: {started.refused or 'no run id'}")
    wanted = {u.validation_branch() for u in candidates}
    _cleanup(gh, state, wanted, active, out)
    out.lines += [f"deleted {b}" for b in out.deleted]
    rt.providers.store.save(KIND, KEY, state)
    return out
