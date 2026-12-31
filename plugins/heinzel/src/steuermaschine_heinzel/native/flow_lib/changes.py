"""One change and its way: the lines of the record, the issues and the queue put together (`collect`).

A change is known by its issue, else by its pull request, else by the branch an agent works on. Its trail has one entry per station it reached, with the time
sm knows it there; a step nobody noted is left out, never filled with a guess."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import names, record
from .catch_up import epoch
from .holds import RELEASE

Line = Mapping[str, Any]
ORDER = {name: index for index, name in enumerate(record.STATIONS)}
TRUNKS = ("main", "master")  # an agent there works on no change of its own
BRIEF = 60.0  # passed through a station faster than this: no stop there
OPEN_NOTE_SECONDS = 60.0  # the local ship note can follow GitHub's opening timestamp by a few seconds
KINDS = {"bug": "bug", "feature": "feature"}
REPOS = {"plugin": "plugins", "sm": "sm", "apple": "apple", "management": "management", "core": "core"}  # the label of an issue: the word here
MERGED_LABEL = re.compile(r"^merged-(\d+)$")
MERGED_NOTE = re.compile(r"\bmerged_in: PR #(\d+) sha=([0-9a-f]{7,40})")
TITLES = {"feat": "feature", "fix": "bug"}  # what a pull request without an issue says it is
CHORES = {"chore", "ci", "test", "docs", "refactor", "perf", "build", "style", "revert"}
SUBJECT = re.compile(r"^([a-z]+)(?:\([^)]*\))?!?:\s*(\S.*)$")


@dataclass(frozen=True)
class PullStep:
    at: float
    step: str
    pr: tuple[str, int]
    inferred: bool = False


@dataclass
class PullDetails:
    repository: str = ""  # the full identity of the named PR, never its display alias
    identified_opening: tuple[str, float] | None = None
    branch: str = ""
    sha: str = ""
    says: str = ""
    last: bool = False


@dataclass
class Change:
    key: str
    title: str = ""
    kind: str | None = None
    priority: int | None = None
    repo: str = ""
    bead: str = ""
    branch: str = ""
    pr: int | None = None
    sha: str = ""
    version: str = ""
    asked_by: str | None = None
    asked: float | None = None
    closed: float | None = None  # its issue is closed
    ended: float | None = None  # when its pull request ended without a merge
    active: bool = False  # its issue is in work
    put_off: bool = False  # its issue is deferred
    last: bool = False  # no release will ever hold it: main is its end
    release: bool = False  # it only writes the number of a version, which is shown itself
    pr_repository: str = ""  # the full identity of the named PR, never its display alias
    says: str = ""  # the first sentence of the description of its pull request
    prs: set[tuple[str, int]] = field(default_factory=set)
    events: list[tuple[float, str]] = field(default_factory=list)
    pull_steps: list[PullStep] = field(default_factory=list)
    inferred_ends: set[float] = field(default_factory=set)
    closed_stops: set[float] = field(default_factory=set)
    trail: list[tuple[str, float]] = field(default_factory=list)

    @property
    def station(self) -> str:
        return self.trail[-1][0]

    @property
    def since(self) -> float:
        return self.trail[-1][1]

    def reached(self, station: str) -> float | None:
        """When it came to STATION first."""
        return next((at for name, at in self.trail if name == station), None)


@dataclass
class Version:
    """A release candidate of the core, or a release."""

    version: str
    repo: str
    began: float
    plugin: str = ""
    tagged: float = 0.0
    holds: list[tuple[str, int]] | None = None
    steps: dict[str, float] = field(default_factory=dict)

    @property
    def candidate(self) -> bool:
        return "rc" in self.version

    @property
    def rejected(self) -> bool:
        """A failed one can still be published or accepted later: the last word counts."""
        return "rejected" in self.steps and self.steps["rejected"] > max(self.steps.get("accepted", 0), self.steps.get("published", 0))

    def state(self) -> tuple[str, float]:
        if self.rejected:
            return "rejected", self.steps["rejected"]
        for step in ("accepted", "published"):
            if step in self.steps:
                return step, self.steps[step]
        return "building", self.began


def versions(lines: Iterable[Line]) -> list[Version]:
    """Every version of the record, the oldest cut first."""
    found: dict[tuple[str, str, str], Version] = {}
    for row in lines:
        if row["step"] not in record.VERSION_STEPS or not row.get("version"):
            continue
        key = (str(row.get("repo")), str(row.get("plugin") or ""), str(row["version"]))
        at = float(row["at"])
        version = found.setdefault(key, Version(key[2], key[0], at, key[1]))
        version.began = min(version.began, at)
        if row["step"] == "cut":
            version.tagged = float(row.get("tagged") or at)
        else:
            version.steps[row["step"]] = at
        if isinstance(row.get("holds"), list):
            version.holds = [(key[0], int(n)) for n in row["holds"]]
    ordered = sorted(found.values(), key=lambda v: v.began)
    for index, version in enumerate(ordered):  # what a rejected candidate held is in the next one as well
        before = next((v for v in reversed(ordered[:index]) if v.candidate and v.repo == version.repo), None)
        if version.candidate and before is not None and before.rejected and version.holds is not None:
            version.holds = list(dict.fromkeys([*(before.holds or []), *version.holds]))
    return ordered


class Collection:
    """The changes, found by issue or by pull request."""

    def __init__(self, beads: Iterable[Mapping[str, Any]], lines: Sequence[Line]) -> None:
        self.by_bead: dict[str, Change] = {}
        self.by_pr: dict[tuple[str, int], Change] = {}
        self.members: dict[tuple[str, int], list[int]] = {}  # a combined pull request: those it stands for
        self.links: dict[tuple[str, int], str] = {}
        self.branches: dict[str, Change] = {}
        self.folders: dict[str, Change] = {}  # the worktree an issue names
        self.worked: dict[str, float] = {}  # a branch: when an agent was first seen on it
        self.merged: set[tuple[str, int]] = set()
        self.closed_prs: set[tuple[str, int]] = set()
        self.details: dict[tuple[str, int], PullDetails] = {}
        beads = list(beads)
        for row in beads:
            self.issue(row)
        for row in lines:
            if row["step"] == "agent" and row.get("branch") not in (None, *TRUNKS):
                self.worked.setdefault(str(row["branch"]), float(row["at"]))
        self.link(beads, lines)

    def issue(self, row: Mapping[str, Any]) -> None:
        bead = record.short(str(row.get("id") or ""))
        labels = {str(x) for x in row.get("labels") or []}
        found = row.get("metadata")
        meta: Mapping[str, Any] = found if isinstance(found, dict) else {}
        kind = str(row.get("issue_type") or "")
        repos = [REPOS[name] for name in REPOS if name in labels]
        priority = row.get("priority")
        change = Change(f"b:{bead}", str(row.get("title") or ""), KINDS.get(kind) or next((KINDS[x] for x in KINDS if x in labels), "chore" if kind else None),
                        priority if type(priority) is int and 0 <= priority <= 4 else None, repos[0] if len(repos) == 1 else "", bead)
        via, by = str(meta.get("via") or ""), str(meta.get("by") or "")
        change.asked_by = "owner" if via == "owner" or by == "human" else "agent" if via or by else None
        change.asked, change.closed = epoch(row.get("created_at")), epoch(row.get("closed_at")) if row.get("status") == "closed" else None
        change.active, change.put_off = row.get("status") == "in_progress", row.get("status") == "deferred"
        if tree := str(meta.get("worktree") or "").partition(":")[2]:
            self.folders[tree] = change
        if started := epoch(row.get("started_at")):
            change.events.append((started, "building"))
        self.by_bead[bead] = change

    def link(self, beads: Sequence[Mapping[str, Any]], lines: Sequence[Line]) -> None:
        """Which issue a pull request belongs to: what the lines say, then the stamps of a merge on the issue."""
        branches = {str(row["branch"]): str(row["bead"]) for row in lines if row.get("branch") and row["branch"] not in TRUNKS and row.get("bead") in self.by_bead}
        for row in lines:
            if row.get("pr") and (bead := row["bead"] if row.get("bead") in self.by_bead else branches.get(str(row.get("branch")))):
                self.links[str(row.get("repo")), int(row["pr"])] = str(bead)
        shas = {str(row["sha"])[:7]: (str(row.get("repo")), int(row["pr"])) for row in lines if row["step"] == "main" and row.get("sha") and row.get("pr")}
        live = {(str(row.get("repo")), int(row["pr"])) for row in lines if row.get("pr") and row.get("from") != "backfill"}
        for issue in beads:
            bead = record.short(str(issue.get("id") or ""))
            named = [("core", int(found[1])) for label in issue.get("labels") or [] if (found := MERGED_LABEL.match(str(label)))]
            named += [pr for found in MERGED_NOTE.finditer(str(issue.get("notes") or "")) if (pr := shas.get(found[2][:7])) is not None]
            for pr in named:
                if pr not in live:  # a change keeps its name: what was seen without its issue stays the pull request it was
                    self.links.setdefault(pr, bead)

    def of(self, repo: str, pr: int) -> Change:
        """The change of a pull request; a new one when nobody knows its issue."""
        found = self.by_pr.get((repo, pr)) or self.by_bead.get(self.links.get((repo, pr), ""))
        if found is None:
            found = Change(f"p:{repo}#{pr}")
        self.by_pr[repo, pr] = found
        found.prs.add((repo, pr))
        return found

    def take(self, row: Line) -> None:
        """One line of the record."""
        at, step, repo = float(row["at"]), str(row["step"]), str(row.get("repo") or "")
        if row.get("pr"):
            pr = int(row["pr"])
            if row.get("members"):
                self.members[repo, pr] = [int(n) for n in row["members"]]
            titles: Mapping[str, Any] = row.get("titles") or {}
            for number in self.members.get((repo, pr), []) if step == "main" else []:
                self._pull(self.of(repo, number), {**row, "title": titles.get(str(number)), "pr": number}, at, step, repo)
            self._pull(self.of(repo, pr), row, at, step, repo)
        elif (change := self.by_bead.get(str(row.get("bead") or ""))) is not None and step in ("building", "review"):
            change.events.append((at, step))
            self._branch(change, row)

    def _pull(self, change: Change, row: Line, at: float, step: str, repo: str) -> None:
        pr = (repo, int(row["pr"]))
        if step == "closed":  # without a merge: its issue, if it has one, is where it was before
            self.closed_prs.add(pr)
            change.pull_steps.append(PullStep(at, step, pr, row.get("from") == "backfill"))
            if change.pr is None or (change.repo, change.pr) == pr:
                change.ended = at
            return
        if step not in ORDER:
            return
        was_closed = pr in self.closed_prs
        self.closed_prs.discard(pr)
        details = self.details.setdefault(pr, PullDetails())
        sha = str(row.get("sha") or "")
        again = step == "review" and not was_closed and sha != "" and sha == details.sha and any(
            old.pr == pr and old.step in ("checks", "queue") for old in change.pull_steps
        )  # shipped twice: no move
        if not again and (step != "main" or pr not in self.merged):  # a pull request merges once: git and the queue both say so, the first one counts
            self._step(change, pr, at, step)
        if step == "main":
            self.merged.add(pr)
            details.last = row.get("last") is True or details.last
        if sha and not (details.sha.startswith(sha) and len(sha) < len(details.sha)):
            details.sha = sha
        details.says = str(row.get("says") or details.says)
        change.repo, change.pr, change.ended = *pr, None
        change.branch, change.sha, change.says, change.last = details.branch, details.sha, details.says, details.last
        change.release = change.release or RELEASE.match(str(row.get("title"))) is not None
        if title := str(row.get("title") or ""):
            full = str(row.get("pr_repository") or "").lower()
            opening = details.identified_opening
            duplicate_ship_note = (
                not full and step == "review" and row.get("branch") and sha and opening is not None
                and title == opening[0] and 0 <= at - opening[1] <= OPEN_NOTE_SECONDS
            )
            if not duplicate_ship_note:
                details.repository = full if "/" in full and names.word(full) == repo else ""
                details.identified_opening = (title, at) if details.repository and step == "review" else None
            if not change.bead:
                self._title(change, title)
        change.pr_repository = details.repository
        self._branch(change, row)
        details.branch = change.branch

    @staticmethod
    def _step(change: Change, pr: tuple[str, int], at: float, step: str) -> None:
        change.events.append((at, step))
        change.pull_steps.append(PullStep(at, step, pr))

    def _title(self, change: Change, text: str) -> None:
        change.title = text
        if (found := SUBJECT.match(text)) is not None:
            change.kind = TITLES.get(found[1]) or ("chore" if found[1] in CHORES else None)
            change.title = found[2]

    def _branch(self, change: Change, row: Line) -> None:
        branch = str(row.get("branch") or "")
        if branch and branch not in TRUNKS:
            change.branch, self.branches[branch] = branch, change
            if (began := self.worked.pop(branch, None)) is not None:
                change.events.append((began, "building"))

    def at_work(self, agent: Mapping[str, Any]) -> Change | None:
        """The change an agent makes on a branch that no issue and no pull request names yet; None on main."""
        branch = str(agent.get("branch") or "")
        if branch in ("", *TRUNKS):
            return None
        kind, _, name = branch.rpartition("/")
        change = Change(f"w:{branch}", repo=str(agent.get("repo") or ""), branch=branch)
        self._title(change, str(agent.get("subject") or "") or f"{name[:1].upper()}{name[1:].replace('-', ' ').replace('_', ' ')}")
        change.kind = TITLES.get(kind) or ("chore" if kind in CHORES else change.kind)
        change.events.append((self.worked.pop(branch, float(agent["since"])), "building"))
        self.branches[branch] = change
        return change

    def ship(self, version: Version) -> None:
        """What a version holds is in it, from its cut on; a rejected candidate gives it back to main."""
        for pr in version.holds or []:
            change = self.of(*pr)
            if version.candidate:  # the request for a cut can be older than the last merge it took in
                merged = [step.at for step in change.pull_steps if step.pr == pr and step.step == "main" and step.at <= version.tagged]
                self._step(change, pr, max([version.began, *merged]), "candidate")
                if version.rejected:
                    self._step(change, pr, version.steps["rejected"], "main")
                    continue
            elif "promoted" in version.steps:
                self._step(change, pr, version.steps["promoted"], "released")
            else:
                continue
            change.version = version.version

    def all(self) -> list[Change]:
        return list({id(c): c for c in [*self.by_bead.values(), *self.by_pr.values()]}.values())


def after_closures(change: Change) -> list[tuple[float, str]]:
    """At a close, return to the last surviving sibling's station, or to the issue itself."""
    steps = sorted(change.pull_steps, key=lambda step: (step.at, ORDER.get(step.step, len(ORDER))))
    latest: dict[tuple[str, int], PullStep] = {}
    current: tuple[str, int] | None = None
    resumed: list[tuple[float, str]] = []
    change.inferred_ends.clear()
    change.closed_stops.clear()
    for step in steps:
        if step.step != "closed":
            latest[step.pr] = step
            current = step.pr
            continue
        prior = latest.get(step.pr)
        if prior is None or ORDER[prior.step] >= ORDER["main"]:
            continue
        del latest[step.pr]
        if current != step.pr:
            continue
        if step.inferred:
            change.inferred_ends.add(step.at)
        survivor = max(latest.values(), key=lambda event: (event.at, ORDER[event.step]), default=None)
        current = survivor.pr if survivor is not None else None
        if survivor is not None:
            resumed.append((step.at, survivor.step))
        elif change.bead:
            resumed.append((step.at, "building" if change.active else "asked"))
        else:
            change.closed_stops.add(step.at)
    return resumed


def way(change: Change) -> list[tuple[str, float]]:
    """The trail out of the events: the first time at each stop, no stop that lasted less than a minute, nothing of before the merge after it."""
    given_up = bool(change.bead) and not change.active and change.closed is None and not change.prs  # begun once, now back among the asked
    resumed = after_closures(change) if any(step.step == "closed" for step in change.pull_steps) else []
    events = sorted((e for e in [*change.events, *resumed] if not (given_up and e[1] == "building")), key=lambda e: (e[0], ORDER[e[1]]))
    if change.asked is not None and (not events or change.asked <= events[0][0]):  # an issue written down after the work began was never waiting
        events.insert(0, (change.asked, "asked"))
    trail: list[tuple[str, float]] = []
    for at, station in events:
        if trail and not any(trail[-1][1] <= closed < at for closed in change.closed_stops):
            last, arrived = trail[-1]
            if (last == station and at not in change.inferred_ends) or (ORDER[last] >= ORDER["main"] and ORDER[station] < ORDER["main"] and at - arrived < BRIEF * 60):
                continue
            if at - arrived < BRIEF and ORDER[station] > ORDER[last] and last != "main":
                trail.pop()
                if trail and trail[-1][0] == station:
                    continue
        trail.append((station, at))
    return trail
