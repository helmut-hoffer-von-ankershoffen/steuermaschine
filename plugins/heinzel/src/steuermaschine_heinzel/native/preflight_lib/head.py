"""What `sm check` takes over from Core's pre-push hook (`make check-fast`, driven by scripts/scoped_checks.py) and the first
CI lane: the hook's type checks, its selection of unit tests, and the repository-wide standards tests.

  types      the commands are read from the hook script (`TYPES` in scripts/scoped_checks.py: mypy and pyright, strict),
             else `uv run mypy` and `uv run pyright`
  related    Core's own `scripts/related_tests.py` run on the changed files, and exactly its selection; "ALL": it cannot tell
  standards  the repository-wide standards tests, always. The list is the Core file `scripts/preflight_standards.txt` when it
             exists (one glob per line, `#` comments; every glob must match a file and the list may not be empty, else FAIL),
             else the setting `preflight_standards` (a glob that matches nothing is a WARN; no file at all is a FAIL)

Every process and the run lock are callables on `Ctx`, bound by `native/preflight.py` to the providers of the call.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from steuermaschine.preflight import FAIL, Step

BASE = "origin/main"  # the ref a head is compared with (setting `preflight_base`, see `bind`)


def bind(base: str) -> None:
    """Set the base ref for this call."""
    global BASE
    BASE = base


@dataclass
class Ctx:
    wt: Path
    sh: Any = None  # (argv, cwd=None, input=None) -> (exit code, output): one process
    gate: Any = None  # (argv, cwd=None) -> (exit code, output): one heavy command through the run lock; 75 = no slot
    standards: list[str] = field(default_factory=list)  # globs of the repo-wide standards tests (setting `preflight_standards`)
    outdir: Path | None = None
    sha: str = ""
    branch: str = ""
    base_sha: str = ""

    def git(self, *args: str, input=None):
        return self.sh(["git", *args], cwd=self.wt, input=input)

    def changed(self, *paths: str, filter_: str = "") -> list[str]:
        args = ["diff", "--name-only", "--no-renames", *([f"--diff-filter={filter_}"] if filter_ else []), BASE, "HEAD", "--", *paths]
        return [p for p in self.git(*args)[1].splitlines() if p.strip()]

    def log(self, name: str, text: str) -> str:
        if not self.outdir:
            return ""
        self.outdir.mkdir(parents=True, exist_ok=True)
        path = self.outdir / f"preflight-head-{self.sha[:8]}-{name}.log"
        path.write_text(text)
        return str(path)


def tail(text: str, n: int = 12) -> str:
    return "\n".join("       | " + line for line in text.strip().splitlines()[-n:])


STANDARDS_FILE = "scripts/preflight_standards.txt"
DEFAULT_STANDARDS = (
    "web/src/test/*standards*.test.ts",
    "tests/unit/**/standards_test.py",
    "tests/unit/**/*logging_standards_test.py",
    "tests/unit/**/terminal*standards*_test.py",
    "tests/unit/documentation_test.py",
    "tests/unit/public_api_test.py",
)
WEB_INPUTS = ("web/", "desktop/")  # the hook's own list (scoped_checks.py): a change there runs its whole fast gate
HOOK_SCRIPT, RELATED_SCRIPT = "scripts/scoped_checks.py", "scripts/related_tests.py"
# The hook runs the type checks for a change that is not web, desktop, plugins or documents only (scoped_checks.py,
# python_overrides). `sm check` also runs them for the root config files (pyproject.toml, uv.lock, Makefile): the hook
# treats those as web inputs, but a pyright or mypy setting there can break every file, and the run is cheap.
TYPES_EXEMPT = re.compile(r"(?:web/|desktop/|plugins/|docs/|[^/]*\.md$|mkdocs\.yml$)")
DEFAULT_TYPES = (("mypy", ["uv", "run", "mypy"]), ("pyright", ["uv", "run", "pyright"]))
PYTEST_MODULE = ["uv", "run", "python", "-m", "pytest"]  # a copied venv's pytest launcher may still point to its source
UNIT_SUITE = [*PYTEST_MODULE, "-m", "unit and not perf", "-n", "2", "-q", "-p", "no:cacheprovider"]  # the hook's unit run (make check-fast)
PYTEST_FILES_CMD = [*PYTEST_MODULE, "-q", "-n", "2", "-p", "no:cacheprovider"]
STANDARDS_SESSION = 55  # files that only read the repository, in one test session
WEB_TESTS_CMD = ["uv", "run", "--quiet", "--script", "scripts/web_build.py", "exec", "vitest", "run"]


def standards_globs(wt: Path, configured: list[str]) -> tuple[list[str], bool]:
    """The globs and whether they come from the Core file."""
    file = wt / STANDARDS_FILE
    if file.is_file():
        lines = (line.split("#", 1)[0].strip() for line in file.read_text(encoding="utf-8").splitlines())
        return [line for line in lines if line], True
    return list(configured or DEFAULT_STANDARDS), False


def glob_files(wt: Path, pattern: str) -> list[str]:
    return sorted(str(p.relative_to(wt)) for p in wt.glob(pattern) if p.is_file() and "node_modules" not in p.parts)


def standards_files(wt: Path, globs: list[str]) -> list[str]:
    return sorted({f for pattern in globs for f in glob_files(wt, pattern)})


def hook_types(wt: Path) -> tuple[list[tuple[str, list[str]]], bool]:
    """The hook's type-check commands, read from its script (`TYPES = '"&mypy=uv run mypy" ...'`), else the defaults; and
    whether they were read (False: the script exists but its TYPES line could not be parsed)."""
    script = wt / HOOK_SCRIPT
    found = re.search(r"^TYPES\s*=\s*'(.*)'", script.read_text(encoding="utf-8"), re.M) if script.is_file() else None
    commands = [(m[1], shlex.split(m[2])) for m in re.finditer(r'"&?([\w-]+)=([^"]+)"', found[1])] if found else []
    return (commands, True) if commands else ([(name, list(cmd)) for name, cmd in DEFAULT_TYPES], not script.is_file())


def run_tests(c: Ctx, s: Step, label: str, files: list[str], workers: int = 2) -> None:
    py = [f for f in files if f.endswith(".py")]
    web = [f for f in files if f.endswith(".ts")]
    start = [str(workers) if before == "-n" else word for before, word in zip(["", *PYTEST_FILES_CMD], PYTEST_FILES_CMD, strict=False)]
    for cmd, group in (([*start, *py], py),
                       ([*WEB_TESTS_CMD, "--maxWorkers=2", *[f.removeprefix("web/") for f in web]], web)):
        if group:
            run_group(c, s, label, cmd, group)


def run_group(c: Ctx, s: Step, label: str, cmd: list[str], group: list[str]) -> None:
    rc, out = c.gate(cmd, cwd=c.wt)  # from the repository root: the Vitest script path is relative to it
    if rc == 75:
        s.fail(f"the run lock gave no slot for the {label} tests (exit 75 = WAIT)", "wait for load to drop and rerun; do not bypass the run lock")
    elif rc != 0:
        s.fail(f"{label} tests failed (exit {rc}): {', '.join(group) or 'the unit suite'}; log {c.log(label, out) or '-'}\n{tail(out)}",
               "fix the code, never the test; the pre-push hook and the first CI lane run these on every head")


def step_standards(c: Ctx) -> Step:
    s = Step("standards")
    globs, from_core = standards_globs(c.wt, c.standards)
    empty = [g for g in globs if not glob_files(c.wt, g)]
    files = standards_files(c.wt, globs)
    if not globs or not files:
        return s.fail(f"no standards test to run: {'the Core file ' + STANDARDS_FILE + ' lists no pattern' if from_core and not globs else 'no pattern matches a file'}"
                      f"{' (' + ', '.join(globs) + ')' if globs else ''}", f"list the repository-wide standards tests in {STANDARDS_FILE}, or fix the setting `preflight_standards`")
    if empty and from_core:
        s.fail(f"{STANDARDS_FILE} lists a pattern that matches no file: {', '.join(empty)}", "correct or remove the stale pattern; a standards list that runs less than it names must not pass")
    elif empty:
        s.warn(f"standards pattern(s) with no file in this checkout: {', '.join(empty)}")
    if s.status != FAIL:
        for at in range(0, len(files), STANDARDS_SESSION):  # about 100 files took 123 s in one session at load 45, and a command is stopped after 150 s
            run_tests(c, s, "standards", files[at:at + STANDARDS_SESSION], workers=4)
    s.detail = f"{len(files)} repository-wide standards test file(s)" if s.status != FAIL else ""
    return s


TEST_LINE = re.compile(r"tests/unit/.*_test\.py")
CLOSEST_LINE = re.compile(r"tests/(?:unit|integration)/.*_test\.py")
NOT_COVERED = "not covered: "


def closest_selection(c: Ctx, changed: list[str]) -> tuple[list[str] | None, str]:
    """`related_tests.py --closest`: the unit and integration tests of the change, the closest first, and what they do not
    cover. (None, "") when this Core cannot say it: an older one takes the option for a changed path and prints ALL. Any
    other answer without the last line is read as none, and `hook_selection` decides."""
    if not (c.wt / RELATED_SCRIPT).is_file():
        return None, ""
    rc, out = c.sh(["sh", "-c", 'exec "$@" 2>/dev/null', "sh", "uv", "run", "--quiet", "python", RELATED_SCRIPT, "--closest", *changed], cwd=c.wt)
    *tests, last = [line.strip() for line in out.splitlines() if line.strip()] or [""]
    if rc != 0 or not last.startswith(NOT_COVERED) or not all(CLOSEST_LINE.fullmatch(line) for line in tests):
        return None, ""
    return tests, last.removeprefix(NOT_COVERED)


def hook_selection(c: Ctx, changed: list[str]) -> tuple[list[str] | None, str]:
    """Core's own related_tests.py on the changed files, read from its standard output ONLY (a tool notice on standard error,
    such as uv's VIRTUAL_ENV warning, must never hide the answer): (tests, "") ; (None, "") for ALL; (None, why) for anything else.
    The script prints ALL, or one test path per line, or nothing; every other line is an error, never "no tests"."""
    rc, out = c.sh(["sh", "-c", 'exec "$@" 2>/dev/null', "sh", "uv", "run", "--quiet", "python", RELATED_SCRIPT, *changed], cwd=c.wt)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if rc != 0:
        return None, f"{RELATED_SCRIPT} failed (exit {rc}); run `uv run python {RELATED_SCRIPT} FILES` in the worktree to see why"
    if "ALL" in lines:
        return (None, "") if lines == ["ALL"] else (None, f"{RELATED_SCRIPT} printed ALL among other lines: {tail(out)}")
    odd = [line for line in lines if not TEST_LINE.fullmatch(line)]
    if odd:
        return None, f"{RELATED_SCRIPT} printed something that is no test path: {', '.join(odd[:3])}"
    return lines, ""
