"""Runs GitHub never starts are left out of every listing of runs.

GitHub kept a run of 7 Dec 2026 `queued` for weeks, without a job, and refused to cancel it (47899874103). Each reader
that asks "does a run still go?" waited for it: a runner host was never updated, a queue looked starved. A run that has
been queued for more than a day and has no job is dead. Many readers ask, in many ways, but every one through the
process runner of the command; so the rule sits there: `gh run list --json ...` and `gh api .../actions/runs?...` answer
without the dead runs, and one line on stderr names each, once per process.

What cannot be proved dead stays in the answer: a run whose jobs cannot be read, an answer cut into pages, a `--jq`.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .protocols import Result

DEAD_AFTER = 24 * 3600.0  # seconds; GitHub starts a queued job of its own machines within minutes, or fails it after a day
LISTING = re.compile(r"/?repos/([^/?]+/[^/?]+)/actions/(?:workflows/[^/?]+/)?runs(?:\?(.*))?")
NEEDED = ("databaseId", "status", "createdAt", "startedAt", "updatedAt", "workflowName", "headBranch")
SHAPED = ("-q", "--jq", "-t", "--template", "--paginate", "-i", "--include")  # the answer is not the plain JSON
HERE = "{owner}/{repo}"  # gh fills it in from the folder it runs in


def _value(words: list[str], *names: str) -> str:
    for i, word in enumerate(words):
        if word in names:
            return words[i + 1] if i + 1 < len(words) else ""
        for name in names:
            if name.startswith("--") and word.startswith(f"{name}="):
                return word[len(name) + 1:]
    return ""


def listing(argv: list[str]) -> tuple[str, str]:
    """(the repository, "list" or "api") when ARGV lists runs that may be queued and prints them as JSON, else ("", "")."""
    words = [str(word) for word in argv]
    if len(words) < 3 or words[0].rsplit("/", 1)[-1] != "gh" or any(word.split("=", 1)[0] in SHAPED for word in words):
        return "", ""
    if words[1:3] == ["run", "list"]:
        status = _value(words, "--status", "-s")
        return (_value(words, "--repo", "-R") or HERE, "list") if _value(words, "--json") and status in ("", "queued") else ("", "")
    if words[1] != "api" or _value(words, "-X", "--method").upper() not in ("", "GET"):
        return "", ""
    found = next((match for word in words[2:] if (match := LISTING.fullmatch(word))), None)
    if found is None:
        return "", ""
    wanted = re.search(r"(?:^|&)status=([a-z_]+)", found[2] or "")
    return (found[1], "api") if wanted is None or wanted[1] == "queued" else ("", "")


def _when(row: dict[str, Any]) -> float | None:
    """When the run was last seen to move: a rerun starts a new attempt under the old creation time."""
    times = []
    for name in ("createdAt", "created_at", "startedAt", "run_started_at", "updatedAt", "updated_at"):
        try:
            times.append(datetime.fromisoformat(str(row[name])).timestamp())
        except (KeyError, ValueError):
            continue
    return max(times, default=None)


class DeadRuns:
    """`run` in front of a process runner's own `run`; it remembers for one process what is dead and what it has said."""

    def __init__(self, run: Callable[..., Result], now: Callable[[], float], say: Callable[[str], Any] | None = None) -> None:
        self._run, self._now, self._say = run, now, say or (lambda text: print(text, file=sys.stderr, flush=True))
        self._dead: dict[int, bool] = {}
        self._said: set[int] = set()

    def run(self, argv: list[str], cwd: str | None = None, timeout: float | None = None, env: dict[str, Any] | None = None) -> Result:
        repo, kind = listing(argv)
        if not kind:
            return self._run(argv, cwd=cwd, timeout=timeout, env=env)
        words, asked = [str(word) for word in argv], [""]
        if kind == "list":  # ask for what the rule reads, answer with what the caller asked for
            fields = _value(words, "--json")
            asked = fields.split(",")
            at = next(i for i, word in enumerate(words) if word == "--json" or word.startswith("--json="))
            more = ",".join([*asked, *(name for name in NEEDED if name not in asked)])
            words = [*words[:at], "--json", more, *words[at + (2 if words[at] == "--json" else 1):]]
        found = self._run(words, cwd=cwd, timeout=timeout, env=env)
        if found.rc:
            return found
        try:
            data = json.loads(found.out)
            rows = data if kind == "list" else data["workflow_runs"]
            dead = [row for row in rows if self._is_dead(row, words[0], repo, cwd, env)]
        except (ValueError, KeyError, TypeError, AttributeError):
            return found
        kept = [row for row in rows if row not in dead]
        if kind == "list":
            self._tell(dead)
            return Result(found.rc, json.dumps([{name: row[name] for name in asked if name in row} for row in kept]), found.err)
        if not dead or data.get("total_count") != len(rows):  # one page of several: its count could not be right
            return found
        self._tell(dead)
        return Result(found.rc, json.dumps({**data, "total_count": len(kept), "workflow_runs": kept}), found.err)

    def _tell(self, dead: list[dict[str, Any]]) -> None:
        new: dict[Any, dict[str, Any]] = {row.get("databaseId", row.get("id")): row for row in dead}
        names = [f"{number} ({row.get('workflowName', row.get('name'))} on {row.get('headBranch', row.get('head_branch'))}, since "
                 f"{str(row.get('createdAt', row.get('created_at')))[:10]})" for number, row in new.items() if number not in self._said]
        self._said.update(new)
        if names:
            self._say(f"sm: left out, queued for more than a day without a job, GitHub never starts it: {', '.join(names)}")

    def _is_dead(self, row: dict[str, Any], gh: str, repo: str, cwd: str | None, env: dict[str, Any] | None) -> bool:
        number, moved = row.get("databaseId", row.get("id")), _when(row)
        if row.get("status") != "queued" or not isinstance(number, int) or moved is None or self._now() - moved <= DEAD_AFTER:
            return False
        if number not in self._dead:
            jobs = self._run([gh, "api", f"repos/{repo}/actions/runs/{number}/jobs?per_page=1"], cwd=cwd, timeout=30, env=env)
            try:
                count = json.loads(jobs.out)["total_count"] if jobs.rc == 0 else None
            except (ValueError, KeyError, TypeError):
                count = None
            if count is None:  # unread: it counts, and the next listing asks again
                return False
            self._dead[number] = count == 0
        return self._dead[number]
