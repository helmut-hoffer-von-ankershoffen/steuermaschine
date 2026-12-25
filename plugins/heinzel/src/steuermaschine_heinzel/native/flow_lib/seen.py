"""Who works where, seen through the command guard that every agent's shell command passes (`sm guard git`).

One small file per agent (`flow/agents/ID.json`), rewritten at most once a minute; the record gets a line only when an
agent begins, comes back after a break or changes its folder. Kept: session, agent, role, folder, branch and times.
Never the command. A failure is silent: the guard answers the same with or without this note.

Each command of a helper starts in the folder of its session again, wherever the helper works. So a helper stays where a
command last named a worktree on a branch; a look at main, at a scratch folder or at a file elsewhere does not move it."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from . import record

EVERY = 60.0  # seconds between two notes of one agent
BREAK = 900.0  # silent for longer: what comes next is a new piece of work
HOLDS = 3600.0  # so long a helper stays in the worktree a command of it named
KEEP = 3 * 86400.0
TRUNKS = ("", "main", "master")  # nobody builds there
PATHS = 8  # of one command that are looked at
OUTSIDE = "outside a worktree"  # what is noted then: a path out of a command can be anything
_WHERE = re.compile(r"""(?:^|[\s;&|(])(?:cd|git\s+-C)\s+(?:--\s+)?("[^"]+"|'[^']+'|[^\s;&|)]+)""")
_PATH = re.compile(r"""(?:^|[\s"'=:(])((?:~|\$HOME|\$\{HOME\})?/[^\s"'`;&|()<>:$*?]+)""")


def folder() -> Path:
    return record.folder() / "agents"


def _full(path: str) -> str:
    return os.path.expanduser(path.replace("${HOME}", "~").replace("$HOME", "~"))


def named(command: str, cwd: str) -> str:
    """The folder a command works in: the first it changes to, else CWD."""
    found = _WHERE.search(command[:2000])
    if not found:
        return cwd
    path = _full(found[1].strip("\"'"))
    return cwd if "$" in path or "`" in path else os.path.normpath(os.path.join(cwd, path))


def worktree(path: str) -> tuple[str, str]:
    """(the worktree PATH is in, its branch), (OUTSIDE, "") when none is there."""
    here = Path(path)
    for level in (here, *here.parents):
        git = level / ".git"
        try:
            if git.is_file():
                git = level / git.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
            elif not git.is_dir():
                continue
            head = (git / "HEAD").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        return str(level), head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else ""
    return OUTSIDE, ""


def helper(command: str, cwd: str, known: dict[str, Any], now: float) -> tuple[str, str, float]:
    """(where a helper works, its branch, when a command last named that place; 0 when none did)."""
    goes = named(command, cwd)
    where, branch = worktree(goes)
    if goes != cwd and branch not in TRUNKS:
        return where, branch, now
    since = float(known.get("named") or 0)
    if since and now - since <= HOLDS:
        return *worktree(str(known["folder"])), since
    for found in list(_PATH.finditer(command[:2000]))[:PATHS]:
        place = worktree(os.path.normpath(_full(found[1])))
        if place[1] not in TRUNKS:
            return *place, now
    return where, branch, 0.0


def note(hook: Any, now: float | None = None) -> bool:
    """One look at an agent, from the JSON its host hands the guard. True when something was written."""
    try:
        return _note(hook, record.clock() if now is None else now)
    except Exception:
        return False


def _note(hook: Any, now: float) -> bool:
    session = str(hook.get("session_id") or "") if isinstance(hook, dict) else ""
    if not session:
        return False
    agent = str(hook.get("agent_id") or "")
    name = hashlib.sha256(f"{session}/{agent}".encode()).hexdigest()[:10]
    path = folder() / f"{name}.json"
    try:
        if 0 <= now - path.stat().st_mtime < EVERY:
            return False
        known = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    command = (hook.get("tool_input") or {}).get("command")
    command, cwd, since = command if isinstance(command, str) else "", str(hook.get("cwd") or ""), 0.0
    if agent:
        where, branch, since = helper(command, cwd, known, now)
    else:
        where, branch = worktree(named(command, cwd))
    last = float(known.get("seen") or 0)
    goes_on = known.get("folder") == where and known.get("branch") == branch and now - last <= BREAK
    row = {"id": name, "session": session, "agent": agent, "role": str(hook.get("agent_type") or ""), "folder": where, "branch": branch,
           "since": known["since"] if goes_on else now, "seen": now, "named": since}
    record.keep(path, row, now)
    if not goes_on and record.room(now):
        record.write("agent", now, agent=name, role=row["role"], folder=where, branch=branch, before=last or None)
    return True


def agents(now: float, within: float = KEEP) -> list[dict[str, Any]]:
    """The agents seen in the last WITHIN seconds, the latest first."""
    found = []
    for path in folder().glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if now - float(row["seen"]) <= within and row["id"] and float(row["since"]):
                found.append(row)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda row: -float(row["seen"]))


def tidy(now: float) -> None:
    """Drop the files of agents that are long gone."""
    for path in folder().glob("*.json*"):
        try:
            if now - path.stat().st_mtime > KEEP:
                path.unlink()
        except OSError:
            continue
