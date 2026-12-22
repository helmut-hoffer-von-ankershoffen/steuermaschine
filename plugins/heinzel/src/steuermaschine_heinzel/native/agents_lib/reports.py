"""Explicit worker reports, local to one project. Routing rows never imply a live worker."""

from __future__ import annotations

import fcntl
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from pydantic import model_validator

from steuermaschine import journal
from steuermaschine.models import Model

from .. import channels
from ..queue_lib import hzlib

TTL = 600
LIMIT = 64
MAX_BYTES = 128 * 1024
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# Do not read or migrate the old free-text journal into the registry-safe report.
FILE = "agent-reports-v2.json"
STATES = {"running", "waiting", "blocked", "done", "failed"}
REPOS = {"core": hzlib.CORE, "plugins": hzlib.PLUGINS, "sm": hzlib.SM}
ROLES = ("coordinator", "builder", "reviewer", "tester", "worker")
ACTIVITIES = ("accessibility", "beta", "build", "ci", "design", "dev", "docs", "implementation", "investigation", "monitoring",
              "plugins", "quality", "queue", "release", "review", "stable", "testing", "throughput", "updater")
# A public role or work area plus an optional numeric slot, never a personal ID.
AGENT = re.compile(r"/root(?:/(?:" + "|".join((*ROLES, *ACTIVITIES)) + r")(?:-[1-9][0-9]?)?)?")
BRANCH = re.compile(r"main|release/v[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:rc[1-9][0-9]{0,5})?")


class Worker(Model):
    """The latest explicit report for one worker. Seen is always set by the local clock."""

    agent: str
    state: str
    seen: str
    parent: str = ""
    role: str = ""
    activity: str = ""
    branch: str = ""
    repo: str = ""
    pr: int | None = None

    @model_validator(mode="after")
    def validate_report(self) -> Self:
        if not self.agent or self.agent == self.parent or self.state not in STATES or not (self.role or self.activity):
            raise ValueError("invalid worker identity, state or description")
        if self.pr is not None and not 1 <= self.pr <= 999999999:
            raise ValueError("invalid pull request number")
        if not AGENT.fullmatch(self.agent) or (self.parent and not AGENT.fullmatch(self.parent)):
            raise ValueError("use a scoped worker alias")
        if (self.role and self.role not in ROLES) or (self.activity and self.activity not in ACTIVITIES):
            raise ValueError("use a public role or activity")
        if (self.repo and self.repo not in REPOS.values()) or (self.branch and not BRANCH.fullmatch(self.branch)):
            raise ValueError("unknown public repository or release branch")
        if self.pr is not None and not self.repo:
            raise ValueError("a pull request needs a public repository")
        datetime.strptime(self.seen, STAMP)
        return self

    def render(self) -> list[str]:
        return [f"{self.seen}  {self.agent}  {self.state}  {self.activity or self.role}"]


def today(rows: list[Any]) -> list[Any]:
    """The kept ROWS with today's word for the Dev channel, so an old report never hides the others. Where the old and the
    new word name one worker, the row that already has the new one stays."""
    agents = {row.get("agent") for row in rows if isinstance(row, dict)}
    found = []
    for row in rows:
        if not isinstance(row, dict):
            found.append(row)  # the caller refuses it
            continue
        named = {**row, **{k: channels.renamed(row[k]) for k in ("agent", "parent", "activity") if isinstance(row.get(k), str)}}
        if named.get("agent") == row.get("agent") or named["agent"] not in agents:
            found.append(named)
    return found


def recent(path: Path, now: float) -> list[Worker]:
    """Readers see a complete old or new snapshot. Never revive future-dated or expired entries."""
    if path.is_symlink():
        raise ValueError("invalid worker journal")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return []
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized worker journal")
    rows = json.loads(raw or b"[]")
    if not isinstance(rows, list) or len(rows) > LIMIT:
        raise ValueError("invalid worker journal")
    reports = [Worker.model_validate(row, strict=True) for row in today(rows)]
    if len({r.agent for r in reports}) != len(reports):
        raise ValueError("duplicate agent")
    return [r for r in reports if 0 <= now - datetime.strptime(r.seen, STAMP).replace(tzinfo=UTC).timestamp() < TTL]


def record(path: Path, clock: Callable[[], float], **fields: str | int | None) -> Worker:
    """Serialize writers across read, expiry, replacement of this agent and atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        now = clock()
        worker = Worker.model_validate({**fields, "seen": datetime.fromtimestamp(now, UTC).strftime(STAMP)}, strict=True)
        previous = [r for r in recent(path, now) if r.agent != worker.agent]
        text = json.dumps([r.model_dump() for r in [worker, *previous][:LIMIT]], ensure_ascii=False) + "\n"
        if not path.exists():
            path.touch(mode=0o600, exist_ok=False)
        journal.replace_text(path, text)
        return worker
