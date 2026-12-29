"""`sm head meta`, and the wiring `sm check`, the suite and `sm ship` share: a process, a heavy command through the run lock,
the commit-meta check and the check of a pull request's texts, bound to the providers and settings of one call.

The rules are in `preflight_lib/`: `head.py` (what the hook and the first CI lane check), `ci_meta.py` (commit subjects, branch
name), `texts.py` (what may be published).
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine import USAGE
from steuermaschine.config import child_environment
from steuermaschine.engine import Refuse
from steuermaschine.github import Gh, GhError
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import NativeRuntime, native, runtime
from steuermaschine.protocols import Result
from steuermaschine.runlock import Request

from .lock import lock_of
from .preflight_lib import ci_meta, head, texts

Shell = Callable[..., tuple[int, str]]


class PreflightSettings(BaseModel):
    """Settings of the local check's shared part, a mixin of the plugin's table."""

    preflight_base: str = Field("origin/main", description="The ref a head is compared with: its changes and its commits are measured against it.")
    preflight_standards: list[str] = Field(list(head.DEFAULT_STANDARDS), description="Globs of the repository-wide standards tests every check runs, whatever the change; "
                                                                                      "the Core file scripts/preflight_standards.txt, when it exists, takes their place.")
    preflight_terms_file: Path | None = Field(None, description="The confidential terms, one per line, in a file outside every repository. The commit-meta check hands this path to "
                                                                 "the core's own checker; none: that checker runs with what its environment supplies.")
    preflight_trusted_checker_repos: list[str] = Field([], description="Names of private repositories without a confidentiality checker of their own "
                                                                       "(`heinzel-management`): their PR texts are checked by Core's checker from origin/main of "
                                                                       "core_repo_dir (blob-verified), with preflight_terms_file required. Any other repository without "
                                                                       "a checker refuses.")


# ----------------------------------------------------------------------------- result models
class CommitMeta(Model):
    """Commit subjects, PR title, branch name and confidential terms of one head, checked as CI checks them."""

    worktree: str
    branch: str = ""
    pull_request: int | None = None
    title: str | None = None
    commits: int = 0
    problems: list[str] = []
    notes: list[str] = []

    @property
    def exit_code(self) -> int:
        return 1 if self.problems else 0

    def render(self) -> list[str]:
        if self.problems:
            return [*self.notes, f"commit meta FAIL ({len(self.problems)}), fix BEFORE pushing:", *("  - " + p for p in self.problems),
                    "  commit subjects cannot change after a push (no force-push): reword BEFORE the first push, else rebuild the branch from origin/main."]
        return [*self.notes, f"commit meta PASS ({self.commits} commits" + (", title" if self.title else "") + ")"]


# ----------------------------------------------------------------------------- the wiring of one call
def setting(rt: NativeRuntime, name: str) -> Any:
    value = rt.settings.get(name) if rt.settings else None
    return PreflightSettings.model_fields[name].default if value is None else value


def path_setting(rt: NativeRuntime, name: str) -> Path | None:
    value = setting(rt, name)
    return Path(str(value)).expanduser() if value else None


def shell(commands: Any) -> Shell:
    """One process through the `Commands` provider, as (exit code, stdout + stderr). The provider has no stdin: text
    for the command's standard input goes through a temporary file and a shell redirect."""

    def sh(cmd: Sequence[object], cwd: object = None, input: str | None = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        argv, where = [str(word) for word in cmd], str(cwd) if cwd else None
        if input is None:
            done = commands.run(argv, cwd=where, env=env)
        else:
            with tempfile.NamedTemporaryFile("w", suffix=".txt") as handle:
                handle.write(input)
                handle.flush()
                done = commands.run(["sh", "-c", 'exec "$@" < "$0"', handle.name, *argv], cwd=where, env=env)
        return done.rc, done.out + done.err

    return sh


class Captured:
    """The run lock's runner for one preflight step: the command runs in its directory and its output is kept for the
    report (the failure quotes it) instead of going to the terminal, where it would end up inside the result."""

    def __init__(self, commands: Any, cwd: str | None):
        self.commands, self.cwd, self.output = commands, cwd, ""

    def run(self, argv: list[str], cwd: str | None = None, timeout: float | None = None) -> Result:
        done: Result = self.commands.run(argv, cwd=cwd, timeout=timeout)
        return done

    def passthrough(self, argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None, timeout: float | None = None) -> int:
        done = self.commands.run(argv, cwd=self.cwd, timeout=timeout, env=env)
        self.output = done.out + done.err
        return int(done.rc)


def gated(allow_full: bool = False, full: bool = True, timeout: int | None = None, rerun_flaky: str = "",
          rerun_hint: str = "", lease: Any = None, max_wait: int = 0,
          environ: dict[str, str] | None = None) -> Shell:
    """One heavy command through the run lock, as (exit code, output). 75: no slot; 2: the lock refuses the command.
    `full` False: a fast check (the fast lane: any load, never exclusive), stopped after `timeout` seconds (exit 124).
    `rerun_flaky`: the reason to rerun, once per tree, a command whose last failure there is a test failure; `rerun_hint`:
    the caller's flag for it, named when the lock refuses a repeat.
    `lease`: the check slot of the run (`check_lib.slots.Lease`). It is given back while the command queues, the queue time counts against what is
    left of the run's wait, and a command not admitted within it ends the run (`Lease.refuse`). `max_wait`: without a
    lease, give up with 75 after this many seconds in the queue (0: wait as long as it takes). `environ`:
    the whole environment of the command, instead of this process's."""

    def gate(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        gate_lock = lock_of(allow_full, str(cwd or ""))
        runner = Captured(gate_lock.commands, str(cwd) if cwd else None)
        gate_lock.commands = runner
        if lease is not None:
            gate_lock.queued, gate_lock.admitted = lease.release, lease.retake
        outcome = gate_lock.run(Request(argv=[str(word) for word in cmd], environ=(child_environment() if environ is None else environ) | (env or {}),
                                           cwd=str(cwd or ""), full=full, timeout_seconds=timeout,
                                           rerun_flaky=rerun_flaky, rerun_hint=rerun_hint,
                                           max_wait_seconds=max_wait if lease is None else max(1, int(lease.left()))))
        if lease is not None:
            lease.queued(outcome.waited_seconds)
            if outcome.status == "gave_up":
                lease.refuse(outcome.reason)
        if outcome.status != "ran":
            return outcome.exit_code, f"sm gate: {'refusing: ' if outcome.status == 'refused' else ''}{outcome.reason}"
        return outcome.exit_code, runner.output

    return gate


def passed_on_repeat(cmd: Sequence[object], cwd: object, env: dict[str, str] | None, reason: str) -> None:
    """Tell the run lock that what failed in CMD (as `gated` ran it) passed when it ran again by itself."""
    lock_of().passed_on_repeat(Request(argv=[str(word) for word in cmd], environ=child_environment() | (env or {}), cwd=str(cwd or ""), rerun_flaky=reason))


def trusted_of(rt: NativeRuntime) -> texts.Trusted:
    """The repositories checked by Core's checker, and the Core clone it is read from (cqzla)."""
    repos = rt.settings.get("preflight_trusted_checker_repos") or []
    core = rt.settings.get("core_repo_dir")
    return texts.Trusted(tuple(str(r) for r in repos), Path(str(core)).expanduser() if core else None)


def meta_of(rt: NativeRuntime, worktree: Path, ref: str = "", pr: int | None = None, *, quote: bool = True) -> CommitMeta:
    """`quote=False`: a problem line names where a text is (commit 2 subject, branch name), never the text, and a
    check that could not be made raises `Refuse` (what a command that publishes needs)."""
    providers: Any = rt.providers
    repo, terms = str(rt.settings.get("repo") or ""), path_setting(rt, "preflight_terms_file")
    gh = Gh(providers.commands, repo=repo, clock=providers.clock)
    base, number = str(setting(rt, "preflight_base")), str(pr) if pr else None
    try:
        if quote:
            found = ci_meta.check(worktree, providers.commands, gh, repo, ref, number, base, terms)
        else:
            subjects, title, branch = ci_meta.gather(worktree, providers.commands, gh, repo, ref, number, base)
            found = {"problems": texts.meta_check(providers.commands, Path(worktree), subjects, title, branch, number, repo, terms, trusted_of(rt)),
                     "commits": len(subjects), "title": title, "branch": branch}
    except (GhError, KeyError, TypeError) as err:
        raise Refuse(f"could not read pull request {pr}: {err}", "sm head meta WORKTREE") from None
    except texts.Unchecked as why:
        raise Refuse(f"the commit subjects and the branch name were not checked, nothing may be published: {why}", "sm self config") from None
    where = f"no terms file at {terms}" if terms else "no terms file is configured (setting preflight_terms_file)"
    notes = [] if terms and terms.is_file() else [f"note: {where}: confidential terms are checked only if the environment supplies them"]
    return CommitMeta(worktree=str(worktree), branch=found["branch"], pull_request=pr, title=found["title"], commits=found["commits"],
                      problems=found["problems"], notes=notes)


def texts_check(rt: NativeRuntime, worktree: Path, *, title: str, body: str = "") -> list[str]:
    """The problems of a pull request title and body that are about to be published; [] when both may be.
    The title must be a conventional commit subject of at most 72 characters; title and body must be free of the
    confidential terms (the head's own checker, with the terms file of the setting `preflight_terms_file`).
    A line names the rule and the fix, never the text and never a term. Reads only. Raises `Refuse` when the terms
    cannot be checked (no checker in the worktree, an unreadable terms file, no terms, a checker without a verdict):
    an unchecked text is not a clean one."""
    providers: Any = rt.providers
    try:
        return texts.check(providers.commands, Path(worktree).expanduser(), title, body, path_setting(rt, "preflight_terms_file"), trusted_of(rt))
    except texts.Unchecked as why:
        raise Refuse(f"title and body were not checked, nothing may be published: {why}", "sm self config") from None


def bound(rt: NativeRuntime, worktree: Path, allow_full: bool = False, full: bool = True, timeout: int | None = None,
          rerun_flaky: str = "", rerun_hint: str = "") -> head.Ctx:
    """The context of one check, bound to this call's providers and settings."""
    providers: Any = rt.providers
    head.bind(str(setting(rt, "preflight_base")))
    gate = gated(allow_full, full, timeout, rerun_flaky=rerun_flaky, rerun_hint=rerun_hint)
    return head.Ctx(wt=worktree, standards=list(setting(rt, "preflight_standards")), sh=shell(providers.commands), gate=gate)


def core_worktree(worktree: Path, usage: str) -> Path:
    wt = worktree.expanduser().resolve()
    if not (wt / "pyproject.toml").is_file():
        raise Refuse(f"{wt} is not a Core worktree (no pyproject.toml)", usage, code=USAGE)
    return wt


# ----------------------------------------------------------------------------- the commands
@native("head meta", writes=False, replaces=("hz-preflight-ci-meta",), help=H(
    "The CI commit-meta check before a push: conventional subjects of at most 72 characters, branch name, confidential terms.",
    "Use before the first push of a branch and before a PR is opened; with --pr also for the title of an open PR.",
    "nothing (read-only).",
    "sm head meta ~/Code/heinzel-chat-composer",
    "sm check WORKTREE",
    "Checks the commit subjects since the base (conventional per the worktree's pyproject schema_pattern), the branch name and,\n"
    "with --pr N, the title and the commits of that pull request. Each problem names its exact fix. Exit 0 PASS, 1 FAIL.\n"
    "Subjects cannot change after a push (no force-push): reword BEFORE the first push. A title edit is NOT seen by a rerun\n"
    "(stale event payload): close and reopen the PR.\n"
    "Confidential terms come from a file outside every repository (setting preflight_terms_file); the core's own checker\n"
    "reads it and names a finding by its number, never by the term."))
def head_meta(worktree: Path = typer.Argument(..., metavar="WORKTREE", help="Core worktree on the branch to check."),
              pr: int | None = typer.Option(None, "--pr", metavar="N", help="Check this pull request instead: its title, branch and commits.")) -> CommitMeta:
    return meta_of(runtime(), core_worktree(worktree, "sm head meta --help"), pr=pr)
