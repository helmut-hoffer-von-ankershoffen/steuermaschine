"""One look when the last check ends.

The loop sleeps up to its interval between two ticks. A queued PR whose last check ended just after a tick waited for the
next one (1476, 23 Dec 2026: 54 of its 123 seconds from the last check to the merge). So while the loop waits and a queued
PR waits for nothing but its checks, one query every LOOK_SECONDS asks GitHub for the state of all of them; when one has left
PENDING, the loop starts its tick, which judges everything itself as always. Without such a PR nothing is asked.

A state wakes the loop once per head: checks that end red, or that the tick does not accept, do not keep it running.
"""

from __future__ import annotations

from typing import Any

from . import hzlib

LOOK_SECONDS = 15.0
MOST = 20  # heads in one query
WAITING = "not armed: checks not settled"
OPEN = ("PENDING", "EXPECTED")
QUERY = "{}: repository(owner: \"{}\", name: \"{}\") {{ pullRequest(number: {}) {{ headRefOid commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{ state }} }} }} }} }} }}"


def waiting(items: Any) -> list[tuple[str, int]]:
    """(repository, PR number) of every queued row that waits for its checks alone."""
    rows = [row for row in items or [] if isinstance(row, dict) and row.get("status") == "queued" and row.get("detail") == WAITING]
    return [(str(row["repo"]), int(row["pr"])) for row in rows if str(row.get("pr")).isdigit() and str(row.get("repo")).count("/") == 1][:MOST]


def states(rows: list[tuple[str, int]]) -> dict[tuple[str, str], str]:
    """{(repository#number, head): state of its checks}, of those GitHub answers for."""
    asked = " ".join(QUERY.format(f"p{n}", *repo.split("/"), number) for n, (repo, number) in enumerate(rows))
    data = hzlib.ghj("api", "graphql", "-f", f"query=query {{ {asked} }}", default=None)
    found = data.get("data") if isinstance(data, dict) else None
    out = {}
    for n, (repo, number) in enumerate(rows):
        try:
            pull = found[f"p{n}"]["pullRequest"]  # type: ignore[index]
            out[f"{repo}#{number}", str(pull["headRefOid"])] = str(pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"])
        except (KeyError, TypeError, IndexError):
            continue  # no answer is no news: the next tick asks everything again
    return out


class Look:
    """The looks of one loop; it remembers what it woke for."""

    def __init__(self) -> None:
        self.woken: set[tuple[str, str, str]] = set()

    def ended(self, rows: list[tuple[str, int]]) -> str:
        """The first PR of ROWS whose checks have left PENDING since the last tick judged it, '' for none."""
        for (key, head), state in (states(rows) if rows else {}).items():
            if state not in OPEN and (key, head, state) not in self.woken:
                self.woken = {seen for seen in self.woken if seen[0] != key} | {(key, head, state)}
                return key
        return ""
