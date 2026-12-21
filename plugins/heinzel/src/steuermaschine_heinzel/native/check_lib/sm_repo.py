"""`sm check` on a worktree of steuermaschine itself: the repository's own hosted static gate and the touched tests.

What runs is this repository's own: `bin/check --hosted-static` (help lint, confidentiality, typos, ruff, mypy, pyright,
dead code and the source debt ratchet: what hosted CI's static jobs check) and the test files the head touches, each run
as on a hosted runner (no global git configuration, UTC). The whole suite with coverage stays hosted CI's job. Which test
belongs to a changed module follows the layout in AGENTS.md: `native/<area>.py` and `native/<area>_lib/` are tested by
`plugins/heinzel/tests/test_native_<area>*.py`, `src/steuermaschine/<module>.py` by `tests/test_core_<module>*.py`.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from pathlib import Path

from steuermaschine.preflight import FAIL, Step

from ..preflight_lib import head

SM_REPO = re.compile(r"(?:^|/)steuermaschine$")
STATIC = ["bin/check", "--hosted-static"]
PYTEST = ["uv", "run", "--quiet", "pytest", "-q", "-n", "4", "-p", "no:cacheprovider"]
HOSTED_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "TZ": "UTC"}  # a hosted runner: no global git identity, UTC
BATCH_FILES = 12  # test files per pytest session: each session stays inside the fast slot's time limit
TEST_FILE = re.compile(r"(?:tests|plugins/[^/]+/tests|examples/[^/]+/tests)/(?:.+/)?test_[^/]+\.py")
NATIVE = re.compile(r"plugins/heinzel/src/steuermaschine_heinzel/native/([a-z0-9_]+?)(?:_lib/.+|\.py)")
CORE = re.compile(r"src/steuermaschine/([a-z0-9_]+)(?:/.+|\.py)")

Git = Callable[..., tuple[int, str]]
Gate = Callable[..., tuple[int, str]]


def is_sm(repo: str) -> bool:
    """`owner/steuermaschine`: a worktree of this repository."""
    return bool(SM_REPO.search(repo.lower()))


def touched_tests(wt: Path, changed: list[str]) -> list[str]:
    """The test files a head touches: changed test files that still exist, and the tests that own a changed module."""
    found: list[str] = []
    for path in changed:
        if TEST_FILE.fullmatch(path):
            found.append(path)
        elif m := NATIVE.fullmatch(path):
            for where in ("plugins/heinzel/tests", "plugins/heinzel/tests/moved"):
                found += [f"{where}/{p.name}" for p in sorted((wt / where).glob(f"test_native_{m.group(1)}.py"))]
                found += [f"{where}/{p.name}" for p in sorted((wt / where).glob(f"test_native_{m.group(1)}_*.py"))]
        elif m := CORE.fullmatch(path):
            found += [f"tests/{p.name}" for p in sorted((wt / "tests").glob(f"test_core_{m.group(1)}.py"))]
            found += [f"tests/{p.name}" for p in sorted((wt / "tests").glob(f"test_core_{m.group(1)}_*.py"))]
    return [path for path in dict.fromkeys(found) if (wt / path).is_file()]


def source(changed: list[str]) -> list[str]:
    """Changed Python modules (not tests) of the core and the plugins."""
    return [p for p in changed if p.endswith(".py") and p.startswith(("src/", "plugins/")) and not TEST_FILE.fullmatch(p) and "/tests/" not in p]


def step_tree(git: Git, base: str, changed: list[str]) -> tuple[Step, str]:
    """A clean tree and commits of its own: the checked tree is the commit. -> (step, `git status` as seen)."""
    s = Step("tree")
    dirty = git("status", "--porcelain")[1].strip()
    if dirty:
        s.fail(f"working tree is not clean ({len(dirty.splitlines())} paths, first: {dirty.splitlines()[0].strip()})",
               "commit the change (never git stash): the check is of the commit")
    ahead = git("rev-list", "--count", f"{base}..HEAD")[1].strip()
    if not ahead.isdigit() or ahead == "0":
        s.fail("the head has no commit of its own over the base", "commit the change on the branch; there is nothing to check")
    if s.status != FAIL:
        s.detail = f"{ahead} commit(s), {len(changed)} changed path(s)"
    return s, dirty


def step_static(gate: Gate, wt: Path) -> Step:
    s = Step("static")
    rc, out = gate(STATIC, cwd=wt)
    if rc == 75:
        return s.fail(f"the run lock gave no slot for {shlex.join(STATIC)} (exit 75 = WAIT)", "run sm check again in a moment; do not bypass the run lock")
    if rc != 0:
        return s.fail(f"{shlex.join(STATIC)} failed (exit {rc})\n{head.tail(out)}", "fix each FAIL line it names; `bin/check --hosted-static` reproduces it")
    s.detail = f"{shlex.join(STATIC)}: static gate green (help lint, confidentiality, typos, ruff, mypy, pyright, dead code, source debt)"
    return s


def step_tests(gate: Gate, wt: Path, changed: list[str]) -> Step:
    s = Step("tests")
    files = touched_tests(wt, changed)
    if not files:
        if src := source(changed):
            s.warn(f"{len(src)} changed module(s) and no test touched or owning them (first: {src[0]}): hosted CI runs the whole suite")
        s.detail = "no touched test file"
        return s
    batches = [files[i:i + BATCH_FILES] for i in range(0, len(files), BATCH_FILES)]
    for index, batch in enumerate(batches, start=1):
        argv = [*PYTEST, *batch]
        rc, out = gate(argv, cwd=wt, env=HOSTED_ENV)
        if rc == 75:
            s.fail(f"the run lock gave no slot for the tests (batch {index} of {len(batches)}, exit 75 = WAIT)", "run sm check again in a moment")
            break
        if rc != 0:
            s.fail(f"tests failed (batch {index} of {len(batches)}, exit {rc}): `{shlex.join(argv)}`\n{head.tail(out)}",
                   "fix the code or the test it names (GIT_CONFIG_GLOBAL=/dev/null TZ=UTC, as on the hosted runner)")
    s.data.update(tests=files)
    if s.status != FAIL:
        s.detail = f"{len(files)} touched test file(s) green, run as on a hosted runner (GIT_CONFIG_GLOBAL=/dev/null TZ=UTC)"
    return s


def step_bound(git: Git, sha: str, dirty: str) -> Step:
    s = Step("bound")
    now, status = git("rev-parse", "HEAD")[1].strip(), git("status", "--porcelain")[1].strip()
    if now != sha:
        s.fail(f"HEAD moved while the checks ran ({sha[:9]} -> {now[:9]})", "run sm check again on the new head")
    elif status != dirty:
        s.fail("the tree changed while the checks ran", "commit or remove the change, then run sm check again")
    else:
        s.detail = f"HEAD is still {sha[:9]}"
    return s
