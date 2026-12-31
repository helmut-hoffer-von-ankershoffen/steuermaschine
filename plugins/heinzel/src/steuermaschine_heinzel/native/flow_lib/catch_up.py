"""What other records of this machine know and the flow record does not: git (merges, tags, what a version holds), the
answers sm keeps of GitHub (releases, acceptance, when a pull request was opened), the queue's journals and the release receipts.

The queue's loop runs it after a tick for the last two days, so a step nobody noted is filled in; `sm flow --backfill` runs
it for 14. It adds only lines the record has not, so it can be repeated. The tracker is not asked, and GitHub only for one
thing: the acceptance.json of a published release candidate with no verdict yet (`Sources.judged`).

A look of the loop takes at most SECONDS and ends at once when the queue has work. What it found by then is written, git is
not asked again about what the record has, and the next look begins with the repository this one stopped at."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from steuermaschine.github import Gh

from ... import state as statedir
from ..queue_lib import hzlib
from . import at_work, holds, names, places, record, seen

DAY = 86400.0
TICK_DAYS = 2
EVERY = 120.0  # seconds between two looks of the queue's loop
SECONDS = 10.0  # for one look of it, all calls of git together
ASKED_A_TICK, ASKED_A_BACKFILL = 2, 100  # candidates whose verdict one look asks GitHub for, the newest first
ASK_YOUNG = DAY  # a look of the loop asks only about a candidate published less than this ago
ASK_SECONDS, BACKFILL_SECONDS = 10.0, 90.0  # for one answer, and for all answers of a backfill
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
        if row["step"] == "review" and row.get("pr_repository"):
            step += ", identified " + str(row["pr_repository"])
        step += ", last" if row["step"] == "main" and row.get("last") else ""
        step += ", held" if step == "promoted" and row.get("holds") else ""  # and says later what it could not say at first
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
    left: Callable[[], float] = lambda: holds.GIT_SECONDS  # seconds this look may still take
    begin: str = ""  # the repository the look before stopped at
    stopped: str = ""  # the one this look stopped at, "" when it came to its end
    known: set[tuple[Any, ...]] = field(default_factory=set)  # what git need not be asked again
    _released: dict[str, dict[str, float]] = field(default_factory=dict)
    known_pulls: set[tuple[str, int]] = field(default_factory=set)

    @property
    def since(self) -> float:
        return self.now - self.days * DAY

    def lines(self, folders: list[str]) -> Iterator[Line]:
        """Every line the sources give, whether the record has it or not."""
        yield from self.opened()
        if self.days > TICK_DAYS:
            yield from self.queued()
        found = list(places.clones(self.commands, self.settings, folders, self.left).items())
        first = next((index for index, (name, _) in enumerate(found) if name == self.begin), 0)
        found = found[first:] + found[:first]
        for index, (name, clone) in enumerate(found):
            new = 0
            try:
                for row in self.repository(name, clone):
                    new += 1
                    yield row
            except holds.OutOfTime:
                # one that gave nothing although it came first would keep the look from the others for ever
                self.stopped = found[(index + 1) % len(found)][0] if index == 0 and not new else name
                return

    def know(self, rows: Iterable[Line]) -> None:
        """What ROWS, the lines of the record, already say."""
        for row in rows:
            if row.get("pr"):
                self.known_pulls.add((str(row.get("repo")), int(row["pr"])))
            if row["step"] == "main" and row.get("title"):
                self.known.add(("main", row.get("repo"), row.get("pr")))
                if row.get("last"):
                    self.known.add(("last", row.get("repo"), row.get("pr")))
            elif row.get("holds") or (row["step"] == "cut" and "holds" in row):  # a release that is said to hold nothing is looked at again
                self.known.add(("version", row.get("repo"), row.get("plugin") or "", row.get("version")))

    def repository(self, name: str, clone: holds.Clone) -> Iterator[Line]:
        yield from self.merged(name, clone)
        yield from self.versions(name, clone)

    # -- pull requests
    def opened(self) -> Iterator[Line]:
        """When a pull request was opened, with its title; its branch where sm opened it."""
        listed = read(self.state / "status-activity.json").get("activity", {}).get("prs", {})
        rows = [(r.get("repo"), r.get("number"), r.get("opened_at"), r.get("title"), key == "open_list")
                for key in ("merged_list", "open_list") for r in _rows(listed.get(key))]
        if self.days > TICK_DAYS:
            rows += [(found[1], r.get("number"), r.get("createdAt"), r.get("title"), False)
                     for path in (self.state / "measurements").glob("merged-*.json")
                     for r in _rows(read(path)) if (found := re.search(r"github\.com/([^/]+/[^/]+)/pull/", str(r.get("url"))))]
        for repo, number, opened, title, is_open in rows:
            at = epoch(opened)
            if at is None or not number:
                continue
            full, number = str(repo or "").lower(), int(number)
            name = names.word(full)
            # Refresh identity on an ongoing card even if it opened before the ordinary catch-up window.
            if at < self.since and not (is_open and (name, number) in self.known_pulls):
                continue
            own = read(self.state / "pr-opened" / f"{re.sub(r'[^a-z0-9._-]+', '--', full)}-{number}.json")
            yield record.line_of("review", at, {"repo": name, "pr": number, "title": title,
                                                "branch": own.get("branch"), "pr_repository": full})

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
        # where every plugin has releases of its own, a change to none of them (tools, CI, a plugin's tests) waits for none: main is its end
        shipped = {c.sha for c in clone.merged(self.since, *holds.SHIPPED)} if any(t.plugin for t in clone.tags()) else None
        for found in clone.merged(self.since):
            last = shipped is not None and found.sha not in shipped
            if found.pr is not None and ("last" if last else "main", name, found.pr) not in self.known:
                yield record.line_of("main", found.at, {"repo": name, "pr": found.pr, "sha": found.sha, "title": found.title, "members": list(found.members),
                                                        "titles": clone.titles(found),
                                                        "pr_repository": clone.slug(),
                                                        "last": last or None,
                                                        "bead": beads.get((name, str(found.pr)))})

    def versions(self, name: str, clone: holds.Clone) -> Iterator[Line]:
        tags = clone.tags()
        plain = [t for t in tags if t.order is not None or t.plugin]
        for tag in plain:
            if tag.at < self.since:
                continue
            candidate = "rc" in tag.version
            own = {"repo": name, "version": tag.version, "plugin": tag.plugin}
            known, out = ("version", name, tag.plugin, tag.version) in self.known, None if candidate else self.released(name).get(tag.name)
            if not candidate and (known or not out):
                continue
            held = None if known else clone.held(tag, holds.before(tag, plain, final=not candidate))
            holding = {} if held is None else {"holds": holds.numbers(held)}
            if out:  # without `holds` what is in it is not known, and a later look can still say it
                yield record.line_of("promoted", out, {**own, "sha": tag.sha, **holding})
                continue
            if held is None and not known:
                continue
            facts = self.candidate(tag)
            if not known:
                yield record.line_of("cut", facts.get("cut") or tag.at, {**own, "sha": tag.sha, "tagged": tag.at, **holding})
            for step in ("published", *record.VERDICTS):
                if at := facts.get(step):
                    mark = "failed_cut" if step == "rejected" and facts.get("failed_cut") else "verdict" if step in record.VERDICTS else ""
                    yield record.line_of(step, at, {**own, mark: True} if mark else own)

    def released(self, name: str) -> dict[str, float]:
        """{tag: when it was released} of the repository NAME, from the releases sm read last."""
        if name not in self._released:
            kept: dict[str, Any] = read(self.state / "status-releases.json")
            rows: Any = next((r.get("rows") for repo, r in kept.items() if names.word(repo) == name and isinstance(r, dict)), [])
            self._released[name] = {str(r.get("tag_name")): at for r in _rows(rows) if not r.get("draft") and (at := epoch(r.get("promoted_at")) or epoch(r.get("published_at")))}
        return self._released[name]

    def candidate(self, tag: holds.Tag) -> dict[str, float]:
        """When a release candidate was asked for, published, accepted or rejected, as far as sm noted it. Accepted or rejected is
        the verdict of its release tail, never TestFlight's taking of the upload; rejected is also a cut that failed and never
        became a release (`failed_cut`)."""
        sample = read(self.state / "status-metrics-samples.json").get("g1", {}).get(tag.name) or {}
        kept = read(self.state / "state" / "release.rc" / "requests.json")
        kept = kept.get("value", kept)
        asked = next((r for r in _rows(kept.get("requests")) if r.get("version") == tag.version), {})
        receipt = read(self.state / "release" / f"{tag.name}.json")
        cut = next((at for text in (asked.get("at"), sample.get("start"), (receipt.get("release_pr_opened") or {}).get("at")) if (at := epoch(text)) and at <= tag.at + SAME), None)
        found = {"cut": cut, "published": self.released("core").get(tag.name) or epoch(sample.get("published"))}
        last: Line = next((r for r in reversed(_rows(kept.get("requests"))) if r.get("version") == tag.version), {})  # a later try may have worked
        if last.get("state") == "failed" and not found["published"]:
            found["rejected"] = found["failed_cut"] = last.get("ended")
        verdict = read(record.verdict_file(tag.name))
        if isinstance(verdict.get("accepted"), bool):
            found["accepted" if verdict["accepted"] else "rejected"] = epoch(verdict.get("at"))
        return {step: float(at) for step, at in found.items() if at}


    # -- verdicts
    def judged(self, lines: list[Line], since: float, most: int, left: Callable[[], float]) -> Iterator[Line]:
        """The verdict of each release candidate of the core published since SINCE that has none in LINES: at most MOST,
        the newest first, while there are seconds LEFT. One that GitHub does not give is asked again by a later look."""
        from ..release_lib import rc  # here: it notes what it reads through this package
        from . import changes  # it reads `epoch` here

        waiting = [v for v in changes.versions(lines) if v.candidate and v.repo == "core" and not v.plugin
                   and v.steps.get("published", 0) >= since and "accepted" not in v.steps and not v.rejected]
        gh = Gh(self.commands, repo=hzlib.CORE)
        for version in sorted(waiting, key=lambda v: v.steps["published"], reverse=True)[:most]:
            if (seconds := left()) <= 0:
                return
            tag = f"v{version.version}"
            try:
                accepted = rc._verdict(gh, hzlib.CORE, tag, min(seconds, ASK_SECONDS))
            except OSError:
                continue
            at = epoch(read(record.verdict_file(tag)).get("at"))
            if accepted is not None and at:
                yield record.line_of("accepted" if accepted else "rejected", at, {"repo": version.repo, "version": version.version, "verdict": True})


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
    sources.know(have)
    new = missing(sources.lines(folders), have)
    if not sources.stopped:  # a look cut short has not seen every merge: it cannot say what ended without one
        new += ended(sources.state, [*have, *new])
    if new:
        write([{**row, "from": "backfill"} if sources.days > TICK_DAYS else row for row in new])
    return new


def fill(rt: Any, days: float, left: Callable[[], float] = lambda: holds.GIT_SECONDS, begin: str = "") -> tuple[list[Line], str]:
    """Add the steps of the last DAYS that other records of this machine know, in the seconds that are LEFT, first those of the
    repository BEGIN. Returns the new lines and the repository it stopped at, "" when it came to its end."""
    now = float(rt.providers.clock.now())
    have = record.lines(now - 31 * DAY)
    folders = [str(row["folder"]) for row in [*seen.agents(now), *(r for r in reversed(have) if r["step"] in ("agent", "building", "review"))] if row.get("folder")]
    sources = Sources(statedir.root(), rt.providers.commands, rt.settings, now, days, left, begin)
    new = run(sources, [*dict.fromkeys(folders)][:40], have)
    if days > TICK_DAYS:
        until = float(rt.providers.clock.now()) + BACKFILL_SECONDS
        asked = sources.judged([*have, *new], sources.since, ASKED_A_BACKFILL, lambda: until - float(rt.providers.clock.now()))
    else:
        asked = sources.judged([*have, *new], now - ASK_YOUNG, ASKED_A_TICK, left)
    if found := missing(asked, [*have, *new]):
        record.append([{**row, "from": "backfill"} if days > TICK_DAYS else row for row in found])
    return [*new, *found], sources.stopped


def tick(rt: Any, waits: Callable[[], bool] = lambda: False) -> None:
    """One look of the queue's loop, every two minutes, at the last two days. It ends when WAITS says that the queue has work."""
    now, mark = float(rt.providers.clock.now()), record.folder() / "caught-up"
    try:
        if 0 <= now - mark.stat().st_mtime < EVERY:
            return
    except OSError:
        pass
    kept = read(mark)
    record.keep(mark, {}, now)
    at_work.note(now)
    _, stopped = fill(rt, TICK_DAYS, lambda: 0.0 if waits() else now + SECONDS - float(rt.providers.clock.now()), str(kept.get("next") or "") if isinstance(kept, dict) else "")
    if stopped:  # the next tick goes on, whenever it comes
        record.keep(mark, {"next": stopped}, now - EVERY)
    seen.tidy(now)
    record.trim()
