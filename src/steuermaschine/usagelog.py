"""The invocation log: one JSON line per `sm` command, appended under the project's state directory.

It records what is needed to see which commands are used, how long they take and where they refuse: the command path,
the NAMES of the flags used (never a value, never an argument), the start time, the duration, the exit code, a reason
code when the command refused or waited, and the caller (`SM_CALLER`, else "unknown"). `record` never raises and never
waits: any error is swallowed, because a statistics line must not change what a command does. The file rotates by size.
"""

from __future__ import annotations

import json
import os
import re
import signal
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .protocols import Commands

FILE = "invocations.jsonl"
CALLS = "calls"  # the trusted call counts: calls/YYYY-MM.tsv, one short line per real call, kept for KEEP_MONTHS
KEEP_MONTHS = 3
MAX_BYTES = 1_000_000  # above this the file moves to `invocations.jsonl.1` (one generation is kept)
FLAG = re.compile(r"^--?[A-Za-z][A-Za-z0-9-]*")
NOTE: dict[str, str] = {}  # the reason of the refusal in progress, set by `reason()`, read and cleared by `record`


WORD = re.compile(r"[a-z]+(?:-[a-z]+)*")


def reason(message: str) -> None:
    """Remember a reason code for the current refusal: the leading words of its message up to the first ':', only words
    of letters (a number, a path, a quoted value or a name with a digit is dropped whole, never cut down to its letters),
    at most six, joined with '-'. A real one-letter word stays."""
    tokens = (t.strip(".,;()!?[]{}<>").lstrip("-") for t in message.split(":", 1)[0].lower().split() if t[:1] not in "'\"`")
    words = [w for t in tokens if WORD.fullmatch(t) for w in t.split("-")]
    NOTE["reason"] = "-".join(words[:6])[:60]


def flag_names(args: list[str], valued: frozenset[str] = frozenset()) -> list[str]:
    """The distinct option names in `args`, in order: `--name=value` gives `--name`, `-n12` gives `-n`; nothing after `--`.
    `valued`: the options that take a value; the word after one of them is its value, even when it starts with '-'."""
    names: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == "--":
            break
        found = FLAG.match(arg)
        if found is None:
            continue
        name = found.group(0) if arg.startswith("--") else arg[:2]
        skip = name in valued and arg == name  # `--name value`, not `--name=value` or `-n12`
        if name not in names:
            names.append(name)
    return names


def valued_options(root: Any, args: list[str]) -> frozenset[str]:
    """The option names that take a value, on every command `args` walk through (the root's own options too)."""
    names: set[str] = set()
    node = root
    nodes = [root]
    for arg in args:
        children = getattr(node, "commands", None)
        if not arg.startswith("-") and children and arg in children:
            node = children[arg]
            nodes.append(node)
    for each in nodes:
        for param in getattr(each, "params", None) or []:
            if getattr(param, "param_type_name", "") == "option" and not getattr(param, "is_flag", False) and not getattr(param, "count", False):
                names.update(getattr(param, "opts", []))
    return frozenset(names)


def command_path(root: Any, args: list[str]) -> str:
    """The command words of `args` found by walking the command tree; option values and arguments never end up in it."""
    words: list[str] = []
    node = root
    for arg in args:
        children = getattr(node, "commands", None)
        if arg.startswith("-") or not children or arg not in children:
            continue
        words.append(arg)
        node = children[arg]
    return " ".join(words)


def is_leaf(root: Any, args: list[str]) -> bool:
    """Whether `args` name a command that runs (a leaf, or a group that runs without a subcommand), not help."""
    if "-h" in args or "--help" in args:
        return False
    node = root
    for arg in args:
        children = getattr(node, "commands", None)
        if not arg.startswith("-") and children and arg in children:
            node = children[arg]
    return not hasattr(node, "commands") or bool(getattr(node, "invoke_without_command", False))


def count_call(home: Path, path: str, code: int, now: float) -> None:
    """One line `YYYY-MM-DD<TAB>command<TAB>exit<TAB>caller` in this month's calls file; files older than KEEP_MONTHS go.
    The lines are short and appended in one write, so concurrent processes do not interleave."""
    at = datetime.fromtimestamp(now, UTC)
    folder = home / CALLS
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{at:%Y-%m}.tsv"
    if not target.exists():
        oldest = (at.year * 12 + at.month - 1) - KEEP_MONTHS
        for old in folder.glob("*.tsv"):
            year, _, month = old.stem.partition("-")
            if year.isdigit() and month.isdigit() and int(year) * 12 + int(month) - 1 <= oldest:
                old.unlink(missing_ok=True)
    with target.open("a", encoding="utf-8") as out:
        out.write(f"{at:%Y-%m-%d}\t{path}\t{code}\t{caller()}\n")


REASONS = {2: "usage", 143: "terminated"}  # the reason of an exit no refusal named: a usage error of the parser, a SIGTERM or SIGHUP
TERMINATED = 143


def terminated(signum: int, frame: Any) -> None:
    """SIGTERM or SIGHUP ends the command as an exit 143 that unwinds, so its log line is still written (SIGKILL cannot be caught)."""
    if signum == signal.SIGHUP:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # the shell of a terminal that closes sends a second one, which would break off the unwinding
    raise SystemExit(TERMINATED)


def failure_class(code: int) -> str:
    """"" for success; refused (1, 75), timeout (124), killed (a signal: 128 and up), else failed."""
    if code == 0:
        return ""
    return "refused" if code in (1, 75) else "timeout" if code == 124 else "killed" if code >= 128 else "failed"


def tree(commands: Commands | None) -> str:
    """The tree SHA of HEAD in the current directory, through the process provider the command already built ("" when
    there is none, it is no repository, git is missing or it takes over 2 s)."""
    if commands is None:
        return ""
    try:
        found = commands.run(["git", "rev-parse", "HEAD^{tree}"], cwd=os.getcwd(), timeout=2)
    except Exception:
        return ""
    text = found.out.strip()
    return text if found.rc == 0 and re.fullmatch(r"[0-9a-f]{40,64}", text) else ""


def caller() -> str:
    from .config import environment

    return re.sub(r"[^A-Za-z0-9._-]", "", environment().sm_caller or "")[:40] or "unknown"


def record(home: Path | None, commands: Commands | None, root: Any, args: list[str], started: float, began: float, code: int) -> None:
    """Append one line for a finished command. Never raises."""
    try:
        if home is None:
            return
        line = {
            "command": command_path(root, args) or "go",
            "flags": flag_names(args, valued_options(root, args)),
            "started_at": datetime.fromtimestamp(started, UTC).strftime("%Y-%m-%dT%H:%M:%S%z"),
            "duration_ms": round((time.perf_counter() - began) * 1000),
            "exit": code,
            "reason": (NOTE.get("reason") or REASONS.get(code, "")) if code else "",
            "caller": caller(),
            "tree": tree(commands),
            "failure": failure_class(code),
        }
        path = home / FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > MAX_BYTES:
            os.replace(path, path.with_name(FILE + ".1"))
        with path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(line, sort_keys=True) + "\n")
        if is_leaf(root, args):
            count_call(home, str(line["command"]), code, started)
    except Exception:
        pass
    finally:
        NOTE.clear()
