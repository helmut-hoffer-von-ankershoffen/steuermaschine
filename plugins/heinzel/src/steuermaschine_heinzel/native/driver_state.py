"""The driver's state in git: the orphan branch `driver-state` of the management repository (queue_records_dir).

What the writing loops decide and no other Mac or GitHub can rebuild: the queue state, the release in flight (its
receipt, holds, merge freeze, gate and waiver records, flow and stage rows), the override audit log, the alarm state,
the iOS upload record, and the notes of the day (`sm note` writes them into research/log/ untracked). Everything else
the driver keeps is history, a cache or per Mac (state/README.md on the branch lists it).

`sm daemon export-state` (the driver, after its loops): copy those files into a worktree of the branch, commit and push
when anything changed. It refuses when origin's branch is not what this Mac last wrote or imported (and when its push
loses a race): then another Mac wrote it, and two writers are never allowed. `sm daemon import-state` (a Mac that becomes the
driver, before its first loop): fetch the branch and mirror it into the state directory and the notes folder.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import typer
from pydantic import Field

from steuermaschine import pushing
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .. import state as statedir

BRANCH = "driver-state"
WORKTREE = "driver-state"  # under the state directory
FILES = ("queue.json", "overrides.jsonl", "alarm.json", "merge-freeze", "release.json", "release-main-gate.json", "release-waiver.json",
         "release-rerun.json", "release-plugins.json", "ios-upload.json")
DIRS = ("release-holds", "release", "release-flow", "stages", "release-dropped", "release-rejections")
NOTES = "research/log"  # in the management checkout; only the dated files `sm note` writes
README = """# driver-state

Written by `sm daemon export-state` on the driver; read by `sm daemon import-state` on a Mac that takes over.
Never edit by hand; never merge into main.

- `state/`: the queue state, the release in flight (receipt, holds, merge freeze, gate, waiver, flow and stage rows),
  the override audit log, the alarm state and the iOS upload record.
- `notes/`: the notes of the day (`sm note`), as research/log/YYYY-MM-DD.md.

Not here, because it is history, a cache or per Mac: queue.log and the journals, the runner and activity caches
(rebuilt from GitHub), process locks, check receipts and validations, build artefacts, the follower's install.
"""


class StateMove(Model):
    action: str  # export | import
    changed: list[str] = Field(default=[], description="Files written (export: into the branch; import: into the state directory).")
    removed: list[str] = []
    commit: str = ""
    pushed: bool = False
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


def _settings() -> dict[str, Any]:
    values = runtime().settings
    values = values.of("heinzel") if hasattr(values, "of") else values
    return values if isinstance(values, dict) else dict(values)


def records() -> Path:
    found = _settings().get("queue_records_dir")
    if not found:
        raise Refuse("the management checkout is not configured: set queue_records_dir", "sm self config", code=2)
    return Path(str(found)).expanduser()


def git(*args: str, cwd: Path, timeout: float = 120) -> Any:
    return runtime().providers.commands.run(["git", "-C", str(cwd), *args], timeout=timeout)


def _must(done: Any, what: str) -> str:
    if done.rc:
        raise Refuse(f"{what}: {((done.err or done.out).strip().splitlines() or [f'exit {done.rc}'])[-1][:200]}", "sm daemon import-state", code=1)
    return str(done.out)


def worktree(repo: Path) -> Path:
    """The branch's worktree under the state directory, made on first use: from origin's branch, else a new orphan."""
    tree = statedir.root() / WORKTREE
    if (tree / ".git").exists():
        return tree
    _must(git("worktree", "prune", cwd=repo), "git worktree prune")
    remote = git("ls-remote", "--exit-code", "--heads", "origin", BRANCH, cwd=repo).rc == 0
    if remote:
        _must(git("fetch", "--quiet", "origin", f"{BRANCH}:refs/remotes/origin/{BRANCH}", cwd=repo), f"git fetch origin {BRANCH}")
        _must(git("worktree", "add", "--quiet", "-B", BRANCH, str(tree), f"origin/{BRANCH}", cwd=repo), "git worktree add")
    else:
        _must(git("worktree", "add", "--quiet", "--orphan", "-b", BRANCH, str(tree), cwd=repo), "git worktree add --orphan")
    return tree


def _mirror(source: Path, target: Path, names: tuple[str, ...], dirs: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Make TARGET's copies of NAMES and DIRS equal to SOURCE's (an absent source removes the target's); locks are never copied."""
    changed, removed = [], []
    for name in names:
        src, dst = source / name, target / name
        if src.is_file():
            if not dst.is_file() or dst.read_bytes() != src.read_bytes():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
                changed.append(name)
        elif dst.exists():
            dst.unlink()
            removed.append(name)
    for folder in dirs:
        want = {p.relative_to(source / folder) for p in (source / folder).rglob("*") if p.is_file() and not p.name.endswith(".lock")} \
            if (source / folder).is_dir() else set()
        have = {p.relative_to(target / folder) for p in (target / folder).rglob("*") if p.is_file() and not p.name.endswith(".lock")} \
            if (target / folder).is_dir() else set()
        for rel in sorted(have - want):
            (target / folder / rel).unlink()
            removed.append(f"{folder}/{rel}")
        for rel in sorted(want):
            src, dst = source / folder / rel, target / folder / rel
            if not dst.is_file() or dst.read_bytes() != src.read_bytes():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
                changed.append(f"{folder}/{rel}")
    return changed, removed


def _notes(repo: Path) -> tuple[str, ...]:
    """The dated note files of research/log that main does not track: they exist only on the Mac that wrote them."""
    folder = repo / NOTES
    tracked = set(_must(git("ls-files", NOTES, cwd=repo), "git ls-files").split())
    return tuple(p.name for p in sorted(folder.glob("20[0-9][0-9]-[0-9][0-9]-[0-9][0-9].md")) if f"{NOTES}/{p.name}" not in tracked) if folder.is_dir() else ()


def export(push: bool = True, by: str = "") -> StateMove:
    repo = records()
    tree = worktree(repo)
    theirs = ""
    if push and git("ls-remote", "--exit-code", "--heads", "origin", BRANCH, cwd=repo).rc == 0:
        _must(git("fetch", "--quiet", "origin", f"{BRANCH}:refs/remotes/origin/{BRANCH}", cwd=repo), f"git fetch origin {BRANCH}")
        theirs = _must(git("rev-parse", f"origin/{BRANCH}", cwd=tree), "git rev-parse").strip()
        ours = git("rev-parse", "--verify", "--quiet", "HEAD", cwd=tree).out.strip()
        if theirs != ours:  # this Mac's worktree holds what it last wrote or imported: anything else is another writer
            raise Refuse(f"{BRANCH} on origin is {theirs[:12]}, not this Mac's {ours[:12] or 'nothing'}: another Mac wrote the driver state; "
                         "never two writers, so this Mac stops here", "sm daemon import-state (only when this Mac is the driver again)", code=1)
    changed, removed = _mirror(statedir.root(), tree / "state", FILES, DIRS)
    notes = _notes(repo)
    more, _ = _mirror(repo / NOTES, tree / "notes", notes, ())
    changed += [f"notes/{n}" for n in more]
    (tree / "README.md").write_text(README) if not (tree / "README.md").is_file() else None
    out = StateMove(action="export", changed=changed, removed=removed)
    _must(git("add", "-A", cwd=tree), "git add")
    if git("diff", "--cached", "--quiet", cwd=tree).rc == 0:
        out.lines = ["export-state: nothing changed"]
        return out
    stamp = runtime().providers.clock.now()
    _must(git("commit", "--quiet", "-m", f"driver-state: {by or 'driver'} at {stamp:.0f}", cwd=tree), "git commit")
    out.commit = _must(git("rev-parse", "HEAD", cwd=tree), "git rev-parse").strip()
    out.lines = [f"export-state: {len(changed)} changed, {len(removed)} removed, commit {out.commit[:12]}"]
    if push:
        done = pushing.push(["git", "-C", str(tree), "push", "--quiet", "origin", f"{BRANCH}:{BRANCH}"], run=runtime().providers.commands.run,
                            where=tree, sha=out.commit, ref=f"refs/heads/{BRANCH}", before=theirs, timeout=120)
        if done.lost:
            raise Refuse(f"{done.lost}; the commit stays in {tree}", f"git -C {tree} push origin {BRANCH}:{BRANCH}", code=1)
        if done.rc:
            raise Refuse(f"push of {BRANCH} refused: {((done.err or done.out).strip().splitlines() or [''])[-1][:200]}; another Mac may be writing it: "
                         "never two writers, so this Mac stops here", "sm daemon import-state", code=1)
        out.pushed = True
        out.lines.append(f"pushed {BRANCH}")
    return out


def import_() -> StateMove:
    repo = records()
    tree = worktree(repo)
    if git("ls-remote", "--exit-code", "--heads", "origin", BRANCH, cwd=repo).rc == 0:
        _must(git("fetch", "--quiet", "origin", BRANCH, cwd=tree), f"git fetch origin {BRANCH}")
        _must(git("reset", "--quiet", "--keep", f"origin/{BRANCH}", cwd=tree), f"git reset --keep origin/{BRANCH}")  # the branch is only written by the driver
    if not (tree / "state").is_dir():
        return StateMove(action="import", lines=[f"import-state: {BRANCH} has no state yet; nothing imported"])
    changed, removed = _mirror(tree / "state", statedir.root(), FILES, DIRS)
    notes = tuple(p.name for p in sorted((tree / "notes").glob("*.md"))) if (tree / "notes").is_dir() else ()
    local = set(_notes(repo))
    fresh = tuple(n for n in notes if n not in local or (repo / NOTES / n).read_bytes() != (tree / "notes" / n).read_bytes())
    for name in fresh:  # a note this Mac wrote itself stays; the branch's copy of the same day is kept beside it
        dst = repo / NOTES / name
        if dst.is_file() and dst.read_bytes() != (tree / "notes" / name).read_bytes() and name in local:
            dst = dst.with_name(f"{dst.stem}.driver.md")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tree / "notes" / name, dst)
        changed.append(f"{NOTES}/{dst.name}")
    return StateMove(action="import", changed=changed, removed=removed,
                     lines=[f"import-state: {len(changed)} written, {len(removed)} removed from {BRANCH}"])


@native("daemon export-state", writes=True, help=H(
    "Copy the driver's state into git: the orphan branch driver-state of the management repository, committed and pushed.",
    "Use after the driver's writing loops, and once by hand on the old driver before a move.",
    "writes a worktree of driver-state under the state directory, commits and pushes it when anything changed; refuses "
    "when origin's branch moved (another Mac wrote it).",
    "sm daemon export-state", "sm daemon import-state",
    "The files: queue.json, the release in flight (release.json, release/, release-flow/, stages/, release-holds/,\n"
    "merge-freeze, the gate, waiver, rerun and plugin records), overrides.jsonl, alarm.json, ios-upload.json, and the\n"
    "untracked notes of research/log."))
def export_state(local: bool = typer.Option(False, "--local", help="Commit in the worktree; push nothing."),
                 by: str = typer.Option("", "--by", metavar="NAME", help="The driver's name, for the commit message.")) -> StateMove:
    return export(push=not local, by=by)


@native("daemon import-state", writes=True, help=H(
    "Take the driver's state from git: mirror the branch driver-state into this Mac's state directory and notes.",
    "Use before the first writing loop of a Mac that becomes the driver.",
    "replaces this Mac's queue state, release records, holds, merge freeze, alarm state and iOS record with the branch's; "
    "adds the branch's notes to research/log (a note of the same day written here is kept, the branch's beside it).",
    "sm daemon import-state", "sm daemon queue"))
def import_state() -> StateMove:
    return import_()
