"""One alarm `queue-red:KEY` for a queued PR with a failed check: every failed job and its first failing tests.

Raised once every check of the head has completed (job logs are readable then), so the whole round is named at once;
read from GitHub whatever holds the arm (a red main, a freeze). It stays while the PR is queued or `needs work` for its
checks, also after a new push, until the checks are green or the PR is not open. A new set of failures is a new alarm,
so an acknowledgement does not carry over. Nothing is decided here: no rerun, no queue status.

`q` is the queue module (state, log, edge).
"""

from __future__ import annotations

import re
from typing import Any

from . import core_facts, hzlib, setup_failure, unacquired

RED = ("FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "ERROR")
GREEN = ("SUCCESS", "SKIPPED", "NEUTRAL")
JOB = re.compile(r"/actions/runs/\d+/job/(\d+)")
SHOWN = 2  # failing tests named per job
PART = "Coverage tests"  # the jobs the Coverage and Coverage floor jobs repeat


def _result(check: dict[str, Any]) -> str:
    """The conclusion of a completed check or status, '' while it runs."""
    if "status" in check:
        return str(check.get("conclusion") or "") if check.get("status") == "COMPLETED" else ""
    state = str(check.get("state") or "")
    return "" if state in ("PENDING", "EXPECTED") else state


def _job(q: Any, repo: str, check: dict[str, Any]) -> tuple[str, list[str], bool, bool]:
    """(name, failing tests, whether the evidence is final, whether the job only repeats the Coverage tests parts)."""
    name = str(check.get("name") or check.get("context") or "?")
    match = JOB.search(str(check.get("detailsUrl") or ""))
    if not match:
        return name, [], True, False
    code, log = hzlib.gh("api", "--allow-escape-sequences", f"repos/{repo}/actions/jobs/{match.group(1)}/logs")
    if code != 0:
        return name, [], False, False
    tests = list(dict.fromkeys(q.FAILED_TEST.findall("\n".join(setup_failure.lines_of(log)))))
    return name, tests, True, setup_failure.derived(log)


def _shown(tests: list[str]) -> str:
    return ", ".join(tests[:SHOWN]) + (f" +{len(tests) - SHOWN} more" if len(tests) > SHOWN else "")


def _texts(reads: list[tuple[str, list[str], bool, bool]]) -> list[tuple[str, bool]]:
    """`name [tests]` and whether the evidence is final, per job. A job that only repeats the Coverage tests parts (Coverage,
    Coverage floor) names the failed part and its first tests instead of reading as a job without a failing test."""
    parts = [(name, tests) for name, tests, _, derived in reads if name.startswith(PART) and tests and not derived]
    out = []
    for name, tests, final, derived in reads:
        if not final:
            out.append((f"{name} [log not readable]", False))
        elif derived and parts:
            out.append((f"{name} [repeats {parts[0][0]}: {_shown(parts[0][1])}" + (f"; {len(parts) - 1} more part(s) failed" if len(parts) > 1 else "") + "]", True))
        elif derived:
            out.append((f"{name} [repeats the Coverage tests parts]", True))
        else:
            out.append((f"{name} [{_shown(tests) if tests else 'no failing test in the log'}]", True))
    return out


def _clear(q: Any, item: dict[str, Any]) -> None:
    q.edge.clear_alarm(f"queue-red:{item['key']}")
    if item.get("red_checks"):
        q.update(item["key"], red_checks=None)


def one(q: Any, item: dict[str, Any]) -> None:
    repo = item["repo"]
    view = hzlib.ghj("pr", "view", item["pr"], "-R", repo, "--json", "state,headRefOid,statusCheckRollup", default=None)
    if not isinstance(view, dict) or not view.get("state"):
        return  # unreadable: what is recorded stays
    if view["state"] != "OPEN":
        _clear(q, item)
        return
    advisory = hzlib.advisory_checks(repo)
    rollup = [c for c in hzlib.latest_checks(view.get("statusCheckRollup") or []) if not hzlib.non_blocking(c.get("name"), advisory)]
    results = [_result(check) for check in rollup]
    if not rollup or not all(results):
        return  # running: an alarm of the earlier round stays
    bad = [check for check, result in zip(rollup, results, strict=True) if result in RED]
    if not bad:
        if all(result in GREEN for result in results):
            _clear(q, item)
        return
    if item.get("status") == "queued" and unacquired.holds(q, item, bad):
        return  # an infrastructure rerun is under way
    aggregate = core_facts.aggregate()
    named = [check for check in bad if check.get("name") != aggregate] or bad
    head = str(view.get("headRefOid") or "")
    signature = " ".join([head, *sorted(str(c.get("detailsUrl") or c.get("name") or c.get("context")) for c in named)])
    stored = item.get("red_checks") or {}
    if stored.get("signature") == signature and stored.get("final"):
        text = stored["text"]
    else:
        jobs = _texts([_job(q, repo, check) for check in sorted(named, key=lambda c: str(c.get("name") or c.get("context")))])
        shown = f"#{item['pr']}" if repo == hzlib.CORE else item["key"]
        why = f"sm why {item['pr']}" if repo == hzlib.CORE else "sm queue why"
        text = f"RED {shown} at {head[:8]}, {len(jobs)} failed: {'; '.join(job for job, _ in jobs)}; {why}"
        if stored.get("signature") != signature:
            q.edge.clear_alarm(f"queue-red:{item['key']}")  # new failures: an earlier acknowledgement does not cover them
        q.update(item["key"], red_checks={"signature": signature, "text": text, "final": all(final for _, final in jobs)})
        q.log(f"{item['key']}: {text}")
    q.edge.raise_alarm(f"queue-red:{item['key']}", "ALERT", text)


def tick(q: Any) -> None:
    """Every PR that is queued, needs work for its checks, or has this alarm. A failure of one never stops the others."""
    for item in q.load()["items"]:
        checks = item.get("status") == "needs work" and str(item.get("detail") or "").startswith("checks ")
        if item.get("status") != "queued" and not checks and not item.get("red_checks"):
            continue
        try:
            one(q, item)
        except Exception as error:  # noqa: BLE001 - one unreadable PR must not stop the others
            q.log(f"{item['key']}: red-check alarm failed: {error!r}")
