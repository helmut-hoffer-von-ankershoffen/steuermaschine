"""gh_budget: the shared GitHub rate-limit backoff and a per-process call counter by caller.

GitHub's primary core limit answers HTTP 403 with `X-RateLimit-Remaining: 0` and `X-RateLimit-Reset`. Once one sm reader
sees that, every sm reader of every process (the queue daemon and each `sm` command) waits until the reset time instead of
hammering: the reset time is kept in one small file. `gh api rate_limit` is free (it does not count), so a refusal that
carries no header asks it for the reset. The counter says which caller spends the budget (logged once per queue tick).
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

FLOOR, CAP = 60, 3600  # seconds: no reset known; never wait longer than one hourly window (a longer value is invalid)
LIMIT_FILE = Path.home() / ".cache" / "steuermaschine" / "gh-limit.json"
CALLS: Counter[str] = Counter()
RATE_WORDS = re.compile(r"rate limit|HTTP 429|abuse detection|secondary rate", re.IGNORECASE)
RESET = re.compile(r"x-ratelimit-reset:\s*(\d+)", re.IGNORECASE)
REMAINING = re.compile(r"x-ratelimit-remaining:\s*(\d+)", re.IGNORECASE)
RESOURCE = re.compile(r"x-ratelimit-resource:\s*(\w+)", re.IGNORECASE)
RETRY = re.compile(r"retry-after:\s*(\d+)", re.IGNORECASE)
SECONDARY = "secondary"  # a secondary (abuse) limit: short, by Retry-After, holds every resource
ALARM_KEY = "gh-rate-limit"


def _nothing(*_args: str) -> None:
    return None


alarm: Callable[..., None] = _nothing  # bound by hzlib: alarm(key, "ALERT", text)
clear_alarm: Callable[..., None] = _nothing


def is_rate_limit(text: str) -> bool:
    return bool(RATE_WORDS.search(text))


def resource_of(args: tuple[str, ...]) -> str:
    """The GitHub rate-limit resource a gh command spends: `gh pr/issue` and `api graphql` use GraphQL, the rest REST (core)."""
    return "graphql" if args[:1] in (("pr",), ("issue",)) or (args[:1] == ("api",) and "graphql" in args) else "core"


def is_safety(args: tuple[str, ...]) -> bool:
    """A call that only reduces risk (disarm auto-merge, cancel a run, close a PR): never held by the backoff."""
    return "--disable-auto" in args or tuple(args[:2]) in {("run", "cancel"), ("pr", "close")}


def count() -> None:
    """Count one gh call under the nearest caller outside the gh plumbing."""
    frame = sys._getframe(1)
    while frame.f_back is not None and frame.f_globals.get("__name__", "").rsplit(".", 1)[-1] in {"hzlib", "gh_budget", "core_facts"}:
        frame = frame.f_back
    CALLS[f"{frame.f_globals.get('__name__', '?').rsplit('.', 1)[-1]}.{frame.f_code.co_name}"] += 1


def summary(top: int = 8) -> str:
    """One log line: the calls of this process by caller, hottest first."""
    return "gh calls " + str(sum(CALLS.values())) + ": " + ", ".join(f"{who} {n}" for who, n in CALLS.most_common(top))


def _read(now: float) -> dict[str, float]:
    """The blocks in the file as {resource: until}. A damaged or implausible file is ignored, removed, and alarmed."""
    try:
        raw = json.loads(LIMIT_FILE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raw = None
    blocks = raw.get("blocks") if isinstance(raw, dict) else None
    good = isinstance(blocks, dict) and all(
        isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v <= now + CAP
        for k, v in blocks.items())
    if not good or not isinstance(blocks, dict):
        LIMIT_FILE.unlink(missing_ok=True)
        alarm(ALARM_KEY, "ALERT", f"the GitHub rate-limit file {LIMIT_FILE} was damaged or held a block longer than {CAP} s; removed")
        return {}
    return {k: float(v) for k, v in blocks.items()}


def blocked_for(resource: str = "core", now: float | None = None) -> int:
    """Seconds still to wait for `resource` (0 when no rate limit holds it)."""
    now = time.time() if now is None else now
    blocks = _read(now)
    until = max(blocks.get(resource, 0.0), blocks.get(SECONDARY, 0.0))
    if blocks and not any(v > now for v in blocks.values()):
        LIMIT_FILE.unlink(missing_ok=True)
        clear_alarm(ALARM_KEY)  # every wait is over: the alert ends
    return max(0, int(until - now + 0.999))


def message(wait: int) -> str:
    when = time.strftime("%H:%M:%SZ", time.gmtime(time.time() + wait))
    return f"GitHub refused (rate limit, HTTP 403/429): retry after {wait} s, at {when}; no GitHub read is tried until then"


def _no_lookup(_resource: str) -> int | None:
    return None


reset_lookup: Callable[[str], int | None] = _no_lookup  # bound by hzlib (the one place that runs gh): `gh api rate_limit` is free


def _reset_from_api(resource: str) -> int | None:
    try:
        return reset_lookup(resource)
    except Exception:  # noqa: BLE001 - a timeout or a parse error of the free lookup means "unknown": the floor applies
        return None


def record(text: str, resource: str = "core", now: float | None = None) -> int:
    """A rate-limit refusal (its stderr and, with `gh api -i`, its headers): keep when the wait ends; the seconds to wait.

    Retry-After means a secondary limit (short, holds every resource). X-RateLimit-Reset counts only with Remaining 0, for
    the resource the answer names. Anything else asks the free rate_limit endpoint, else waits FLOOR."""
    now = time.time() if now is None else now
    named = RESOURCE.search(text)
    resource = named.group(1).lower() if named else resource
    retry, reset, left = RETRY.search(text), RESET.search(text), REMAINING.search(text)
    until: float | None = None
    if retry:
        resource, until = SECONDARY, now + int(retry.group(1))
    elif reset and left and int(left.group(1)) == 0:
        until = float(reset.group(1))
    else:
        found = _reset_from_api(resource)
        until = float(found) if found else None
    if until is None or until <= now:
        until = now + FLOOR  # no usable time, or a clock ahead of GitHub's: never a 1 s retry loop
    until = min(until, now + CAP)
    blocks = {k: v for k, v in _read(now).items() if v > now}
    blocks[resource] = max(blocks.get(resource, 0.0), until)  # the later time wins
    try:
        LIMIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        part = LIMIT_FILE.with_name(f"{LIMIT_FILE.name}.{os.getpid()}")
        part.write_text(json.dumps({"blocks": blocks}))
        os.replace(part, LIMIT_FILE)
    except OSError:
        pass  # the in-process answer still holds; other processes find out by their own refusal
    wait = int(blocks[resource] - now + 0.999)
    alarm(ALARM_KEY, "ALERT", f"GitHub rate limit ({resource}): GitHub reads are held for {wait} s")
    return wait
