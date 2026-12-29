"""The checks of `sm check`: the cheap ones, for exactly what one Core head changes, before any review or push.

Nothing here knows which test belongs to which path. Three sources at the commit say it:
  the selector   Core's scripts/affected.py, as `sm head select` reads it: the tests of the changed paths (the docs
                 style test for a document or an ADR, the tests that import a changed module, the Vitest files of a
                 changed web file), or "the full set"
  the hook       Core's scripts/scoped_checks.py: which changed files are web files or documents (its own predicates),
                 the steps it runs for them (biome, the generated client, tsc, Vitest; the template, the generated
                 documents, typos, the Markdown tests), its early guards (the contract tests of a changed path) and its
                 type-check commands
  the standards  Core's scripts/preflight_standards.txt, else the setting `preflight_standards`

Checks, in the order they run (every one runs, so one pass names every finding). The cheap, deterministic ones come
first, so a loaded machine whose budget (120 s) ends early has still run the global consistency checks hosted CI fails on
(bead m1l9u: the lane cost table, the hygiene and standards tests); what the budget leaves is named "not run":
  tree        clean tree, head ahead of the base: the receipt is bound to the commit, so the commit must be what ran
  ruff        format, lint and spelling of the changed Python files
  hook        Core's hook answered for the changed paths; if it did not, its steps and guards are unknown and the run fails
  guards      the hook's early guards of the changed paths: Core's cheap consistency tests (the lane cost table for a
              changed integration file, the command hints for a changed command, the CI tests for a workflow change)
  parity      what PR CI fails on that the hook does not run: the lockfile (`uv lock --check`), the template
              (scripts/sync_template.py --check) and the import contracts (`uv run lint-imports`), each when a path it reads changed
  standards   the repository-wide standards tests
  docs        the hook's document steps when documents or the site's tooling changed
  types       the hook's type checks over the changed Python files only (never the whole project), on a Mac also as on Linux, when the change is not
              web, desktop, plugins or documents only; no slot or a timeout fails (never skipped)
  web         the hook's web steps when web files changed: lint, generated client, types, the selected Vitest files
  tests       the selector's tests of the changed paths
  bound       HEAD and the tree are still what the checks began with
Every test command runs as on a hosted runner without a git identity (GIT_CONFIG_GLOBAL=/dev/null): a test that needs
the developer's global git configuration fails here, not in CI (bead h1x3g).
Coverage and the whole-project type checks are not run here: PR CI enforces them before merge (owner decision 2026-11-21: fast local checks, CI is the gate). Every
step either runs or fails.
"""
from __future__ import annotations

import ast
import fnmatch
import functools
import itertools
import json
import re
import shlex
import shutil
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from steuermaschine.preflight import FAIL, SKIP, Preflight, Step

from ..lock_lib import refuse
from ..preflight_lib import head
from . import closest
from .budget import OverBudget

STEPS = ("tree", "ruff", "hook", "guards", "parity", "standards", "docs", "types", "web", "tests", "bound")
HOSTED_GIT = {"GIT_CONFIG_GLOBAL": "/dev/null"}  # what a hosted runner has: no global git configuration, so no identity
TIMED_OUT = 124  # the exit code of a command the run lock stopped at its time limit
FAST_SECONDS = 150  # every command of a fast check is stopped after this long: about two minutes, and a little margin
HEAVY_SECONDS = 600  # the whole Vitest suite runs alone in the heavy lane: beside three fast slots it outgrew FAST_SECONDS
VITEST_FILE = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$")
MERGED_WORKERS = 4  # the fast slot's worker cap: merged documentation pytest steps use all of it
EXACT_PYTEST_BATCH_FILES = 6  # keep focused commands small enough for their individual time cap
INTEGRATION_PYTEST_BATCH_FILES = 3  # real subprocesses and installation fixtures can fill the fast slot on their own
NO_SLOT = "a fast slot is free in a moment (`sm gate status` shows who holds them); run sm check again; do not bypass the run lock"
# Runs in the worktree's own interpreter: Core's hook answers for the changed paths; this code only asks.
PROBE = """
import importlib.util, json, sys
from pathlib import Path
wt, ask = Path(sys.argv[1]), json.loads(sys.argv[2])
try:
    spec = importlib.util.spec_from_file_location("core_scoped_checks", wt / "scripts" / "scoped_checks.py")
    hook = importlib.util.module_from_spec(spec)
    # Always inspect the current hook bytes, never a timestamp/size-matched pyc.
    exec(compile(Path(spec.origin).read_bytes(), spec.origin, "exec"), hook.__dict__)
    changed, picked, note = ask["changed"], ask["vitest"], ""
    docs = [p for p in changed if hook.is_document(p) or hook.is_docs_tooling(p)]
    web = [p for p in changed if p not in docs and hook.scoped_steps([p]) is not None]
    web_steps = []
    if web and picked is None:
        web_steps = hook.scoped_steps(web)
    elif web and not picked:
        web_steps = [s for s in hook.scoped_steps(web) if s != hook.web_test_step(None)]
    elif web:
        try:
            web_steps = hook.scoped_steps(web, web_test_files=" ".join(picked))
        except ValueError as why:
            web_steps, note = hook.scoped_steps(web), f"the hook does not take the selected Vitest files ({why}): every Vitest file ran"
    found = {"web": web_steps, "docs": hook.scoped_steps(docs) if docs else [], "guards": hook.early_guard_commands(changed),
             "web_files": web, "doc_files": docs, "note": note}
except Exception as why:
    found = {"error": f"{type(why).__name__}: {why}"}
print(json.dumps(found))
"""


@dataclass
class Plan:
    """What the head changes and what the three sources select for it."""

    changed: list[str] = field(default_factory=list)
    selector: str = ""  # core: the checkout's scripts/affected.py; port: the moved copy
    full: bool = False  # the selector cannot narrow this change
    pytest: list[str] | None = None  # the tests of the changed paths; None: the whole suite (nothing narrower is known)
    narrowed: str = ""  # how a full selection was narrowed, or why the whole unit suite runs
    error: str = ""  # the selection could not be made (Core's import graph failed): the run fails, nothing is guessed
    web: list[tuple[str, list[str]]] = field(default_factory=list)  # (step name, argv) of the hook's web steps
    docs: list[tuple[str, list[str]]] = field(default_factory=list)
    guards: list[list[str]] = field(default_factory=list)
    docs_in_guards: list[tuple[str, list[str]]] = field(default_factory=list)  # docs steps identical to an early guard: run once, as the guard
    web_files: list[str] = field(default_factory=list)
    docs_files: list[str] = field(default_factory=list)
    hook: str = ""  # why the hook's steps could not be read; "": they were
    note: str = ""
    extra: list[str] = field(default_factory=list)  # tests the caller added (--sel)
    named_web_tests: list[str] = field(default_factory=list)
    vitest_exact: bool = False
    web_deferred: bool = False
    pytest_exact: bool = False
    python_deferred: bool = False
    lanes: list[str] = field(default_factory=list)  # the e2e lanes the selector names: never run here
    ordered: bool = False  # `pytest` has the closest tests first
    not_covered: str = ""  # what Core's closest tests leave out, in its own words


@dataclass
class Ctx(head.Ctx):
    plan: Plan = field(default_factory=Plan)
    passed_guards: set[tuple[str, ...]] = field(default_factory=set)  # early guards that passed: a docs step identical to one is not run again
    ran: list[list[str]] = field(default_factory=list)  # the hook's own commands that passed, word for word: the push hook need not repeat them
    test_files: set[str] = field(default_factory=set)  # the Python test files that ran whole and passed
    dirty: str = ""  # `git status --porcelain` as the tree check saw it
    full: bool = False  # the hidden --full: the whole unit suite may run here, through the heavy lane
    budget: Any = None  # check_lib.budget.Budget: the wall time of the local run (None: no budget, as with --full)
    unrun: str = ""  # why a step that must run tests ran none of them: the run is never READY (exit 75)
    deferred: str = ""  # why the rest of the run is left to CI (the budget is spent); "": nothing was
    ci: list[str] = field(default_factory=list)  # what CI must run because it did not run here, one line each
    heavy: Any = None  # the gate of a whole-suite command (the heavy lane, one at a time under the load bars); None: `gate`


    def log(self, name: str, text: str) -> str:
        """Save failed command output outside the checkout, privately even with a permissive umask."""
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="sm-check-failure-",
                                             suffix=".log", dir=self.outdir, delete=False) as handle:
                handle.write(text)
                return handle.name
        except OSError as error:
            return f"unavailable (OS error {error.errno})"  # preserve the original failure and its tail


HARMLESS = tuple(map(re.compile, (r"-[xq]", r"-n (?:\d+|auto)", r"-p no:cacheprovider", r"-o junit_\w+=\w+", r"--(?:session-timeout|junit-?xml)=\S+",
                                  r"tests/[\w/]+_test\.py(?:::\S+)?")))
"""The words of a pytest command that leave no test out of a file it names; `-x` only ends a run that is red."""


def whole_test_files(argv: Sequence[object]) -> set[str]:
    """The Python test files a pytest command runs whole; none when it has a word that is not known to leave no test out."""
    words = [str(word) for word in argv]
    rest = words[words.index("pytest") + 1:] if "pytest" in words else []
    pairs = iter(rest)
    said = [f"{word} {next(pairs, '')}" if word in ("-n", "-p", "-o") else word for word in pairs]
    return {word for word in rest if re.fullmatch(r"tests/[\w/]+_test\.py", word)} if said and all(any(known.fullmatch(word) for known in HARMLESS) for word in said) else set()


def noting(c: Ctx, gate: Any) -> Any:
    """GATE, and the test files of each command that passed are kept in `c.test_files`."""
    def run(argv: Sequence[object], *args: Any, **more: Any) -> tuple[int, str]:
        rc, out = gate(argv, *args, **more)
        if rc == 0:
            c.test_files |= whole_test_files(argv)
        return rc, out

    return run


def steps_of(lines: list[str]) -> list[tuple[str, list[str]]]:
    """The hook's step lines (`"&name=command"`: & marks a step that may run beside the one before) as (name, argv)."""
    out = []
    for line in lines:
        name, _, command = str(line).lstrip("&").partition("=")
        if command.strip():
            out.append((name, shlex.split(command)))
    return out


def hook_facts(c: head.Ctx, changed: list[str], vitest: list[str] | None) -> tuple[dict[str, Any], str]:
    """What Core's own hook says about the changed paths -> (facts, why they could not be read)."""
    if not (c.wt / head.HOOK_SCRIPT).is_file():
        return {}, f"Core has no {head.HOOK_SCRIPT}"
    ask = json.dumps({"changed": changed, "vitest": vitest})
    rc, out = c.sh(["sh", "-c", 'exec "$@" 2>/dev/null', "sh", "uv", "run", "--quiet", "python", "-c", PROBE, str(c.wt), ask], cwd=c.wt)
    lines = [line for line in out.splitlines() if line.strip()]
    try:
        found = json.loads(lines[-1]) if rc == 0 and lines else None
    except ValueError:
        found = None
    if not isinstance(found, dict):
        return {}, f"{head.HOOK_SCRIPT} could not be asked (exit {rc})"
    if found.get("error"):
        return {}, f"{head.HOOK_SCRIPT} does not answer: {found['error']}"
    return found, ""


def plan(c: Ctx, selection: dict[str, Any], extra: list[str], *, web_tests: list[str] | None = None, vitest_exact: bool = False,
         pytest_exact: bool = False) -> Plan:
    """Bind the selector's answer and the hook's answer for the head's changed paths."""
    changed = c.changed()
    full = bool(selection.get("full")) or selection.get("pytest") == ["ALL"]
    p = Plan(changed=changed, selector=str(selection.get("selector", "")), full=full, extra=list(extra), lanes=list(selection.get("e2e_lanes") or []))
    if not full:
        p.pytest = list(selection.get("pytest") or [])
    else:
        narrow(c, p)
    vitest = selection.get("vitest") or []
    whole_web = vitest == ["ALL"]
    picked = None if whole_web else list(vitest)
    if vitest_exact:
        picked = web_tests
    elif web_tests:
        picked = list(dict.fromkeys([*(picked or []), *web_tests]))
    facts, p.hook = hook_facts(c, changed, picked)
    p.web, p.docs = steps_of(facts.get("web") or []), steps_of(facts.get("docs") or [])
    p.guards = [[str(word) for word in command] for command in facts.get("guards") or []]
    p.web_files, p.docs_files, p.note = list(facts.get("web_files") or []), list(facts.get("doc_files") or []), str(facts.get("note") or "")
    if web_tests and not p.hook:
        expected = {f"./{file.removeprefix('web/')}" for file in picked or []}
        targets = [{arg for arg in argv if arg.startswith("./")} for name, argv in p.web if name == "web-tests"]
        matched = targets == [expected] if vitest_exact else any(expected <= step_targets for step_targets in targets)
        if p.note or not matched:
            p.hook = p.note or "the hook did not select a Vitest step for the named files"
        else:
            p.named_web_tests = list(picked or [])
            p.vitest_exact = vitest_exact
            p.web_deferred = whole_web or (vitest_exact and not set(vitest).issubset(web_tests))
    p.pytest_exact = pytest_exact
    return p


def share_docs_guards(p: Plan) -> None:
    """Run an identical full-file docs tooling test once, as the early guard (which runs first, in the same check
    environment); the docs step names it."""
    docs = []
    for name, argv in p.docs:
        if (len(argv) == 9 and argv[:3] == ["uv", "run", "pytest"]
                and re.fullmatch(r"tests/unit/[\w/]+_test\.py", argv[3])
                and name == f"tooling-{Path(argv[3]).stem}"
                and argv[4:] == ["-n", "2", "-x", "-q", "--session-timeout=120"] and argv in p.guards):
            p.docs_in_guards.append((name, argv))
        else:
            docs.append((name, argv))
    p.docs = docs


def narrow(c: Ctx, p: Plan) -> None:
    """The selector says "everything". Core's own import graph (the push hook's selection) may still name the unit
    tests of the change; when it says ALL too, the whole unit suite runs; when it fails, the run fails."""
    mappable = [f for f in p.changed if not f.startswith(head.WEB_INPUTS)]
    if not mappable:
        p.pytest, p.narrowed = [], "the selector selects the full set; only web inputs changed, so no Python unit tests are selected"
        return
    near, p.not_covered = head.closest_selection(c, p.changed)
    if near is not None:
        p.pytest, p.ordered = near, True
        p.narrowed = f"the selector selects the full set; {head.RELATED_SCRIPT} names the {len(near)} test file(s) closest to the change"
        return
    if not (c.wt / head.RELATED_SCRIPT).is_file():
        p.narrowed = f"the selector selects the full set and Core has no {head.RELATED_SCRIPT} to narrow it: the whole unit suite runs"
        return
    picked, why = head.hook_selection(c, mappable)
    if why:
        p.pytest, p.error = [], why
    elif picked is None:
        p.narrowed = f"the selector and {head.RELATED_SCRIPT} both select everything: the whole unit suite runs"
    else:
        p.pytest, p.narrowed = picked, f"the selector selects the full set; {head.RELATED_SCRIPT} narrows the unit tests to {len(picked)} file(s)"


def module_names(path: str) -> tuple[str, str]:
    """(stem, dotted name) of a changed source file: `src/heinzel/web/auth.py` is ("auth", "heinzel.web.auth"); a package's
    `__init__.py` is named by its directory."""
    parts = Path(path.removeprefix("src/")).with_suffix("").parts
    parts = parts[:-1] if parts and parts[-1] == "__init__" else parts
    return (parts[-1] if parts else "", ".".join(parts))


def _named_owner(stem: str, name: str, package_init: bool) -> bool:
    if not name:
        return False
    exact = stem in (f"test_{name}", f"{name}_test")
    return exact if package_init else name in set(re.split(r"[_.]", stem)) or exact


def owning_tests(c: Ctx, files: list[str]) -> list[str]:
    """The selected tests that directly own a changed source module: the test file is named for the module
    (`test_x.py`, `x_test.py`, `test_x_*.py`) or imports it by its dotted name. Empty when no test owns a change."""
    owners = [(module_names(path), Path(path).name == "__init__.py") for path in production(c)]
    found = []
    for test in files:
        stem = Path(test).stem
        try:
            text = (c.wt / test).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        named = any(_named_owner(stem, name, package_init) for (name, _), package_init in owners)
        imports = any(
            dotted and (_imports_exact_package(text, dotted) if package_init else re.search(rf"(?<![\w.]){re.escape(dotted)}\b", text))
            for (_, dotted), package_init in owners
        )
        if named or imports:
            found.append(test)
    return found


def _imports_exact_package(text: str, dotted: str) -> bool:
    """A changed package initializer is owned by tests importing that package itself, not any descendant."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return False
    parent, _, leaf = dotted.rpartition(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(alias.name == dotted for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module == dotted or (node.module == parent and any(alias.name == leaf for alias in node.names))):
            return True
    return False


def production(c: Ctx) -> list[str]:
    """The Python files under src/ the head changes and keeps: what scoped coverage measures."""
    return [f for f in c.changed("src", filter_="d") if f.endswith(".py")]


def changed_unit_tests(c: Ctx) -> list[str]:
    """Changed pytest modules eligible for implicit local execution."""
    root = c.wt.resolve()
    return [
        path for path in c.plan.changed if path.startswith("tests/unit/")
        and (Path(path).match("test_*.py") or Path(path).match("*_test.py"))
        and (c.wt / path).is_file() and (c.wt / path).resolve().is_relative_to(root)
    ]


def selected_tests(c: Ctx) -> list[str]:
    """The selector's tests plus the caller's, without the ones a hook step already runs by name."""
    hooks = [argv for _, argv in [*c.plan.web, *c.plan.docs]] + c.plan.guards
    hook_words = {word for argv in hooks for word in argv}
    # A non-pytest command may mention a test as data. It does not own an explicitly requested pytest run.
    verified_hook_files = {file for argv in hooks for file in hook_pytest_files(c, argv)}
    files = dict.fromkeys([*(c.plan.pytest or []), *c.plan.extra, *changed_unit_tests(c)])
    return [t for t in files if (t not in hook_words or (t in c.plan.extra and t not in verified_hook_files)) and (c.wt / t).exists()]


def defer_locked(c: Ctx, s: Step, files: list[str]) -> list[str]:
    """FILES without the test files the run lock refuses on this machine (`refuse.desktop_refusal`, asked per file, so
    nothing else is ever left out here): each is named as deferred to CI instead of failing the run."""
    locked = [name for name in files if (c.wt / name).is_file() and refuse.desktop_refusal(["pytest", name], c.wt)]
    for name in locked:
        c.ci.append(f"{name} (the run lock refuses it on this machine)")
        s.warn(f"{name} is not run here, the run lock refuses it on this machine: left to PR CI")
    if locked:
        c.plan.python_deferred = True
    return [name for name in files if name not in locked]


# ---- steps ---------------------------------------------------------------------------------------------------------

BACKUP_GLOBS = ("*.orig", "*.rej", "*-e", "*.BACKUP.*", "*.LOCAL.*", "*.BASE.*", "*.REMOTE.*")
_MARK_OPEN, _MARK_CLOSE = re.compile(r"^<{7} ", re.M), re.compile(r"^>{7} ", re.M)


def has_conflict_markers(text: str) -> bool:
    """A conflict block: an opening and a closing marker line (a lone `=======` is a Markdown or RST underline)."""
    return bool(_MARK_OPEN.search(text) and _MARK_CLOSE.search(text))


def is_backup_name(path: str, tracked: set[str]) -> bool:
    """`x.orig`, `x.rej`, `x.BACKUP.1`, `x.LOCAL.2`; and `x.py-e` (a sed -i backup) only beside a tracked `x.py`."""
    name = path.rsplit("/", 1)[-1]
    if path.endswith("-e"):
        return path[:-2] in tracked
    return any(fnmatch.fnmatch(name, g) for g in BACKUP_GLOBS if g != "*-e")


def conflict_leftovers(c: Ctx, s: Step) -> None:
    """Fail on conflict markers in the files this head changed (so fixtures and docs that show markers on the base stay
    allowed) and in untracked, not-ignored files; fail on a changed backup file; warn on any backup file, ignored or not."""
    changed = [p for p in c.changed(filter_="ACMR") if (c.wt / p).is_file()]
    untracked = [p for p in c.git("ls-files", "--others", "--exclude-standard")[1].splitlines() if p.strip()]
    tracked = {p for p in c.git("ls-files")[1].splitlines() if p.strip()}
    for path in dict.fromkeys([*changed, *untracked]):
        try:
            text = (c.wt / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if has_conflict_markers(text):
            s.fail(f"{path} contains a conflict marker block (<<<<<<< ... >>>>>>>)", f"resolve the conflict in {path} (or delete the file if it is a leftover); markers on the base are not flagged")
    backups = {p for p in c.git("ls-files", "--others", "--", *(f":(glob)**/{g}" for g in BACKUP_GLOBS))[1].splitlines() if p.strip()}
    backups |= {p for p in tracked if is_backup_name(p, tracked)}
    for path in sorted(p for p in backups if is_backup_name(p, tracked)):
        if path in changed:
            s.fail(f"{path} is a backup/merge leftover tracked by this head", f"git rm {path}")
        else:
            s.warn(f"stray backup file {path} (tracked, untracked or ignored): delete it if it is a leftover")


def step_tree(c: Ctx) -> Step:
    s = Step("tree")
    conflict_leftovers(c, s)
    dirty = c.dirty = c.git("status", "--porcelain")[1].strip()
    if dirty:
        s.fail(f"working tree is not clean ({len(dirty.splitlines())} paths, first: {dirty.splitlines()[0].strip()})",
               "commit the change (or remove the stray files): the receipt is bound to the commit, so the commit must be what was checked")
    ahead = c.git("rev-list", "--count", f"{head.BASE}..HEAD")[1].strip()
    if not ahead.isdigit() or ahead == "0":
        s.fail("the head has no commit of its own over the base", "commit the change on the branch; there is nothing to check")
    s.detail = f"{ahead or '?'} commit(s), {len(c.plan.changed)} changed path(s)"
    return s


def step_ruff(c: Ctx) -> Step:
    s = Step("ruff")
    files = [f for f in c.changed(filter_="ACMR") if f.endswith(".py") and (c.wt / f).is_file()]
    if not files:
        s.detail = "no Python file changed"
        return s
    for name, cmd in (("format", ["uv", "run", "ruff", "format", "--check", "--force-exclude", "--", *files]),
                      ("lint", ["uv", "run", "ruff", "check", "--no-fix", "--force-exclude", "--", *files])):
        rc, out = c.sh(cmd, cwd=c.wt)
        if rc != 0:
            s.fail(f"ruff {name} failed on the changed files (exit {rc}); log {c.log(name, out)}\n{head.tail(out)}", "`make format` fixes the format and what ruff can fix; fix the rest in the source")
    rc, out = c.sh(["uv", "run", "typos", "--force-exclude", "--", *files], cwd=c.wt)
    if rc != 0:
        s.fail(f"typos failed on the changed Python files (exit {rc}); log {c.log('typos', out)}\n{head.tail(out)}",
               "correct the spelling or use the repository's spelling allow-list")
    s.detail = f"{len(files)} changed Python file(s): format, lint and spelling clean" if s.status != FAIL else ""
    return s


def verify_named_vitest(report: Path, expected: list[str], root: Path, *, exact: bool) -> None:
    """Require passing bodies in all selected files, and no extra files for exact selection."""
    data = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("success") is not True or not isinstance(results := data.get("testResults"), list):
        raise ValueError("the Vitest JSON report is invalid or unsuccessful")
    actual = []
    for result in results:
        if not isinstance(result, dict) or not isinstance(name := result.get("name"), str):
            raise ValueError("the Vitest JSON report contains an invalid file entry")
        assertions = result.get("assertionResults")
        if result.get("status") != "passed" or not isinstance(assertions, list):
            raise ValueError("a reported Vitest file did not pass")
        statuses = [assertion.get("status") if isinstance(assertion, dict) else None for assertion in assertions]
        if "passed" not in statuses or any(status not in ("passed", "pending", "todo", "skipped") for status in statuses):
            raise ValueError("a reported Vitest file has no passing test or contains a failed test")
        actual.append(Path(name))
    observed = set(actual)
    requested = {root / name for name in expected}
    if len(observed) != len(actual) or not requested.issubset(observed):
        raise ValueError("the reported Vitest inventory contains duplicate files or omits a selection")
    if exact and requested != observed:
        raise ValueError("the reported Vitest file inventory differs from the exact selection")


def run_named_vitest(c: Ctx, argv: list[str]) -> tuple[int, str]:
    with tempfile.TemporaryDirectory(prefix="sm-vitest-") as directory:
        report = Path(directory) / "results.json"
        command = [*argv, "--reporter=default", "--reporter=json", f"--outputFile.json={report}"]
        rc, out = c.gate(command, cwd=c.wt)
        if rc == 0:
            try:
                verify_named_vitest(report, c.plan.named_web_tests, c.wt, exact=c.plan.vitest_exact)
            except (OSError, ValueError) as error:
                return 1, f"{out}\nnamed Vitest evidence: {error}"
        return rc, out


def hook_pytest_files(c: Ctx, argv: list[str]) -> set[str]:
    """The named files in a direct Core pytest hook whose original invocation can provide file evidence."""
    if argv[:3] != ["uv", "run", "pytest"] and argv[:len(head.PYTEST_MODULE)] != head.PYTEST_MODULE:
        return set()
    return set(c.plan.extra).intersection(argv)


def run_named_pytest(c: Ctx, argv: list[str], expected: set[str]) -> tuple[int, str]:
    """Use the selected pytest session to verify at least one passing case in each requested file."""
    with tempfile.TemporaryDirectory(prefix="sm-pytest-") as directory:
        report = Path(directory) / "results.xml"
        # Core's guards and documentation steps do not request JUnit. Preserve a future hook's own artifact.
        if any(arg.split("=", 1)[0] in ("--junitxml", "--junit-xml") for arg in argv):
            return 1, "cannot collect named-file evidence without overriding the hook's own JUnit report"
        rc, out = c.gate([*argv, "-o", "junit_family=xunit1", f"--junitxml={report}"], cwd=c.wt)
        if rc:
            return rc, out
        try:
            cases = ET.parse(report).iterfind(".//testcase")
            passing = {
                (c.wt / path).resolve() for case in cases if (path := case.get("file"))
                and not any(child.tag in {"skipped", "failure", "error"} for child in case)
            }
        except (ET.ParseError, OSError, ValueError) as error:
            return 1, f"{out}\nnamed pytest evidence: {error}"
        missing = sorted(file for file in expected if (c.wt / file).resolve() not in passing)
        if missing:
            return 1, f"{out}\nnamed pytest evidence: pytest reported no passing case from {', '.join(missing)}"
        return rc, out


def whole_vitest(name: str, argv: list[str]) -> bool:
    """The hook's web-tests step without a test file: the whole Vitest suite, one command."""
    return name == "web-tests" and not any(VITEST_FILE.search(arg) for arg in argv)


def pytest_parts(argv: list[str]) -> tuple[list[str], list[str]] | None:
    """(test files, flags) of a plain `uv run pytest FILE... FLAGS` command, or None for any other shape."""
    if argv[:3] != ["uv", "run", "pytest"]:
        return None
    rest = argv[3:]
    files = list(itertools.takewhile(lambda a: re.fullmatch(r"tests/[\w/]+_test\.py", a), rest))
    flags = rest[len(files):]
    return (files, flags) if files and all(a.startswith("-") or a.isdigit() for a in flags) else None


def merge_pytest(steps: list[tuple[str, list[str]]]) -> list[tuple[str, list[str]]]:
    """Neighbouring plain pytest steps with the same flags become one command (at most EXACT_PYTEST_BATCH_FILES files):
    each `uv run pytest` start, import and collection costs seconds, and one session spreads the files over MERGED_WORKERS
    workers (m1l9u: seven documentation tooling steps took 90 s one by one). Every file still runs, and a failure names
    the merged steps."""
    groups: list[list[tuple[str, list[str]]]] = []  # runs of steps that may share one session
    for step in steps:
        parts = pytest_parts(step[1])
        last = pytest_parts(groups[-1][-1][1]) if groups else None
        held = sum(len((pytest_parts(argv) or ([], []))[0]) for _, argv in groups[-1]) if groups else 0
        if parts and last and last[1] == parts[1] and held + len(parts[0]) <= EXACT_PYTEST_BATCH_FILES:
            groups[-1].append(step)
        else:
            groups.append([step])
    out: list[tuple[str, list[str]]] = []
    for group in groups:
        if len(group) == 1:
            out.extend(group)
            continue
        files = [f for _, argv in group for f in (pytest_parts(argv) or ([], []))[0]]
        flags = list((pytest_parts(group[0][1]) or ([], []))[1])
        if "-n" in flags and flags.index("-n") + 1 < len(flags) and flags[flags.index("-n") + 1].isdigit():
            flags[flags.index("-n") + 1] = str(max(MERGED_WORKERS, int(flags[flags.index("-n") + 1])))
        out.append(("+".join(name for name, _ in group), ["uv", "run", "pytest", *files, *flags]))
    return out


def run_steps(c: Ctx, s: Step, steps: list[tuple[str, list[str]]], fix: str, *, own_evidence: bool = False) -> None:
    """own_evidence: the caller collects and verifies its own pytest report, so no named-file report is added.
    The whole Vitest suite never runs in a fast slot: beside other suites it timed out there; it takes the heavy lane."""
    failures = len(s.failures)
    for name, argv in merge_pytest(steps):
        if name == "web-tests" and c.plan.named_web_tests:
            rc, out = run_named_vitest(c, argv)
        elif c.heavy is not None and whole_vitest(name, argv):
            rc, out = c.heavy(argv, cwd=c.wt)
        elif not own_evidence and (expected := hook_pytest_files(c, argv)):
            rc, out = run_named_pytest(c, argv, expected)
        else:
            rc, out = c.gate(argv, cwd=c.wt)
        if rc == 75:
            s.fail(f"the run lock gave no slot for {name} (exit 75 = WAIT)", NO_SLOT)
            return
        if rc != 0:
            log = c.log(name, out)
            s.fail(f"{name} failed (exit {rc}): `{shlex.join(argv)}`{'; log ' + log if log else ''}\n{head.tail(out)}", fix)
    if len(s.failures) == failures:
        c.ran += [argv for _, argv in steps]


PREK_PIN = re.compile(r'^PREK="([^"]+)"\s*$', re.M)  # the prek a prek-generated git hook calls first
GIT_HOOKS = ("pre-commit", "pre-push", "commit-msg")


def resolvable(pin: str) -> bool:
    """A prek pin a hook can run: an existing file, or a bare command name found on PATH."""
    if "/" not in pin:
        return shutil.which(pin) is not None
    return Path(pin).is_file()


def stale_hooks(c: Ctx) -> list[str]:
    """The git hooks of the worktree (core.hooksPath, else the shared hooks directory) whose pinned prek is gone, as when
    the worktree whose virtual environment held it was deleted. Unreadable hooks are not judged here."""
    rc, out = c.git("rev-parse", "--path-format=absolute", "--git-path", "hooks")
    if rc or not out.strip():
        return []
    where = Path(out.strip().splitlines()[0])
    stale = []
    for name in GIT_HOOKS:
        try:
            text = (where if where.is_absolute() else c.wt / where).joinpath(name).read_text()
        except (OSError, UnicodeDecodeError):
            continue
        if any(not resolvable(pin) for pin in PREK_PIN.findall(text)):
            stale.append(name)
    return stale


def step_hook(c: Ctx) -> Step:
    """Core's hook must answer: it alone knows the web steps, the document steps and the early guards of the changed
    paths. A hook that is missing, fails or says something else leaves them unknown, and unknown is not green. The git
    hooks of every worktree must call a prek that exists (bead mgis)."""
    s = Step("hook")
    if stale := stale_hooks(c):
        s.fail(f"the git hook(s) {', '.join(stale)} call a prek that no longer exists (the environment that held it was deleted)",
               "reinstall the hooks from the main checkout against a prek that stays (`uv tool install prek`); never skip them")
    if c.plan.hook:
        return s.fail(f"{c.plan.hook}: the web steps, the document steps and the early guards of this head are unknown",
                      f"run `uv run python {head.HOOK_SCRIPT} --help` in the worktree and fix the cause; without the hook's answer no receipt is written")
    if s.status != FAIL:
        s.detail = f"{head.HOOK_SCRIPT} answered: {len(c.plan.web_files)} web file(s), {len(c.plan.docs_files)} document(s), {len(c.plan.guards)} early guard command(s)"
    return s


def step_guards(c: Ctx) -> Step:
    """The hook's early guards of the changed paths, before every slower step: Core's own cheap consistency tests (which
    paths need which guard is Core's scripts/scoped_checks.py at the commit; never listed here)."""
    s = Step("guards")
    if c.plan.hook:
        return Step("guards", SKIP, "not run: the hook did not answer (see the hook check)")
    if not c.plan.guards:
        s.detail = "no early guard for the changed paths"
        return s
    for argv in c.plan.guards:
        failures = len(s.failures)
        run_steps(c, s, [("the hook's early guard", argv)], "fix the code, never the test: the push hook runs these guards before anything else")
        if len(s.failures) == failures:
            c.passed_guards.add(tuple(argv))
    s.detail = f"{len(c.plan.guards)} early guard command(s) green" if s.status != FAIL else ""
    return s


PARITY = (  # (name, regex of the paths it reads, argv, the script it needs in the checkout, fix)
    ("lock", r"(.*/)?(pyproject\.toml|uv\.lock)", ["uv", "lock", "--check"], "", "`uv lock` and commit the lockfile"),
    ("template", r"Makefile|pyproject\.toml|\.github/workflows/ci\.yml|template/.*|\.gitignore|src/heinzel/bootstrap_pyyaml\.py|scripts/(sync_template\.py|template_.*)",
     ["uv", "run", "--script", "scripts/sync_template.py", "--check"], "scripts/sync_template.py", "`make template-sync`; commit only the template lines of this change"),
    ("contracts", r".*\.py|pyproject\.toml", ["uv", "run", "lint-imports"], "", "fix the import the contract names; never loosen the contract"),
)


def step_parity(c: Ctx) -> Step:
    """The checks of the PR's lint job that Core's hook leaves out, for the paths each one reads."""
    s = Step("parity")
    ran = []
    for name, reads, argv, script, fix in PARITY:
        if (script and not (c.wt / script).is_file()) or not any(re.fullmatch(reads, f) for f in c.plan.changed):
            continue
        run_steps(c, s, [(name, argv)], fix)
        ran.append(name)
    s.detail = (f"{', '.join(ran)} green" if ran else "no path changed that the lock, template or contracts read") if s.status != FAIL else ""
    return s


def hook_step(name: str, files: str, fix: str) -> Any:
    """A check that runs the hook's own steps for one kind of changed file (`web`, `docs`); the hook says which files those are."""

    def step(c: Ctx) -> Step:
        s = Step(name)
        steps, touched = getattr(c.plan, name), getattr(c.plan, f"{name}_files")
        if c.plan.hook:
            return Step(name, SKIP, "not run: the hook did not answer (see the hook check)")
        shared = [label for label, _ in c.plan.docs_in_guards] if name == "docs" else []
        if not steps and not shared:
            s.detail = f"no {files} changed"
            return s
        reused = [(label, argv) for label, argv in steps if tuple(argv) in c.passed_guards]  # passed as an early guard in this run
        if reused:
            s.data["reused_from_guards"] = [argv for _, argv in reused]
            shared += [label for label, _ in reused]
            steps = [step for step in steps if step not in reused]
        run_steps(c, s, steps, fix)
        if name == "web" and c.plan.note:
            s.warn(c.plan.note)
        if name == "web" and c.plan.web_deferred:
            c.ci.append("the whole Vitest suite")
            s.warn("PR CI must run the whole Vitest suite.")
        if s.status != FAIL:
            details = [f"{', '.join(n for n, _ in steps)} green"] if steps else []
            if shared:
                details.append(f"{', '.join(shared)} ran as early guards")
            s.detail = f"{len(touched)} changed {files}: {', '.join(details)}"
        if s.detail and name == "web" and c.plan.named_web_tests:
            s.detail += " (named Vitest files: " + ", ".join(c.plan.named_web_tests) + ")"
        return s

    return step


def verify_exact_pytest(report: Path, expected: list[str]) -> None:
    """Require a successful executed case in each requested file and no cases elsewhere."""
    root = ElementTree.parse(report).getroot()
    if root.tag != "testsuites":
        raise ValueError("the pytest JUnit report has an unexpected root")
    cases = root.findall("./testsuite/testcase")
    actual, passed = set(), set()
    for case in cases:
        actual.add(case.get("file"))
        if case.find("failure") is not None or case.find("error") is not None:
            raise ValueError("a reported pytest case failed")
        if case.find("skipped") is None:
            passed.add(case.get("file"))
    if actual != set(expected) or actual != passed:
        raise ValueError("the pytest report must contain passing cases for exactly the requested files")


def pytest_batches(files: list[str], other_limit: int) -> list[list[str]]:
    """Exactly named files, by number. Keep the input order within each group; smaller integration batches come last."""
    integration: list[str] = []
    other: list[str] = []
    for file in files:
        (integration if Path(file).parts[:2] == ("tests", "integration") else other).append(file)
    batches: list[list[str]] = []
    for group, limit in ((other, other_limit), (integration, INTEGRATION_PYTEST_BATCH_FILES)):
        count = (len(group) + limit - 1) // limit
        batches.extend(group[i * len(group) // count:(i + 1) * len(group) // count] for i in range(count))
    return batches


def exact_pytest(c: Ctx, s: Step) -> Step:
    files = c.plan.extra
    automatic = set(c.plan.pytest or []) | set(changed_unit_tests(c))
    c.plan.python_deferred = c.plan.full or c.plan.pytest is None or not automatic.issubset(files)
    if c.plan.python_deferred:
        c.ci.append("automatic Python test selection")
        s.warn("the complete automatic Python test selection requires full hosted PR CI")
    selected, files = files, defer_locked(c, s, files)
    verified: list[str] = []
    with tempfile.TemporaryDirectory(prefix="sm-pytest-") as directory:
        batches = pytest_batches(files, EXACT_PYTEST_BATCH_FILES)
        for index, batch in enumerate(batches, start=1):
            report = Path(directory) / f"results-{index}.xml"
            argv = [*head.PYTEST_FILES_CMD,
                    "-o", "junit_family=xunit1", f"--junitxml={report}", "--", *batch]
            label = f"exact pytest {index} of {len(batches)}"
            try:
                run_steps(c, s, [(label, argv)], "fix the failing tests before taking a check receipt", own_evidence=True)
            except OverBudget:
                if s.status == FAIL:
                    break
                raise
            if s.status == FAIL:
                break
            try:
                verify_exact_pytest(report, batch)
            except (OSError, ValueError, ElementTree.ParseError) as error:
                s.fail(f"invalid exact pytest evidence ({label}, {', '.join(batch)}): {error}",
                       "run the named files and confirm that every file has a passing test")
                break
            verified.extend(batch)
            if c.budget:
                c.budget.ensure()
    if c.plan.lanes:
        s.warn(f"e2e lanes the selector names are not run here: {', '.join(c.plan.lanes)}")
    s.data.update(tests=selected, verified_files=verified, guards=len(c.plan.guards), selector=c.plan.selector, unit_suite=False)
    if len(files) != len(selected):
        s.data.update(tests_ran=len(files), tests_selected=len(selected))
    if s.status != FAIL:
        s.detail = f"{len(files)} exact Python test file(s)"
    return s


def run_selected_tests(c: Ctx, s: Step, files: list[str], costs: closest.Costs) -> None:
    """Run named files with their own evidence, stopping the selection at the first new failed batch."""
    explicit = set(c.plan.extra)
    named = [file for file in files if file in explicit]
    remaining = [file for file in files if file not in explicit]
    failures = len(s.failures)
    for batch in closest.batches(named, costs):
        run_steps(c, s, [("named tests", [*head.PYTEST_FILES_CMD, *batch])], "fix the named test or its selection")
        if len(s.failures) > failures:
            return
    for batch in closest.batches(remaining, costs):
        head.run_tests(c, s, "selected", batch, workers=closest.WORKERS)
        if len(s.failures) > failures:
            return


def step_tests(c: Ctx) -> Step:
    s = Step("tests")
    missing = [
        name for name in c.plan.extra
        if Path(name).is_absolute() or name.startswith("-")
        or re.fullmatch(r"(?:test_.+|.+_test)\.py", Path(name).name) is None
        or not (c.wt / name).is_file() or not (c.wt / name).resolve().is_relative_to(c.wt.resolve())
        or (c.plan.pytest_exact and (c.wt / name).resolve() != c.wt.resolve() / name)
        or (c.plan.pytest_exact and Path(name).as_posix() != name)
    ]
    if missing:
        return s.fail(f"named Python test files are missing or outside the worktree: {', '.join(missing)}",
                      "correct the Python test paths in the --sel file")
    if c.plan.error:
        s.fail(c.plan.error, "run it by hand in the worktree and fix the cause; the tests of a change are never guessed")
    if c.plan.pytest_exact:
        return exact_pytest(c, s)
    whole = c.plan.pytest is None
    files = selected_tests(c)
    if not files and (src := production(c)):  # no coverage is measured here, but a src/ change with no test still never passes
        s.fail(f"{len(src)} file(s) under src/ changed and no test is selected for them ({c.plan.error or c.plan.narrowed or 'the selector names none'})",
               'write the tests of the changed files, or name the covering ones: --sel FILE with {"python": [test files]}')
    if whole and not c.full:  # nothing narrows the change: the whole suite is PR CI's job, never run on this machine without --full
        c.ci.append("the whole unit suite")
        s.warn(f"{c.plan.narrowed}: the whole unit suite runs on PR CI, not here (a full local run is the coordinator's call: sm check --full)")
    elif whole:
        inside = refuse.desktop_files(head.UNIT_SUITE, c.wt)
        defer_locked(c, s, inside)  # one such file in it, and the run lock refuses the whole suite
        rc, out = c.gate([*head.UNIT_SUITE, *(f"--ignore={path}" for path in inside)], cwd=c.wt)
        if rc != 0:
            outcome = "got no slot (exit 75 = WAIT)" if rc == 75 else f"was refused or failed (exit {rc})"
            s.fail(f"{c.plan.narrowed}; it {outcome}; log {c.log("unit-suite", out)}\n{head.tail(out)}",
                   "fix the failing tests; when the run lock refuses the whole suite on this machine, the coordinator runs `sm check WORKTREE --allow-full`")
    if c.plan.narrowed and not whole:
        s.warn(c.plan.narrowed + (f"; not covered: {c.plan.not_covered}" if c.plan.not_covered else "; integration tests of the change run on CI"))
    elif c.plan.narrowed and c.full:
        s.warn(c.plan.narrowed)
    if c.plan.not_covered:
        c.ci.append(f"what no selected test covers: {c.plan.not_covered}")
    costs = closest.read(c.wt)
    passed = [file for file in files if file in c.test_files]  # whole and green a moment ago, among the standards tests
    todo = [file for file in files if file not in c.test_files]
    always = {*c.plan.extra, *changed_unit_tests(c)}
    files_run, left = closest.fitting(todo, costs, always)
    if left and not c.plan.ordered:  # the change's own tests first, then by distance when Core can say it
        own = set(owning_tests(c, todo))
        rank = {file: place for place, file in enumerate(head.closest_selection(c, c.plan.changed)[0] or [])}
        files_run, left = closest.fitting(sorted(todo, key=lambda file: (file not in own, rank.get(file, len(rank)))), costs, always)
    owned = not left or bool(owning_tests(c, [*passed, *files_run]))
    if not owned and not c.plan.ordered and not always.intersection(files):
        files_run, left = [], todo
        c.unrun = (f"{len(files)} selected test files take over {closest.SECONDS / 60:.0f} min, and no test owns a changed module "
                   "or was eligible as a changed or named test")
        s.warn(f"no receipt: {c.unrun}")
    elif not owned:
        c.plan.python_deferred = True  # none of the change's own tests ran here: the pull request must run them all
    if left:
        c.ci.append(closest.left_out(files, left, costs))
    if left and not c.unrun:
        s.warn(f"{len(files)} test files are selected, about {costs.minutes(files):.0f} min: the closest that fit {closest.SECONDS / 60:.0f} min run here, "
               f"{len(left)} are left to PR CI")
    unlocked = defer_locked(c, s, files_run)
    refused = len(files_run) - len(unlocked)
    if left and refused and not unlocked and not passed:
        c.unrun = "the run lock refused every selected test file that fits the time"
        s.warn(f"no receipt: {c.unrun}")
    if c.budget is not None and unlocked:
        c.budget.allow(sum(closest.START_SECONDS + sum(map(costs.of, batch)) / closest.WORKERS for batch in closest.batches(unlocked, costs)))
    run_selected_tests(c, s, unlocked, costs)
    if c.plan.lanes:
        s.warn(f"e2e lanes the selector names are not run here: {', '.join(c.plan.lanes)}")
    s.data.update(tests=files, guards=len(c.plan.guards), selector=c.plan.selector, unit_suite=whole and c.full)
    where = f"{len(files)} selected test file(s)" + (f", {len(passed)} of them among the standards tests" if passed else "")
    if left or refused:  # the receipt and the approval say how many ran here, and which did not
        ran = len(passed) + len(unlocked)
        s.data.update(tests_ran=ran, tests_selected=len(files), left_out=left)
        why_left = [*([f"over {closest.SECONDS / 60:.0f} min"] if left else []), *(["refused by the run lock"] if refused else [])]
        where = f"{ran} of {len(files)} selected test file(s) ran, {len(files) - ran} deferred to PR CI ({', '.join(why_left)})"
    suite = "the whole unit suite, " if whole and c.full else "the whole unit suite left to PR CI, " if whole else ""
    s.detail = f"{suite}{where}" if s.status != FAIL else ""
    return s


SCOPE_KEYS = {"mypy": ("mypy", "files"), "pyright": ("pyright", "include")}
"""Where each type checker's own configuration names what it checks: an explicit file list overrides that scope."""


def typed_scope(wt: Path, name: str) -> list[str] | None:
    """The paths the project's configuration has `name` check (pyproject.toml `[tool.mypy] files`, `[tool.pyright]
    include`); None when it names none, or the configuration cannot be read (then every changed file is passed)."""
    if name not in SCOPE_KEYS:
        return None
    try:
        tool = tomllib.loads((wt / "pyproject.toml").read_text(encoding="utf-8")).get("tool", {})
    except (OSError, tomllib.TOMLDecodeError):
        return None
    section, key = SCOPE_KEYS[name]
    found = tool.get(section, {}).get(key)
    paths = [found] if isinstance(found, str) else found
    return [str(path).rstrip("/") for path in paths] if isinstance(paths, list) and paths else None


PLATFORM = sys.platform  # a test replaces it
FOR_LINUX = {"mypy": ["--platform", "linux", "--cache-dir", ".mypy_cache/linux"], "pyright": ["--pythonplatform", "Linux"]}
"""What has a type checker judge the code as on Linux, where CI runs it. mypy gets a cache of its own: it drops a cache made for another platform."""


def type_runs(name: str, cmd: list[str]) -> list[tuple[str, list[str]]]:
    """The runs of one type checker, each with its name: as on this machine and, where that is no Linux, once more as on Linux. What
    is there on one of them only (`os.setns`, a branch on `sys.platform`) is an error, or an ignore too many, on the other."""
    more = FOR_LINUX.get(name)
    return [(name, cmd), *([(f"{name} for Linux", [*cmd, *more])] if more and not PLATFORM.startswith("linux") else [])]


def in_scope(files: list[str], scope: list[str] | None) -> list[str]:
    """The files inside the checker's own scope: passed by name, a file outside it would be checked anyway."""
    if scope is None:
        return files
    return [f for f in files if any(f == root or f.startswith(root + "/") for root in scope)]


def step_types(c: Ctx) -> Step:
    """The hook's type checks over the changed Python files only, on a Mac also as on Linux (PR CI's lint job runs them over the whole project:
    an owner decision, 2026-11-21). A gating step: a command with no slot (75) or at its time limit (124) FAILS, so a busy
    machine never yields a green receipt with the type checks unrun."""
    s = Step("types")
    changed = c.changed(filter_="ACMRD")
    if not [f for f in changed if not head.TYPES_EXEMPT.match(f)]:
        s.detail = "only documents, web/, desktop/ or plugins/ changed: the hook runs no type check"
        return s
    files = [f for f in c.changed(filter_="ACMR") if f.endswith(".py") and not head.TYPES_EXEMPT.match(f) and (c.wt / f).is_file()]
    if not files:
        s.detail = "no Python file was added or changed (only deletions or other files): nothing to type-check here"
        return s
    commands, read = head.hook_types(c.wt)
    if not read:
        s.warn(f"could not read TYPES from {head.HOOK_SCRIPT}: the default mypy and pyright commands ran")
    checked, typed = [], set()
    for name, cmd in commands:
        scoped = in_scope(files, typed_scope(c.wt, name))
        if not scoped:
            continue  # nothing it would check over the project changed: it checks none of these files either
        typed.update(scoped)
        for label, argv in type_runs(name, cmd):
            checked.append(label)
            rc, out = c.gate([*argv, *scoped], cwd=c.wt)
            if rc in (75, TIMED_OUT):
                s.fail(f"{label} {'got no slot' if rc == 75 else 'ran out of time'} (exit {rc}): the type check did not run",
                       NO_SLOT if rc == 75 else "run sm check again when the machine is less busy; a type check that did not run is never a pass")
            elif rc != 0:
                log = c.log(label.replace(" ", "-"), out)
                s.fail(f"{label} failed on the changed files (exit {rc}){'; log ' + log if log else ''}\n{head.tail(out)}",
                       f"fix the reported errors (`{' '.join([*argv, *scoped])}` reproduces; pyright reportPrivateUsage: no access to a `_name` of another module)")
            if rc != 0:
                break  # as on Linux it would mostly say the same again; the next run says what only Linux shows
    if s.status != FAIL and not checked:
        s.detail = f"no changed Python file is in the type checkers' configured scope ({len(files)} outside it): nothing to type-check here"
    elif s.status != FAIL:
        s.detail = f"{', '.join(checked)} clean over {len(typed)} changed Python file(s) in their scope; the whole project is PR CI's job"
    return s


def step_bound(c: Ctx) -> Step:
    s = Step("bound")
    now, dirty = c.git("rev-parse", "HEAD")[1].strip(), c.git("status", "--porcelain")[1].strip()
    if now != c.sha:
        s.fail(f"HEAD moved while the checks ran ({c.sha[:9]} -> {now[:9]})", "run sm check again on the new head")
    elif dirty != c.dirty:
        s.fail("the tree changed while the checks ran", "commit or remove the change, then run sm check again")
    s.detail = f"HEAD is still {c.sha[:9]}, the tree is {'as it was' if dirty else 'clean'}" if s.status != FAIL else ""
    return s


def guarded(name: str, run: Any) -> Any:
    """A step inside the run's budget: it starts only while the time lasts; once the budget is spent it and every later
    step (the `bound` check excepted: it only reads git) is a SKIP row that says "deferred to CI"."""

    @functools.wraps(run)
    def step(c: Ctx) -> Step:
        if c.budget is None or name == "bound":
            return run(c)
        try:
            if not c.deferred:
                c.budget.ensure()
                began = c.budget.clock()
                done = run(c)
                if (took := c.budget.clock() - began) >= 1 and done.detail:  # where the time went: the cost of each step that took a second or more
                    done.detail += f" [{took:.0f} s]"
                return done
        except OverBudget as stop:
            c.deferred = stop.reason
        c.ci.append(f"{name}")
        if name == "guards":
            c.ci.extend(f"docs/{label} ({shlex.join(argv)})" for label, argv in c.plan.docs_in_guards)
        return Step(name, SKIP, f"deferred to CI: {c.deferred}")

    return step


def checks() -> Preflight:
    table = {"tree": step_tree, "ruff": step_ruff, "types": step_types, "hook": step_hook, "guards": step_guards, "parity": step_parity,
             "web": hook_step("web", "web file(s)", "fix the reported lint or type errors; a stale generated client: regenerate it as the step's message says"),
             "docs": hook_step("docs", "document(s)", "fix the document or regenerate the generated file the step names"),
             "standards": head.step_standards, "tests": step_tests, "bound": step_bound}
    registry = Preflight()
    for name in STEPS:
        registry.add(name, guarded(name, table[name]))
    return registry
