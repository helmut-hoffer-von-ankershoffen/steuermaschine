"""What other records of this machine know and the flow record does not: git (merges, tags, what a version holds), the
answers sm keeps of GitHub (releases, acceptance, when a pull request was opened), the queue's journals and the release receipts.

The queue's tick runs it for the last two days, so a step nobody noted is filled in; `sm flow --backfill` runs it for
14. It adds only lines the record has not, so it can be repeated. Nothing is asked of GitHub or the tracker."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ... import state as statedir
from . import holds, names, places, record, seen

DAY = 86400.0
TICK_DAYS = 2
EVERY = 120.0  # seconds between two looks of the queue's tick
SAME = 900.0  # two notes of one step of one change this close together are the same step
ONCE = {"asked", "main", *record.VERSION_STEPS}  # a change does these once, whatever the time says
Line = dict[str, Any]


def epoch(text: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp() if text else None
    except ValueError:
        return None


def read(path: Path) -> Any:
    """The JSON of PATH, {} when there is none or it cannot be read."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def subject(row: Line) -> str:
    """What a line is about: a version, a pull request, else an issue."""
    if row["step"] in record.VERSION_STEPS:
        return f"v:{row.get('repo')}/{row.get('plugin') or ''}/{row.get('version')}"  # two plugins can have the same number
    return f"p:{row.get('repo')}#{row['pr']}" if row.get("pr") else f"b:{row.get('bead')}"


@dataclass
class Known:
    """The lines the record has, to leave out what would come twice."""

    once: set[tuple[str, str]] = field(default_factory=set)
    times: dict[tuple[str, str], list[float]] = field(default_factory=dict)

    def add(self, row: Line) -> bool:
        """Take ROW in; False when it is there already."""
        step = "main, named" if row["step"] == "main" and row.get("title") else str(row["step"])  # git names what the queue merged
        key = (step, subject(row))
        times = self.times.setdefault(key, [])
        if (row["step"] in ONCE and times) or any(abs(at - row["at"]) <= SAME for at in times):
            return False
        times.append(float(row["at"]))
        return True


def station_of(row: Line) -> tuple[str, float | None]:
    """(where a queue entry stands, since when if the entry says it): red or running checks are `checks`, green ones wait in the `queue`."""
    if row.get("status") == "merged":
        return "main", None
    green = [float(at) for name in ("green_waiting_since", "ready_since") if (at := row.get(name))]
    return ("queue", min(green)) if row.get("status") == "queued" and green else ("checks", None)


@dataclass
class Sources:
    """Where the lines come from; every path is only read."""

    state: Path
    commands: Any
    settings: Any
    now: float
    days: float = TICK_DAYS
    _released: dict[str, dict[str, float]] = field(default_factory=dict)

    @property
    def since(self) -> float:
        return self.now - self.days * DAY

    def lines(self, folders: list[str]) -> Iterator[Line]:
        """Every line the sources give, whether the record has it or not."""
        yield from self.opened()
        if self.days > TICK_DAYS:
            yield from self.queued()
        for name, clone in places.clones(self.commands, self.settings, folders).items():
            yield from self.merged(name, clone)
            yield from self.versions(name, clone)

    # -- pull requests
    def opened(self) -> Iterator[Line]:
        """When a pull request was opened, with its title; its branch where sm opened it."""
        listed = read(self.state / "status-activity.json").get("activity", {}).get("prs", {})
        rows = [(r.get("repo"), r.get("number"), r.get("opened_at"), r.get("title")) for r in [*listed.get("merged_list", []), *listed.get("open_list", [])]]
        if self.days > TICK_DAYS:
            rows += [(found[1], r.get("number"), r.get("createdAt"), r.get("title")) for path in (self.state / "measurements").glob("merged-*.json")
                     for r in _rows(read(path)) if (found := re.search(r"github\.com/([^/]+/[^/]+)/pull/", str(r.get("url"))))]
        for repo, number, opened, title in rows:
            at = epoch(opened)
            if at is None or at < self.since or not number:
                continue
            own = read(self.state / "pr-opened" / f"{re.sub(r'[^a-z0-9._-]+', '--', str(repo).lower())}-{int(number)}.json")
            yield record.line_of("review", at, {"repo": names.word(str(repo)), "pr": int(number), "title": title, "branch": own.get("branch")})

    def queued(self) -> Iterator[Line]:
        """Each move of a pull request through the merge queue, from the queue's journals."""
        for path in sorted((self.state / "journals" / "pr").glob("*.jsonl")):
            if path.stat().st_mtime < self.since:
                continue
            last = ""
            for row in _whole(path):
                data = row.get("data")
                if row.get("event") != "queue" or not isinstance(data, dict) or not str(data.get("pr") or "").isdigit():
                    continue
                station, since = station_of(data)
                at = since or (data.get("added") if not last else None) or row.get("at")
                moved, last = station != last, station
                if moved and isinstance(at, (int, float)) and at >= self.since:
                    yield record.line_of(station, float(at), {"repo": names.word(str(data.get("repo"))), "pr": int(data["pr"]), "bead": data.get("bead"),
                                                              "sha": data.get("merge_sha") if station == "main" else None})

    # -- git
    def merged(self, name: str, clone: holds.Clone) -> Iterator[Line]:
        beads = {(names.word(str(r.get("repo"))), str(r.get("pr"))): r.get("bead") for r in _rows(read(self.state / "queue.json").get("items"))}
        # where every plugin has releases of its own, a change to none of them (tools, CI) is never in one: main is its end
        shipped = {c.sha for c in clone.merged(self.since, "plugins")} if any(t.plugin for t in clone.tags()) else None
        for found in clone.merged(self.since):
            if found.pr is not None:
                yield record.line_of("main", found.at, {"repo": name, "pr": found.pr, "sha": found.sha, "title": found.title, "members": list(found.members),
                                                        "titles": clone.titles(found),
                                                        "last": (shipped is not None and found.sha not in shipped) or None,
                                                        "bead": beads.get((name, str(found.pr)))})

    def versions(self, name: str, clone: holds.Clone) -> Iterator[Line]:
        tags = clone.tags()
        plain = [t for t in tags if t.order is not None or t.plugin]
        for tag in plain:
            if tag.at < self.since:
                continue
            candidate = "rc" in tag.version
            own = {"repo": name, "version": tag.version, "plugin": tag.plugin}
            held = clone.held(tag, holds.before(tag, plain, final=not candidate))
            holding = {} if held is None else {"holds": holds.numbers(held)}
            if not candidate:
                if out := self.released(name).get(tag.name):
                    yield record.line_of("promoted", out, {**own, "sha": tag.sha, **holding})
                continue
            if held is None:
                continue
            facts = self.candidate(tag)
            yield record.line_of("cut", facts.get("cut") or tag.at, {**own, "sha": tag.sha, "tagged": tag.at, **holding})
            for step in ("published", "accepted", "rejected"):
                if at := facts.get(step):
                    yield record.line_of(step, at, own)

    def released(self, name: str) -> dict[str, float]:
        """{tag: when it was released} of the repository NAME, from the releases sm read last."""
        if name not in self._released:
            kept: dict[str, Any] = read(self.state / "status-releases.json")
            rows: Any = next((r.get("rows") for repo, r in kept.items() if names.word(repo) == name and isinstance(r, dict)), [])
            self._released[name] = {str(r.get("tag_name")): at for r in _rows(rows) if not r.get("draft") and (at := epoch(r.get("promoted_at")) or epoch(r.get("published_at")))}
        return self._released[name]

    def candidate(self, tag: holds.Tag) -> dict[str, float]:
        """When a release candidate was asked for, published, accepted or rejected, as far as sm noted it."""
        sample = read(self.state / "status-metrics-samples.json").get("g1", {}).get(tag.name) or {}
        kept = read(self.state / "state" / "release.rc" / "requests.json")
        kept = kept.get("value", kept)
        asked = next((r for r in _rows(kept.get("requests")) if r.get("version") == tag.version), {})
        receipt = read(self.state / "release" / f"{tag.name}.json")
        newest = ((read(self.state / "status-metrics.json").get("metrics") or {}).get("rc") or {}).get("newest") or {}
        cut = next((at for text in (asked.get("at"), sample.get("start"), (receipt.get("release_pr_opened") or {}).get("at")) if (at := epoch(text)) and at <= tag.at + SAME), None)
        found = {"cut": cut, "published": self.released("core").get(tag.name) or epoch(sample.get("published")), "accepted": epoch(sample.get("accepted"))}
        if asked.get("state") == "failed":
            found["rejected"] = asked.get("ended")
        elif newest.get("tag") == tag.name and newest.get("rejected"):
            found["rejected"] = read(self.state / "status-metrics.json").get("at")
        return {step: float(at) for step, at in found.items() if at}


def _rows(value: Any) -> list[dict[str, Any]]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _whole(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def ended(state: Path, lines: Iterable[Line]) -> list[Line]:
    """The pull requests that neither merged nor are open any more, from the list of open ones sm read last: closed by then."""
    kept = read(state / "status-activity.json")
    listed = (kept.get("activity") or {}).get("prs") or {}
    at, rows = kept.get("at"), _rows(listed.get("open_list"))
    counts = _rows(listed.get("repos"))
    whole = {names.word(str(r.get("repo"))) for r in counts if sum(int(r.get(name) or 0) for name in ("ready", "needs_work", "pending", "held", "draft"))
             == sum(1 for o in rows if o.get("repo") == r.get("repo"))}  # only a repository whose open pull requests were all listed
    here = {(names.word(str(o.get("repo"))), int(o.get("number") or 0)) for o in rows}
    last: dict[tuple[str, int], Line] = {}
    merged = set()
    for row in lines:
        if row.get("pr") and row["step"] in ("review", "checks", "queue", "main", "closed"):
            key = (str(row.get("repo")), int(row["pr"]))
            if row["step"] == "main":
                merged |= {key, *((key[0], int(n)) for n in row.get("members") or [])}
            last[key] = max(last.get(key, row), row, key=lambda r: float(r["at"]))
    return [record.line_of("closed", float(at), {"repo": key[0], "pr": key[1]}) for key, row in sorted(last.items())
            if at and key[0] in whole and key not in here and key not in merged and row["step"] != "closed" and row["at"] < at - SAME]


def missing(found: Iterable[Line], have: Iterable[Line]) -> list[Line]:
    """The lines of FOUND that HAVE does not say already, oldest first."""
    known = Known()
    for row in have:
        known.add(row)
    return [row for row in sorted(found, key=lambda r: float(r["at"])) if known.add(row)]


def run(sources: Sources, folders: list[str], have: list[Line], write: Callable[[list[Line]], None] = record.append) -> list[Line]:
    """Add what is missing. Returns the new lines."""
    new = missing(sources.lines(folders), have)
    new += ended(sources.state, [*have, *new])
    if new:
        write([{**row, "from": "backfill"} if sources.days > TICK_DAYS else row for row in new])
    return new


def fill(rt: Any, days: float) -> list[Line]:
    """Add the steps of the last DAYS that other records of this machine know. Returns the new lines."""
    now = float(rt.providers.clock.now())
    have = record.lines(now - 31 * DAY)
    folders = [str(row["folder"]) for row in [*seen.agents(now), *(r for r in reversed(have) if r["step"] in ("agent", "building", "review"))] if row.get("folder")]
    return run(Sources(statedir.root(), rt.providers.commands, rt.settings, now, days), [*dict.fromkeys(folders)][:40], have)


def tick(rt: Any) -> None:
    """The part of the queue's tick: every two minutes, of the last two days."""
    now, mark = float(rt.providers.clock.now()), record.folder() / "caught-up"
    try:
        if 0 <= now - mark.stat().st_mtime < EVERY:
            return
    except OSError:
        pass
    record.keep(mark, now, now)
    fill(rt, TICK_DAYS)
    seen.tidy(now)
    record.trim()
