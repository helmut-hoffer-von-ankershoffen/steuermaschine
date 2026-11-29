"""The texts of a pull request, checked before they are published: the title against the commit-subject rule, title
and body against the confidential terms.

    problems = check(commands, worktree, title, body, terms_file)        # [] = publish; raises Unchecked = do not

A problem line names the rule and the fix. It never repeats the title or the body and never a term: the caller
prints the lines, and they end up in logs. The terms are matched by the head's own checker
(`scripts/check_confidentiality.py`), which names a finding by its line and the term's number; this module reads
neither the terms nor the checker's words, only the line numbers. The texts reach the checker as files, not as
arguments, so they are in no process list.

It refuses (raises `Unchecked`) rather than pass when the answer is not known: the worktree has no checker, a
configured terms file cannot be read, or the checker ended without a verdict.

A registered private repository without a checker of its own (`Trusted.repos`, the setting
`preflight_trusted_checker_repos`) is checked by Core's checker as it is at origin/main of the local Core clone: the
script and its lock are read by blob id into a private temporary directory, each blob's bytes are verified against
its id, and the configured terms file is required (cqzla). Any other repository without a checker still refuses.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from steuermaschine.config import child_environment
from steuermaschine.defaults import Subprocess

from . import ci_meta

CHECKER = Path("scripts") / "check_confidentiality.py"
FINDING = re.compile(r":(\d+): confidential term #\d+\s*$", re.M)
NO_TERMS = re.compile(r"no (confidential )?terms configured", re.I)


class Unchecked(Exception):
    """The texts could not be checked. Nothing may be published on the strength of this call."""


@dataclass(frozen=True)
class Trusted:
    """Private repositories (by name) that have no checker and use Core's, read from `core` at origin/main."""

    repos: tuple[str, ...] = ()
    core: Path | None = None


def _git_bytes(repo: Path, *args: str) -> bytes:
    """One read-only git command, GIT_* stripped; raises Unchecked when it fails."""
    env = {k: v for k, v in child_environment().items() if not k.startswith("GIT_")} | {"GIT_NO_REPLACE_OBJECTS": "1"}
    try:
        code, out = Subprocess().run_bytes(["git", "-C", str(repo), *args], cwd=str(repo), timeout=60, env=env)
    except OSError as error:
        raise Unchecked(f"git {args[0]} could not run in the Core clone {repo}: {type(error).__name__}") from None
    if code in (124, 127):
        raise Unchecked(f"git {args[0]} could not run in the Core clone {repo}: " + ("timed out" if code == 124 else "no git or no such directory"))
    if code != 0:
        raise Unchecked(f"git {args[0]} failed in the Core clone {repo} (setting core_repo_dir)")
    return out


def repo_name(worktree: Path) -> str:
    """The repository name of the worktree's origin (`heinzel-management`), "" when it has none."""
    try:
        url = _git_bytes(worktree, "remote", "get-url", "origin").decode().strip()
    except Unchecked:
        return ""
    return url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")


def _verified_blob(core: Path, path: str) -> bytes:
    """The bytes of `path` at origin/main, checked against the blob id git names for it."""
    blob = _git_bytes(core, "rev-parse", "--verify", f"origin/main:{path}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", blob):
        raise Unchecked(f"Core's {path} has no blob id at origin/main")
    data = _git_bytes(core, "cat-file", "blob", blob)
    header = f"blob {len(data)}\0".encode()
    actual = (hashlib.sha1(header + data, usedforsecurity=False) if len(blob) == 40 else hashlib.sha256(header + data)).hexdigest()
    if actual != blob:
        raise Unchecked(f"Core's {path} at origin/main does not match its blob id: the Core clone is not trustworthy")
    return data


@contextmanager
def checker_for(worktree: Path, terms_file: Path | None, trusted: Trusted | None) -> Iterator[tuple[Path, Path]]:
    """(the checker script, the pattern root) for a worktree: its own checker, or for a registered private repository
    Core's from origin/main in a private temporary directory. Raises Unchecked otherwise."""
    if (worktree / CHECKER).is_file():
        yield worktree / CHECKER, worktree
        return
    if trusted is None or not trusted.repos or repo_name(worktree) not in trusted.repos:
        raise Unchecked(f"{worktree} has no {CHECKER}: the confidential terms cannot be checked there")
    if terms_file is None:
        raise Unchecked("a repository checked by Core's checker needs the terms file: set preflight_terms_file in [heinzel]")
    if trusted.core is None or not (trusted.core / ".git").exists():
        raise Unchecked(f"no Core clone at {trusted.core or '(unset)'} for the trusted checker: set core_repo_dir in [heinzel]")
    script, lock = _verified_blob(trusted.core, str(CHECKER)), _verified_blob(trusted.core, f"{CHECKER}.lock")
    with tempfile.TemporaryDirectory(prefix="sm-checker-") as scratch:
        target = Path(scratch) / CHECKER.name
        target.write_bytes(script)
        target.with_name(target.name + ".lock").write_bytes(lock)
        yield target, trusted.core


def title_problems(title: str, worktree: Path) -> list[str]:
    """The commit-subject rule for a title (conventional by the head's own pattern, at most 72 characters), without
    repeating the title."""
    return [problem.replace(f": '{title}' -> ", " -> ", 1) for problem in ci_meta.check_subject("PR title", title, ci_meta.pattern(worktree))]


def term_lines(commands: Any, worktree: Path, text: str, terms_file: Path | None, script: Path | None = None) -> list[int]:
    """The lines of `text` on which the head's checker (or `script`) finds a confidential term. Raises `Unchecked` without a verdict."""
    env = child_environment() | {ci_meta.TERMS_ENV: str(terms_file)} if terms_file else None
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "text"
        path.write_text(text, encoding="utf-8")
        done = commands.run(["uv", "run", "--quiet", "--script", str(script or worktree / CHECKER), *(["--require"] if terms_file else []), "--commit-msg", str(path)],
                            cwd=str(worktree), env=env, timeout=120)
    said = f"{done.out}\n{done.err}"
    lines = sorted({int(number) for number in FINDING.findall(said)})
    if done.rc == 0 and not lines and not NO_TERMS.search(said):
        return []
    if lines:
        return lines
    if NO_TERMS.search(said):
        raise Unchecked("no confidential terms are loaded: " + (f"the terms file {terms_file} has no term" if terms_file else "set preflight_terms_file in [heinzel]"))
    raise Unchecked(f"the head's confidential-terms checker ended with exit {done.rc} and no verdict (run it by hand in {worktree}: uv run --script {CHECKER} --text x)")


def meta_check(commands: Any, worktree: Path, subjects: list[str], title: str | None, branch: str | None, pr: str | None, repo: str = "",
               terms_file: Path | None = None, trusted: Trusted | None = None) -> list[str]:
    """The rules of `ci_meta.evaluate` (subjects, PR title, branch name, confidential terms), with lines that name
    where a text is ("commit 2 subject", "PR title", "branch name") and never the text. The terms are checked in
    one call of the head's checker on a file, not on argv. Raises `Unchecked` when the terms could not be checked."""
    with checker_for(worktree, terms_file, trusted) as (script, root):
        return _meta_check(commands, worktree, script, root, subjects, title, branch, pr, repo, terms_file)


def _meta_check(commands: Any, worktree: Path, script: Path, root: Path, subjects: list[str], title: str | None, branch: str | None, pr: str | None,
                repo: str, terms_file: Path | None) -> list[str]:
    pat = ci_meta.pattern(root)
    named = [(f"commit {number} subject (1 = newest)", subject) for number, subject in enumerate(subjects, 1)]
    problems: list[str] = []
    for what, text in named:
        problems += [p.replace(f": '{text}' -> ", " -> ", 1) for p in ci_meta.check_subject(what, text, pat)]
    if title is not None:
        named.append(("PR title", title))
        hint = f" -> edit with `gh pr edit {pr} --title ...`, THEN `{ci_meta.reopen(pr, repo)}` (reruns use the old event payload)" if pr else ""
        problems += [p.replace(f": '{title}' -> ", " -> ", 1) + hint for p in ci_meta.check_subject("PR title", title, pat)]
    if branch:
        named.append(("branch name", branch))
        if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*", branch):
            problems.append("branch name -> lowercase letters, digits, - _ . / only")
    where: list[str] = []  # the label of each line of the text the checker sees
    for what, text in named:
        where += [what] * max(1, len(text.splitlines()))
    text = "\n".join(line for _, t in named for line in (t.splitlines() or [""]))
    found = term_lines(commands, worktree, text, terms_file, script) if text.strip() else []
    for what in dict.fromkeys(where[line - 1] for line in found if 0 < line <= len(where)):
        problems.append(f"confidential: the {what} contains a confidential term -> reword it (the term is not shown)")
    if found and not any(0 < line <= len(where) for line in found):
        problems.append("confidential: a commit subject, the PR title or the branch name contains a confidential term -> reword it (the term is not shown)")
    return problems


def check(commands: Any, worktree: Path, title: str, body: str, terms_file: Path | None = None, trusted: Trusted | None = None) -> list[str]:
    """Every problem of a title and a body, each with its fix; [] when both may be published."""
    if terms_file is not None and not (terms_file.is_file() and os.access(terms_file, os.R_OK)):
        raise Unchecked(f"the configured terms file {terms_file} cannot be read (setting preflight_terms_file)")
    with checker_for(worktree, terms_file, trusted) as (script, root):
        problems = [problem.replace(f": '{title}' -> ", " -> ", 1) for problem in ci_meta.check_subject("PR title", title, ci_meta.pattern(root))]
        for what, text in (("PR title", title), ("PR body", body)):
            problems += [f"{what}: contains a confidential term (line {line}) -> reword that line"
                         for line in (term_lines(commands, worktree, text, terms_file, script) if text.strip() else [])]
    return problems
