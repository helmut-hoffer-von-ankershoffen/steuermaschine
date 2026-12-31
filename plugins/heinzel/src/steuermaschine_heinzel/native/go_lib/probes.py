"""The real state `go` decides on, read-only: git and gh reads, the process list, the adopted state files.
Every probe degrades: one that fails or runs out of time becomes {"unknown": why}.

A `World` carries the providers (the runtime of a native call does not cross into the probe threads).
"""

from __future__ import annotations

import contextvars
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse
from steuermaschine.github.client import Gh
from steuermaschine.github.forge import GitHub

from ... import dropped_release
from .. import updater_hold
from ..coord_lib.base import setting as coord_setting
from ..coord_lib.base import tracker_dir
from ..mini_lib import host as mini_host
from ..queue_lib import core_facts, hzlib
from ..release_lib import rc
from ..release_lib.versions import RC_SUFFIX
from . import legacy
from .decide import ACTIVE, candidate_run, durations, unknown


@dataclass
class World:
    commands: object
    clock: object
    state_dir: Path  # the adopted state files
    core: str  # the bare Core repository on this machine
    repo: str  # OWNER/NAME
    settings: dict[str, Any] = field(default_factory=dict)
    focus_list: dict[str, Any] | None = None  # the focus list of `sm focus` (None: never written, the old focus file is adopted)
    acks: dict[str, Any] = field(default_factory=dict)  # alarm keys acknowledged with `sm alarm ack`
    runs: list[Any] = field(default_factory=list)  # the run states of the engine pipeline (sm head admit)
    requests: list[Any] = field(default_factory=list)  # what `sm release build` asked for, newest first (release_lib/rc.py)
    journals: Any = None  # steuermaschine.subjects.Journals: the queue, train, release and alarm state (journal_view.py)
    _ps: list[Any] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def gh(self) -> Gh:
        return Gh(self.commands, repo=self.repo, timeout=12.0, clock=self.clock)

    def now(self) -> float:
        return self.clock.now()

    def sh(self, argv: list[str], timeout: float = 12, cwd: str | None = None) -> str:
        """Run a read-only command; RuntimeError with a short reason on any failure."""
        name = os.path.basename(argv[0])
        res = self.commands.run(argv, cwd=cwd, timeout=timeout)
        if res.rc:
            tail = (res.err or res.out).strip().splitlines()[-1:] or [""]
            raise RuntimeError(f"{name} timed out after {timeout:.0f}s" if res.rc == 124 else f"{name} exited {res.rc}: {tail[0][:120]}")
        return res.out

    def gh_json(self, args: list[str], timeout: float = 12):
        data, why = self.gh.try_json(args, timeout=timeout, retry=False)
        if why:
            raise RuntimeError(f"gh: {why}"[:160])
        return data

    def processes(self) -> list[tuple[int, str, str]]:
        """(pid, elapsed, command line) of every process; read once per call."""
        with self._lock:
            if self._ps is None:
                rows = []
                for line in self.sh(["ps", "-ww", "-axo", "pid=,etime=,command="], timeout=5).splitlines():
                    parts = line.split(None, 2)
                    if len(parts) == 3 and parts[0].isdigit():
                        rows.append((int(parts[0]), parts[1], parts[2]))
                self._ps = rows
            return self._ps


def setting(w: World, name: str, default):
    value = (w.settings or {}).get(name)
    return default if value in (None, "") else value


# ---------------------------------------------------------------- git and GitHub
def core_of(w: World) -> str:
    """The Core checkout git reads run in; a probe fails with the setting's name when it is not set (never the cwd)."""
    if not w.core:
        raise RuntimeError("core_repo_dir is not set")
    return w.core


def probe_main(w: World) -> dict[str, Any]:
    # without a Core checkout on this Mac (read-only use) the GitHub API names main's head
    argv = ["git", "-C", core_of(w), "ls-remote", "origin", "refs/heads/main"] if w.core else ["gh", "api", f"repos/{w.repo}/commits/main", "--jq", ".sha"]
    out = w.sh(argv, timeout=10)
    sha = out.split()[0] if out.split() else ""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("git ls-remote returned no main")
    return {"sha": sha}


def probe_runs(w: World) -> list[Any]:
    return w.gh_json(["run", "list", "-R", w.repo, "-L", "60", "--json", "databaseId,headBranch,headSha,status,conclusion,workflowName,event,createdAt,updatedAt"])


def probe_active_runs(w: World) -> dict[str, Any]:
    """Separate bounded active inventory; incomplete reads never establish idle."""
    result = GitHub(w.commands, repo=w.repo, timeout=12, clock=w.clock).active(limit=300)
    return {"complete": result.state == "ok" and not result.truncated,
            "reason": result.state if result.state != "ok" else "truncated" if result.truncated else "",
            "runs": [{"databaseId": run.id, "headBranch": run.branch, "status": run.status,
                      "workflowName": run.workflow} for run in result.runs]}


def probe_prs(w: World) -> list[Any]:
    return w.gh_json(["pr", "list", "-R", w.repo, "--state", "open", "-L", "60", "--json",
                      "number,title,headRefName,headRefOid,isDraft,mergeStateStatus,statusCheckRollup"])


def probe_releases(w: World) -> dict[str, Any]:
    latest = w.gh_json(["api", f"repos/{w.repo}/releases/latest"]) or {}
    return {"latest": str(latest.get("tag_name", "")).removeprefix("v"), "published": latest.get("published_at", "")}


def probe_ready(w: World) -> dict[str, Any]:
    """The work that can start now, in the order we take it: from the tracker's export alone, whatever its age."""
    from ..tasks_lib import export, schema

    try:
        found = export.load(tracker_dir(w.settings))
    except Refuse:  # no tracker is configured
        return {}
    rows = (found.startable() if found else None) or []
    prefix = str(coord_setting(w.settings, "coord_bead_prefix"))
    return {"count": len(rows), "first": [{"bead": str(row["id"]).removeprefix(prefix), "priority": row.get("priority"), "title": str(row.get("title") or ""),
                                           "next": schema.NEXT in schema.labels(row)} for row in rows[:3]]}


def probe_since_tag(w: World, main_sha: str, latest: str) -> dict[str, Any]:
    if not (main_sha and latest):
        raise RuntimeError("needs main and the latest release")
    if not w.core:
        return {"count": int(w.sh(["gh", "api", f"repos/{w.repo}/compare/v{latest}...{main_sha}", "--jq", ".ahead_by"], timeout=15).strip())}
    return {"count": int(w.sh(["git", "-C", core_of(w), "rev-list", "--count", f"v{latest}..{main_sha}"], timeout=8).strip())}


# ---------------------------------------------------------------- the merge queue, the train, releases
def open_batch(items: list[dict]) -> dict | None:
    """As `batch_queue.open_batch`, whose module needs the queue's settings: the row of the batch under test."""
    return next((i for i in items if i.get("batch_members") and not i.get("batch_done")), None)


def queue_waits(items: list[dict], now: float) -> list[str]:
    """`item 790: waiting 277 min: BLOCKED with green checks ...` for every queued PR, from what the last tick recorded."""
    out = []
    batch = open_batch(items)
    for item in items:
        if item.get("status") != "queued":
            continue
        if batch and item is not batch and item.get("repo") == hzlib.CORE:  # waits on purpose while the batch is tested
            continue
        if item.get("waiting_since"):
            out.append(f"item {item['key']}: waiting {int((now - item['waiting_since']) / 60)} min: {item.get('wait_reason') or 'reason not recorded'}")
        elif item.get("ready_since"):
            age = int((now - item["ready_since"]) / 60)
            if age > 15:
                out.append(f"item {item['key']}: ready and unmerged for {age} min; a gate above holds it, or the runner is not ticking (sm mini loops)")
    return out


FREEZE_STATUS = {
    "release": "the verified release hold blocks ordinary merges across all repositories, including tooling",
    "incident": "the incident merge freeze holds every repository",
    "uncertain": "unverified release hold state blocks every repository",
}


def queue_verdict(data: dict, scope: hzlib.FreezeScope, stalls: list[str]) -> str:
    if scope != "open":
        return FREEZE_STATUS[scope]
    queued = [i["key"] for i in data["items"] if i.get("status") == "queued"]
    if not queued:
        return "nothing queued"
    if data.get("blocked") == "merge freeze is on":
        return "the freeze was lifted after the last tick; the next tick (within 5 minutes) gates again"
    if data.get("blocked"):
        return f"last tick: {data['blocked']}"
    if stalls:
        return "no queue-level block recorded, but " + "; ".join(line.removeprefix("item ") for line in stalls)
    return "no block recorded; the next tick should merge"


def main_runs(w: World, limit: int = 5) -> list[dict]:
    rows, _ = w.gh.try_json(["run", "list", "-R", w.repo, "--workflow", core_facts.ci_file(), "--branch", "main", "-L", str(limit),
                             "--json", "status,conclusion,databaseId,headSha,attempt,createdAt"], timeout=12, retry=False)
    return rows if isinstance(rows, list) else []


def probe_queue(w: World) -> dict[str, Any]:
    data = _source(w).queue_state()
    scope = hzlib.freeze_scope(w.state_dir)
    queued = [str(i.get("key")) for i in data["items"] if i.get("status") == "queued"]
    added = {str(i.get("key")): i.get("added") for i in data["items"] if i.get("status") == "queued" and i.get("added")}
    batch = open_batch(data["items"])
    return {"queued": queued, "batch": str(batch.get("pr") or "") if batch else "",
            "in_batch": [str(m.get("key")) for m in batch.get("batch_members") or []] if batch else [], "freeze": scope != "open", "freeze_scope": scope, "verdict": queue_verdict(data, scope, queue_waits(data["items"], w.now())),
            "main_runs": [{"databaseId": r.get("databaseId"), "headSha": r.get("headSha"), "status": r.get("status"), "conclusion": r.get("conclusion") or ""}
                          for r in main_runs(w)], "added": added}


def probe_train(w: World) -> dict[str, Any]:
    """One line per active train and per release tail, from their state files; `running` from the process list."""
    running = {m[1] for _, _, cmd in _processes_or_none(w) if (m := re.search(r"-train run (\d+\.\d+\.\d+(?:rc[1-9]\d*)?)(?![\w.])", cmd))}
    trains = [f"train v{t['version']}: {t.get('phase')} ({'running' if t.get('version') in running else 'idle'}, attempts {t.get('attempts', 0)})"
              + (f": {t['reason']}" if t.get("reason") else "") for t in _source(w).active_trains()]
    tails, active_tail = [], None
    for version, data in _source(w).release_tails():
        if data.get("version") == version and not data.get("finished"):
            active_tail = version
        absorbed = f" (absorbed by {data['absorbed_by']})" if data.get("absorbed_by") else ""
        verdict = ("ACCEPTED" if data.get("accepted") else f"NOT ACCEPTED{absorbed}") if data.get("finished") else (
            "acceptance dispatched" if data.get("acceptance_requested") else "tail running")
        tails.append(f"{version} tail: {verdict}, acceptance run {data.get('acceptance_run_id') or data.get('acceptance_run') or '-'}")
    return {"trains": trains, "tails": tails[-2:], "active_tail": active_tail}


def _processes_or_none(w: World) -> list[Any]:
    try:
        return w.processes()
    except RuntimeError:
        return []


def probe_release(w: World) -> dict[str, Any]:
    accepted = _source(w).accepted_versions()
    return {"active": _source(w).release_receipt(), "latest_accepted": max(accepted, key=legacy.version_key) if accepted else None,
            "dropped": _source(w).dropped_candidates(), "build": newest_build(w)}


def newest_build(w: World) -> dict[str, Any]:
    """The newest build that was asked for, first one still on its way. One that found nothing new to cut is none."""
    rows = [r for r in w.requests if isinstance(r, dict) and r.get("state") and r.get("state") != rc.NOTHING]
    row = next((r for r in rows if r["state"] in (rc.CUTTING, rc.TAGGED)), rows[0] if rows else {})
    return {key: row[key] for key in ("version", "state") if key in row}


def probe_holds(w: World) -> dict[str, Any]:
    files = _source(w).hold_files()
    prs = {}
    actions = setting(w, "go_pr_actions_file", None)
    try:
        rows = legacy.pr_actions(Path(str(actions)).expanduser() if actions else None)
        prs = {k: str(v.get("action", "")) for k, v in rows.items() if isinstance(v, dict) and v.get("hold") is True}
    except (OSError, ValueError) as exc:
        files.append(f"PR action table unreadable: {exc}")
    return {"files": files, "prs": prs}


def probe_alarms(w: World) -> dict[str, Any]:
    return _source(w).alarm_state()


def _source(w: World) -> Any:
    """Where the queue, train, release and alarm state is read: the subject journals (journal_view.py)."""
    from ..journal_view import source

    return source(w)


PIPELINE_KINDS = ("runs.head.admit",)
OPEN = ("finished", "superseded")
HISTORY_DAYS = 2.0  # a run not updated for this long is history (setting go_history_days): its journal keeps it, go skips it
# The steps of `sm head admit` today, as the pipeline names them (a test compares them: a step missing here hides its runs);
# a run that names any other is state of the deleted admission. No import: it would bring the whole registry into each review unit.
ADMIT_STEPS = ("check", "suite", "protected review", "pr", "queue")


def from_deleted_admission(state: dict) -> bool:
    """A head.admit run saved by the old admission (packet, prepare, plan steps): not work, so never a NEXT."""
    named = [*(state.get("steps") or {}), *([state["running"]] if state.get("running") else [])]
    return state.get("pipeline") == "head.admit" and any(name not in ADMIT_STEPS for name in named)


def probe_pipelines(w: World) -> list[Any]:
    """The unfinished pipeline runs, each with what `go` needs to judge it: is the process of a running step alive,
    and where is the worktree's head now (a head run whose worktree moved on is superseded by the next run)."""
    from steuermaschine.go import is_history

    out = []
    days = float((getattr(w, "settings", None) or {}).get("go_history_days") or HISTORY_DAYS)
    now = w.now() if hasattr(w, "now") else None
    root = getattr(w, "state_dir", None)
    retired = dropped_release.dropped_heads(root) if root is not None else {}
    for state in w.runs:
        if not isinstance(state, dict) or state.get("status") in OPEN or from_deleted_admission(state) or (now is not None and is_history(state, now, days)):
            continue
        if state.get("pipeline") == "head.admit" and state.get("key") in retired:
            continue
        row = {k: state.get(k) for k in ("pipeline", "key", "label", "arg", "status", "phase", "next", "waiting_on", "trap", "running", "pid", "review", "fingerprint")}
        row["external_done"] = any(v.get("status") == "done" and k in ("apply", "pr", "queue", "admit apply", "resume") for k, v in (state.get("steps") or {}).items())
        if state.get("status") == "running" and isinstance(state.get("pid"), int):
            row["alive"] = _alive(state["pid"])
        if state.get("arg") and not row.get("alive") and state.get("pipeline") == "head.admit" and not Path(str(state["arg"])).is_dir():
            continue  # its worktree is gone: merged, or given up; no command can continue it
        if state.get("pipeline") == "head.admit" and state.get("arg"):
            try:
                row["worktree_head"] = w.sh(["git", "-C", str(state["arg"]), "rev-parse", "HEAD"], timeout=5).strip()
            except RuntimeError:
                row["worktree_head"] = ""
        out.append(row)
    return out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def host_text(w: World, host: str, path: str) -> str | None:
    """A file of the live service's host, read there (`cat`); None when it cannot be read."""
    try:
        return w.sh(mini_host.argv(host, ["cat", path]), timeout=20)
    except RuntimeError:
        return None


def probe_mini(w: World, live: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"cli": None, "live": None, "live_ok": None}
    binary = str(setting(w, "mini_cli", "hz"))
    host = mini_host.host_of(w.settings)  # the live service on another Mac: the same read-only probes over ssh
    argv = [binary, "--version"]
    reply = w.sh(mini_host.argv(host, argv) if host else argv, timeout=20 if host else 10)
    found = re.findall(rf"^\S+ (\d+\.\d+\.\d+{RC_SUFFIX})$", reply, re.MULTILINE)
    out["cli"] = found[0] if found else None
    out["held"] = updater_hold.held_version(w.settings, (lambda path: host_text(w, host, path)) if host else None)
    if out["held"]:
        try:
            tail = next((data for version, data in _source(w).release_tails() if version == out["held"]), None)
        except Exception:  # the tail is extra: unreadable means the plain hold is named
            tail = None
        if (found := updater_hold.rejection(tail)) is not None:
            out["rejected"] = {"run": found[0], "reason": found[1]}
    return out


# ---------------------------------------------------------------- declared focus
def focus_head(w: World, worktree: str) -> dict[str, Any]:
    """Branch, head, subject and dirtiness of a worktree, read live (the head may move after it was declared)."""
    git = ["git", "-C", worktree]
    head = w.sh([*git, "rev-parse", "HEAD"], timeout=5).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise RuntimeError("no commit checked out")
    return {"head": head, "branch": w.sh([*git, "rev-parse", "--abbrev-ref", "HEAD"], timeout=5).strip(),
            "subject": w.sh([*git, "log", "-1", "--format=%s"], timeout=5).strip()[:72],
            "dirty": bool(w.sh([*git, "status", "--porcelain", "--untracked-files=no"], timeout=8).strip())}


def declared_focus(w: World) -> list[dict]:
    """The declared focus worktrees: the focus list of `sm focus` (entries that are paths). The focus file of the
    scripted era is history and is not read: NEXT comes from GitHub and the journals only."""
    return [{"worktree": key, "for": value.get("for") or "", "note": value.get("note") or "", "source": "focus-list"}
            for key, value in (w.focus_list or {}).items() if isinstance(value, dict) and str(key).startswith(("/", "~"))]


def probe_focus(w: World) -> list[Any]:
    """The declared focus heads with their live state; one read per entry tells whether the head is merged."""
    out = []
    for entry in declared_focus(w):
        row = {**entry, "head": None, "branch": entry.get("branch"), "prs": None}
        try:
            row.update(focus_head(w, str(entry["worktree"])))
        except RuntimeError as exc:
            if "No such file or directory" in str(exc):  # the worktree is gone: merged or given up, nothing ships from it
                continue
            row["error"] = str(exc)
        if row["head"] and row.get("branch") not in (None, "HEAD"):
            try:
                row["prs"] = w.gh_json(["pr", "list", "-R", w.repo, "--head", row["branch"], "--state", "all", "-L", "10", "--json", "number,state,headRefOid"], timeout=10)
            except RuntimeError:
                row["prs"] = None  # unknown is never merged
        out.append(row)
    return out


# ---------------------------------------------------------------- candidate history
def _active_history_rows(value: object) -> list[dict]:
    return [row for row in value if isinstance(row, dict) and str(row.get("status")) in ACTIVE] if isinstance(value, list) else []


def collect_times(w: World, state: dict) -> None:
    """Ask only for a running candidate's own history. gh pages through the workflow, independently of other traffic."""
    inventory = state.get("active_runs") or {}
    active = _active_history_rows(inventory.get("runs") if isinstance(inventory, dict) else None)
    # The independent inventory can time out or truncate even when the candidate is in the recent run list.
    active += _active_history_rows(state.get("runs"))
    for cut, key in ((False, "release_times"), (True, "cut_times")):
        if not any(candidate_run(row, cut=cut) for row in active):
            continue
        try:
            # GitHub has no release-branch prefix filter. Bound that scan and never imply it was exhaustive.
            limit = 20 if cut else 300
            workflow = rc.CUT_WORKFLOW if cut else core_facts.ci_file()
            rows = w.gh_json(["run", "list", "-R", w.repo, "--workflow", workflow, "--status", "completed",
                              "-L", str(limit), "--json", "databaseId,headBranch,status,conclusion,workflowName,createdAt,updatedAt"],
                             timeout=10)
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise RuntimeError("unreadable candidate history")
            sample = durations(rows, cut=cut)
            if len(rows) >= limit and len(sample) < 5:
                raise RuntimeError("candidate history incomplete")
            state[key] = sample
        except Exception as exc:
            state[key] = unknown(exc)


# ---------------------------------------------------------------- all of them, under one deadline
def collect(w: World, live: bool = False, budget: float | None = None) -> dict[str, Any]:
    """Run every probe in parallel under one deadline; a late or failing probe becomes {'unknown': why}."""
    budget = float(budget or setting(w, "go_budget_seconds", 18))
    probes = {"main": probe_main, "runs": probe_runs, "active_runs": probe_active_runs, "prs": probe_prs, "releases": probe_releases,
              "queue": probe_queue, "train": probe_train, "release": probe_release, "holds": probe_holds, "mini": lambda world: probe_mini(world, live),
              "alarms": probe_alarms, "focus": probe_focus, "ready": probe_ready,
              "pipelines": probe_pipelines}
    state: dict = {}
    done: dict = {}

    def work(name: str, fn) -> None:
        try:
            done[name] = fn(w)
        except Exception as exc:
            done[name] = unknown(exc if isinstance(exc, RuntimeError) else f"{type(exc).__name__}: {exc}")

    # with the command's context: without it a probe reads GitHub past the providers, on a process and a clock of its own
    threads = {name: threading.Thread(target=work, args=(name, fn), daemon=True, name=f"go-{name}", context=contextvars.copy_context())
               for name, fn in probes.items()}
    for thread in threads.values():
        thread.start()
    deadline = _Deadline(budget)
    for name, thread in threads.items():
        thread.join(deadline.left())
        state[name] = done[name] if name in done else unknown(f"no answer within {budget:.0f}s")
    try:
        state["since_tag"] = probe_since_tag(w, state["main"].get("sha", ""), state["releases"].get("latest", ""))
    except Exception as exc:
        state["since_tag"] = unknown(exc)
    try:
        state["main_ci"] = probe_exact_main_ci(w, state)
    except Exception as exc:
        state["main_ci"] = unknown(exc)
    try:
        state["main_workload"] = probe_main_workload(w, state)
    except Exception as exc:
        state["main_workload"] = unknown(exc)
    collect_times(w, state)
    return state


def full_candidate_jobs(w: World, sha: str) -> frozenset[str] | None:
    """The success jobs of the full candidate workload, from Core's reviewed release policy at `sha` (None: unknown)."""
    from ..queue_lib import core_policy, release_candidate

    try:
        policy = core_policy.at_commit_api(lambda path: w.gh_json(["api", f"repos/{w.repo}/{path}"], timeout=10), sha)
    except release_candidate.CandidateError:
        return None
    return frozenset(name for name, conclusion in policy.expected_jobs("workflow_dispatch").items() if conclusion == "success")


def probe_exact_main_ci(w: World, state: dict) -> dict[str, Any]:
    """Read the CI workflow for the exact main SHA; incomplete inventories are unknown."""
    from . import decide

    sha = state.get("main", {}).get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("main SHA unavailable")
    rows = w.gh_json(["run", "list", "-R", w.repo, "--workflow", core_facts.ci_file(), "--branch", "main", "--commit", sha,
                      "-L", "100", "--json", "databaseId,headBranch,headSha,status,conclusion,workflowName,event,createdAt"], timeout=12)
    if not isinstance(rows, list) or len(rows) >= 100:
        raise RuntimeError("main CI inventory unavailable or incomplete")
    fields = ("databaseId", "headBranch", "headSha", "status", "conclusion", "workflowName", "event")
    if any(not isinstance(row, dict) or any(field not in row for field in fields) or type(row["databaseId"]) is not int for row in rows):
        raise RuntimeError("main CI inventory malformed")
    result = decide.main_ci(rows, sha, exact=True)
    return {**result, "sha": sha}


def probe_main_workload(w: World, state: dict) -> dict[str, Any]:
    """What main's CI run actually ran (focused, full or unknown), from its job list: one read of that run's jobs."""
    from . import decide

    sha = state["main"].get("sha", "") if isinstance(state.get("main"), dict) else ""
    ci = state.get("main_ci") if isinstance(state.get("main_ci"), dict) else {}
    if ci.get("sha") != sha:
        return {"run": None, "workload": "unknown"}
    if not ci.get("run"):
        return {"run": None, "workload": "unknown"}
    data = w.gh_json(["api", f"repos/{w.repo}/actions/runs/{ci['run']}/jobs?per_page=100"], timeout=10)
    jobs = data.get("jobs") if isinstance(data, dict) else None
    full = full_candidate_jobs(w, sha)
    if full is None:
        return {"run": ci["run"], "workload": "unknown"}
    return {"run": ci["run"], "workload": decide.workload(jobs, full)}


class _Deadline:
    """Wall time left of a budget. Real time on purpose: it bounds real threads (the clock provider may be a fake)."""

    def __init__(self, seconds: float):
        import time as _time

        self._now, self.end = _time.monotonic, _time.monotonic() + seconds

    def left(self) -> float:
        return max(0.1, self.end - self._now())
