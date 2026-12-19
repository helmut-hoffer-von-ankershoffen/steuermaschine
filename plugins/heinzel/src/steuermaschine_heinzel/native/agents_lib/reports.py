"""Explicit worker reports, local to one project. Routing rows never imply a live worker."""

from __future__ import annotations

import fcntl
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from pydantic import model_validator

from steuermaschine import journal
from steuermaschine.models import Model

TTL = 600
LIMIT = 64
MAX_BYTES = 128 * 1024
STAMP = "%Y-%m-%dT%H:%M:%SZ"
FILE = "agent-reports.json"
STATES = {"running", "waiting", "blocked", "done", "failed"}
SECRET = re.compile(r"(?i)gh[pousr]_|github_pat_|sk-|xox[baprs]-|bearer|password|token\b|secret\b|api[ _-]?key|private[ _-]?key|AKIA|[a-z0-9]{40,}")
AGENT = r"(?:/root(?:/[a-zA-Z0-9_-]+)*|[a-zA-Z0-9][a-zA-Z0-9_-]{0,47})"
LABEL = r"[\w #.,:()+-]+"
PATTERNS = {
    "agent": AGENT, "parent": AGENT, "role": LABEL, "activity": LABEL,
    "bead": r"(?:[a-z][a-z0-9]{0,20}-)?[a-z0-9]{3,8}",
    "branch": r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_.-]+)*",
    "repo": r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+",
}


class Worker(Model):
    """The latest explicit report for one worker. Seen is always set by the local clock."""

    agent: str
    state: str
    seen: str
    parent: str = ""
    role: str = ""
    activity: str = ""
    bead: str = ""
    branch: str = ""
    repo: str = ""
    pr: int | None = None

    @model_validator(mode="after")
    def validate_report(self) -> Self:
        if not self.agent or self.agent == self.parent or self.state not in STATES or not (self.role or self.activity):
            raise ValueError("invalid worker identity, state or description")
        if self.pr is not None and not 1 <= self.pr <= 999999999:
            raise ValueError("invalid pull request number")
        for field, pattern in PATTERNS.items():
            value = getattr(self, field)
            if value and (len(value) > 110 or value.strip() != value or ".." in value or SECRET.search(value) or not re.fullmatch(pattern, value)):
                raise ValueError(f"invalid {field}")
        datetime.strptime(self.seen, STAMP)
        return self

    def render(self) -> list[str]:
        return [f"{self.seen}  {self.agent}  {self.state}  {self.activity or self.role}"]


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
    reports = [Worker.model_validate(row, strict=True) for row in rows]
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
