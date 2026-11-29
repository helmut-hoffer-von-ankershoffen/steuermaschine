"""The tool map: every old tool of a project and what became of it. Generic mechanics; the rows are a plugin's data
(hook `sm_tool_map`). It answers "what replaced X" and "what is not ported yet", from the command tree itself.

A row's status is computed, never written down:
    native    the row names a command path and that command exists; a row naming a group also lists in `requires`
              the command paths of every old subcommand, and all of them exist (a partial port stays missing)
    missing   the row names a command path and no such command exists yet (not ported)
    internal  no command of its own: its logic lives inside other commands or a library
    retired   gone, with the reason in the note
"""

from __future__ import annotations

import re
from pathlib import Path

from .models import ToolMapRow

SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache", "dist", "build"})
MAX_FILES = 5000  # files read per search, over all roots: a grep over whole repos is capped, not unbounded
MAX_BYTES = 512_000  # a larger file is skipped (generated or binary)


def status(row: ToolMapRow, paths: set[str]) -> str:
    if row.kind in ("internal", "retired"):
        return row.kind
    if row.requires:  # a group: native only when the commands of every old subcommand exist
        return "native" if all(r in paths for r in row.requires) else "missing"
    return "native" if row.path in paths else "missing"


def progress(row: ToolMapRow, paths: set[str]) -> tuple[int, int]:
    """(ported, of): how many of the commands a row needs exist; (0, 0) for internal and retired rows."""
    if row.kind in ("internal", "retired"):
        return 0, 0
    needed = row.requires or [row.path]
    return sum(1 for r in needed if r in paths), len(needed)


def resolve(rows: list[ToolMapRow], paths: set[str]) -> list[ToolMapRow]:
    """Rows with their status and their per-command progress (`ported` of `of`)."""
    out = []
    for row in rows:
        ported, of = progress(row, paths)
        out.append(row.model_copy(update={"status": status(row, paths), "ported": ported, "of": of}))
    return out


def where(rows: list[ToolMapRow], name: str) -> ToolMapRow | None:
    by_tool = {r.tool: r for r in rows}
    for candidate in (name, name + ".py", *(f"{prefix}{name}" for prefix in sorted({r.tool.split("-")[0] + "-" for r in rows if "-" in r.tool}))):
        if candidate in by_tool:
            return by_tool[candidate]
    return None


def describe(row: ToolMapRow, prog: str) -> str:
    also = f"   (also: {', '.join(prog + ' ' + a for a in row.also)})" if row.also else ""
    note = f"   # {row.note}" if row.note else ""
    if row.status == "native":
        return f"{row.tool} -> {prog} {row.path}{also}{note}"
    if row.status == "missing":
        return f"{row.tool}: not ported yet; it becomes `{prog} {row.path}`" + (f" (owner: {row.owner})" if row.owner else "") + note
    if row.status == "retired":
        return f"{row.tool}: retired, no command{note}"
    return f"{row.tool}: internal, no command of its own{note}"


def counts(rows: list[ToolMapRow]) -> dict[str, int]:
    return {k: sum(1 for r in rows if r.status == k) for k in ("native", "missing", "internal", "retired")}


def _files(roots: list[Path], max_files: int) -> list[Path]:
    out: list[Path] = []
    for root in roots:
        stack = [root]
        while stack and len(out) < max_files:
            here = stack.pop()
            try:
                entries = sorted(here.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if entry.name not in SKIP_DIRS:
                        stack.append(entry)
                elif entry.is_file() and len(out) < max_files:
                    out.append(entry)
    return out


def with_callers(rows: list[ToolMapRow], roots: list[Path], max_files: int = MAX_FILES) -> list[ToolMapRow]:
    """Rows with `callers`: every `file:line` under `roots` that names the old tool as a whole word (read-only, capped
    at `max_files` files; larger and unreadable files are skipped). A hand-kept callers list would go stale."""
    names = {r.tool: re.compile(r"(?<![\w-])" + re.escape(r.tool) + r"(?![\w-])") for r in rows}
    hits: dict[str, list[str]] = {r.tool: [] for r in rows}
    for path in _files(roots, max_files):
        try:
            if path.stat().st_size > MAX_BYTES:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for tool, pattern in names.items():
            if tool not in text:
                continue
            hits[tool] += [f"{path}:{n}" for n, line in enumerate(text.splitlines(), 1) if pattern.search(line)]
    return [r.model_copy(update={"callers": hits[r.tool]}) for r in rows]
