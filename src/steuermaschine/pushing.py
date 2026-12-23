"""One `git push` that survives its own pre-push checks.

git opens the SSH connection first and runs the pre-push hook while it is open. On a busy machine the hook takes
minutes, the connection is silent, and the server closes it: the checks passed and nothing arrives. `push` therefore

- keeps the connection alive (`GIT_SSH_COMMAND` of this one call; no configuration file is written). The user's own SSH
  command stays: the options are added to an `ssh ...` command, and any other program is used as it is.
- repeats the push once, hooks included, when only the connection was lost: git died of it (it did not report a failed
  push, which is what a failed hook or a rejection ends with), the remote head is read and is still the one from
  before, and the worktree is still at the checked commit.
- counts a push that did arrive as done, although the connection dropped after it.

Before anything leaves, the commits are scanned for credentials (`leaks`): a finding, or a scan that did not happen, is a push
that did not happen (`refused`).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import leaks
from .config import child_environment
from .protocols import Result

KEEP_ALIVE = "-o ServerAliveInterval=30 -o ServerAliveCountMax=10"
LOST = re.compile(r"^(?:Connection to \S+ closed by remote host|Connection (?:closed|reset) by \S+|client_loop: send disconnect"
                  r"|Timeout, server \S+ not responding|Read from remote host \S+: |fatal: the remote end hung up unexpectedly)", re.MULTILINE)
PUSH_OF = "SM_PUSH_OF"
REPORTED = "error: failed to push some refs"  # git's last word after a failed hook or a rejection, never after it died
DIED = (128, 141, 243, -13)  # git's own fatal exit, and SIGPIPE as a shell, an exit code and Python show it


@dataclass(frozen=True)
class Pushed(Result):
    """The last attempt. `lost`: the plain sentence when the connection is what failed, else empty; `refused`: why the commits
    never left this machine."""

    lost: str = ""
    notes: list[str] = field(default_factory=list)
    refused: str = ""


def ssh_command(run: Callable[..., Any], where: Path | str, env: Mapping[str, str]) -> str:
    """The SSH command git would use in WHERE, kept alive; empty when it is the user's own program."""
    own = env.get("GIT_SSH_COMMAND", "")
    if not own:
        configured = run(["git", "-C", str(where), "config", "--get", "core.sshCommand"], timeout=30, env=dict(env))
        own = configured.out.strip() if configured.rc == 0 else ""
    if not own:
        return "" if env.get("GIT_SSH") else f"ssh {KEEP_ALIVE}"
    try:
        program = shlex.split(own)[0]
    except (ValueError, IndexError):
        return ""
    return "" if program.rsplit("/", 1)[-1] != "ssh" or "serveralive" in own.lower() else f"{own} {KEEP_ALIVE}"


def completed(run: Callable[..., Any]) -> Callable[..., Result]:
    """A runner with the shape of `subprocess.run` as one that returns a `Result`."""

    def call(argv: list[str], **options: Any) -> Result:
        done = run(argv, capture_output=True, text=True, check=False, **options)
        return Result(done.returncode, done.stdout or "", done.stderr or "")

    return call


def push(argv: list[str], *, run: Callable[..., Any], where: Path | str, sha: str, ref: str, before: str, remote: str = "origin",
         timeout: float | None = None, env: Mapping[str, str] | None = None) -> Pushed:
    """Run ARGV, a `git push` of SHA (the HEAD of WHERE) to REF. BEFORE: the remote head the caller read, '' for none."""
    base = dict(child_environment() if env is None else env)
    ssh = ssh_command(run, where, base)
    base["LANGUAGE"] = "en"  # git's messages are read below
    base[PUSH_OF] = sha  # a pre-push check may ask whether sm pushes this very commit, or a person by hand
    pushing = {**base, "GIT_SSH_COMMAND": ssh} if ssh else base
    refs = [word for word in argv[argv.index("push") + 1:] if not word.startswith("-")][1:]
    if len(refs) != 1:  # the scan reads one commit and what it brings
        return Pushed(1, "", why := f"a push of {len(refs)} refs at once is not scanned for credentials; nothing was pushed: push each by itself", refused=why)
    if why := leaks.refusal(run, where, sha, remote, base):
        return Pushed(1, "", why, refused=why)
    notes: list[str] = []
    again = False
    while True:
        done = run(argv, cwd=str(where), timeout=timeout, env=pushing)
        text = f"{done.out}\n{done.err}"
        if done.rc == 0 or not LOST.search(text):
            return Pushed(done.rc, done.out, done.err, notes=notes)
        read = run(["git", "-C", str(where), "ls-remote", "--heads", remote, ref], timeout=120, env=pushing)
        words = read.out.split()
        now = "" if not words else words[0] if words[1:] == [ref] else None
        if read.rc == 0 and now == sha != before:
            return Pushed(0, done.out, done.err, notes=[*notes, f"connection to GitHub lost after the push; {sha[:8]} did arrive"])
        if done.rc not in DIED or REPORTED in text:
            return Pushed(done.rc, done.out, done.err, notes=notes)
        head = run(["git", "-C", str(where), "rev-parse", "HEAD"], timeout=30, env=base)
        why = ("the remote head could not be read, so whether it arrived is unknown" if read.rc or now is None
               else f"the remote branch moved to {now[:8] or 'nothing'} meanwhile" if now != before
               else "nothing arrived, and the worktree is no longer at the checked commit" if head.rc or head.out.strip() != sha
               else "nothing arrived, also not on the second try" if again else "")
        if why:
            return Pushed(done.rc, done.out, done.err, f"connection to GitHub lost during the push (exit {done.rc}); {why}", notes)
        again = True
        notes.append("connection to GitHub lost during the push; nothing arrived and the head is the same: pushing once more, checks included")
