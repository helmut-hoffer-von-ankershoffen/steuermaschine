"""Rerun a Core or steuermaschine CI run that is red only for infrastructure reasons.

A run qualifies when EVERY job of its latest attempt that did not pass, the aggregate aside, is one of:
- never given a hosted runner: it failed or was cancelled without executing a step and carries GitHub's not-acquired
  annotation (main's newest completed push and macOS-lane runs, and the CI run of a queued PR's pinned head);
- queued past the limit (setting queue_infra_queued_minutes, default 45): a job no runner took for that long, in a run
  where nothing else still runs, is cancelled ONCE per run (recorded before the request) and then counts as never
  acquired: GitHub keeps such a job queued for hours (the macOS arm64 shortage, 2026-12-09). The attempt cancelled so is
  rerun also when other jobs of it failed by themselves (bead a1vk2): they go along that one time, for GitHub reruns
  every failed job of a run together. The next attempt is judged by the rule above again;
- for a queued PR's run only: its tool download failed in setup, so no test ran, or it only repeats such a job
  (setup_failure.py); or its test sessions ran out of their time and no test had failed (slow_machine.py), once, on its
  first attempt. Main and release PRs keep their first attempt.
- on main only (both repositories; also while a release candidate holds main, bead iu93k): a job whose self-hosted runner
  lost communication with GitHub (runner_lost.py: no failed step, a self-hosted runner, and GitHub's annotation; never
  a missing log alone). Such a run is rerun ONCE: only its attempt 1 and only when nothing was rerun for it before; a
  second loss is never rerun (logged and remembered once). Only main's own runs count (a push or dispatch on main of
  the repository, never a fork's branch named main). A run red only by lost runners is rerun although a release is
  active (the release waits on exactly that run); a lost runner beside a never-acquired job keeps the release guard.
  The queue log, the note, the audit line and `sm queue why` name each runner and the time.
- on main only, as for a lost runner: a job that was ended from outside, by its own time limit, a fault of GitHub's machines or
  a self-hosted machine that had to stop (cut_off.py). Rerun ONCE per run, also during a release, when its log was read, shows no failure before the end and did not
  go silent long before it; else, and when it is cut off again or Core's focused jobs would refuse a second attempt, it is
  the ALERT `main-cut-off:RUN` at once, with the job, its time, the reason and the command.
At most LIMIT reruns per run id; each is recorded in the queue state BEFORE the request is sent, so an attempt is never
asked for twice, whatever the outcome, and written to the audit log overrides.jsonl (gate `infra-rerun`). Anything else,
or anything unreadable, changes nothing. A release/* branch (the candidate's first-attempt rule) and main during a
release are never touched; a job that ran a step and failed (a real test failure) never qualifies. What counts as green
is decided elsewhere and is unchanged. `sm queue why` lists the records of the last day (why_lines).

The aggregate: Core's from its policy; steuermaschine's is a required check of main's ruleset that started after every
infrastructure job had ended (it only repeats their results: `TEST: abandoned`).

`q` is the queue module (state, log, readers).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from steuermaschine.github.logs import job_log

from ..release_lib import candidate_capacity
from . import core_facts, cut_off, hzlib, main_lanes, overrides, runner_lost, setup_failure, slow_machine, wire

LIMIT = 2
STALE = "queued past the limit"
OWN_FAILURE = "failed by itself"  # beside a job this module cancelled: no infrastructure, rerun along with it once
SETTLE_SECONDS = 600  # GitHub may still show the old failed checks this long after a request
STATE = "unacquired_reruns"
RED = ("failure", "cancelled", "timed_out", "startup_failure")
PASSED = ("success", "skipped", "neutral")
SHA = re.compile(r"[0-9a-f]{40}")
FOCUSED = "Focused"  # Core's focused jobs accept run attempt 1 only
QUEUED_MINUTES = 45.0  # the default of the setting queue_infra_queued_minutes
SHOWN_SECONDS = 86400  # `sm queue why` lists the records of the last day


def repos() -> tuple[str, ...]:
    """The repositories whose main and queued PRs get the rerun."""
    return (hzlib.CORE, hzlib.SM)


def workflow(repo: str) -> list[str]:
    """`gh run list` words naming the CI workflow: Core's from its policy; any other repository: every workflow, one
    stream per workflow name (no fact of its CI is typed in here)."""
    return ["--workflow", core_facts.ci_file()] if repo == hzlib.CORE else []


def streams(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Runs grouped by workflow name, each newest first as given."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("workflowName") or ""), []).append(row)
    return list(grouped.values())


def queued_limit() -> float:
    """Seconds a job may sit queued without a runner before its run is cancelled for a rerun."""
    value = wire.setting("queue_infra_queued_minutes")
    return float(value if isinstance(value, (int, float)) and value > 0 else QUEUED_MINUTES) * 60


def _read(path: str, repo: str = hzlib.CORE) -> Any:
    value = hzlib.ghj("api", f"repos/{repo}/{path}", default=None)
    if value is None:
        raise ValueError(f"{path} unreadable")
    return value


def _annotations(job: dict[str, Any], repo: str) -> list[dict[str, Any]]:
    if repo == hzlib.CORE:
        return candidate_capacity.annotations(job, api=_read)
    if job.get("check_run_url") != f"https://api.github.com/repos/{repo}/check-runs/{job.get('id')}":
        raise ValueError("annotations are not bound to the same job")
    rows = _read(f"check-runs/{job['id']}/annotations?per_page=100", repo)
    if not isinstance(rows, list) or len(rows) >= 100:
        raise ValueError("annotation inventory unreadable")
    return rows


def _not_acquired(job: dict[str, Any], repo: str = hzlib.CORE) -> bool:
    if job.get("conclusion") not in ("failure", "cancelled") or job.get("steps") != []:
        return False
    rows = _annotations(job, repo)
    failures = [row.get("message") for row in rows if row.get("annotation_level") == "failure"]
    return bool(failures) and all(message == candidate_capacity.NOT_ACQUIRED for message in failures)


def _log(job: dict[str, Any], repo: str = hzlib.CORE) -> str:
    if type(job.get("id")) is not int:
        return ""
    code, log = hzlib.gh(*job_log(repo, job["id"]))
    return log if code == 0 else ""


def _api(path: str) -> Any:
    return hzlib.ghj("api", path, default=None)


def _cancelled_here(job: dict[str, Any], stale: tuple[str, ...]) -> bool:
    """JOB is one of STALE, the jobs that waited when this module cancelled their run, and never ran a step."""
    return job.get("name") in stale and job.get("conclusion") == "cancelled" and job.get("steps") == []


def _infra(job: dict[str, Any], setup: bool, repo: str = hzlib.CORE, stale: tuple[str, ...] = (), lost: bool = False, first: bool = False) -> str:
    """Why JOB, which did not pass, says nothing about the code: "never acquired", "queued past the limit" (a job this
    module cancelled, STALE, that never ran a step), "runner-lost (runner R lost at T)" and "cut off (its limit of N min at T)"
    (only with LOST: main),
    "download failed in setup" (Core, only with SETUP), "too slow (...)" (the same, only on the FIRST attempt), "derived" (the coverage floor repeating its Coverage job), or ""
    for anything else or unreadable."""
    if _cancelled_here(job, stale):
        return STALE
    if _not_acquired(job, repo):
        return "never acquired"
    if lost and (evidence := runner_lost.job_lost(job, repo, _api)):
        return f"{runner_lost.CAUSE} ({evidence})"
    if lost and (evidence := cut_off.job_cut_off(job, repo, _api)):
        return f"{cut_off.CAUSE} ({evidence})"
    if repo != hzlib.CORE or not setup or job.get("conclusion") != "failure" or str(job.get("name")).startswith(FOCUSED):
        return ""
    log = _log(job)
    if setup_failure.download(log):
        return "download failed in setup"
    if first and (evidence := slow_machine.too_slow(job, log)):
        return f"{slow_machine.CAUSE} ({evidence})"
    return "derived" if setup_failure.derived(log) else ""


def _jobs(q: Any, repo: str, run_id: int, attempt: int) -> list[dict[str, Any]] | None:
    if repo == hzlib.CORE:
        jobs: Any = q.attempt_jobs(run_id, attempt)
        return jobs if isinstance(jobs, list) else None
    payload = hzlib.jobs_payload(repo, run_id, attempt)
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list) or payload.get("total_count") != len(payload["jobs"]):
        return None
    jobs = payload["jobs"]
    return jobs if jobs and all(isinstance(job, dict) and isinstance(job.get("name"), str) for job in jobs) else None


def _stamp(text: Any) -> float:
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except ValueError:
        return 0.0


def _aggregates(repo: str, jobs: list[dict[str, Any]], infra: dict[str, str]) -> set[str]:
    """The jobs that only repeat the others' results: Core's aggregate; in another repository a required check that started
    after every infrastructure job had ended (it was waiting on them: `needs`)."""
    if repo == hzlib.CORE:
        return {core_facts.aggregate()}
    ended = max((_stamp(job.get("completed_at")) for job in jobs if job.get("name") in infra), default=0.0)
    required = hzlib.required_checks(repo) or frozenset()
    return {str(job["name"]) for job in jobs if job.get("name") in required and ended and _stamp(job.get("started_at")) >= ended}


def infra_jobs(q: Any, run_id: int, attempt: int, sha: str, setup: bool, repo: str = hzlib.CORE, lost: bool = False) -> dict[str, str]:
    """{name: why} of the jobs that did not pass, when EVERY one of them is infrastructure, or when this module cancelled
    ATTEMPT for want of a runner (the others are then OWN_FAILURE); {} otherwise."""
    jobs = _jobs(q, repo, run_id, attempt)
    if not jobs or any(job.get("status") != "completed" or job.get("head_sha") != sha for job in jobs):
        return {}
    cancelled = (q.load().get(STATE, {}).get(str(run_id)) or {}).get("stale", {})
    stale = tuple(cancelled.get("jobs") or ())
    ours = cancelled.get("attempt") == attempt and any(_cancelled_here(job, stale) for job in jobs)
    aggregate = core_facts.aggregate() if repo == hzlib.CORE else ""
    found: dict[str, str] = {}
    later: list[dict[str, Any]] = []
    for job in jobs:
        if job["name"] == aggregate or job.get("conclusion") in PASSED:
            continue
        why = _infra(job, setup, repo, stale, lost, attempt == runner_lost.ONCE)
        if not why and repo != hzlib.CORE:
            later.append(job)  # perhaps the aggregate: judged once the infrastructure jobs are known
            continue
        if not why and not ours:
            return {}
        found[str(job["name"])] = why or OWN_FAILURE
    real = {str(job["name"]) for job in later} - (_aggregates(repo, jobs, found) if later else set())
    if real and not ours:
        return {}
    found |= dict.fromkeys(sorted(real), OWN_FAILURE)
    return found if set(found.values()) - {"derived"} else {}


def _audit(line: str, repo: str, run_id: int, sha: str, attempt: int) -> None:
    """One line in the audit log beside the operator's overrides; an unwritable log is said in the queue log, not fatal."""
    overrides.audit(overrides.entry("sm daemon queue", "infra-rerun", line, repo=repo, run=run_id, head=sha, attempt=attempt))


def _record(q: Any, line: str, repo: str, run_id: int, sha: str, attempt: int) -> None:
    q.log(line)
    hzlib.note(f"sm queue: {line}")
    try:
        _audit(line, repo, run_id, sha, attempt)
    except OSError as error:
        q.log(f"infra-rerun audit log not written: {error!r}")


def is_lost(why: str) -> bool:
    """A cause that is rerun once per run and also during a release: the runner was lost, or GitHub cut the job off."""
    return why.startswith((runner_lost.CAUSE, cut_off.CAUSE))


def is_cut_off(why: str) -> bool:
    return why.startswith(cut_off.CAUSE)


ALARM = "main-cut-off:"


def warn(q: Any, run_id: int, record: dict[str, Any]) -> None:
    """The ALERT of a run that was cut off and is not rerun any more, kept while it is main's newest run."""
    if text := (record.get("lost_refused") or {}).get("alarm"):
        q.wire.raise_alarm(f"{ALARM}{run_id}", "ALERT", text)


def clear_old(q: Any, repo: str, newest: set[int]) -> None:
    """Take the ALERT back once another run is main's newest finished one, or the run goes again or is green."""
    records = q.load().get(STATE, {})
    for run_id, record in records.items():
        refused = record.get("lost_refused") or {}
        if refused.get("alarm") and str(record.get("repo") or hzlib.CORE) == repo and int(run_id) not in newest:
            q.wire.clear_alarm(f"{ALARM}{run_id}")
            records = {**records, run_id: {**record, "lost_refused": {k: v for k, v in refused.items() if k != "alarm"}}}
            q.update(**{STATE: records})


def lost_again(attempt: int, attempts: list[int]) -> bool:
    """A lost runner at this ATTEMPT is never rerun: it is not attempt 1, or this run was rerun before (once per run)."""
    return attempt != runner_lost.ONCE or bool(attempts)


def main_origin(run: dict[str, Any], repo: str) -> bool:
    """RUN is main's own: a push or dispatch on main of REPO itself, never a fork's branch that is named main."""
    head = run.get("head_repository")
    return (run.get("event") in ("push", "workflow_dispatch") and run.get("head_branch") == "main"
            and isinstance(head, dict) and head.get("full_name") == repo)


def refuse_lost(q: Any, records: dict[str, Any], record: dict[str, Any], run_id: int, attempt: int, jobs: dict[str, str],
                repo: str, sha: str, what: str, once: str = "never rerun a second time") -> None:
    """Remember, once, that ATTEMPT of RUN_ID lost its runners or was cut off again and is not rerun, for the reason ONCE:
    logged and audited, an ALERT when it was cut off; later ticks stop before reading its jobs."""
    evidence = {name: why for name, why in jobs.items() if is_lost(why)}
    where = "" if repo == hzlib.CORE else f"{repo.split('/')[-1]} "
    reasons = "; ".join(f"{name} ({why})" for name, why in evidence.items())
    cut = any(is_cut_off(why) for why in evidence.values())
    refused: dict[str, Any] = {"attempt": attempt, "at": int(time.time()), "jobs": evidence}
    if cut:
        refused["alarm"] = (f"{where}main run {run_id} at {sha[:8]} is not green and nothing will change that: {reasons}, attempt {attempt}; {once}. "
                            f"Read its log, then by hand: gh run rerun {run_id} --failed -R {repo}; for good: "
                            + ("look at the machine (sm self runners)" if all(cut_off.STOPPED in why for why in evidence.values() if is_cut_off(why))
                               else "make the job shorter or raise its limit"))
    again = " again" if attempt > 1 or record.get("attempts") else ""
    record = {**record, "sha": sha, "repo": repo, "what": what, "lost_refused": refused}
    q.update(**{STATE: {**records, str(run_id): record}})
    _record(q, f"infra-rerun refused: {where}{what} run {run_id} at {sha[:8]}, {'cut off' if cut else runner_lost.CAUSE}{again} at attempt {attempt}: "
               f"{reasons}; {once}: {'see the alarm' if cut else 'check the runner host (sm self runners)'}", repo, run_id, sha, attempt)
    warn(q, run_id, record)


def request(q: Any, run_id: int, sha: str, what: str, guard: Callable[[], str] = lambda: "", setup: bool = False,
            repo: str = hzlib.CORE, lost: bool = False) -> bool:
    """Send one rerun of RUN_ID when it qualifies. True while a rerun of this run is sent and its result is not in.
    LOST: a job whose self-hosted runner was lost qualifies too (main only), once per run."""
    records = q.load().get(STATE, {})
    record = records.get(str(run_id), {"attempts": [], "at": 0})
    attempts = record.get("attempts") or []
    recent = bool(attempts) and time.time() - record.get("at", 0) < SETTLE_SECONDS
    run = _read(f"actions/runs/{run_id}", repo)
    if run.get("id") != run_id or run.get("head_sha") != sha or type(run.get("run_attempt")) is not int:
        return False
    if run.get("status") != "completed":
        return recent or cancel_stale(q, repo, run, what, guard)
    attempt = run["run_attempt"]
    if attempt in attempts:
        return recent
    if len(attempts) >= LIMIT or run.get("conclusion") not in RED:
        return False
    if (record.get("lost_refused") or {}).get("attempt") == attempt:
        warn(q, run_id, record)
        return False  # refused once already: this attempt's jobs are final
    jobs = infra_jobs(q, run_id, attempt, sha, setup, repo, lost and main_origin(run, repo))
    if not jobs:
        return False
    if any(is_lost(why) for why in jobs.values()):
        if lost_again(attempt, attempts):
            refuse_lost(q, records, record, run_id, attempt, jobs, repo, sha, what)
            return False
        if any(map(is_cut_off, jobs.values())) and (once := why_not_again(q, repo, run_id, attempt, jobs)):
            refuse_lost(q, records, record, run_id, attempt, jobs, repo, sha, what, once)
            return False
        if not all(is_lost(why) for why in jobs.values()) and guard():
            return False  # a lost runner beside another infrastructure cause keeps the release guard
    elif guard():
        return False
    evidence = {name: why for name, why in jobs.items() if is_lost(why)}
    q.update(**{STATE: {**records, str(run_id): {**record, "attempts": [*attempts, attempt], "sha": sha, "at": int(time.time()),
                                                  "repo": repo, "what": what, **({"runner_lost": evidence} if evidence else {})}}})
    code, _ = hzlib.gh("run", "rerun", str(run_id), "--failed", "-R", repo)
    outcome = "requested" if code == 0 else f"request outcome uncertain (exit {code}), not sent again"
    reasons = "; ".join(f"{why}: {', '.join(name for name, other in jobs.items() if other == why)}" for why in dict.fromkeys(jobs.values()))
    where = "" if repo == hzlib.CORE else f"{repo.split('/')[-1]} "
    _record(q, f"infra-rerun {len(attempts) + 1}/{LIMIT}: {where}{what} run {run_id} at {sha[:8]}, {reasons}; {outcome}", repo, run_id, sha, attempt)
    return True


def why_not_again(q: Any, repo: str, run_id: int, attempt: int, jobs: dict[str, str]) -> str:
    """Why the cut-off jobs among JOBS are not rerun by themselves: what their logs say (cut_off.doubt), or Core's focused jobs."""
    rows = _jobs(q, repo, run_id, attempt) or []
    found = {str(job["name"]): job for job in rows}
    doubts = [f"{name}: {doubt}" for name, why in jobs.items() if is_cut_off(why)
              and (doubt := cut_off.doubt(_log(found[name], repo) if name in found else "", why.partition("(")[2]))]
    if not doubts and repo == hzlib.CORE and (focused := q.rerun_refusing_jobs(rows, {})):
        doubts = [f"{', '.join(focused)} would refuse a second attempt"]
    return f"not rerun: {'; '.join(doubts)}" if doubts else ""


def cancel_stale(q: Any, repo: str, run: dict[str, Any], what: str, guard: Callable[[], str] = lambda: "") -> bool:
    """Cancel RUN once when a job of its current attempt has waited for a runner longer than the limit and nothing else of it
    still runs: GitHub keeps such a job queued for hours. The next tick reruns the cancelled jobs (request). True when sent."""
    run_id, sha, attempt = run["id"], run["head_sha"], run["run_attempt"]
    records = q.load().get(STATE, {})
    record = records.get(str(run_id)) or {"attempts": [], "at": 0}
    if record.get("stale"):
        return False  # once per run
    jobs = _jobs(q, repo, run_id, attempt)
    if not jobs or any(job.get("head_sha") != sha for job in jobs):
        return False
    now = time.time()
    waiting = [job for job in jobs if job.get("status") == "queued" and not job.get("runner_name") and not job.get("steps")]
    stuck = [job for job in waiting if (since := _stamp(job.get("created_at"))) and now - since > queued_limit()]
    if not stuck or any(job.get("status") not in ("completed", "queued") for job in jobs) or guard():
        return False
    names = sorted(str(job["name"]) for job in waiting)
    q.update(**{STATE: {**records, str(run_id): {**record, "stale": {"at": int(now), "jobs": names, "attempt": attempt},
                                                  "sha": sha, "repo": repo, "what": what}}})
    code, _ = hzlib.gh("run", "cancel", str(run_id), "-R", repo)
    outcome = "cancelled; the next tick reruns them" if code == 0 else f"cancel outcome uncertain (exit {code}), not sent again"
    minutes = int(max(now - _stamp(job.get("created_at")) for job in stuck) / 60)
    where = "" if repo == hzlib.CORE else f"{repo.split('/')[-1]} "
    _record(q, f"infra-cancel: {where}{what} run {run_id} at {sha[:8]}, queued without a runner up to {minutes} min: {', '.join(names)}; {outcome}",
            repo, run_id, sha, attempt)
    return code == 0


def why_lines(q: Any, now: float | None = None) -> list[str]:
    """What the automatic infrastructure reruns did in the last day, for `sm queue why`."""
    now = time.time() if now is None else now
    lines = []
    for run_id, record in sorted((q.load().get(STATE) or {}).items()):
        refused = record.get("lost_refused") or {}
        stale, at = record.get("stale") or {}, max(int(record.get("at") or 0), int((record.get("stale") or {}).get("at") or 0),
                                                     int(refused.get("at") or 0))
        if now - at > SHOWN_SECONDS:
            continue
        repo = str(record.get("repo") or hzlib.CORE)
        where = f"{'' if repo == hzlib.CORE else repo.split('/')[-1] + ' '}{record.get('what') or 'run'}"
        done = [f"cancelled after a queue wait ({', '.join(stale.get('jobs') or [])})"] if stale else []
        done += [f"reran attempt {a}" for a in record.get("attempts") or []]
        done += [f"{why}: {name}" for name, why in (record.get("runner_lost") or {}).items()]
        again = cut_off.CAUSE if any(map(is_cut_off, (refused.get("jobs") or {}).values())) else runner_lost.CAUSE
        done += [f"{again}{' again' if (refused.get('attempt') or 1) > 1 or record.get('attempts') else ''} at attempt {refused.get('attempt')}, not rerun: " + ", ".join(refused.get("jobs") or {})] if refused else []
        lines.append(f"infra-rerun: {where} run {run_id} at {str(record.get('sha') or '')[:8]}: {'; '.join(done) or 'nothing sent'} "
                     f"({int((now - at) / 60)} min ago; automatic, at most {LIMIT} reruns per run: no rerun by hand)")
    return lines


def main_runs(q: Any, repo: str = hzlib.CORE) -> None:
    """Main's newest push run and macOS-lane run, when red and no newer run of the same kind is unfinished (a rerun would
    compete with it), or when unfinished with a job queued past the limit."""
    rows = hzlib.ghj("run", "list", "-R", repo, *workflow(repo), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event,workflowName", default=None)
    if not isinstance(rows, list) or not rows or not all(q.valid_main_run(row) for row in rows):
        return
    kinds = main_lanes.split_runs(rows) if repo == hzlib.CORE else streams([row for row in rows if row.get("event") == "push"])
    clear_old(q, repo, {int(stream[0]["databaseId"]) for stream in kinds if stream and stream[0]["status"] == "completed" and stream[0]["conclusion"] in RED})
    for stream in kinds:
        if not stream:
            continue
        newest = stream[0]
        if (newest["status"] == "completed" and newest["conclusion"] in RED) or newest["status"] != "completed":
            request(q, newest["databaseId"], newest["headSha"], "main", q.release_active if repo == hzlib.CORE else (lambda: ""), repo=repo,
                    lost=True)


def _pr_runs(repo: str, head: str) -> list[dict[str, Any]] | None:
    rows = hzlib.ghj("run", "list", "-R", repo, *workflow(repo), "--commit", head, "-L", "20",
                     "--json", "databaseId,headSha,event,status,conclusion,createdAt,workflowName", default=None)
    if not isinstance(rows, list):
        return None
    return [row for row in rows if row.get("event") == "pull_request" and row.get("headSha") == head]


def pr_run(q: Any, item: dict[str, Any]) -> int:
    """The CI run of ITEM's pinned and still current head, when a rerun of it is under way; 0 otherwise. A release PR is left alone:
    the release judges its first attempt itself."""
    head = item.get("reviewed_head") or item.get("guarded_head")
    repo = item.get("repo")
    if repo not in repos() or not isinstance(head, str) or not SHA.fullmatch(head):
        return 0
    runs = _pr_runs(repo, head)
    if not runs:
        return 0
    view: Any = None
    for stream in [runs] if repo == hzlib.CORE else streams(runs):
        newest = max(stream, key=lambda row: row["databaseId"])
        run_id = int(newest["databaseId"])
        known = str(run_id) in q.load().get(STATE, {})
        if newest.get("status") == "completed" and newest.get("conclusion") not in RED and not known:
            continue
        created = _stamp(newest.get("createdAt"))
        if newest.get("status") != "completed" and not known and (not created or time.time() - created <= queued_limit()):
            continue  # too young (or of unknown age) for a queue wait to count: no further reads
        if view is None:
            view = hzlib.ghj("pr", "view", item["pr"], "-R", repo, "--json", "state,headRefOid,headRefName", default=None)
        if not isinstance(view, dict) or view.get("state") != "OPEN" or view.get("headRefOid") != head:
            return 0
        branch = view.get("headRefName")
        if not isinstance(branch, str) or branch.startswith("release/"):
            return 0
        if request(q, run_id, head, f"#{item['pr']}", setup=True, repo=repo):
            return run_id
    return 0


def unfinished_run(item: dict[str, Any]) -> int:
    """The CI run of ITEM's pinned head while it is still running; 0 otherwise. Its job logs, which decide whether a
    failure is infrastructure, are readable only once it completed."""
    head = item.get("reviewed_head") or item.get("guarded_head")
    if item.get("repo") != hzlib.CORE or not isinstance(head, str) or not SHA.fullmatch(head):
        return 0
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", core_facts.ci_file(), "--commit", head, "-L", "20",
                     "--json", "databaseId,headSha,event,status,conclusion", default=None)
    runs = [row for row in rows or [] if row.get("event") == "pull_request" and row.get("headSha") == head]
    newest = max(runs, key=lambda row: row["databaseId"], default={})
    return int(newest["databaseId"]) if newest and newest.get("status") != "completed" else 0


def holds(q: Any, item: dict[str, Any], bad: list[dict[str, Any]]) -> bool:
    """ITEM's failed checks BAD all stem from a run that is still running or is being rerun: wait instead of
    `needs work`."""
    try:
        run_id = pr_run(q, item) or unfinished_run(item)
        if not run_id:
            return False
        posted = core_facts.api_checks()  # judged again after the rerun
        return all(f"/runs/{run_id}/" in str(check.get("detailsUrl") or "") or check.get("name") in posted for check in bad)
    except Exception as error:  # noqa: BLE001 - unreadable evidence keeps the ordinary verdict
        q.log(f"{item.get('key')}: unacquired-rerun check failed: {error!r}")
        return False


def tick(q: Any) -> None:
    """Main of each repository, then every queued PR. A failure of one never stops the others."""
    for repo in repos():
        try:
            main_runs(q, repo)
        except Exception as error:  # noqa: BLE001 - unreadable evidence reruns nothing and never stops merges
            q.log(f"unacquired-rerun of {'main' if repo == hzlib.CORE else repo.split('/')[-1] + ' main'} failed: {error!r}")
    for item in q.load()["items"]:
        if item["status"] != "queued":
            continue
        try:
            pr_run(q, item)
        except Exception as error:  # noqa: BLE001 - one unreadable PR must not stop the others
            q.log(f"{item['key']}: unacquired-rerun failed: {error!r}")
