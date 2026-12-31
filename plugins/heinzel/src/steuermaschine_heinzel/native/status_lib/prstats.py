"""Pull request statistics over every configured repository (`sm status --stats`): the open pull requests by age, CI,
merge state, queue and the first reason they do not merge, and the throughput of the last 24 hours and 7 days.

Read-only and lock-free. GitHub is read with one GraphQL document of three aliased searches (open, merged, closed
without merge) per page; the queue's state file is read as it is, never under the queue lock. The reason per pull
request is `why.verdict`, the one `sm why PR` prints, fed from the same batch answer instead of per-PR calls."""

from __future__ import annotations

import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from steuermaschine.github.author import is_bot
from steuermaschine.localtime import duration
from steuermaschine.models import Model

from .. import why
from ..why_lib import threads as review_threads
from . import prtable

AGES = ("<1d", "1-2d", "2-7d", ">7d")
CI_STATES = ("green", "red", "pending", "none")
MERGE_STATES = ("mergeable", "behind", "conflicting", "unknown")
PAGE = 25  # a page of 100 PRs with their checks times out at GitHub (HTTP 504)
MAX_PAGES = 40  # GitHub's search stops at 1000 results
TIMEOUT = 30
WEEK = 7 * 86400
DAY = 86400

CONTEXTS = """commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: 100) { nodes {
      __typename ... on CheckRun { name status conclusion } ... on StatusContext { context state } } } } } } }"""
FIELDS = {
    "open": f"""number title isDraft createdAt mergeable mergeStateStatus repository {{ nameWithOwner }} author {{ login __typename }}
    reviewThreads(first: 50) {{ nodes {{ isResolved isOutdated path line }} }} {CONTEXTS}""",
    "merged": f"number createdAt mergedAt repository {{ nameWithOwner }} {CONTEXTS}",
    "closed": "number closedAt repository { nameWithOwner }",
}


def query(kind: str) -> str:
    return (f"query($q: String!, $after: String) {{ search(query: $q, type: ISSUE, first: {PAGE}, after: $after) {{ pageInfo {{ hasNextPage endCursor }} "
            f"nodes {{ ... on PullRequest {{ {FIELDS[kind]} }} }} }} }}")


class OpenPr(Model):
    repo: str
    number: int
    title: str = ""
    author: str = ""
    bot: bool = False
    dependabot: bool = False
    draft: bool = False
    created: str = ""
    age: str = ""  # <1d | 1-2d | 2-7d | >7d
    open_for: str = ""  # a duration
    ci: str = "none"  # green | red | pending | none
    merge: str = "unknown"  # mergeable | behind | conflicting | unknown
    merge_state: str = ""  # GitHub's mergeStateStatus
    queue: str = ""  # the queue entry's status (queued, needs work ...), "" when not in the queue
    why: str = ""  # the first reason it does not merge, as `sm why PR` says it


class RepoStats(Model):
    repo: str
    open: int = 0
    drafts: int = 0
    bots: int = 0
    dependabot: int = 0
    ages: dict[str, int] = {}
    ci: dict[str, int] = {}
    merge: dict[str, int] = {}
    queued: int = 0
    merged_24h: int = 0
    merged_7d: int = 0
    closed_24h: int = 0
    closed_7d: int = 0

    def cells(self) -> list[str]:
        return [self.repo, *(str(v) for v in (self.open, self.drafts, self.bots, *(self.ages.get(a, 0) for a in AGES),
                                              *(self.ci.get(c, 0) for c in CI_STATES), *(self.merge.get(m, 0) for m in MERGE_STATES[:3]),
                                              self.queued, self.merged_24h, self.merged_7d, self.closed_7d))]


HEAD = ["REPO", "OPEN", "DRAFT", "BOT", *AGES, "GREEN", "RED", "PEND", "NOCI", "OK", "BEHIND", "CONFL", "QUEUED", "MRG24h", "MRG7d", "CLS7d"]


class PrStats(Model):
    """Open pull requests and throughput over the configured repositories."""

    open: int | None = None  # None: the open search failed
    drafts: int = 0
    bots: int = 0
    dependabot: int = 0
    repos: list[RepoStats] = []
    prs: list[OpenPr] = []
    reasons: dict[str, int] = {}  # the reason class of each open pull request that is not a draft -> count
    merged_24h: int = 0
    merged_7d: int = 0
    closed_24h: int = 0
    closed_7d: int = 0
    median_merge_seconds_7d: float | None = None
    merged_red_7d: int = 0  # merges of the last 7 days whose head CI is red
    ci_red_rate_7d: float | None = None
    unknown: list[str] = []

    def render(self) -> list[str]:
        if self.open is None:
            return ["open PRs: unknown (GitHub did not answer the search)", *(f"UNKNOWN  {u}" for u in self.unknown)]
        out = [f"open PRs: {self.open}" + (f" ({self.drafts} draft, {self.bots} bot, {self.dependabot} dependabot)" if self.open else "")]
        cells = [HEAD, *[r.cells() for r in self.repos]]
        widths = [max(len(c[i]) for c in cells) for i in range(len(HEAD))]
        out += ["  ".join(v.rjust(widths[i]) if i else v.ljust(widths[i]) for i, v in enumerate(c)).rstrip() for c in cells]
        median = duration(self.median_merge_seconds_7d) if self.median_merge_seconds_7d is not None else "-"
        rate = f"{self.merged_red_7d} of {self.merged_7d} ({self.ci_red_rate_7d:.0%})" if self.ci_red_rate_7d is not None else "-"
        out.append(f"THROUGHPUT  24h: {self.merged_24h} merged, {self.closed_24h} closed unmerged   7d: {self.merged_7d} merged, "
                   f"{self.closed_7d} closed unmerged   median open->merge 7d: {median}   merged with red CI 7d: {rate}")
        if self.reasons:
            out.append("WHY  " + "; ".join(f"{n} {r}" for r, n in sorted(self.reasons.items(), key=lambda kv: (-kv[1], kv[0]))))
        width = max((len(f"{p.repo} #{p.number}") for p in self.prs), default=0)
        for p in self.prs:
            marks = " ".join(filter(None, ["draft" if p.draft else "", "bot" if p.bot else "", p.queue]))
            out.append(f"  {f'{p.repo} #{p.number}':<{width}}  {p.open_for:>8}  ci {p.ci:<7}  {p.merge:<11}  {marks + '  ' if marks else ''}{clip(p.why)}")
        return out + [f"UNKNOWN  {u}" for u in self.unknown]


def clip(text: str, width: int = 110) -> str:
    return text if len(text) <= width else text[:width - 3] + "..."


def full_name(owner: str, repo: str) -> str:
    return repo if "/" in repo else f"{owner}/{repo}"


def epoch(text: str) -> float | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() if text else None
    except ValueError:
        return None


def searches(full: list[str], now: float) -> dict[str, str]:
    repos = " ".join(f"repo:{r}" for r in full)
    since = datetime.fromtimestamp(now - WEEK).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    since = f"{since[:-2]}:{since[-2:]}"  # the search wants +01:00
    return {"open": f"is:pr is:open {repos}", "merged": f"is:pr is:merged merged:>={since} {repos}", "closed": f"is:pr is:closed is:unmerged closed:>={since} {repos}"}


def fetch_kind(gh: Any, kind: str, text: str, doc: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """Every node of one search, page by page (with the GraphQL document DOC, else the kind's own); (nodes, why the read stopped)."""
    got: list[dict[str, Any]] = []
    cursor = ""
    for _ in range(MAX_PAGES):
        argv = ["api", "graphql", "-f", f"query={doc or query(kind)}", "-f", f"q={text}", *(["-f", f"after={cursor}"] if cursor else [])]
        data, why_not = gh.try_json(argv, timeout=TIMEOUT, retry=False)
        if why_not:
            return got, f"{kind} pull requests: {why_not}"
        try:
            found = data["data"]["search"]
            got += [n for n in found["nodes"] if isinstance(n, dict) and n.get("number")]
            if not found["pageInfo"]["hasNextPage"]:
                return got, ""
            cursor = str(found["pageInfo"]["endCursor"])
        except (KeyError, TypeError):
            return got, f"{kind} pull requests: no search results in the answer"
    return got, f"{kind} pull requests: more than {MAX_PAGES} pages; the counts are partial"


def fetch(gh: Any, full: list[str], now: float) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """The three searches (open, merged in 7d, closed unmerged in 7d), in parallel; (nodes per kind, what could not be read)."""
    terms = searches(full, now)
    with ThreadPoolExecutor(max_workers=len(terms)) as pool:
        done = dict(zip(terms, pool.map(lambda kind: fetch_kind(gh, kind, terms[kind]), terms), strict=True))
    return {kind: nodes for kind, (nodes, _) in done.items()}, [why_not for _, why_not in done.values() if why_not]


def age_bucket(seconds: float) -> str:
    return AGES[0] if seconds < DAY else AGES[1] if seconds < 2 * DAY else AGES[2] if seconds < WEEK else AGES[3]


def ci_state(node: dict[str, Any]) -> str:
    found = prtable.ci_of(prtable.contexts(node))
    return "green" if found == "ok" else "red" if found.startswith("FAIL") else "pending" if found.startswith("running") else "none"


def merge_class(node: dict[str, Any]) -> str:
    state, mergeable = str(node.get("mergeStateStatus") or ""), str(node.get("mergeable") or "")
    if mergeable == "CONFLICTING" or state == "DIRTY":
        return "conflicting"
    if state == "BEHIND":
        return "behind"
    return "mergeable" if mergeable == "MERGEABLE" else "unknown"


def check_states(node: dict[str, Any]) -> list[why.CheckState]:
    """The checks `prtable.ci_of` counts, as `why.verdict` takes them: green ones SUCCESS, the rest as they are."""
    own = [(n, o) for n, o in prtable.contexts(node) if n != "review" and not n.lower().startswith("focused ") and "sonar" not in n.lower()]
    return [why.CheckState(name=n, latest="SUCCESS" if o in prtable.GOOD else o) for n, o in own]


def queue_items(data: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """(repo lower, number) -> the entry `sm why PR` reads: the one that is not merged, else the first."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for item in data.get("items") or []:
        key = (str(item.get("repo") or "").lower(), str(item.get("pr") or ""))
        if key not in out or (out[key].get("status") == "merged" and item.get("status") != "merged"):
            out[key] = item
    return out


def reason_class(text: str) -> str:
    """`required check not green: Lint` -> `required check not green`: the reason without its particulars."""
    head = text.split(":", 1)[0].split(" (", 1)[0].strip()
    return head or "?"


def open_pr(node: dict[str, Any], now: float, item: dict[str, Any] | None, holds: tuple[bool, list[str]], main_ok: bool) -> OpenPr:
    repo = str((node.get("repository") or {}).get("nameWithOwner") or "")
    author = node.get("author") or {}
    login = str(author.get("login") or "?")
    created = str(node.get("createdAt") or "")
    seconds = max(0.0, now - (epoch(created) or now))
    state = str(node.get("mergeStateStatus") or "")
    threads = review_threads.parse({"data": {"repository": {"pullRequest": {"reviewThreads": node.get("reviewThreads") or {}}}}})
    frozen, release_holds = holds
    return OpenPr(repo=repo.split("/")[-1], number=int(node["number"]), title=str(node.get("title") or ""), author=login,
                  bot=is_bot(author) is True, dependabot="dependabot" in login.lower(),
                  draft=bool(node.get("isDraft")), created=created, age=age_bucket(seconds), open_for=duration(seconds), ci=ci_state(node),
                  merge=merge_class(node), merge_state=state, queue=str(item.get("status") or "") if item else "",
                  why=why.verdict(f"{repo} {node['number']}", "OPEN", state, check_states(node), item, frozen, release_holds, main_ok, threads))


def build(nodes: dict[str, list[dict[str, Any]]], names: list[str], now: float, queue: dict[str, Any], holds: tuple[bool, list[str]],
          main_ok: dict[str, bool], unknown: list[str]) -> PrStats:
    """The statistics out of the search answers. `names`: the repositories as OWNER/NAME, in the configured order;
    `main_ok`: per OWNER/NAME lower, whether main lets the queue merge (a repository missing from it: yes)."""
    items = queue_items(queue)
    prs = []
    for node in nodes.get("open") or []:
        full = str((node.get("repository") or {}).get("nameWithOwner") or "")
        prs.append(open_pr(node, now, items.get((full.lower(), str(node.get("number")))), holds, main_ok.get(full.lower(), True)))
    prs.sort(key=lambda p: (p.created, p.repo, p.number))
    repos = {n.split("/")[-1]: RepoStats(repo=n.split("/")[-1], ages=dict.fromkeys(AGES, 0), ci=dict.fromkeys(CI_STATES, 0), merge=dict.fromkeys(MERGE_STATES, 0))
             for n in names}
    for p in prs:
        r = repos.setdefault(p.repo, RepoStats(repo=p.repo, ages=dict.fromkeys(AGES, 0), ci=dict.fromkeys(CI_STATES, 0), merge=dict.fromkeys(MERGE_STATES, 0)))
        r.open, r.drafts, r.bots, r.dependabot, r.queued = r.open + 1, r.drafts + p.draft, r.bots + p.bot, r.dependabot + p.dependabot, r.queued + (p.queue == "queued")
        r.ages[p.age] += 1
        r.ci[p.ci] += 1
        r.merge[p.merge] += 1
    spans: list[float] = []
    red = 0
    for node in nodes.get("merged") or []:
        at, began = epoch(str(node.get("mergedAt") or "")), epoch(str(node.get("createdAt") or ""))
        done = repos.get(str((node.get("repository") or {}).get("nameWithOwner") or "").split("/")[-1])
        if at is None or done is None or at < now - WEEK:
            continue
        done.merged_7d += 1
        done.merged_24h += at >= now - DAY
        spans += [at - began] if began is not None else []
        red += ci_state(node) == "red"
    for node in nodes.get("closed") or []:
        at = epoch(str(node.get("closedAt") or ""))
        shut = repos.get(str((node.get("repository") or {}).get("nameWithOwner") or "").split("/")[-1])
        if at is None or shut is None or at < now - WEEK:
            continue
        shut.closed_7d += 1
        shut.closed_24h += at >= now - DAY
    reasons: dict[str, int] = {}
    for p in prs:
        if not p.draft:
            reasons[reason_class(p.why)] = reasons.get(reason_class(p.why), 0) + 1
    rows = list(repos.values())
    merged = sum(r.merged_7d for r in rows)
    read = not any(u.startswith("open ") and "partial" not in u for u in unknown)
    return PrStats(open=len(prs) if read else None, drafts=sum(p.draft for p in prs), bots=sum(p.bot for p in prs), dependabot=sum(p.dependabot for p in prs), repos=rows, prs=prs,
                   reasons=reasons, merged_24h=sum(r.merged_24h for r in rows), merged_7d=merged, closed_24h=sum(r.closed_24h for r in rows),
                   closed_7d=sum(r.closed_7d for r in rows), median_merge_seconds_7d=statistics.median(spans) if spans else None, merged_red_7d=red,
                   ci_red_rate_7d=red / merged if merged else None, unknown=unknown)

