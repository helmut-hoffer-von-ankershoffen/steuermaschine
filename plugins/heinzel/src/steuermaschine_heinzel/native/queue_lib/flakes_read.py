"""Failing jobs and tests of a specific run attempt, cached only after a complete read."""

import json
import re
import sys

from steuermaschine.defaults import FileStore
from steuermaschine.github.logs import api_words
from steuermaschine.hashing import canonical_sha256

from ... import state as statedir
from . import hzlib, run_jobs, wire

CACHE = statedir.path("flakes")
FAILURE = frozenset(("action_required", "failure", "startup_failure", "timed_out"))  # gh --log-failed
STEP_LIMIT = 2  # one product step and one aggregate step, with at most 16s of overhead before the fallback
STEP_TIMEOUT = 8
GH_API_VERSION = "X-GitHub-Api-Version: 2026-03-10"
TEST = re.compile(r"FAILED (\S+::\S+)|^\s*FAIL\s+(\S+ > .+)$|^\s*\d+\) (\[[^\]]+\] › .+?)(?: \(\d|$)|✘\s+\d+ (\[[^\]]+\] › .+?)(?: \(\d|$)")
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s?")
ENV_ASSIGNMENT = re.compile(r"  [A-Za-z_][A-Za-z0-9_-]*: (.*)")
# Match gh run view's caret notation before handing text to the same test-name parser.
CONTROLS = {code: f"^{chr(64 + code % 128)}" for code in (*range(32), *range(128, 160)) if code not in (9, 10, 11, 13)}
type StepInventory = list[tuple[int, str]] | None


def gh(*args: str) -> str:
    """One bounded gh read: its stdout, or "" when it failed or ran past hzlib.GH_READ_TIMEOUT."""
    try:
        done = wire.run(["gh", *args], capture_output=True, text=True, check=False, timeout=hzlib.GH_READ_TIMEOUT)
    except wire.ProcessTimeout:
        print(f"refused: gh {' '.join(args[:3])} timed out after {hzlib.GH_READ_TIMEOUT}s; nothing is assumed from it", file=sys.stderr, flush=True)
        return ""
    return done.stdout if done.returncode == 0 else ""


def test_names(log: str) -> list[str]:
    """Failing test names out of a `--log-failed` text (pytest FAILED lines, vitest FAIL lines, Playwright failures)."""
    names = []
    for raw in log.splitlines():
        line = STAMP.sub("", raw.split("\t")[-1].removeprefix("\ufeff")).strip()
        match = TEST.search(line)
        if match:
            names.append(next(g for g in match.groups() if g).strip())
    return names


def _failed_steps(job: dict) -> StepInventory:
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    found = []
    seen = set()
    for step in steps:
        if not isinstance(step, dict):
            return None
        number, name, conclusion = step.get("number"), step.get("name"), step.get("conclusion")
        if (type(number) is not int or number < 1 or number in seen or not isinstance(name, str) or not name
                or name.splitlines() != [name] or "\t" in name or step.get("status") != "completed"
                or conclusion not in (*FAILURE, "success", "skipped", "neutral", "cancelled")):
            return None
        seen.add(number)
        if conclusion in FAILURE:
            found.append((number, name))
    return sorted(found) or None


def _environment_object(rows: list[str]) -> bool:
    try:
        return isinstance(json.loads("\n".join(rows)), dict)
    except (ValueError, RecursionError):
        return False


def _log_rows(rows: list[str]) -> list[str]:
    """Timestamped evidence, excluding runner env data. Untimestamped rows are only valid inside a formatted JSON env value."""
    verified = []
    pending = []
    in_group = in_env = False
    for row in rows:
        clean = row.removeprefix("\ufeff")
        stamp = STAMP.match(clean)
        if not stamp:
            if pending:
                pending.append(row)
            elif row.strip():
                return []
            continue
        if pending and not _environment_object(pending):
            return []
        pending = []
        body = clean[stamp.end():]
        if in_env and body != "##[endgroup]":
            if not (assignment := ENV_ASSIGNMENT.fullmatch(body)):
                return []
            if assignment[1] == "{":
                pending = ["{"]
            continue
        if body.startswith("##[group]Run "):
            if in_group:
                return []
            in_group = True
        elif body == "##[endgroup]":
            in_group = in_env = False
        elif body == "env:" and in_group:
            in_env = True
            continue
        verified.append(row)
    return [] if in_env else verified


def _specific_logs(repo: str, failed: list[dict], inventory: list[StepInventory]) -> str:
    requests = [(job["id"], job["name"], number, step) for job, steps in zip(failed, inventory, strict=True) for number, step in steps or []]
    if len(requests) > STEP_LIMIT:
        return ""

    logs = []
    for jid, job, number, step in requests:
        _, *flags, path = api_words(f"repos/{repo}/actions/jobs/{jid}/steps/{number}/logs")
        try:
            code, response = hzlib.look(path, *flags, "--include", "-H", GH_API_VERSION, seconds=STEP_TIMEOUT)
        except (OSError, UnicodeError):
            return ""
        headers, _, raw = response.replace("\r\n", "\n").partition("\n\n")
        if code != 0 or not re.match(r"^HTTP/[\d.]+ 200(?: |\n|$)", headers):
            return ""
        rows = _log_rows(raw.translate(CONTROLS).splitlines())
        if not rows or not raw.endswith("\n"):
            return ""
        logs.extend(f"{job}\t{step}\t{row}" for row in rows)
    return "\n".join(logs)


def _step_tests(log: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    for raw in log.splitlines():
        parts = raw.split("\t", 2)
        if len(parts) != 3:
            return {}
        sections.setdefault(parts[0], {}).setdefault(parts[1], []).append(parts[2])
    seen: dict[str, dict[str, list[str]]] = {}
    for job, sections_by_step in sections.items():
        seen[job] = {}
        for step, raw_rows in sections_by_step.items():
            if not (rows := _log_rows(raw_rows)):
                return {}
            seen[job][step] = test_names("\n".join(rows))
    return seen


def _job_tests(steps: StepInventory, found: dict[str, list[str]]) -> list[str] | None:
    """None means unreadable. An empty list means no complete per-step test evidence to classify the job by."""
    expected = [name for _, name in steps or []]
    if found.keys() == {"UNKNOWN STEP"} and "UNKNOWN STEP" not in expected:
        # Older gh can supply the full job log. It can only stand in for one failed step.
        if not expected:
            return []  # the full log is displayable, but no failed step can be identified
        return found["UNKNOWN STEP"] if len(expected) == 1 else None
    if len(found) != len(expected) or found.keys() != set(expected):
        return None
    return [test for names in found.values() for test in names] if all(found.values()) else []


def _attempt_tests(repo: str, run_id: int, attempt: int, jobs: list[dict]) -> dict | None:
    if not run_jobs.valid_attempt(jobs, run_id, attempt) or not any(job["conclusion"] == "failure" for job in jobs):
        return None
    failed = [job for job in jobs if job.get("conclusion") in FAILURE]
    names = {job["name"] for job in failed}
    if (sum(job["name"] in names for job in jobs) != len(names)
            or any(not name or name.splitlines() != [name] or "\t" in name for name in names)):
        return None  # gh's name-prefixed archive cannot disambiguate these jobs
    inventory = [_failed_steps(job) for job in failed]
    exact = all(steps and all(job.get(field) is not None for field in ("id", "run_id", "run_attempt"))
                for job, steps in zip(failed, inventory, strict=True))
    fingerprint = canonical_sha256(json.dumps([(job.get("id"), job["name"], job["conclusion"], steps)
                                               for job, steps in zip(failed, inventory, strict=True)]))
    cache, key = FileStore(CACHE), f"{repo}-{run_id}-{attempt}-{fingerprint}"
    if exact and (saved := cache.load("attempt-failures", key)):
        return saved
    log = _specific_logs(repo, failed, inventory) if exact else ""
    if not log:
        log = gh("run", "view", str(run_id), "-R", repo, "--attempt", str(attempt), "--log-failed")
        if not log.endswith("\n"):
            return None
    by_step = _step_tests(log)
    if by_step.keys() != names:
        return None
    by_job = {job["name"]: _job_tests(steps, by_step[job["name"]]) for job, steps in zip(failed, inventory, strict=True)}
    if any(tests is None for tests in by_job.values()):
        return None
    tests = [test for steps in by_step.values() for names in steps.values() for test in names]
    data = {"tests": tests, "by_job": by_job}
    if exact:
        cache.save("attempt-failures", key, data)
    return data


def read_attempt_by_job(repo: str, run_id: int, attempt: int, jobs: list[dict]) -> dict:
    """Failing tests per failed job. Unavailable or incomplete logs raise so the queue fails closed."""
    if data := _attempt_tests(repo, run_id, attempt, jobs):
        return data["by_job"]
    raise RuntimeError(f"run {run_id} attempt {attempt}: failed-job log unavailable")


def read_attempt(repo: str, run_id: int, attempt: int, jobs: list[dict]) -> dict:
    """Failing jobs and tests from the same complete attempt inventory the classifier already read."""
    data = _attempt_tests(repo, run_id, attempt, jobs) or {}
    return {"jobs": [job["name"] for job in jobs if job.get("conclusion") == "failure"], "tests": data.get("tests", [])}
