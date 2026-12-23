"""What was green for a commit is not run again when its check did not get to its end.

The budget of a check is wall time (budget.py). On a machine that our own other work loads, every step takes longer, and the check
ends with nothing failed and no receipt. Run again it began from the start, with the same end in sight: twice on 23 December 2026,
ten minutes each. So each test and type command that passed is remembered, and the next run of the same check goes on from there.

It counts only for exactly the same state: the commit, its base, a clean tree, the same worktree and tools, and `around`: what a test
depends on and no commit says. It counts for `SECONDS`: a push counts its hour (`check.RAN_SECONDS`) from the oldest part, and the
suite and the push come after the check. A command is known by its words: one with a report of its own names a new file each time,
so its caller always gets a real run. Never remembered: what failed, what passed only on its repeat, and what a suite receipt
answered (asking it again costs nothing). `sm check --fresh` takes nothing over.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KIND = "heinzel.check.parts"  # state: per commit, the commands that passed
SECONDS = 2100.0
WORTH = frozenset({"pytest", "vitest", "mypy", "pyright", "tsc"})  # what takes long and leaves nothing behind that a later step needs
REPORTS = ("--junitxml", "--junit-xml", "--outputFile")
VARIABLES = ("PYTEST", "PYTHON", "HZ_", "HEINZEL_", "NODE_", "VITEST", "UV_", "CI", "TZ", "LANG", "LC_", "PATH")
"""How the variables begin that change what a test does. Not all of them: every agent's shell differs, and nothing would be taken over."""
INSTALLED = (".venv/lib/python*/site-packages", "*/node_modules/.modules.yaml", "node_modules/.modules.yaml", "src/heinzel/heads/web/static",
             "src/heinzel/heads/web/static/**/*")
"""What an install or a build of the web app changes, in a worktree of Core; each by its time and size."""

Gate = Callable[..., tuple[int, str]]


def around(worktree: Path, environ: Mapping[str, str], git: Callable[..., tuple[int, str]]) -> tuple[str, int]:
    """(a digest of what the tests of WORKTREE depend on beside the commit, the newest change of a tracked file). A file that was
    edited and put back has its old content and a new time of change (`st_ctime`, which a program cannot choose). No step of a
    check writes a tracked file, not even with the same content: seen in the receipts of 22 and 23 December 2026."""
    code, listed = git("ls-files", "-z")
    if code:  # nobody knows what changed: this state is like no other
        return f"unknown {uuid.uuid4().hex}", 0
    said = {name: value for name, value in environ.items() if name.startswith(VARIABLES)}
    if "PATH" in said:  # the same places in the same order: a second mention changes nothing
        said["PATH"] = ":".join(dict.fromkeys(said["PATH"].split(":")))
    found, newest = [], 0
    for path in sorted({path for pattern in INSTALLED for path in worktree.glob(pattern)}):
        try:
            stat = path.stat()
        except OSError:
            continue
        found.append([str(path), stat.st_mtime_ns, stat.st_size])
    for name in filter(None, listed.split("\0")):  # the last name is empty: WORKTREE itself, which each new cache folder changes
        try:
            newest = max(newest, (worktree / name).lstat().st_ctime_ns)
        except OSError:
            continue  # a deleted file: the tree is not clean, and nothing is remembered
    return hashlib.sha256(json.dumps([sorted(said.items()), found, newest]).encode()).hexdigest(), newest


@dataclass
class Parts:
    """The green commands of the commit HEAD in STATE (base, worktree, tools) and what is AROUND it."""

    store: Any
    now: Callable[[], float]
    say: Callable[[str], None]
    head: str
    state: dict[str, Any]
    around: Callable[[], tuple[str, int]]
    on: Callable[[], bool] = lambda: True  # asked at each command: the first step finds out whether the tree is clean
    repeats: Callable[[], int] = lambda: 0  # how many commands of this run passed only on their repeat or by a suite receipt
    fresh: bool = False  # take nothing over; what passes is remembered all the same
    begin: tuple[str, int] = field(init=False)
    before: dict[str, float] = field(init=False, default_factory=dict)  # command -> when it passed, in earlier runs
    green: dict[str, float] = field(init=False, default_factory=dict)  # and in this one
    used: dict[str, float] = field(init=False, default_factory=dict)  # what this run took over, as a person reads it, and when it passed

    def __post_init__(self) -> None:
        self.begin = self.around()
        found = self.store.load(KIND, self.head)
        rows = found.get("green") if isinstance(found, dict) and found.get("state") == {**self.state, "around": self.begin[0]} else None
        if isinstance(rows, dict) and not self.fresh:
            self.before = {str(name): float(at) for name, at in rows.items() if isinstance(at, (int, float))}

    @staticmethod
    def name(cmd: Sequence[object], cwd: object, env: dict[str, str] | None) -> str:
        """How the command is known; '' when it is none to remember."""
        words = [str(word) for word in cmd]
        if not WORTH & {Path(word).name for word in words} or any(word.startswith(REPORTS) for word in words):
            return ""
        return json.dumps([words, str(cwd or ""), sorted((env or {}).items())])

    def kept(self, gate: Gate) -> Gate:
        """GATE without the commands that passed already."""

        def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
            name = self.name(cmd, cwd, env) if self.on() else ""
            at = self.before.get(name)
            if at is not None and 0 <= self.now() - at <= SECONDS:
                shown = " ".join(str(word) for word in cmd)[:90]
                self.used[shown] = min(at, self.used.get(shown, at))
                note = f"passed {(self.now() - at) / 60:.0f} min ago for this very commit; not run again"
                self.say(f"sm check: {shown}: {note}")
                return 0, note
            before = self.repeats()
            rc, out = gate(cmd, cwd=cwd, env=env)
            if rc == 0 and name and self.repeats() == before:  # the receipt says why something ran twice: such a pass is not taken over without it
                self.green[name] = self.now()
            return rc, out

        return run

    def save(self) -> None:
        """Remember what passed. Only at the end of a run, when commit and tree are proven to be the same as at its begin: a test
        that ran while somebody edited a file says nothing about the commit, also when the file was put back.

        The first command of a run may install; the tests come after it, so what is installed counts as it is now. What an
        earlier run left is remembered on only when nothing around it changed."""
        if not self.on() or not {**self.before, **self.green}:
            return
        now = self.around()
        if now[1] != self.begin[1]:
            self.say("sm check: a file of the commit was written while the checks ran; what passed is not kept for another run")
            return
        green = {**(self.before if now == self.begin else {}), **self.green}
        self.store.save(KIND, self.head, {"state": {**self.state, "around": now[0]}, "green": green})

    @property
    def oldest(self) -> float:
        """Since when what this run says holds: the oldest part it took over, else now."""
        return min(self.used.values(), default=self.now())
