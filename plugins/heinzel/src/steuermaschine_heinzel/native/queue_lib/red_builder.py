"""The red-main builder (wjbsq; owner approval 2026-11-21): when Core's main turns red on a merge and the failure is not a
known flake, start ONE headless builder on the standard agent tier (ljnfi) in a fresh worktree, with the brief "fix or
revert red main", capped at 3M tokens, one attempt per run id.

- The revert path is unchanged and stays the default: auto_revert opens the revert PR whatever the builder does. A
  builder that hands over READY is reported (sm note); one that does not changes nothing.
- One start per main run id (the store key), never a second attempt; the switch `red_builder` off: revert only.
- The watcher (every queue tick) counts the builder's tokens (`Tokens.count` over its log and over the agent's session
  transcripts of its worktree: ~/.claude/projects/<worktree path with every other character as ->/*.jsonl) and stops that
  PID, and only it, at the cap; a builder that ended is reported once.
- It runs on the standard tier, so it spends no paid review budget; a paid tier is refused while agent_paid_allowed is off.
"""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

KIND, LOCK = "heinzel.red-builder", "heinzel.red-builder.start"
BRIEF = ("Core's main CI run {run} turned red at {sha} (merge of PR #{pr}; failing jobs: {jobs}). Fix or revert red main in "
         "this worktree ({worktree}, branch {branch}): read the failing jobs with `sm why`, make the smallest fix or a revert, "
         "commit, and hand over with `sm check`. Print one line `READY <full head SHA>` when done. One attempt; do not push.")


class RedBuilderSettings(BaseModel):
    """Settings of the red-main builder (mixin of the plugin's settings table)."""

    red_builder: bool = Field(True, description="On a red main (unknown failure on a merge): start one standard-tier builder beside the auto-revert.")
    red_builder_token_cap: int = Field(3_000_000, ge=1, description="The builder is stopped at this many tokens (its own output counted).")
    red_builder_worktrees: Path | None = Field(None, description="Where the builder's fresh worktree goes (one per red run); none: no builder starts, "
                                                              "the revert runs alone and a note names this key.")


def setting(settings: Any, name: str) -> Any:
    value = (settings or {}).get(name)
    return RedBuilderSettings.model_fields[name].default if value is None else value


def maybe_start(store: Any, settings: Any, red: dict[str, Any], merge: dict[str, Any], jobs: str, *, core: str,
                run: Callable[..., Any], spawn: Callable[[list[str], str, Path], int], argv_of: Callable[[str], list[str]],
                now: float) -> str:
    """Start the builder for this red run once; returns what happened ("" when the switch is off)."""
    if not setting(settings, "red_builder"):
        return ""
    root = setting(settings, "red_builder_worktrees")
    key = str(red["run"])
    with store.lock(LOCK):
        if store.load(KIND, key):
            return ""  # one attempt per run id
        if root is None:
            store.save(KIND, key, {"run": key, "state": "not-started", "why": "red_builder_worktrees is not set", "at": now})
            return "red builder not started: set red_builder_worktrees"
        worktree = Path(str(root)).expanduser() / f"heinzel-red-{key}"
        branch = f"fix/red-main-{key}"
        added = run(["git", "-C", core, "worktree", "add", "-b", branch, str(worktree), str(red["sha"])], timeout=120)
        if added.rc != 0:
            store.save(KIND, key, {"run": key, "state": "not-started", "why": (added.err or added.out).strip()[:200], "at": now})
            return f"red builder not started: git worktree add failed for run {key}"
        try:
            argv = argv_of(BRIEF.format(run=key, sha=str(red["sha"])[:12], pr=merge.get("pr", "?"), jobs=jobs, worktree=worktree, branch=branch))
        except ValueError as exc:  # a paid or missing tier: refused, the revert runs alone
            store.save(KIND, key, {"run": key, "state": "not-started", "why": str(exc), "at": now})
            return f"red builder not started: {exc}"
        log = worktree.parent / f"heinzel-red-{key}.log"
        pid = spawn(argv, str(worktree), log)
        store.save(KIND, key, {"run": key, "state": "running", "pid": pid, "log": str(log), "worktree": str(worktree), "branch": branch, "at": now})
    return f"red builder started for run {key} (pid {pid}, {worktree})"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def transcripts(worktree: str, home: Path | None = None) -> list[Path]:
    """The session transcripts a Claude agent writes for this working directory."""
    import re

    folder = (home or Path.home()) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", worktree)
    return sorted(folder.glob("*.jsonl")) if folder.is_dir() else []


def watch(store: Any, settings: Any, *, tokens_of: Callable[[Path], int], is_alive: Callable[[int], bool] = alive,
          kill: Callable[[int], None] = lambda pid: os.kill(pid, signal.SIGTERM), note: Callable[[str], None]) -> list[str]:
    """One look at every running builder: stop it at the cap; report one that ended (READY or not) once."""
    cap, done = int(setting(settings, "red_builder_token_cap")), []
    for key in store.keys(KIND):
        rec = store.load(KIND, key) or {}
        if rec.get("state") != "running":
            continue
        pid, log = int(rec.get("pid") or 0), Path(str(rec.get("log") or ""))
        used = tokens_of(log) + sum(tokens_of(t) for t in transcripts(str(rec.get("worktree") or "")))
        if is_alive(pid) and used >= cap:
            kill(pid)  # its own PID only, never a pattern
            rec |= {"state": "capped", "tokens": used}
            note(f"red builder of main run {key} stopped at {used} tokens (cap {cap}); the revert path stands")
        elif not is_alive(pid):
            text = log.read_text(errors="replace") if log.is_file() else ""
            ready = next((line.split()[1] for line in reversed(text.splitlines()) if line.startswith("READY ") and len(line.split()) == 2), "")
            rec |= {"state": "ready" if ready else "ended", "ready": ready, "tokens": used}
            note(f"red builder of main run {key}: READY {ready} in {rec.get('worktree')} (branch {rec.get('branch')}); review and ship it"
                 if ready else f"red builder of main run {key} ended without READY; the revert path stands")
        else:
            continue
        store.save(KIND, key, rec)
        done.append(key)
    return done
