"""Failing jobs and tests of a specific run attempt, cached only after a complete read."""

import re
import sys

from steuermaschine.defaults import FileStore
from steuermaschine.github.logs import api_words

from ... import state as statedir
from . import hzlib, wire

CACHE = statedir.path("flakes")
FAILURE = frozenset(("action_required", "failure", "startup_failure", "timed_out"))  # gh --log-failed
STEP_LIMIT = 2  # one product step and one aggregate step, with at most 16s of overhead before the fallback
STEP_TIMEOUT = 8
GH_API_VERSION = "X-GitHub-Api-Version: 2026-03-10"
TEST = re.compile(r"FAILED (\S+::\S+)|^\s*FAIL\s+(\S+ > .+)$|^\s*\d+\) (\[[^\]]+\] › .+?)(?: \(\d|$)|✘\s+\d+ (\[[^\]]+\] › .+?)(?: \(\d|$)")
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s?")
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
        line = STAMP.sub("", raw.split("\t")[-1]).strip()
        match = TEST.search(line)
        if match:
            names.append(next(g for g in match.groups() if g).strip())
    return names


def tests_by_job(log: str) -> dict:
    """Failing test names of a `--log-failed` text grouped by the job name GitHub prefixes to every line."""
    grouped: dict = {}
    for raw in log.splitlines():
        job, sep, _rest = raw.partition("\t")
        if sep:
            grouped.setdefault(job, []).extend(test_names(raw))
    return grouped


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
                or "\t" in name or step.get("status") != "completed"
                or conclusion not in (*FAILURE, "success", "skipped", "neutral", "cancelled")):
            return None
        seen.add(number)
        if conclusion in FAILURE:
            found.append((number, name))
    return sorted(found) or None


def _specific_logs(repo: str, run_id: int, attempt: int, failed: list[dict], inventory: list[StepInventory]) -> str:
    ids = set()
    requests = []
    for job, steps in zip(failed, inventory, strict=True):
        jid = job.get("id")
        if (type(jid) is not int or jid < 1 or jid in ids or type(job.get("run_id")) is not int or job["run_id"] != run_id
                or type(job.get("run_attempt")) is not int or job["run_attempt"] != attempt or not steps):
            return ""
        ids.add(jid)
        requests.extend((jid, job["name"], number, step) for number, step in steps)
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
        rows = [row for row in raw.translate(CONTROLS).splitlines() if row.strip()]
        if not rows or not raw.endswith("\n") or not all(STAMP.match(row.removeprefix("\ufeff")) for row in rows):
            return ""
        logs.extend(f"{job}\t{step}\t{row}" for row in rows)
    return "\n".join(logs)


def _archive_complete(log: str, failed: list[dict], inventory: list[StepInventory]) -> bool:
    seen: dict[str, set[str]] = {}
    for raw in log.splitlines():
        parts = raw.split("\t", 2)
        if len(parts) != 3:
            return False
        if parts[2].strip():
            seen.setdefault(parts[0], set()).add(parts[1])
    if seen.keys() != {job["name"] for job in failed}:
        return False
    for job, steps in zip(failed, inventory, strict=True):
        found = seen[job["name"]]
        expected = [name for _, name in steps or []]
        # Older gh can fall back to the full job log, tagged UNKNOWN STEP.
        if found == {"UNKNOWN STEP"} and "UNKNOWN STEP" not in expected:
            continue
        if len(found) != len(expected) or found != set(expected):
            return False
    return True


def _attempt_tests(repo: str, run_id: int, attempt: int, jobs: list[dict]) -> dict | None:
    if not any(job.get("conclusion") == "failure" for job in jobs):
        return None
    failed = [job for job in jobs if job.get("conclusion") in FAILURE]
    names = {job["name"] for job in failed}
    if (sum(job["name"] in names for job in jobs) != len(names)
            or any(not name or name.splitlines() != [name] or "\t" in name for name in names)):
        return None  # gh's name-prefixed archive cannot disambiguate these jobs
    cache, key = FileStore(CACHE), f"{repo}-{run_id}-{attempt}"
    if saved := cache.load("attempt-failures", key):
        if saved["by_job"].keys() == names:
            return saved
    inventory = [_failed_steps(job) for job in failed]
    log = _specific_logs(repo, run_id, attempt, failed, inventory)
    if not log:
        log = gh("run", "view", str(run_id), "-R", repo, "--attempt", str(attempt), "--log-failed")
        if not _archive_complete(log, failed, inventory):
            return None
    data = {"tests": test_names(log), "by_job": tests_by_job(log)}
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
