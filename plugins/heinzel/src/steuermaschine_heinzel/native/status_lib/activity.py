"""`sm status --activity`: what moved today and this week, for a dashboard (the heinzel-sm plugin's Activity tab).

Pull requests: merged and opened today (since local midnight) and this week (the last 7 days), per repository; the open
ones grouped ready, needs work, pending (checks still run) and held (a draft is counted apart), each with its URL and why it does not merge; and a
14-day trend of merges. Beads: opened and closed today and this week, the open ones by priority and by kind, the oldest
open P0 or P1, per repository (the bead's repo labels, mapped by the setting status_bead_repos), and closed per day.

Fast: two GitHub searches (merged in 14 days, opened in 7 days) and the open pull requests of each repository, all at
the same time, and one read of the bead tracker. The answer is kept for status_activity_cache_seconds (default 60) in
the state directory, so a dashboard that asks every minute costs GitHub one read a minute. Published releases go back
90 days; the pages older than the newest 100 are reused for an hour.
"""

from __future__ import annotations

import contextvars
import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from steuermaschine.github.author import is_bot
from steuermaschine.models import Model

from ..release_lib import stage as stages
from ..tasks_lib import handoffs
from . import table

DAY = 86400
TREND_DAYS = 14
MAX_PAGES = 10  # a page holds 100 pull requests
URGENT = 1  # P0 and P1
OPEN_STATUSES = ("open", "in_progress", "blocked")
SEARCH = """query($q: String!, $after: String) { search(query: $q, type: ISSUE, first: 100, after: $after) {
  pageInfo { hasNextPage endCursor } nodes { ... on PullRequest { number title url createdAt mergedAt headRefName isCrossRepository author { __typename login } repository { nameWithOwner } } } } }"""


class RepoPrs(Model):
    repo: str  # OWNER/NAME
    merged_today: int = 0
    merged_week: int = 0
    opened_today: int = 0
    opened_week: int = 0
    ready: int = 0
    needs_work: int = 0
    pending: int = 0
    held: int = 0
    draft: int = 0


class OpenPr(Model):
    repo: str
    number: int
    title: str
    state: str  # ready | needs work | pending | held | draft
    why: str = ""  # needs work and held: the reason
    url: str
    age_hours: int
    opened_at: str = ""
    branch_key: str = ""
    author_is_bot: bool | None = None


MERGED_LISTED = 300  # newest merges listed one by one, enough for two weeks
RELEASES_PAGE = 100  # GitHub releases per API page
RELEASE_DAYS = 90  # how far back releases are read
RELEASE_PAGES = 10  # never more pages of one repository than this
RELEASES_KEEP = 3600  # how long the older pages are reused


class MergedPr(Model):
    repo: str
    number: int
    title: str = ""
    url: str = ""
    merged_at: str  # UTC
    opened_at: str = ""
    branch_key: str = ""
    author_is_bot: bool | None = None


class Release(Model):
    repo: str
    tag: str
    published_at: str  # UTC
    url: str = ""
    stage: str = ""  # Core's version tags: build | candidate | release, by the release's flag
    promoted_at: str = ""  # UTC: when a candidate with a plain number became the release

    @property
    def kind(self) -> str:
        """The stage; of a row without one (an answer kept by an older sm), by its number alone."""
        return self.stage or stages.listed(self.tag, None)

    @property
    def candidate(self) -> bool:
        """It was cut as a candidate, whatever it is now."""
        return self.kind == stages.CANDIDATE or bool(self.promoted_at)

    @property
    def released_at(self) -> str:
        """When people on Stable got it."""
        return self.promoted_at or self.published_at


class PrActivity(Model):
    merged_today: int = 0
    merged_week: int = 0
    opened_today: int = 0
    opened_week: int = 0
    open: dict[str, int] = {}  # ready, needs_work, pending, held, draft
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


BUG_DAYS = 90  # how far back the open-bug history is rebuilt from the tracker's created and closed times
BEADS_CONTRACT = 2  # the version of the `beads` part: 2 added contract, tracker, read, bugs_by_status and BugDay.opened/closed


class BugDay(Model):
    date: str  # YYYY-MM-DD, local; the count is at the end of that day (now, for today)
    P0: int = 0
    P1: int = 0
    P2: int = 0
    P3: int = 0
    opened: int = 0  # bugs created on that day (every priority)
    closed: int = 0  # bugs closed on that day (every priority)


class BeadActivity(Model):
    contract: int = BEADS_CONTRACT  # docs/status-activity.md; absent in answers before version 2
    tracker: str = "beads"  # the tracker every bead figure comes from
    read: bool = True  # False: the tracker could not be read (the reason is in `unknown`): every bead figure is 0, not a count, and the bug counts are empty
    open_bugs_by_priority: dict[str, int] = {}  # the bugs not closed (open, in_progress or blocked), by priority
    bugs_by_status: dict[str, dict[str, int]] = {}  # the same bugs split by status: {"open": {"P0": n, ...}, "in_progress": {...}, "blocked": {...}}
    bug_history: list[BugDay] = []  # open bugs per priority at the end of each of the last BUG_DAYS days, oldest first, rebuilt from created_at and closed_at
    bug_history_note: str = "rebuilt from the tracker's created and closed times; a bug's current priority is used for every day; deleted bugs are not counted"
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
    releases_cut: list[str] = []  # repositories with older releases than listed inside the last 90 days
    read_at: str = ""  # when GitHub and the tracker were read (UTC); older than now when the answer came from the cache
    unknown: list[str] = []

    def render(self) -> list[str]:
        p, b = self.prs, self.beads
        out = [f"PRs    today: {p.merged_today} merged, {p.opened_today} opened   week: {p.merged_week} merged, {p.opened_week} opened   "
               f"open: {p.open.get('ready', 0)} ready, {p.open.get('needs_work', 0)} needs work, {p.open.get('pending', 0)} pending, {p.open.get('held', 0)} held, {p.open.get('draft', 0)} draft"]
        out += [f"  {r.repo}: today {r.merged_today} merged, {r.opened_today} opened; week {r.merged_week} merged, {r.opened_week} opened; "
                f"open {r.ready} ready, {r.needs_work} needs work, {r.pending} pending, {r.held} held" for r in p.repos]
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
    if row["group"] == "pending":
        return "checks still run"
    return "held (hold label or the action table)" if row["group"] == "held" else ""


def _branch(repo: str, node: dict[str, Any]) -> str:
    return handoffs.branch_key(repo, node.get("headRefName")) if node.get("isCrossRepository") is False else ""


def _opened(node: dict[str, Any], end: float) -> str:
    at = handoffs.stamp(node.get("createdAt"))
    return at if at and at <= utc(end) else ""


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
        by_number = {item["number"]: item for item in items}
        for pr in table.rows({name.split("/")[1]: items}, {}, stamp, prefix):
            group = pr["group"]
            repo = rows[name.lower()]
            setattr(repo, group.replace(" ", "_"), getattr(repo, group.replace(" ", "_")) + 1)
            if group != "draft":
                node = by_number[pr["number"]]
                opened_at = _opened(node, now)
                age = max(0, int((now - (epoch(opened_at or pr["updated"]) or now)) // 3600))
                found.append(OpenPr(repo=name, number=pr["number"], title=str(node.get("title") or ""), state=group, why=why_of(pr),
                                    url=f"https://github.com/{name}/pull/{pr['number']}", age_hours=age, opened_at=opened_at, branch_key=_branch(name, node),
                                    author_is_bot=is_bot(node.get("author"))))
    order = {"needs work": 0, "held": 1, "ready": 2, "pending": 3}
    found.sort(key=lambda o: (order.get(o.state, 3), -o.age_hours))
    listed_rows = list(rows.values())
    merges = [MergedPr(repo=rows[key].repo, number=int(n["number"]), title=str(n.get("title") or ""), url=str(n.get("url") or ""),
                       merged_at=utc(at), opened_at=_opened(n, min(at, now)), branch_key=_branch(rows[key].repo, n),
                       author_is_bot=is_bot(n.get("author")))
              for n in merged_nodes if (at := epoch(n.get("mergedAt"))) is not None
              and (key := str((n.get("repository") or {}).get("nameWithOwner") or "").lower()) in rows]
    merges.sort(key=lambda m: m.merged_at, reverse=True)
    out = PrActivity(merged_list=merges[:MERGED_LISTED], merged_today=sum(r.merged_today for r in listed_rows), merged_week=sum(r.merged_week for r in listed_rows),
                     opened_today=sum(r.opened_today for r in listed_rows), opened_week=sum(r.opened_week for r in listed_rows),
                     open={k: sum(getattr(r, k) for r in listed_rows) for k in ("ready", "needs_work", "pending", "held", "draft")}, repos=listed_rows, open_list=found)
    return out, per_day, unknown


def releases(gh: Any, names: list[str], now: float, history: Path | None, keep: float) -> tuple[list[Release], list[str], list[str]]:
    """The published releases of each repository (drafts left out), newest first; the repositories whose list does not
    reach RELEASE_DAYS back; and what could not be read.

    The newest page is read every time, and the pages of drafts that GitHub puts before it. A repository with a full page is read on until a release older than
    RELEASE_DAYS; those rows are kept in HISTORY and reused for KEEP seconds, so the older pages cost one read a
    KEEP and not one per call. Without HISTORY, read fresh pages for an exact publication count until the list ends or the page cap is
    reached, irrespective of individual publication dates."""
    try:
        data = json.loads(history.read_text()) if history is not None else {}
        kept = {str(n): (float(e["at"]), list(e["rows"]), bool(e["cut"])) for n, e in data.items() if now - float(e["at"]) < keep}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        kept = {}

    def page(name: str, number: int) -> tuple[list[dict[str, Any]], str]:
        more = f"&page={number}" if number > 1 else ""
        data, why = gh.try_json(["api", f"repos/{name}/releases?per_page={RELEASES_PAGE}{more}"], timeout=30)
        if why or not isinstance(data, list):
            return [], why or "no list in the answer"
        if history is None and any(not isinstance(r, dict) or not r.get("tag_name") or (not r.get("draft") and epoch(r.get("published_at")) is None) for r in data):
            return [], "incomplete GitHub release rows"
        return [{key: r.get(key) for key in ("tag_name", "published_at", "draft", "html_url", "prerelease")} | {"promoted_at": stages.promoted_at(r.get("assets") or [])}
                for r in data if isinstance(r, dict)], ""

    def complete(rows: list[dict[str, Any]]) -> bool:
        """This page is the last one needed: the list ends on it, or it reaches RELEASE_DAYS back."""
        return len(rows) < RELEASES_PAGE or (history is not None and any((at := epoch(r.get("published_at"))) is not None and at < now - RELEASE_DAYS * DAY for r in rows))

    def read(name: str) -> tuple[list[dict[str, Any]], float | None, bool, str]:
        """(the rows, when the older pages were read now, whether the list is cut, why not all)"""
        newest: list[dict[str, Any]] = []
        for first in range(1, RELEASE_PAGES + 1):  # the drafts come first: the newest page is the first one that shows a published release
            rows, why = page(name, first)
            newest += rows
            if why or complete(rows):
                return newest, None, False, why
            if not all(r.get("draft") for r in rows):
                break
        if name in kept:
            (_, older, cut), read_at = kept[name], None
        else:
            older, read_at = [], now
            for number in range(first + 1, RELEASE_PAGES + 1):
                rows, why = page(name, number)
                if why:
                    return newest + older, None, True, why
                older += rows
                if complete(rows):
                    break
            cut = not complete(rows)
        # one row per tag: a release published between two page reads moves a row onto the next page
        by_tag = {r.get("tag_name"): r for r in [*older, *newest]}
        return list(by_tag.values()), read_at, cut, ""

    with ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        reads = [pool.submit(contextvars.copy_context().run, read, n) for n in names]
    found: list[Release] = []
    cut_names: list[str] = []
    unknown: list[str] = []
    store = {name: {"at": at, "rows": rows, "cut": cut} for name, (at, rows, cut) in kept.items()}
    for name, future in zip(names, reads, strict=True):
        rows, read_at, cut, why = future.result()
        if cut:
            cut_names.append(name)
        if why:
            unknown.append(f"releases of {name}: {why}")
        if read_at is not None:
            store[name] = {"at": read_at, "rows": rows, "cut": cut}
        found += [Release(repo=name, tag=str(r.get("tag_name") or ""), published_at=utc(at), url=str(r.get("html_url") or ""),
                          stage=stages.listed(str(r.get("tag_name") or ""), r.get("prerelease")), promoted_at=str(r.get("promoted_at") or ""))
                  for r in rows if not r.get("draft") and (at := epoch(r.get("published_at"))) is not None]
    if keep > 0 and history is not None:
        _write(history, store)
    found.sort(key=lambda r: r.published_at, reverse=True)
    return found, cut_names, unknown


def core_publications(gh: Any, repo: str, now: float) -> tuple[list[Release], str]:
    """Published Core releases, with a reason when the list cannot establish exact counts."""
    rows, cut, errors = releases(gh, [repo], now, None, 0)
    return rows, "; ".join(errors) or ("GitHub release page limit reached" if cut else "")


# ----------------------------------------------------------------------------- beads
def beads(rows: list[dict[str, Any]], now: float, repo_of: Callable[[str], str], repo_labels: set[str], kind_of: Callable[[dict[str, Any]], str],
          prefix: str = "") -> tuple[BeadActivity, dict[str, int]]:
    """(the bead part, beads closed per local day) from the tracker's rows (every status)."""
    today, week = midnight(now), now - 7 * DAY
    out = BeadActivity(open_by_priority={f"P{n}": 0 for n in range(4)}, open_bugs_by_priority={f"P{n}": 0 for n in range(4)},
                       bugs_by_status={status: {f"P{n}": 0 for n in range(4)} for status in OPEN_STATUSES})
    bugs: list[tuple[float, float | None, int]] = []  # (created, closed or None, priority) of every bug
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
        if created and kind_of(row) == "bug":
            bugs.append((created, closed if row.get("status") == "closed" else None, min(int(row["priority"]), 3) if str(row.get("priority", "")).isdigit() else 3))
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
        if kind == "bug":
            out.open_bugs_by_priority[f"P{min(priority, 3)}"] += 1
            out.bugs_by_status[str(row.get("status"))][f"P{min(priority, 3)}"] += 1
        if priority <= URGENT and created:
            urgent.append((created, row))
    out.open_by_kind = dict(sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0])))
    if urgent:
        created, row = min(urgent, key=lambda pair: pair[0])
        out.oldest_urgent = UrgentBead(id=str(row["id"]).removeprefix(prefix), priority=int(row["priority"]), title=str(row.get("title") or ""),
                                       age_days=round((now - created) / DAY, 1))
    out.repos = sorted(per_repo.values(), key=lambda r: r.repo)
    for back in range(BUG_DAYS - 1, -1, -1):
        end = min(today - back * DAY + DAY, now)
        start, counts = today - back * DAY, [0, 0, 0, 0]
        for created, closed, priority in bugs:
            if created <= end and (closed is None or closed > end):
                counts[priority] += 1
        opened = sum(start <= created < end for created, _, _ in bugs)
        shut = sum(closed is not None and start <= closed < end for _, closed, _ in bugs)
        out.bug_history.append(BugDay(date=day_of(end - 1), P0=counts[0], P1=counts[1], P2=counts[2], P3=counts[3], opened=opened, closed=shut))
    return out, per_day


def unread(part: BeadActivity) -> BeadActivity:
    """PART of a tracker that could not be read: `read` false and no bug counts, so a reader that ignores `read` (heinzel-sm
    0.4.5 and older) says "not counted" instead of a row of zeros."""
    kinds = {kind: n for kind, n in part.open_by_kind.items() if kind != "bug"}
    return part.model_copy(update={"read": False, "open_bugs_by_priority": {}, "bugs_by_status": {}, "open_by_kind": kinds})


def trend(now: float, merged: dict[str, int], closed: dict[str, int]) -> list[TrendDay]:
    return [TrendDay(date=day, merged=merged.get(day, 0), beads_closed=closed.get(day, 0)) for day in days(now)]


# ----------------------------------------------------------------------------- the cache
def cached(path: Path, seconds: float, now: float, read: Callable[[], Activity]) -> Activity:
    """The answer in PATH when it is younger than SECONDS and complete, else READ() (kept in PATH when complete)."""
    try:
        data = json.loads(path.read_text())
        # an answer of an sm before contract 2 has no `beads.contract`: its new fields would read as zeros, so it is read again
        if seconds > 0 and now - float(data.get("at", 0)) < seconds and "contract" in data["activity"].get("beads", {}):
            return Activity.model_validate(data["activity"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    found = read()
    if seconds > 0 and not found.unknown:
        _write(path, {"at": now, "activity": found.model_dump(mode="json")})
    return found


def _write(path: Path, data: Any) -> None:
    """DATA as JSON in PATH, whole or not at all; a cache that cannot be written is only slower."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f"{path.name}.{time.time_ns()}.partial")
        partial.write_text(json.dumps(data))
        partial.replace(path)
    except OSError:
        pass
