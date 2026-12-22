"""The local usage records of Claude Code: who spent how many tokens, when and on which model.

Read are only numbers and these fields: the time, the model, the working folder, the id of a message (one message is
written once per block, always with the same numbers), and of a subagent its type, its title and whether it finished. What was said is
never looked at, and a title serves only to find the issue or pull request it names: it is in no answer.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .sources import epoch


@dataclass(frozen=True)
class Call:
    at: float
    model: str
    new: int
    write_5m: int
    write_1h: int
    read: int
    output: int
    fast: bool = False


@dataclass
class Run:
    """One session, or one subagent of it."""

    id: str
    agent: bool
    title: str = ""
    kind: str = ""  # the agent type
    finished: bool = False
    folders: set[str] = field(default_factory=set)
    calls: list[Call] = field(default_factory=list)


def _int(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


def call_of(row: dict[str, Any]) -> tuple[str, Call] | None:
    """(the message's id, its usage) of one record; None for any other record."""
    message = row.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    at = epoch(row.get("timestamp"))
    if row.get("type") != "assistant" or not isinstance(message, dict) or not isinstance(usage, dict) or at is None or not message.get("id"):
        return None
    written = _int(usage.get("cache_creation_input_tokens"))
    kept = usage.get("cache_creation")
    parts = kept if isinstance(kept, dict) else {}
    hour = min(written, _int(parts.get("ephemeral_1h_input_tokens")))
    return str(message["id"]), Call(at, str(message.get("model") or ""), _int(usage.get("input_tokens")), written - hour, hour, _int(usage.get("cache_read_input_tokens")),
                                    _int(usage.get("output_tokens")), usage.get("speed") == "fast")


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"usage"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue  # the line being written now
            if isinstance(row, dict):
                yield row


def read(folder: Path, since: float) -> list[Run]:
    """The runs under FOLDER (one project of Claude Code) with a call since SINCE. A copied record counts once.

    Raises:
        OSError: The folder cannot be read.
    """
    found: list[Run] = []
    seen: set[str] = set()
    paths = [p for p in folder.iterdir() if p.suffix == ".jsonl"] + [p for d in folder.iterdir() if d.is_dir() for p in (d / "subagents").glob("agent-*.jsonl")]
    for path in sorted(paths, key=lambda p: (p.stat().st_mtime, p.name)):
        if path.stat().st_mtime < since:
            continue
        agent = path.parent.name == "subagents"
        run = Run(path.stem.removeprefix("agent-"), agent)
        if agent:
            try:
                about = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                about = {}
            run.title, run.kind, run.finished = str(about.get("description") or ""), str(about.get("agentType") or ""), about.get("finished") is True
        for row in _rows(path):
            one = call_of(row)
            if one is None or one[0] in seen or one[1].at < since:
                continue
            seen.add(one[0])
            run.calls.append(one[1])
            if row.get("cwd"):
                run.folders.add(str(row["cwd"]))
        if run.calls:
            run.calls.sort(key=lambda c: c.at)
            found.append(run)
    return found
