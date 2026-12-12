"""`sm status --activity`: what moved today and this week, for a dashboard (the heinzel-sm plugin's Activity tab).

Pull requests: merged and opened today (since local midnight) and this week (the last 7 days), per repository; the open
ones grouped ready, needs work and held (a draft is counted apart), each with its URL and why it does not merge; and a
14-day trend of merges. Beads: opened and closed today and this week, the open ones by priority and by kind, the oldest
open P0 or P1, per repository (the bead's repo labels, mapped by the setting status_bead_repos), and closed per day.

Fast: two GitHub searches (merged in 14 days, opened in 7 days) and the open pull requests of each repository, all at
the same time, and one read of the bead tracker. The answer is kept for status_activity_cache_seconds (default 60) in
the state directory, so a dashboard that asks every minute costs GitHub one read a minute.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from steuermaschine.models import Model

from . import table

DAY = 86400
TREND_DAYS = 14
MAX_PAGES = 10  # a page holds 100 pull requests
URGENT = 1  # P0 and P1
OPEN_STATUSES = ("open", "in_progress", "blocked")
SEARCH = """query($q: String!, $after: String) { search(query: $q, type: ISSUE, first: 100, after: $after) {
  pageInfo { hasNextPage endCursor } nodes { ... on PullRequest { number title url createdAt mergedAt repository { nameWithOwner } } } } }"""


class RepoPrs(Model):
    repo: str  # OWNER/NAME
    merged_today: int = 0
    merged_week: int = 0
    opened_today: int = 0
    opened_week: int = 0
    ready: int = 0
    needs_work: int = 0
    held: int = 0
    draft: int = 0


class OpenPr(Model):
    repo: str
    number: int
    title: str
    state: str  # ready | needs work | held | draft
    why: str = ""  # needs work and held: the reason
    url: str
    age_hours: int


MERGED_LISTED = 300  # newest merges listed one by one, enough for two weeks
RELEASES_READ = 100  # newest GitHub releases read per repository


class MergedPr(Model):
    repo: str
    number: int
    title: str = ""
    url: str = ""
    merged_at: str  # UTC


class Release(Model):
    repo: str
    tag: str
    published_at: str  # UTC
    url: str = ""


class PrActivity(Model):
    merged_today: int = 0
    merged_week: int = 0
    opened_today: int = 0
    opened_week: int = 0
    open: dict[str, int] = {}  # ready, needs_work, held, draft
    repos: list[RepoPrs] = []
    open_list: list[OpenPr] = []
    merged_list: list[MergedPr] = []  # merged in the last 14 days, newest first


class UrgentBead(Model):
    id: str
    priority: int
    title: str
    age_days: float


class RepoBeads(Model):
    repo: str  # OWNER/NAME when status_bead_repos maps the label, else the label
    open: int = 0
    opened_today: int = 0
    closed_today: int = 0


class BeadActivity(Model):
    opened_today: int = 0
    closed_today: int = 0
    opened_week: int = 0
    closed_week: int = 0
    open_by_priority: dict[str, int] = {}
    open_by_kind: dict[str, int] = {}
    oldest_urgent: UrgentBead | None = None
    repos: list[RepoBeads] = []


class TrendDay(Model):
    date: str  # YYYY-MM-DD, local
    merged: int = 0
    beads_closed: int = 0


class Activity(Model):
    """Pull requests and beads: today, this week, per repository, and 14 days of merges and closed beads."""

    prs: PrActivity = PrActivity()
    beads: BeadActivity = BeadActivity()
    trend: list[TrendDay] = []
    releases: list[Release] = []  # published GitHub releases of the repositories, newest first
    read_at: str = ""  # when GitHub and the tracker were read (UTC); older than now when the answer came from the cache
    unknown: list[str] = []

    def render(self) -> list[str]:
        p, b = self.prs, self.beads
        out = [f"PRs    today: {p.merged_today} merged, {p.opened_today} opened   week: {p.merged_week} merged, {p.opened_week} opened   "
               f"open: {p.open.get('ready', 0)} ready, {p.open.get('needs_work', 0)} needs work, {p.open.get('held', 0)} held, {p.open.get('draft', 0)} draft"]
        out += [f"  {r.repo}: today {r.merged_today} merged, {r.opened_today} opened; week {r.merged_week} merged, {r.opened_week} opened; "
                f"open {r.ready} ready, {r.needs_work} needs work, {r.held} held" for r in p.repos]
        urgent = f"   oldest P{b.oldest_urgent.priority}: {b.oldest_urgent.id} ({b.oldest_urgent.age_days:g} d) {b.oldest_urgent.title}" if b.oldest_urgent else ""
        out.append(f"BEADS  today: {b.opened_today} opened, {b.closed_today} closed   week: {b.opened_week} opened, {b.closed_week} closed{urgent}")
        out.append("  open by priority: " + ", ".join(f"{k} {v}" for k, v in b.open_by_priority.items()) + "; by kind: " + ", ".join(f"{k} {v}" for k, v in b.open_by_kind.items()))
        out += [f"  {r.repo}: {r.open} open, today {r.opened_today} opened, {r.closed_today} closed" for r in b.repos]
        out.append("TREND  " + "  ".join(f"{d.date[5:]} {d.merged}/{d.beads_closed}" for d in self.trend) + "   (merged/beads closed per day)")
        out += [f"  {o.state:<10} {o.repo} #{o.number} ({o.age_hours} h) {o.title[:70]}" + (f": {o.why}" if o.why else "") for o in p.open_list]
        return out + [f"UNKNOWN  {u}" for u in self.unknown]


# ----------------------------------------------------------------------------- times
def midnight(now: float) -> float:
    """The start of the local day of NOW."""
    local = datetime.fromtimestamp(now).astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def day_of(stamp: float) -> str:
    return datetime.fromtimestamp(stamp).astimezone().strftime("%Y-%m-%d")


def utc(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(text: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(text)).timestamp() if text else None
    except ValueError:
        return None


def days(now: float) -> list[str]:
    today = datetime.fromtimestamp(now).astimezone().date()
    return [(today - timedelta(days=n)).isoformat() for n in range(TREND_DAYS - 1, -1, -1)]


# ----------------------------------------------------------------------------- GitHub
def search(gh: Any, text: str) -> tuple[list[dict[str, Any]], str]:
    """Every pull request of one search, page by page; (nodes, why the read stopped)."""
    got: list[dict[str, Any]] = []
    cursor = ""
    for _ in range(MAX_PAGES):
        data, why = gh.try_json(["api", "graphql", "-f", f"query={SEARCH}", "-f", f"q={text}", *(["-f", f"after={cursor}"] if cursor else [])], timeout=30)
        if why:
            return got, why
        try:
            found = data["data"]["search"]
            got += [n for n in found["nodes"] if isinstance(n, dict) and n.get("number")]
            if not found["pageInfo"]["hasNextPage"]:
                return got, ""
            cursor = str(found["pageInfo"]["endCursor"])
        except (KeyError, TypeError):
            return got, "no search results in the answer"
    return got, f"more than {MAX_PAGES} pages; the counts are partial"


def iso_since(stamp: float) -> str:
    text = datetime.fromtimestamp(stamp).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    return f"{text[:-2]}:{text[-2:]}"


def why_of(row: dict[str, Any]) -> str:
    if row["group"] == "needs work":
        return f"CI red: {row['failing']}" if row["failing"] else f"merge state {row['state']}"
    return "held (hold label or the action table)" if row["group"] == "held" else ""


def pull_requests(gh: Any, names: list[str], now: float, opened: Callable[[str, str], tuple[list[dict[str, Any]], str]]) -> tuple[PrActivity, dict[str, int], list[str]]:
    """(the pull request part, merges per local day, what could not be read). OPENED(owner, name) lists one repository's
    open pull requests in the shape of the status table."""
    repos = " ".join(f"repo:{n}" for n in names)
    with ThreadPoolExecutor(max_workers=2 + len(names)) as pool:
        merged = pool.submit(search, gh, f"is:pr is:merged merged:>={iso_since(now - TREND_DAYS * DAY)} {repos}")
        created = pool.submit(search, gh, f"created:>={iso_since(now - 7 * DAY)} is:pr {repos}")
        listed = [pool.submit(opened, *n.split("/", 1)) for n in names]
        (merged_nodes, why_merged), (created_nodes, why_created) = merged.result(), created.result()
        open_rows = [future.result() for future in listed]
    unknown = [f"merged pull requests: {why_merged}"] * bool(why_merged) + [f"opened pull requests: {why_created}"] * bool(why_created)
    today, week = midnight(now), now - 7 * DAY
    rows = {n.lower(): RepoPrs(repo=n) for n in names}
    per_day: dict[str, int] = {}
    for node in merged_nodes:
        at, row = epoch(node.get("mergedAt")), rows.get(str((node.get("repository") or {}).get("nameWithOwner") or "").lower())
        if at is None or row is None:
            continue
        per_day[day_of(at)] = per_day.get(day_of(at), 0) + 1
        row.merged_today += at >= today
        row.merged_week += at >= week
    for node in created_nodes:
        at, row = epoch(node.get("createdAt")), rows.get(str((node.get("repository") or {}).get("nameWithOwner") or "").lower())
        if at is not None and row is not None:
            row.opened_today += at >= today
            row.opened_week += at >= week
    found: list[OpenPr] = []
    stamp = datetime.fromtimestamp(now).astimezone()
    for name, (items, why) in zip(names, open_rows, strict=True):
        unknown += [why] if why else []
        prefix = {name.split("/")[1]: ""}
        for pr in table.rows({name.split("/")[1]: items}, {}, stamp, prefix):
            group = pr["group"]
            repo = rows[name.lower()]
            setattr(repo, group.replace(" ", "_"), getattr(repo, group.replace(" ", "_")) + 1)
            created_at = next((i.get("createdAt") for i in items if i["number"] == pr["number"]), "") or pr["updated"]
            age = max(0, int((now - (epoch(created_at) or now)) // 3600))
            if group != "draft":
                title = next((str(i.get("title") or "") for i in items if i["number"] == pr["number"]), pr["summary"])
                found.append(OpenPr(repo=name, number=pr["number"], title=title, state=group, why=why_of(pr), url=f"https://github.com/{name}/pull/{pr['number']}", age_hours=age))
    order = {"needs work": 0, "held": 1, "ready": 2}
    found.sort(key=lambda o: (order.get(o.state, 3), -o.age_hours))
    listed_rows = list(rows.values())
    merges = [MergedPr(repo=rows[key].repo, number=int(n["number"]), title=str(n.get("title") or ""), url=str(n.get("url") or ""), merged_at=utc(at))
              for n in merged_nodes if (at := epoch(n.get("mergedAt"))) is not None
              and (key := str((n.get("repository") or {}).get("nameWithOwner") or "").lower()) in rows]
    merges.sort(key=lambda m: m.merged_at, reverse=True)
    out = PrActivity(merged_list=merges[:MERGED_LISTED], merged_today=sum(r.merged_today for r in listed_rows), merged_week=sum(r.merged_week for r in listed_rows),
                     opened_today=sum(r.opened_today for r in listed_rows), opened_week=sum(r.opened_week for r in listed_rows),
                     open={k: sum(getattr(r, k) for r in listed_rows) for k in ("ready", "needs_work", "held", "draft")}, repos=listed_rows, open_list=found)
    return out, per_day, unknown


def releases(gh: Any, names: list[str]) -> tuple[list[Release], list[str]]:
    """The published GitHub releases of each repository (drafts left out), newest first, and what could not be read."""
    with ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        reads = [pool.submit(gh.try_json, ["api", f"repos/{n}/releases?per_page={RELEASES_READ}"], timeout=30) for n in names]
    found: list[Release] = []
    unknown: list[str] = []
    for name, future in zip(names, reads, strict=True):
        data, why = future.result()
        if why or not isinstance(data, list):
            unknown.append(f"releases of {name}: {why or 'no list in the answer'}")
            continue
        found += [Release(repo=name, tag=str(r.get("tag_name") or ""), published_at=utc(at), url=str(r.get("html_url") or ""))
                  for r in data if isinstance(r, dict) and not r.get("draft") and (at := epoch(r.get("published_at"))) is not None]
    found.sort(key=lambda r: r.published_at, reverse=True)
    return found, unknown


# ----------------------------------------------------------------------------- beads
def beads(rows: list[dict[str, Any]], now: float, repo_of: Callable[[str], str], repo_labels: set[str], kind_of: Callable[[dict[str, Any]], str],
          prefix: str = "") -> tuple[BeadActivity, dict[str, int]]:
    """(the bead part, beads closed per local day) from the tracker's rows (every status)."""
    today, week = midnight(now), now - 7 * DAY
    out = BeadActivity(open_by_priority={f"P{n}": 0 for n in range(4)})
    per_repo: dict[str, RepoBeads] = {}
    per_day: dict[str, int] = {}
    urgent: list[tuple[float, dict[str, Any]]] = []
    kinds: dict[str, int] = {}
    for row in rows:
        created, closed = epoch(row.get("created_at")), epoch(row.get("closed_at")) if row.get("status") == "closed" else None
        repos = [repo_of(label) for label in (str(x) for x in row.get("labels") or []) if label in repo_labels]
        is_open = row.get("status") in OPEN_STATUSES
        for name in repos:
            entry = per_repo.setdefault(name, RepoBeads(repo=name))
            entry.open += is_open
            entry.opened_today += bool(created and created >= today)
            entry.closed_today += bool(closed and closed >= today)
        if created:
            out.opened_today += created >= today
            out.opened_week += created >= week
        if closed:
            out.closed_today += closed >= today
            out.closed_week += closed >= week
            per_day[day_of(closed)] = per_day.get(day_of(closed), 0) + 1
        if not is_open:
            continue
        priority = int(row["priority"]) if str(row.get("priority", "")).isdigit() else 4
        out.open_by_priority[f"P{priority}"] = out.open_by_priority.get(f"P{priority}", 0) + 1
        kind = kind_of(row) or "unknown"
        kinds[kind] = kinds.get(kind, 0) + 1
        if priority <= URGENT and created:
            urgent.append((created, row))
    out.open_by_kind = dict(sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0])))
    if urgent:
        created, row = min(urgent, key=lambda pair: pair[0])
        out.oldest_urgent = UrgentBead(id=str(row["id"]).removeprefix(prefix), priority=int(row["priority"]), title=str(row.get("title") or ""),
                                       age_days=round((now - created) / DAY, 1))
    out.repos = sorted(per_repo.values(), key=lambda r: r.repo)
    return out, per_day


def trend(now: float, merged: dict[str, int], closed: dict[str, int]) -> list[TrendDay]:
    return [TrendDay(date=day, merged=merged.get(day, 0), beads_closed=closed.get(day, 0)) for day in days(now)]


# ----------------------------------------------------------------------------- the cache
def cached(path: Path, seconds: float, now: float, read: Callable[[], Activity]) -> Activity:
    """The answer in PATH when it is younger than SECONDS and complete, else READ() (kept in PATH when complete)."""
    try:
        data = json.loads(path.read_text())
        if seconds > 0 and now - float(data.get("at", 0)) < seconds:
            return Activity.model_validate(data["activity"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    found = read()
    if seconds > 0 and not found.unknown:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(f"{path.name}.{time.time_ns()}.partial")
            partial.write_text(json.dumps({"at": now, "activity": found.model_dump(mode="json")}))
            partial.replace(path)
        except OSError:
            pass
    return found
