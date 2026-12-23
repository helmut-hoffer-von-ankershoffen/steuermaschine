"""Core's reviewed CI facts for the readers that judge Core's main or its pull requests (and, by the same convention,
the other Heinzel repositories): the release policy of a given commit, or of the tip of Core's main.

One accessor so no reader types a workflow file, a job or a check name. A commit's policy never changes, so it is kept
for the life of the process; the tip of main is read again after a minute. Anything unreadable raises CandidateError:
each caller fails closed in its own way (a hold, a NO-GO, "unknown").
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from . import core_policy, gh_budget
from .release_candidate import REPOSITORY, CandidateError, require

GH_DIRS = "/opt/homebrew/bin:/usr/local/bin:/usr/bin"
MAIN_TTL = 60.0  # seconds a read of main's tip is reused
_BY_COMMIT: dict[str, core_policy.Policy] = {}
_MAIN: list[tuple[float, str]] = []


class CoreUnreadable(CandidateError):
    """Core could not be read just now (rate limit, network, server error): a transient wait, never "no policy"."""


ATTEMPTS, BACKOFF = 3, 2.0  # transient failures (network, 5xx): seconds, doubled


def _absent(stderr: str, head: str) -> bool:
    return "HTTP 404" in stderr or "Not Found" in stderr or head.startswith("HTTP/") and " 404" in head.splitlines()[0]


def _gh_json(path: str) -> Any:
    """One read-only `gh api -i` call on the Core repository. None when the path is absent (HTTP 404). A rate-limit
    refusal (403/429) keeps GitHub's reset time (gh_budget: every sm reader of every process waits for it, no hammering)
    and raises CoreUnreadable naming it; other failures are retried briefly, then raise CoreUnreadable with GitHub's words."""
    if wait := gh_budget.blocked_for("core"):
        raise CoreUnreadable(gh_budget.message(wait))
    gh = shutil.which("gh") or shutil.which("gh", path=GH_DIRS)  # a launchd job's PATH has no Homebrew directory
    if not gh:
        raise CoreUnreadable("Core cannot be read: gh is not installed; try again later")
    why = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(BACKOFF * 2 ** (attempt - 1))
        gh_budget.count()
        try:
            done = subprocess.run([gh, "api", "-i", f"repos/{REPOSITORY}/{path}"], capture_output=True, text=True,
                                  timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            why = f"{type(exc).__name__}: {exc}"
            continue
        head, body = re.split(r"\r?\n\r?\n", done.stdout, maxsplit=1) if done.stdout.startswith("HTTP/") and re.search(r"\r?\n\r?\n", done.stdout) else ("", done.stdout)
        if done.returncode == 0:
            try:
                return json.loads(body)
            except ValueError:
                why = "GitHub answered with something that is not JSON"
                continue
        if _absent(done.stderr, head):
            return None
        if gh_budget.is_rate_limit(f"{done.stderr}\n{head}\n{body}"):
            raise CoreUnreadable(gh_budget.message(gh_budget.record(f"{done.stderr}\n{head}")))
        why = (done.stderr.strip().splitlines() or [f"gh exited {done.returncode}"])[0][:200]
    raise CoreUnreadable(f"Core cannot be read now ({why}); try again later: {path}")


def _get(path: str) -> Any:
    value = _gh_json(path)
    if value is None and path.startswith("contents/"):
        return None  # the file is absent at that commit: the caller words it ("missing at")
    require(value is not None, f"{path} not found")
    return value


def at(commit: str) -> core_policy.Policy:
    """The release policy of Core commit `commit` (exact SHA)."""
    if commit not in _BY_COMMIT:
        _BY_COMMIT[commit] = core_policy.at_commit_api(_get, commit)
    return _BY_COMMIT[commit]


def main_sha() -> str:
    now = time.monotonic()
    if _MAIN and now - _MAIN[0][0] < MAIN_TTL:
        return _MAIN[0][1]
    found = _get("commits/main")
    sha = found.get("sha") if isinstance(found, dict) else None
    require(isinstance(sha, str) and core_policy.SHA.fullmatch(sha), "Core main has no exact commit")
    assert isinstance(sha, str)
    _MAIN[:] = [(now, sha)]
    return sha


NO_POLICY = f"Core main has no {core_policy.PATH}; merge the Core policy head first"


def at_main() -> core_policy.Policy:
    """The release policy at the tip of Core's main: the base every queue, triage and gate decision is judged by.
    Main without the manifest raises one clear line (NO_POLICY), never a trace."""
    sha = main_sha()
    try:
        return at(sha)
    except CandidateError as exc:
        if not isinstance(exc, CoreUnreadable) and f"{core_policy.PATH} missing at" in str(exc):  # absent, not garbled
            raise CandidateError(NO_POLICY) from None
        raise  # unreadable keeps its cause; garbled names its fault


def safe(commit: str | None = None) -> core_policy.Policy | None:
    """The policy at `commit` (default: main's tip), or None when it cannot be read (the caller fails closed)."""
    try:
        return at(commit) if commit else at_main()
    except CandidateError:
        return None


def forget() -> None:
    """Drop the cached reads (tests; a long-running process never needs it: a commit's policy is immutable)."""
    _BY_COMMIT.clear()
    _MAIN.clear()


# The facts the readers use, at main's tip (each raises CandidateError when the policy is unreadable).
def aggregate() -> str:
    """The aggregate job of Core's CI run (red whenever another job is; it repeats the real failures)."""
    return at_main().aggregate


def aggregate_or_empty() -> str:
    """`aggregate`, or '' while the policy cannot be read."""
    try:
        return aggregate()
    except CandidateError:
        return ""


def ci_file() -> str:
    """The file name of Core's CI workflow (`gh run list --workflow`, the Actions API)."""
    return at_main().workflow_file


def ci_path() -> str:
    return at_main().workflow


def judge_file() -> str:
    """The file name of the merge-gate workflow (it posts the API checks)."""
    return at_main().judge_file


def judge_path() -> str:
    return at_main().judge_workflow


def gate_check(role: str) -> str:
    """The name of the merge-gate workflow's check of `role` (coverage or sonar)."""
    found = at_main().gate_checks.get(role)
    if not found:
        raise CandidateError(f"this Core's release policy has no {role} check (it posts no merge-gate checks)")
    return found


def api_checks() -> tuple[str, ...]:
    """The checks the merge-gate workflow posts (all required contexts but the aggregate): the Sonar gate, then the
    coverage floor."""
    gates = at_main().gate_checks
    return tuple(gates[role] for role in ("sonar", "coverage") if role in gates)


def contexts() -> tuple[str, ...]:
    """Every required status context: the aggregate, then the merge-gate workflow's checks."""
    return (aggregate(), *api_checks())


class Names:
    """A tuple of names read from the policy when it is used, never at import (a module constant that stays one)."""

    def __init__(self, read: Callable[[], Iterable[str]]) -> None:
        self._read = read

    def _names(self) -> tuple[str, ...]:
        return tuple(self._read())

    def __iter__(self) -> Iterator[str]:
        return iter(self._names())

    def __contains__(self, name: object) -> bool:
        return name in self._names()

    def __len__(self) -> int:
        return len(self._names())

    def __getitem__(self, index: Any) -> Any:
        return self._names()[index]

    def __add__(self, other: Iterable[str]) -> tuple[str, ...]:
        return self._names() + tuple(other)

    def __radd__(self, other: Iterable[str]) -> tuple[str, ...]:
        return tuple(other) + self._names()

    def __eq__(self, other: object) -> bool:
        return tuple(other) == self._names() if isinstance(other, (tuple, list, Names)) else NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"Names({self._read.__name__})"


API_CHECKS = Names(api_checks)  # the merge-gate workflow's checks
CONTEXTS = Names(contexts)  # every required status context
