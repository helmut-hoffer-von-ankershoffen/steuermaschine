"""`sm ci backfill`: idle self-hosted VMs run short validating work, and that work yields to real jobs.

The decisions are `backfill_lib/plan.py` (pure). This module reads the facts (runners, waiting jobs, the backfill runs in
flight, the API budget, this host's load, SELF_HOSTED_MAC), starts units through `sm ci one dispatch` (looked up in the
registry, so its own guards apply: SHA guard, focused cap, job ceiling, release candidate first) and cancels backfill
runs while a real job waits. Without --apply it only prints the plan. The daemon tick runs it with --apply when
`daemon_loops` names `backfill`, on the driver only.

Units, by priority: 1 flaky tests of `backfill_tests` repeated (rounds from the fail rate, e2e split into timed batches); 2 the e2e
lanes of main's tip, once per tip; 3 the e2e lanes of the head of each Core PR queued for merge, once per head
(`backfill_kinds` names which kinds run). Each unit gets a validation branch of its own (Core's focused-job.yml runs one
run per ref): an empty commit on the tip, made through the API and recorded before the dispatch, deleted when its run
ends, when the dispatch is refused, or when a later tick finds no run on it. With --apply the state is locked and saved
after every start and cancel.
"""

from __future__ import annotations

import copy
import os
from contextlib import suppress
from datetime import datetime
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse, Wait
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import call, native, runtime
from steuermaschine.protocols import Busy
from steuermaschine.runners import rate_limit

from . import driver
from .backfill_lib import plan
from .dispatch import journal
from .dispatch_lib import rules

KIND, KEY, LOCK = "heinzel.backfill", "state", "ci.backfill"
ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")
KINDS = ("flaky", "main-lane", "candidate")
RETRY_SECONDS = 1800
BATCH_SECONDS = 600  # leave headroom below the 900 s focused pytest session limit
KEEP_DONE_SECONDS = 2 * plan.DAY
PER_PAGE = 100
SUBJECT = "chore: validation only"  # the subject of `sm ci one dispatch --throwaway`: the same empty commit


class BackfillSettings(BaseModel):
    """Settings of `sm ci backfill` (mixin of the plugin's settings table)."""

    backfill_tests: list[str] = Field([], description="Test ids to repeat on main's tip, each `ID` or `ID@RATE` (fail rate 1/3, 5%); "
                                                      "rounds from `sm ci one repeats`, at most backfill_max_repeat. E2e repeats run in batches before cooldown.")
    backfill_kinds: list[str] = Field(["flaky", "main-lane"], description="Which units run: flaky, main-lane, candidate (lanes of Core PRs queued for merge).")
    backfill_lanes: list[str] = Field(list(rules.LANES), description="The e2e lanes of a main-lane or candidate unit, one unit each.")
    backfill_labels: list[str] = Field(["heinzel-mac-ci", "heinzel-mac", "heinzel-mac-release"], description="Runner labels whose queued jobs are real "
                                                                                                          "work backfill yields to; runners with the first one are the pool.")
    backfill_repos: list[str] = Field([], description="Repositories whose queued jobs count as real work (OWNER/NAME); empty: the core repository only.")
    backfill_gate_variable: str = Field("SELF_HOSTED_MAC", description="Core's repository variable that routes macOS jobs to the VMs; `off` holds "
                                                                       "the backfill. Empty: not read.")
    backfill_idle_minutes: float = Field(5.0, ge=0, description="A VM counts as idle for backfill only this many minutes after it started "
                                                                "(VMs run one job each, so that is also the time since its last job).")
    backfill_reserve: int = Field(2, ge=0, description="Idle VMs always left free for a real job (a PR CI start brings 4 macOS jobs; "
                                                       "a backfill run yields only on the next tick).")
    backfill_max_in_flight: int = Field(2, ge=0, le=rules.MAX_FOCUSED, description="Backfill runs at once (focused runs: at most 5 in all).")
    backfill_api_floor: int = Field(1500, ge=0, description="No unit starts, and only the reads for yielding run, while the GitHub API budget is below this.")
    backfill_max_units_per_day: int = Field(120, ge=0, description="Units started per local day.")
    backfill_max_load_per_core: float = Field(1.5, gt=0, description="No unit starts while this host's 1-minute load per core is above this "
                                                                     "(this host only: the VMs of other hosts are not read).")
    backfill_max_repeat: int = Field(20, ge=1, le=rules.MAX_REPEAT, description="Rounds of a repeated-test unit at most: a unit stays short.")
    backfill_flaky_cooldown_hours: float = Field(6.0, ge=0, description="Hours before the same test is repeated again.")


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
            "batches": data.get("batches", {}), "results": data.get("results", []), "author": data.get("author", {})}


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


def _queued_prs(gh: Gh, repo: str) -> list[tuple[str, str]]:
    """(head branch, head sha) of the PRs of `repo` queued for merge, whose head is in `repo` and is the guarded head."""
    try:
        listed = call(_registry("queue list"), active=True)
    except (Refuse, Wait):
        return []
    heads = []
    for entry in getattr(listed, "entries", []):
        if getattr(entry, "status", "") != "queued" or not str(getattr(entry, "pr", "")).isdigit():
            continue
        if (getattr(entry, "repo", "") or repo) != repo:  # a plugins or sm PR number is not a Core PR
            continue
        data, why = gh.api(f"pulls/{entry.pr}")
        if why or not isinstance(data, dict) or data.get("state") != "open":
            continue
        head = data.get("head") or {}
        guarded = getattr(entry, "guarded_head", "") or getattr(entry, "reviewed_head", "")
        if (head.get("repo") or {}).get("full_name") != repo or (guarded and head.get("sha") != guarded):
            continue
        heads.append((head["ref"], head["sha"]))
    return heads


def _real_jobs(gh: Gh, repos: list[str], labels: set[str], ours: set[int]) -> tuple[frozenset[str], ...] | None:
    """The labels of each job queued for our labels in runs that are not backfill runs; None when a read failed or a
    list was cut off (backfill then holds: it never starts while it cannot see the queue)."""
    found: list[frozenset[str]] = []
    for repo in repos:
        for status in ACTIVE:
            data, why = gh.try_json(["api", f"repos/{repo}/actions/runs?status={status}&per_page={PER_PAGE}"])
            runs = (data or {}).get("workflow_runs") if not why else None
            if runs is None or len(runs) >= PER_PAGE:
                return None
            for run in runs:
                if run.get("id") in ours:
                    continue
                jobs, why = gh.try_json(["api", f"repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page={PER_PAGE}"])
                if why or jobs is None:
                    return None
                found += [frozenset(j.get("labels") or []) for j in jobs.get("jobs", [])
                          if j.get("status") == "queued" and labels & set(j.get("labels") or [])]
    return tuple(found)


def _load_per_core() -> float | None:
    try:
        return os.getloadavg()[0] / max(1, os.cpu_count() or 1)
    except OSError:
        return None


def _exclusive_claim() -> str:
    """What an exclusive run (a release push) claims on this host's run lock; empty when none holds or waits, or the
    lock cannot be read (backfill then goes by its other holds)."""
    from steuermaschine.commands.gate import lock_of

    try:
        return lock_of().exclusive_claim()
    except (OSError, RuntimeError, ValueError):
        return ""


def _self_hosted(gh: Gh, name: str) -> bool:
    if not name:
        return True
    data, why = gh.api(f"actions/variables/{name}")
    return not why and isinstance(data, dict) and str(data.get("value", "")).strip().lower() != "off"


def _delete(gh: Gh, state: dict[str, Any], branch: str, out: Backfill) -> None:
    """Delete a validation branch backfill made, only while it points at the commit it made; forget it when it is gone."""
    made = state["made"].get(branch) or {}
    ref, why = gh.api(f"git/ref/heads/{branch}")
    tip = ((ref or {}).get("object") or {}).get("sha", "") if not why else ""
    if tip and tip.startswith(made.get("sha8", "-")):
        _, failed = gh.api(f"git/refs/heads/{branch}", method="DELETE")
        if failed:
            out.lines.append(f"not deleted {branch}: {failed}")
            return
        out.deleted.append(branch)
        out.lines.append(f"deleted {branch}")
    state["made"].pop(branch, None)


def _adopt(gh: Gh, state: dict[str, Any], now: float, out: Backfill) -> None:
    """A validation branch backfill made with no run in its state (a tick stopped between the push and the save): adopt
    its active run, else delete the branch."""
    known = {row["branch"] for row in state["in_flight"]}
    for branch, made in list(state["made"].items()):
        if branch in known:
            continue
        data, why = gh.api("actions/runs", {"branch": branch, "per_page": 5})
        if why:
            continue
        run = next((r for r in (data or {}).get("workflow_runs", []) if r.get("status") in ACTIVE), None)
        if run:
            state["in_flight"].append({"run": run["id"], "key": made.get("key", branch), "branch": branch, "at": made.get("at", now),
                                       "cooldown": made.get("cooldown", 24.0), "batch": made.get("batch")})
            out.lines.append(f"adopted run {run['id']} on {branch}")
        else:
            _delete(gh, state, branch, out)


def _batch(unit: plan.Unit, state: dict[str, Any]) -> dict[str, Any]:
    """Probe an e2e selector with two rounds. A single round can expand into many slow parametrized cases."""
    if unit.kind != "flaky" or not unit.tests[0].startswith("tests/e2e/"):
        return {}
    previous = state["batches"].get(unit.key, {})
    if previous.get("sha") != unit.sha or previous.get("target") != unit.repeat:
        previous = {}
    done = previous.get("done", 0)
    return {"sha": unit.sha, "target": unit.repeat, "done": done, "size": min(previous.get("limit", 2), unit.repeat - done)}


def _finish_batch(state: dict[str, Any], row: dict[str, Any], conclusion: str, now: float) -> None:
    """Only green runs count. Use elapsed wall time including startup and polling as a conservative cost estimate."""
    batch = row.get("batch")
    if not batch or conclusion not in {"success", "failure", "timed_out"}:
        return
    size, key = batch["size"], row["key"]
    elapsed = max(1, now - row["at"])
    if conclusion == "success":
        limit = max(1, min(size * 2, int(BATCH_SECONDS * size / elapsed)))
        done = batch["done"] + size
        if done < batch["target"]:
            state["done"].pop(key, None)  # remainder still subject to all normal scheduling gates
        else:
            done = 0
    else:
        # Keep failures visible and the normal cooldown. Downsize a long failed session on the next attempt.
        limit = max(1, size // 2) if conclusion == "timed_out" or elapsed >= BATCH_SECONDS else size
        done = batch["done"] if conclusion == "timed_out" else 0
    state["batches"][key] = {"sha": batch["sha"], "target": batch["target"], "done": done, "limit": limit}


def _refresh(rt: Any, gh: Gh, state: dict[str, Any], now: float, out: Backfill, record: bool = True) -> list[plan.InFlight]:
    """The backfill runs still active. Failure or the last successful batch marks its unit done. Any other end
    (cancelled, timed out) makes it due again after RETRY_SECONDS; its result goes to the journal; its branch is deleted."""
    active, ended = [], []
    for row in state["in_flight"]:
        data, why = gh.api(f"actions/runs/{row['run']}")
        status = (data or {}).get("status", "") if not why else "unknown"
        if status in ACTIVE or status == "unknown":
            active.append(plan.InFlight(run=row["run"], key=row["key"], branch=row["branch"], status=status, at=row["at"]))
            continue
        conclusion = (data or {}).get("conclusion") or ""
        cooldown = float(row.get("cooldown", 24.0))
        state["done"][row["key"]] = now if conclusion in plan.FINISHED else now - cooldown * 3600 + RETRY_SECONDS
        _finish_batch(state, row, conclusion, now)
        state["results"] = [*state["results"], {"run": row["run"], "key": row["key"], "conclusion": conclusion}][-50:]
        if record:
            journal(rt, f"backfill {row['key']}: run {row['run']} {conclusion or 'ended'}")
        ended.append(row)
    state["in_flight"] = [r for r in state["in_flight"] if r not in ended]
    for row in ended if record else []:
        if row["branch"] in state["made"]:
            _delete(gh, state, row["branch"], out)
    return active


def _author(gh: Gh, state: dict[str, Any]) -> dict[str, str]:
    """The signed-in account's noreply identity for the empty commit (never a private email)."""
    if not state["author"]:
        data, why = gh.try_json(["api", "user"])
        if why or not isinstance(data, dict) or not data.get("login"):
            raise Refuse(f"cannot read the signed-in GitHub account: {why or 'no login'}", "gh auth status")
        state["author"] = {"name": str(data["login"]), "email": f"{data['id']}+{data['login']}@users.noreply.github.com"}
    return dict(state["author"])


def _make_branch(gh: Gh, unit: plan.Unit, author: dict[str, str]) -> tuple[str, str]:
    """An empty commit on the unit's tip (the tip's tree, the tip as parent) on the unit's own validation branch."""
    branch = unit.validation_branch()
    commit, why = gh.api(f"git/commits/{unit.sha}")
    tree = ((commit or {}).get("tree") or {}).get("sha") if not why else None
    if not tree:
        raise Refuse(f"cannot read commit {unit.sha[:8]}: {why or 'no tree'}", "sm ci backfill")
    made, why = gh.api("git/commits", method="POST", fields={"message": SUBJECT, "tree": tree, "parents[]": unit.sha,
                                                             "author[name]": author["name"], "author[email]": author["email"]})
    sha = (made or {}).get("sha", "") if not why else ""
    if not rules.SHA.fullmatch(sha or "") or (made or {}).get("tree", {}).get("sha") != tree:
        raise Refuse(f"the validation commit for {unit.key} was not made: {why or 'unexpected answer'}", "sm ci backfill")
    _, why = gh.api("git/refs", method="POST", fields={"ref": f"refs/heads/{branch}", "sha": sha})
    if why:
        raise Refuse(f"{branch} was not created: {why}", "sm ci backfill")
    return branch, sha


def _start(rt: Any, gh: Gh, unit: plan.Unit, state: dict[str, Any], now: float, out: Backfill) -> Started:
    """Make the unit's branch, record it, dispatch on it by name; a refusal or an error deletes the branch again and
    makes the unit due after RETRY_SECONDS. The state is saved after each step."""
    branch = unit.validation_branch()
    try:
        branch, sha = _make_branch(gh, unit, _author(gh, state))
        batch = _batch(unit, state)
        state["made"][branch] = {"batch": batch, "at": now, "sha8": sha[:8], "key": unit.key, "cooldown": unit.cooldown_hours}
        rt.providers.store.save(KIND, KEY, state)
        kwargs: dict[str, Any] = {"branch": branch}
        if unit.suite:
            kwargs["suite"] = unit.suite
        else:
            kwargs.update(test=list(unit.tests), repeat=batch.get("size", unit.repeat))
        if (scope := _freeze_scope()) != "open":  # branch creation took several remote calls
            raise Refuse(f"{scope} freeze before dispatch", "sm ci backfill")
        result = call(_registry("ci one dispatch"), **kwargs)
        run = getattr(result, "run", None)
        if not run:
            raise Refuse("no run id from the dispatch", "sm ci one status")
    except Exception as error:  # a refusal, a GitHub error or a bug: this unit stops, the others go on
        state["done"][unit.key] = now - unit.cooldown_hours * 3600 + RETRY_SECONDS
        if branch in state["made"]:
            with suppress(Exception):
                _delete(gh, state, branch, out)
        rt.providers.store.save(KIND, KEY, state)
        return Started(key=unit.key, branch=branch, refused=str(error)[:300] or type(error).__name__)
    state["in_flight"].append({"run": run, "batch": batch, "key": unit.key, "branch": branch, "at": now, "cooldown": unit.cooldown_hours})
    day = _today(now)
    state["days"] = {day: int(state["days"].get(day, 0)) + 1}
    rt.providers.store.save(KIND, KEY, state)
    return Started(key=unit.key, run=run, branch=branch)


def _candidates(gh: Gh, s: dict[str, Any], repo: str, room: bool) -> list[plan.Unit]:
    kinds = set(s.get("backfill_kinds") or [])
    lanes = list(s.get("backfill_lanes") or rules.LANES)
    units: list[plan.Unit] = []
    ref, why = gh.api("git/ref/heads/main")
    main_sha = ((ref or {}).get("object") or {}).get("sha", "") if not why else ""
    if main_sha and "flaky" in kinds:
        units += flaky_units(list(s.get("backfill_tests") or []), main_sha, int(s.get("backfill_max_repeat", 20)),
                             float(s.get("backfill_flaky_cooldown_hours", 6.0)))
    if main_sha and "main-lane" in kinds:
        units += lane_units("main-lane", "main", main_sha, lanes, 2, "main")
    if "candidate" in kinds and room:
        for branch, sha in _queued_prs(gh, repo):
            units += lane_units("candidate", branch, sha, lanes, 3, f"pr:{branch}")
    return units


def _limits(s: dict[str, Any]) -> plan.Limits:
    return plan.Limits(idle_minutes=float(s.get("backfill_idle_minutes", 5.0)), reserve=int(s.get("backfill_reserve", 2)),
                       max_in_flight=int(s.get("backfill_max_in_flight", 2)), api_floor=int(s.get("backfill_api_floor", 1500)),
                       max_units_per_day=int(s.get("backfill_max_units_per_day", 120)),
                       max_load_per_core=float(s.get("backfill_max_load_per_core", 1.5)))


def _freeze_scope() -> str:
    from .queue_lib import hzlib

    return hzlib.freeze_scope()


def _freeze_holds(gh: Gh, state: dict[str, Any], out: Backfill) -> bool:
    """Only proven open allows dispatch. Only a proven release may request cancellation."""
    scope = _freeze_scope()
    if scope == "open":
        return False
    out.start = []
    if scope == "release":
        _yield_release(gh, state, out)
    else:
        out.hold = f"{scope} freeze: backfill waits"
        out.lines.append(out.hold)
    return True


def _yield_release(gh: Gh, state: dict[str, Any], out: Backfill) -> Backfill:
    """Only cancel recorded, still matching backfill. The next ordinary tick owns cleanup and retries."""
    out.hold = "release freeze: backfill yields"
    out.lines.append(out.hold)
    for row in state["in_flight"]:
        run, branch = row["run"], row["branch"]
        made = state["made"].get(branch, {})
        if run in out.cancel:
            continue
        if not (type(run) is int and run > 0 and branch.startswith("validation/backfill-")
                and made.get("key") == row["key"] and len(made.get("sha8", "")) == 8):
            continue
        data, why = gh.api(f"actions/runs/{run}")
        if (why or not data or data.get("id") != run or data.get("status") not in ACTIVE
                or data.get("event") != "workflow_dispatch" or data.get("path") != f".github/workflows/{rules.WORKFLOW}"
                or data.get("head_branch") != branch or (data.get("head_sha") or "")[:8] != made["sha8"]):
            continue
        if run not in out.in_flight:
            out.in_flight.append(run)
        if _freeze_scope() != "release":
            break
        out.cancel.append(run)
        if out.applied:
            _, failed = gh.api(f"actions/runs/{run}/cancel", method="POST")
            out.lines.append(f"cancelled backfill {run}" if not failed else f"cancel {run} failed: {failed}")
    return out


def yield_on_freeze() -> list[str]:
    """The driver queue just observed a freeze. Never dispatch, adopt runs or delete refs here."""
    rt, s = runtime(), _settings()
    if "backfill" not in (s.get("daemon_loops") or []) or _freeze_scope() != "release":
        return []
    try:
        with rt.providers.store.lock(LOCK):
            gh = Gh(rt.providers.commands, repo=str(s.get("repo") or ""), clock=rt.providers.clock)
            return _yield_release(gh, _state(rt), Backfill(applied=True)).lines
    except Busy:
        return ["backfill busy: the active tick checks the freeze before dispatch"]


def _look(rt: Any, s: dict[str, Any], apply: bool) -> Backfill:
    repo = str(s.get("repo") or "")
    gh = Gh(rt.providers.commands, repo=repo, clock=rt.providers.clock)
    now = rt.providers.clock.now()
    state = _state(rt)
    state["done"] = {k: v for k, v in state["done"].items() if now - float(v) < KEEP_DONE_SECONDS}
    out = Backfill(applied=apply)
    if _freeze_holds(gh, state, out):
        return out
    limits = _limits(s)
    budget = rate_limit(gh)
    low = budget is None or budget.remaining < limits.api_floor
    if low and not state["in_flight"]:  # nothing to yield: spend no more reads
        out.hold = "the GitHub API budget is unknown" if budget is None else f"GitHub API budget {budget.remaining} below the floor {limits.api_floor}"
        out.lines = [f"backfill: hold: {out.hold}"]
        return out
    if apply:
        _adopt(gh, state, now, out)
    active = _refresh(rt, gh, state if apply else copy.deepcopy(state), now, out, record=apply)
    pool, labels = (s.get("backfill_labels") or ["heinzel-mac-ci"])[0], set(s.get("backfill_labels") or [])
    data, why = gh.api("actions/runners", {"per_page": 100})
    runners = tuple(plan.Runner(name=r["name"], online=r.get("status") == "online", busy=bool(r.get("busy")),
                                labels=frozenset(label.get("name", "") for label in r.get("labels") or []))
                    for r in (data or {}).get("runners", []) if not why and any(label.get("name") == pool for label in r.get("labels") or []))
    _, room = plan.eligible(plan.Facts(now=now, runners=runners, real_jobs=(), in_flight=tuple(active)), limits)
    claim = _exclusive_claim()
    real = _real_jobs(gh, list(s.get("backfill_repos") or [repo]), labels, {a.run for a in active}) if (active or room) and not claim else ()
    wants = bool(room) and real == () and not low and not claim
    candidates = _candidates(gh, s, repo, room > 0) if wants else []
    facts = plan.Facts(now=now, runners=runners, real_jobs=real, in_flight=tuple(active), api_remaining=budget.remaining if budget else None,
                       load_per_core=_load_per_core(), units_today=int(state["days"].get(_today(now), 0)), done=state["done"],
                       self_hosted=_self_hosted(gh, str(s.get("backfill_gate_variable") or "")) if wants else True, exclusive=claim)
    decision = plan.decide(facts, candidates, limits)
    out.hold, out.idle, out.eligible, out.real_queued = decision.hold, decision.idle, decision.eligible, facts.real_queued
    out.in_flight, out.cancel, out.start = [a.run for a in active], decision.cancel, [u.key for u in decision.start]
    out.lines = [f"backfill: {len(runners)} VM runners, {'unknown' if real is None else facts.real_queued} real job(s) waiting, "
                 f"{len(active)} backfill run(s) in flight", *out.lines, *decision.lines()]
    if not apply:
        out.lines.append("dry run: nothing started or cancelled (--apply)")
        return out
    for run in decision.cancel:
        _, failed = gh.api(f"actions/runs/{run}/cancel", method="POST")
        out.lines.append(f"cancelled {run}" if not failed else f"cancel {run} failed: {failed}")
    rt.providers.store.save(KIND, KEY, state)
    for unit in decision.start:
        if _freeze_holds(gh, state, out):  # the freeze can start while this tick owns the lock
            return out
        started = _start(rt, gh, unit, state, now, out)
        out.started.append(started)
        out.lines.append(f"started {unit.key}: run {started.run} on {started.branch}" if started.run
                         else f"not started {unit.key}: {started.refused}")
    rt.providers.store.save(KIND, KEY, state)
    if state["in_flight"]:  # includes a busy pool with no new dispatch
        _freeze_holds(gh, state, out)
    return out


@native("ci backfill", writes=True, help=H(
    "Idle self-hosted VMs run short validating work (repeated tests, main's e2e lanes, queued PR lanes) that yields to real jobs.",
    "Use when VMs idle and you want the plan; the daemon tick runs it with --apply when daemon_loops names backfill.",
    "without --apply nothing (GitHub reads only); with --apply makes one validation branch per unit (an empty commit), starts "
    "focused runs on them through `sm ci one dispatch`, cancels backfill runs while a real job or a release push waits, deletes those branches.",
    "sm ci backfill", "sm ci one status",
    "Starts nothing during any freeze or while its state is uncertain. A verified release freeze yields matching tracked backfill.\n"
    "Holds, and cancels every backfill run, while an exclusive run (a release push) waits for this host's run lock or holds it.\n"
    "Holds while a real job waits or the waiting jobs cannot be read, below backfill_api_floor, while SELF_HOSTED_MAC is off,\n"
    "above backfill_max_load_per_core (this host only), at the daily cap, at backfill_max_in_flight, and while fewer than\n"
    "backfill_reserve + 1 VMs were idle for backfill_idle_minutes. Yielding comes with the next tick: a real job may wait\n"
    "one tick interval (daemon_interval_seconds) plus a VM boot."))
def ci_backfill(apply: bool = typer.Option(False, "--apply", help="Start and cancel runs; without it only the plan is printed.")) -> Backfill:
    rt, s = runtime(), _settings()
    found = driver.current()
    if apply and not found.drives:
        return Backfill(hold=found.refusal("the backfill"), lines=[found.refusal("the backfill")])
    if not apply:
        return _look(rt, s, False)
    try:
        with rt.providers.store.lock(LOCK):
            return _look(rt, s, True)
    except Busy:
        return Backfill(applied=True, hold="another backfill holds its lock", lines=["backfill: another backfill holds its lock; nothing done"])
