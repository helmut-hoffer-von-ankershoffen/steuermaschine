"""Between two ticks: look at the one thing somebody waits for, and wake the loop when it has happened.

A PR that turned green just after a tick stood still until the next one (#1480, 23 Dec 2026: green at 03:58:39, the last tick
ended at 03:57:54, the next began at 04:02:54), and so did the build timer when main turned green. So while the loop
waits, `Look` asks every LOOK_SECONDS for exactly that:

- the aggregate check of the head of a queued PR that waits for nothing but its checks; once that has ended, for all
  checks of the head, because the queue waits for the others too (Docs of 1476 ended last);
- the aggregate check of main's newest commit, when the build timer waits for nothing but main, or a queued PR for a run of main:
  the push run that lets it merge beside the Mac lane (beside_lane), or the lane.

At most MOST heads, and nothing at all while nobody waits. Each question is a conditional one: GitHub counts no unchanged
answer. Each has one try of ANSWER_SECONDS, and none begins when the next tick is nearer than that: the
loop hears nothing else meanwhile. Any error ends the looking until the next tick, whose interval is as long as ever. The look decides nothing: it starts
the tick, which reads and judges everything anew. An event wakes the loop once, so what the tick does not accept (a red check,
a missing review) does not keep it running; and no head wakes it more than MOST_WAKES times, whatever its checks do.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from . import hzlib
from .release_watch import parse

LOOK_SECONDS = 20.0
ANSWER_SECONDS = 10.0
MOST = 3
MOST_WAKES = 4  # the aggregate and all checks, and both once more after a repeat
WAITING = "not armed: checks not settled"
FOR_MAIN = "has not completed; arming waits for it"  # auto_arm.main_hold: a run of main
SHA = re.compile(r"[0-9a-f]{40}")


class Failed(Exception):
    """GitHub did not answer as expected: no more looks before the next tick."""


@dataclass(frozen=True)
class Head:
    """What somebody waits for: the checks of REF in REPO, called LABEL in the log. AGGREGATE: the check that repeats every other
    one ("" in a repository without one)."""

    label: str
    repo: str
    ref: str  # a commit, or a branch
    aggregate: str
    each: bool = False  # wake for every run of the aggregate that ends, not only when all have: main has one per run


def waiting(items: Any, timer: Any, core: str, aggregate_of: Callable[[], str]) -> list[Head]:
    """The heads somebody waits for: main when the row TIMER of the build timer says so, then the queued PRs that wait for their
    checks alone, in the order of the queue. AGGREGATE_OF reads the name of the aggregate check, only when somebody waits."""
    rows = [row for row in items or [] if isinstance(row, dict) and row.get("status") == "queued" and row.get("detail") == WAITING]
    held = any(isinstance(row, dict) and row.get("status") == "queued" and FOR_MAIN in str(row.get("detail")) for row in items or [])
    timed = isinstance(timer, dict) and bool(timer.get("waits_main"))
    aggregate = aggregate_of() if timed or held or any(row.get("repo") == core for row in rows) else ""
    main = [Head("main", core, "main", aggregate, each=held)] if (timed or held) and aggregate else []
    heads = []
    for row in rows:
        sha = next((str(row[key]) for key in ("expected_head", "guarded_head", "reviewed_head") if SHA.fullmatch(str(row.get(key) or ""))), "")
        if sha and str(row.get("repo")).count("/") == 1:
            heads.append(Head(f"#{row.get('pr')}", str(row["repo"]), sha, aggregate if row["repo"] == core else ""))
    return [*main, *heads]


@dataclass
class Look:
    """The looks of one loop. It remembers GitHub's answers with their tags, and what it woke for."""

    answers: dict[str, tuple[str, list[dict[str, Any]], int]] = field(default_factory=dict)  # URL -> (tag, runs, how many there are)
    woken: set[tuple[str, str]] = field(default_factory=set)  # (commit, what had ended there)
    wakes: dict[tuple[str, str], int] = field(default_factory=dict)  # (repository, commit) -> how often it woke the loop

    def choose(self, heads: list[Head]) -> list[Head]:
        """At most MOST of HEADS, first those that have more to tell; none that has woken the loop MOST_WAKES times."""
        able = [head for head in heads if head.ref == "main" or self.wakes.get((head.repo, head.ref), 0) < MOST_WAKES]
        return sorted(able, key=lambda head: (head.ref, "all") in self.woken)[:MOST]

    def _runs(self, head: Head, choice: str) -> tuple[list[dict[str, Any]], int]:
        """(the newest check runs of HEAD that CHOICE takes, how many there are); GitHub sends them only when they changed."""
        url = f"repos/{head.repo}/commits/{head.ref}/check-runs?filter=latest&{choice}"
        known = self.answers.get(url)
        code, out = hzlib.look(url, "-i", *(["-H", f"If-None-Match: {known[0]}"] if known else []), seconds=ANSWER_SECONDS)
        status, tag, data = parse(code, out)
        if status == 304 and known:
            return known[1], known[2]
        runs, count = (data.get("check_runs"), data.get("total_count")) if status == 200 and isinstance(data, dict) else (None, None)
        if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs) or type(count) is not int:
            raise Failed(f"HTTP {status or '?'}")
        self.answers = {**(self.answers if len(self.answers) < 50 else {}), url: (tag, runs, count)}
        return runs, count

    def ended(self, heads: list[Head]) -> str:
        """What has happened at one of HEADS since the loop last woke for it; '' for nothing.

        Raises:
            Failed: GitHub did not answer as expected.
        """
        for head in heads:
            told = any(commit == head.ref and what.startswith(f"{head.aggregate}:") for commit, what in self.woken)
            if happened := self._all(head) if told or not head.aggregate else self._one(head):
                key = head.repo, head.ref
                self.wakes = {**(self.wakes if len(self.wakes) < 200 else {}), key: self.wakes.get(key, 0) + 1}
                return happened
        return ""

    def _one(self, head: Head) -> str:
        runs, count = self._runs(head, f"per_page=100&check_name={quote(head.aggregate)}")
        ended = [run for run in runs if run.get("status") == "completed"]
        if not ended or count != len(runs) or (len(ended) < len(runs) and not head.each):
            return ""
        for run in sorted(ended, key=lambda run: -int(run.get("id") or 0))[:None if head.each else 1]:
            event = str(run.get("head_sha") or head.ref), f"{head.aggregate}:{run.get('id')}"  # a repeat has an id of its own
            if event not in self.woken:
                self.woken = {row for row in self.woken if len(self.woken) < 200} | {event}
                verdict = str(run.get("conclusion"))
                return f"{head.aggregate} of {head.label} is {'green' if verdict == 'success' else f'red ({verdict})'}"
        return ""

    def _all(self, head: Head) -> str:
        """A head of Core has more checks than a page holds, so GitHub is asked for the unfinished ones: is there one?"""
        event = head.ref, "all"
        if any(self._runs(head, f"per_page=1&status={status}")[1] for status in ("in_progress", "queued")):
            self.woken.discard(event)  # what begins later ends later
            return ""
        if event in self.woken:
            return ""
        self.woken.add(event)
        return f"every check of {head.label} has ended"
