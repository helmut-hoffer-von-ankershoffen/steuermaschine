"""The full local suite as evidence: which tree, which command, which tests failed. Pure; `native/suite.py` runs it.

A receipt is keyed by the git tree and the command (`key`): a rebase that changes nothing and a second worktree have the
same tree, another command proves something else. `argv` adds what this machine needs to the configured command: the
desktop tests the run lock never admits here are left out by name (hosted CI runs them), and a JUnit report, which alone
says which tests failed; the text output is never searched for test names.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

from ..lock_lib import refuse

RECEIPT = "heinzel.suite"  # receipt store: one green run per tree and command
FAILED = "heinzel.suite.failed"  # state store: the last red run of a tree and command, with its failures
HEADS = "heinzel.suite.head"  # state store: a commit whose tree has a receipt, for readers that know only the commit
LAST = "heinzel.suite.last"  # state store: the tests that passed only alone in the last full run of a branch
ENVIRONMENT = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME", "SHELL", "HZ_GATE_HELD", "SM_CALLER")
"""All that the check of the environment, the suite and a second run get from the caller: where programs, the home and
temporary files are, the language, who runs it, and the run lock's own two. Everything else could change which tests run
or on what code (PYTEST_ADDOPTS, also through UV_ENV_FILE; UV_PROJECT_ENVIRONMENT; HZ_TEST_TIMEOUT_SCALE), so nothing else goes through."""
BEGAN = "heinzel.suite.began"  # state store: when this machine ran its first full suite
LEFT = "heinzel.suite.left"  # state store: a commit whose suite was left to the pull request's CI, with the reason; never a receipt
MAX_RETRY = 5  # more failed tests than this are no flake: they are named, none is run again
WIDTH = 300
STOPPED = re.compile(r"^!{3,} (.+?) !{3,}\s*$", re.MULTILINE)  # pytest's own line for a session that ended early (a session timeout, an interrupt)


@dataclass(frozen=True)
class Failure:
    test: str  # the pytest node id
    message: str = ""
    seconds: float = 0.0


@dataclass(frozen=True)
class Outcome:
    passed: int = 0
    failures: tuple[Failure, ...] = ()


def began(store: Any) -> float | None:
    """When this machine ran its first full suite, None before it: no flaky test can have been seen earlier."""
    at = (store.load(BEGAN, "at") or {}).get("at")
    return float(at) if isinstance(at, int | float) else None


def why_left(row: Mapping[str, Any] | None) -> str:
    """Why the suite of a commit was left to CI ('' when it was not), with the tests that had failed here before."""
    failed = list((row or {}).get("failed") or [])
    return str((row or {}).get("reason") or "") + (f"; the suite had FAILED here: {', '.join(failed[:3])}{f' and {len(failed) - 3} more' if len(failed) > 3 else ''}" if failed else "")


def key(tree: str, command: Sequence[str]) -> str:
    return f"{tree}-{hashlib.sha256(json.dumps(list(command)).encode()).hexdigest()[:12]}"


def left_out(command: Sequence[str], worktree: Path) -> list[str]:
    """The files the command would select that this machine never runs, and what the command itself leaves out."""
    named = [word.partition("=")[2] for word in command if word.startswith(("--deselect=", "--ignore="))]
    named += [value for flag, value in pairwise(command) if flag in ("--deselect", "--ignore")]
    return list(dict.fromkeys([*named, *refuse.desktop_files(list(command), worktree)]))


def reported(report: Path) -> list[str]:
    """The JUnit report, and no kept test folder of a passed test: pytest deletes those as each test ends, not a check at its end."""
    return ["-o", "junit_family=xunit1", "-o", "tmp_path_retention_policy=failed", f"--junitxml={report}"]


def argv(command: Sequence[str], worktree: Path, report: Path) -> list[str]:
    return [*command, *(f"--ignore={path}" for path in refuse.desktop_files(list(command), worktree)), *reported(report)]


def alone(command: Sequence[str], test: str, report: Path) -> list[str]:
    """One test by itself, started the way the suite starts pytest."""
    words = list(command)
    return [*words[:words.index("pytest") + 1], "-q", "-p", "no:cacheprovider", *reported(report), test]


def node_id(case: ET.Element) -> str:
    """`tests/unit/x_test.py::TestA::test_b[c]` of an xunit1 case: the class is what its classname adds to the module."""
    file, name = case.get("file") or "", case.get("name") or ""
    module = file.removesuffix(".py").replace("/", ".")
    classes = (case.get("classname") or "").removeprefix(module).strip(".")
    return "::".join([file, *(classes.split(".") if classes else []), name])


def read(report: Path) -> Outcome:
    """What the JUnit report says. Raises OSError or ET.ParseError when there is none."""
    passed, failures = 0, {}
    for case in ET.parse(report).iter("testcase"):
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        if bad is not None:
            text = (bad.get("message") or bad.text or "").strip()
            test = node_id(case)
            failures.setdefault(test, Failure(test, " ".join(text.split())[:WIDTH], float(case.get("time") or 0)))
        elif case.find("skipped") is None:
            passed += 1
    return Outcome(passed, tuple(failures.values()))


def unfinished(rc: int, output: str, found: Outcome | None) -> str:
    """Why a run proves nothing, although it may name failures; '' when every selected test ended."""
    if rc == 124:
        return "it was stopped at its time limit"
    if stopped := STOPPED.search(output):
        return f"pytest stopped early: {stopped.group(1)}"
    if found is None:
        return f"it left no readable report (exit {rc})"
    if rc not in (0, 1) or (rc == 1) != bool(found.failures) or not found.passed:
        return f"exit {rc} with {found.passed} passed and {len(found.failures)} failed tests"
    return ""


def shown(failures: Sequence[Failure | dict[str, Any]], most: int = 20) -> str:
    rows = [f if isinstance(f, dict) else f.__dict__ for f in failures]
    lines = [f"  {row['test']}" + (f"\n      {row['message']}" if row.get("message") else "") for row in rows[:most]]
    return "\n".join([*lines, *([f"  and {len(rows) - most} more"] if len(rows) > most else [])])


# Asked in a worktree of Core with the commit its change starts at: does the pull request's CI run everything, or only what the
# change can affect? The answer is the one Core's CI gives itself: `selection` of scripts/ci_focus.py, where every doubt is
# the full run, and before it the two cases in which its workflow runs no Python tests at all (contexts.py; documents and the site).
ASK_CI = r'''
import json, re, subprocess, sys
from pathlib import Path
root, base = Path.cwd(), sys.argv[1]
SITE = r"docs/.*|[^/]*\.md|mkdocs\.yml|scripts/(site_[a-z_]+|check_docs)\.py|tests/unit/(site_[a-z_]+|docs_style|documentation)_test\.py"
def answer(full, why):
    print(json.dumps({"full": full, "why": why}))
    raise SystemExit(0)
def run(argv, text=None):
    return subprocess.run(argv, input=text, capture_output=True, text=True, check=True, timeout=120).stdout
sys.path.insert(0, str(root / "scripts"))
import ci_focus
changed = run(["git", "-c", "core.quotepath=off", "diff", "--name-only", "--no-renames", base, "HEAD"]).splitlines()
if changed and all(re.fullmatch(SITE, path) for path in changed):
    answer(False, "only documents and the site changed")
if len(changed) < 200:
    python = run([sys.executable, "-I", "scripts/contexts.py", "ci", "--checks", "python"], "".join(f"{path}\n" for path in changed))
    if "python=false" in python.split():
        answer(False, "its CI runs no Python tests for this change")
try:
    tests, _lanes, _why = ci_focus.selection(root, base)
except Exception as error:
    if type(error) not in (LookupError, SyntaxError):  # a doubt about the change is the same there; a slow git is this machine's
        raise
    answer(True, " ".join(str(error).split())[:160] or type(error).__name__)
answer(False, f"its CI runs only the {len(tests)} test files the change can affect")
'''


# The pre-push script of the Core repository, run without what receipts prove: the unit and integration tests of a suite
# receipt, the commands and test files that the check receipt of this commit lists, and the steps of make targets that the
# PR's CI requires. It only narrows the script's own answers (which unit tests, which early guards, which document and web
# steps, which make target); every other step runs as always, the structure ratchets that the Makefile adds to every push
# too. A script that no longer has them runs unchanged. The step that prepares the web app stays while a web step is left.
# No step left is said as a step that does nothing: an empty answer would mean the whole gate to the script. The steps of a
# make target are what `make -n` prints, here and for the targets of CI: compared word for word, never listed.
COVERED_PUSH = '''# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
import importlib.util, json, os, shlex, subprocess, sys
from pathlib import Path
proven, own = json.loads(sys.argv[1]), "tests/unit/scoped_checks_test.py"
suite, left_out, ran = proven["suite"], set(proven["left_to_ci"]), {tuple(argv) for argv in proven["ran"]}
files_ran, targets = set(proven["files"]), proven["targets"]
KEPT = ("confidential", "gitleaks")  # what must be known before anything is public is never left to CI
path = Path(sys.argv[2]).resolve()
sys.argv = sys.argv[2:]
sys.path.insert(0, str(path.parent))
spec = importlib.util.spec_from_file_location("core_scoped_checks", path)
hook = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = hook
exec(compile(path.read_bytes(), str(path), "exec"), hook.__dict__)
overrides, guards = getattr(hook, "python_overrides", None), getattr(hook, "early_guard_commands", None)
scoped = getattr(hook, "scoped_steps", None)
def covered(command):
    if tuple(command) in ran:
        return True
    files = [word.split("::")[0] for word in command if word.startswith("tests/")]
    return (suite and command[:3] == ["uv", "run", "pytest"] and bool(files)
            and all(file.startswith(("tests/unit/", "tests/integration/")) and file not in left_out for file in files))
words = lambda step: tuple(shlex.split(step.partition("=")[2]))
name = lambda step: step.lstrip("&").partition("=")[0]
STEPS = "scripts/steps.py"
def steps_in(command):
    shown = subprocess.run([command[0], "-n", *command[1:]], cwd=path.parents[1], capture_output=True, text=True, check=True, timeout=60)
    lines = [shlex.split(line) for line in shown.stdout.replace("\\\\\\n", " ").splitlines() if STEPS in line]
    return [step for line in lines for step in line[line.index(STEPS) + 1:]]
def unit_left(step):
    left = [word for word in words(step) if word not in files_ran]
    return f"unit={shlex.join(left)}" if any(word.startswith("tests/") for word in left) else ""
def command_left(changed, selected=None):
    command = whole_command(changed, selected)
    try:
        here, there = steps_in(command), {words(step) for target in targets for step in steps_in(["make", target])}
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        print(f"make does not tell its steps ({error}): every step runs", file=sys.stderr)
        return command
    if not here or not there:
        return command
    left = [step for step in here if any(word in step for word in KEPT) or (words(step) not in ran and words(step) not in there)]
    left = [step for step in (unit_left(step) if name(step) == "unit" else step for step in left) if step]
    print("left to the PR's CI or proven by the check: " + ", ".join(name(step) for step in here if name(step) not in map(name, left)), file=sys.stderr)
    return ["env", "STEPS_KEEP_GOING=1", "uv", "run", "--quiet", "--script", STEPS, left[0].lstrip("&"), *left[1:]] if left else ["true"]
whole_command = getattr(hook, "push_command", None)
if callable(whole_command) and ran and targets:
    hook.push_command = command_left
def steps_left(changed, **more):
    steps = scoped(changed, **more)
    if not steps:
        return steps
    left = [step for step in steps if words(step) not in ran]
    if any(name(step).startswith("web-") for step in left):
        left = [step for step in steps if step in left or name(step) == "web-prepare"]
    return left or ["check-receipt=true"]
if callable(scoped) and ran:
    hook.scoped_steps = steps_left
if callable(overrides) and callable(guards):
    if suite:
        hook.python_overrides = lambda changed, selected=None: overrides(changed, [own])
    hook.early_guard_commands = lambda changed: [command for command in guards(changed) if not covered(command)]
else:
    print("the push script changed: its unit tests run although a receipt covers them", file=sys.stderr)
os.chdir(path.parents[1])
try:
    hook.main()
except subprocess.CalledProcessError as error:
    sys.exit(error.returncode)
'''
