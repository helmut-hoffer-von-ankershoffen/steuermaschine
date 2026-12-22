"""What the measurements are read from, and how little of it is read twice.

GitHub: the releases with their tag commits (one GraphQL page holds 100), and per Berlin day the pull requests merged and
the CI runs created on it. A day that ended a day ago, with every run finished, never changes: it is read once and kept
under `measurements/` of the state directory. So a normal answer reads the releases, today and yesterday. The trees of
the commits CI ran on are kept for good. sm's own: the release receipts; the tracker and hz's samples are read by the caller.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")
DAY = 86400
SHA = re.compile(r"[0-9a-f]{40}")
TREES = 80  # commits per tree query
RUN_FIELDS = "databaseId,attempt,conclusion,status,headBranch,headSha,event,createdAt,startedAt,updatedAt,displayTitle"
RUN_LIMIT = 900  # GitHub's search ends at 1000 rows
RELEASES = """query($owner: String!, $name: String!, $after: String) { repository(owner: $owner, name: $name) {
  releases(first: 50, after: $after, orderBy: {field: CREATED_AT, direction: DESC}) { pageInfo { hasNextPage endCursor } nodes {
    tagName isPrerelease isDraft createdAt publishedAt url releaseAssets(first: 100) { nodes { name createdAt } }
    tagCommit { oid messageHeadline committedDate parents(first: 2) { nodes { oid committedDate } } } } } } }"""
MERGED = """query($q: String!, $after: String) { search(query: $q, type: ISSUE, first: 25, after: $after) { pageInfo { hasNextPage endCursor } nodes {
  ... on PullRequest { number title url createdAt mergedAt mergeCommit { oid } commits(last: 1) { nodes { commit { oid
    statusCheckRollup { contexts(first: 100) { nodes { __typename ... on CheckRun { name conclusion completedAt } } } } } } } } } } }"""


def epoch(text: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp() if text else None
    except ValueError:
        return None


def day_of(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, BERLIN).date().isoformat()


def bounds(day: str) -> tuple[float, float]:
    """(start, end) of a Berlin day in seconds."""
    first = date.fromisoformat(day)
    return tuple(datetime.combine(d, time(), BERLIN).timestamp() for d in (first, first + timedelta(days=1)))  # type: ignore[return-value]


def days(since: str, now: float, most: int) -> list[str]:
    """The Berlin days from SINCE (at most the last MOST) up to today, oldest first."""
    today = date.fromisoformat(day_of(now))
    first = max(date.fromisoformat(since), today - timedelta(days=most - 1))
    return [(first + timedelta(days=n)).isoformat() for n in range((today - first).days + 1)]


def _span(day: str) -> str:
    """The day as GitHub's search range, with its own offset."""
    start, end = bounds(day)
    return "..".join(datetime.fromtimestamp(t, BERLIN).isoformat() for t in (start, end - 1))


class Sources:
    def __init__(self, gh: Any, repo: str, folder: Path, now: float):
        self.gh, self.repo, self.folder, self.now, self.unknown = gh, repo, folder, now, list[str]()

    def _kept(self, name: str) -> Any:
        try:
            return json.loads((self.folder / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _keep(self, name: str, value: Any) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{name}.json"
        draft = path.with_suffix(".tmp")
        draft.write_text(json.dumps(value), encoding="utf-8")
        draft.replace(path)

    def _pages(self, query: str, variables: dict[str, str], pick: Callable[[Any], Any], enough: Callable[[list[Any]], bool] = lambda rows: False) -> list[Any] | None:
        rows: list[Any] = []
        after = ""
        for _ in range(20):
            words = [w for name, value in {**variables, **({"after": after} if after else {})}.items() for w in ("-f", f"{name}={value}")]
            data, why = self.gh.try_json(["api", "graphql", "-f", f"query={query}", *words], timeout=45)
            try:
                found = pick(data["data"])
                rows += [n for n in found["nodes"] if isinstance(n, dict) and n]
                if not found["pageInfo"]["hasNextPage"] or enough(rows):
                    return rows
                after = str(found["pageInfo"]["endCursor"])
            except (KeyError, TypeError):
                self.unknown.append(why or "GitHub sent no list")
                return None
        return rows

    def releases(self, since: float) -> list[dict[str, Any]] | None:
        """Every version published since SINCE and the one before, newest first; also one set back to a draft afterwards."""
        owner, name = self.repo.split("/", 1)
        rows = self._pages(RELEASES, {"owner": owner, "name": name}, lambda d: d["repository"]["releases"],
                           lambda got: any((epoch(r.get("createdAt")) or 0) < since for r in got))
        return None if rows is None else [r for r in rows if r.get("publishedAt")]

    def _daily(self, kind: str, wanted: Iterable[str], read: Callable[[str], list[Any] | None], final: Callable[[list[Any]], bool]) -> dict[str, list[Any] | None]:
        """Per day the rows, None for a day that could not be read; a finished day is kept."""
        found: dict[str, list[Any] | None] = {}
        for day in wanted:
            kept = self._kept(f"{kind}-{day}")
            if isinstance(kept, list):
                found[day] = kept
                continue
            rows = found[day] = read(day)
            if rows is not None and self.now > bounds(day)[1] + DAY and final(rows):
                self._keep(f"{kind}-{day}", rows)
        return found

    def merged(self, wanted: Iterable[str]) -> dict[str, list[Any] | None]:
        return self._daily("merged", wanted, lambda day: self._pages(MERGED, {"q": f"repo:{self.repo} is:pr is:merged merged:{_span(day)}"}, lambda d: d["search"]), lambda rows: True)

    def runs(self, wanted: Iterable[str], workflow: str) -> dict[str, list[Any] | None]:
        def read(day: str) -> list[Any] | None:
            rows, why = self.gh.try_json(["run", "list", "-R", self.repo, "--workflow", workflow, "--created", _span(day), "-L", str(RUN_LIMIT), "--json", RUN_FIELDS], timeout=90)
            if not isinstance(rows, list) or len(rows) >= RUN_LIMIT:
                self.unknown.append(f"CI runs of {day}: {why or 'more than GitHub lists'}")
                return None
            return rows

        return self._daily("runs", wanted, read, lambda rows: all(r.get("status") == "completed" for r in rows))

    def trees(self, shas: Iterable[str]) -> dict[str, str]:
        """Commit -> tree. A commit without an answer is left out, and asked again next time: it is unread, not empty."""
        kept = self._kept("trees")
        known: dict[str, str] = {sha: tree for sha, tree in kept.items() if tree} if isinstance(kept, dict) else {}
        missing = sorted({s for s in shas if SHA.fullmatch(s)} - set(known))
        owner, name = self.repo.split("/", 1)
        for start in range(0, len(missing), TREES):
            part = missing[start:start + TREES]
            fields = " ".join(f'c{n}: object(oid: "{sha}") {{ ... on Commit {{ tree {{ oid }} }} }}' for n, sha in enumerate(part))
            data, why = self.gh.try_json(["api", "graphql", "-f", f'query={{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}'], timeout=45)
            try:
                got = dict(data["data"]["repository"])
            except (KeyError, TypeError):
                self.unknown.append(f"trees of {len(part)} commits: {why or 'no answer'}")
                break
            known.update({sha: str(tree) for n, sha in enumerate(part) if (tree := ((got.get(f"c{n}") or {}).get("tree") or {}).get("oid"))})
        if missing:
            self._keep("trees", known)
        return known

    def remembered(self, name: str) -> Any:
        return self._kept(name)

    def remember(self, name: str, value: Any) -> None:
        self._keep(name, value)


def receipts(folder: Path) -> dict[str, dict[str, Any]]:
    """sm's release receipts by version."""
    found = {}
    for path in folder.glob("v*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            found[path.stem.removeprefix("v")] = data
    return found
