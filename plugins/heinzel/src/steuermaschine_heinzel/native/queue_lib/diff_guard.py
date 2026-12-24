#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""hz-diff-guard <pr> | plugins <pr> | acme <pr> | sf <pr>: PASS or FLAG for a PR's diff, with file:line.

Reads `gh pr diff`, or a verified Git diff of the exact base and head commits when GitHub refuses to render a large PR
(too many lines or files), and flags the changes that make a red check go away instead of fixing it:
  timeout    a raised numeric timeout or deadline (timeout-minutes, --session-timeout, STEP_TIMEOUT, any *_timeout / *_deadline)
  threshold  a lowered coverage floor or threshold (fail_under, --cov-fail-under, *_threshold, coverage floors)
  skip       a new skip, skipif, xfail, `.only`, `xit`, `fit`
  deleted    a deleted test function whose name does not reappear in the diff and that no added test with the same
             assertions replaces (a renamed test or a test moved to a renamed file is not "test removed")
  retry      retries or reruns (--reruns, retries: N, nick-fields/retry, flaky)
  coe        continue-on-error that is not `false`
  no-verify  --no-verify
  sonar      Sonar exclusions and NOSONAR
  quarantine any change to core's quarantine lane (tests/quarantine.toml, scripts/quarantine.py, tests/_quarantine.py):
             an added or extended entry takes a test out of the required jobs, so it always needs an independent review;
             also any +/- line mentioning quarantine in Makefile, the CI workflow or tests/conftest.py
Markdown, rst and txt files are not scanned. Exit 1 on FLAG, 2 when the diff can't be read (a large diff whose commits
cannot be fetched, or whose PR moves while it is read, is unreadable too). `hz-queue add` runs this and refuses a flagged PR unless given `--reviewed "reason"`."""

import re
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from steuermaschine import fetching, pushing
from steuermaschine.config import child_environment

from . import wire  # moved: siblings are imported relatively, no sys.path entry
from . import hzlib  # noqa: E402
from . import core_facts  # noqa: E402

DOC_FILES = (".md", ".mdx", ".rst", ".txt")
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
NUMBER_KEY = re.compile(r"(?P<key>[A-Za-z_][A-Za-z0-9_.-]*|--[A-Za-z0-9_-]+)\s*(?:=|:|\s)\s*[\"']?(?P<n>\d+(?:\.\d+)?)", re.I)
TIMEOUT_KEY = re.compile(r"timeout|deadline", re.I)
THRESHOLD_KEY = re.compile(r"fail[-_]?under|threshold|coverage|cov[-_]min|min[-_]?cov|floor", re.I)
ADDED_RULES = [
    ("skip", re.compile(r"pytest\.mark\.(skip|skipif|xfail)\b|\bpytest\.(skip|xfail)\(|\bxfail\b|\bunittest\.skip|\b(it|test|describe)\.skip\b|\bskipIf\b|\bxit\(|\bxdescribe\(|\bxtest\(|\bt\.Skip\(")),
    ("skip", re.compile(r"\.only\(|\bfdescribe\(|\bfit\(|\btest\.only\b")),
    ("retry", re.compile(r"--reruns?\b|\breruns?\s*[=:]\s*[1-9]|\bretries\s*[=:]\s*[1-9]|--retries\b|nick-fields/retry|retry-action|@retry\b|\bflaky\b|rerunfailures|rerun-failed|max[_-]attempts", re.I)),
    ("coe", re.compile(r"continue-on-error\s*:\s*(?!false\b)\S", re.I)),
    ("no-verify", re.compile(r"--no-verify\b")),
    ("sonar", re.compile(r"NOSONAR|sonar\.[\w.]*(exclusions|ignore)", re.I)),
]
QUARANTINE_FILES = ("tests/quarantine.toml", "scripts/quarantine.py", "tests/_quarantine.py")
# The required expiry check runs `make quarantine-check` from the CI workflow: a quarantine line there is wiring too.
QUARANTINE_WIRING = core_facts.Names(lambda: ("Makefile", core_facts.ci_path(), "tests/conftest.py"))
TEST_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w+)|^\s*(?:it|test)(?:\.each\([^)]*\))?\(\s*[\"'`]([^\"'`]+)[\"'`]|^\s*func\s+(Test\w+)\(")
SHA = re.compile(r"[0-9a-f]{40}")
DIFF_LIMIT_ERROR = "HTTP 406: Sorry, the diff exceeded the maximum number of "  # "files (300)" or "lines (20000)"
FETCH_TIMEOUT = 120  # of the last try: the queue's tick waits for it, and arms nothing meanwhile


@dataclass(frozen=True)
class PullSource:
    base: str
    head: str
    base_ref: str
    head_ref: str
    changed_files: int


def pull_source(repo: str, number: str) -> PullSource | None:
    data = hzlib.ghj("api", f"repos/{repo}/pulls/{number}")
    if not isinstance(data, dict) or data.get("state") != "open" or data.get("number") != int(number):
        return None
    commits, refs = [], []
    for key in ("base", "head"):
        side = data.get(key)
        if not isinstance(side, dict) or not isinstance(origin := side.get("repo"), dict):
            return None
        sha = side.get("sha")
        ref = side.get("ref")
        if (origin.get("full_name") != repo or not isinstance(sha, str) or not SHA.fullmatch(sha)
                or not isinstance(ref, str) or not ref):
            return None
        commits.append(sha)
        refs.append(ref)
    count = data.get("changed_files")
    return PullSource(commits[0], commits[1], refs[0], refs[1], count) if type(count) is int and count > 0 else None


def empty_local_attributes(path: Path) -> bool:
    """Git's info attributes still override the selected tree, even with --attr-source."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    return stat.S_ISREG(info.st_mode) and info.st_size == 0


def large_diff(repo: str, number: str) -> str | None:
    """Recreate a refused patch by exact Git objects, never from the incomplete REST `patch` fields. Core is read in its
    configured clone; any other repository in a bare repository that lives only for this read."""
    if not re.fullmatch(r"[1-9][0-9]*", number):
        return None
    if repo == hzlib.CORE:
        clone = wire.setting("core_repo_dir")
        return clone_diff(repo, number, Path(clone).expanduser()) if clone else None
    with tempfile.TemporaryDirectory(prefix="sm-pr-diff-") as scratch:
        for args in (("init", "--quiet", "--bare", "--template=", scratch),
                     ("-C", scratch, "remote", "add", "origin", f"https://github.com/{repo}.git")):
            if wire.run(["git", *args], capture_output=True, text=True, timeout=30, env=object_environment(), check=False).returncode:
                return None
        return clone_diff(repo, number, Path(scratch))


def object_environment() -> dict[str, str]:
    """The environment that reads Git objects: no user or system configuration can change the patch."""
    return child_environment(drop_prefixes=("GIT_",), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", GIT_ATTR_NOSYSTEM="1")


def fetch_commits(clone: Path, shas: list[str]) -> None:
    """Fetch exact commits from origin; no ref moves. This one call keeps the user's Git configuration, which holds the
    credentials of a private repository. A failure is not read here: the caller verifies the commits are present."""
    argv = ["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-C", str(clone), "fetch", "--quiet", "--no-tags",
            "--no-write-fetch-head", "--no-recurse-submodules", "origin", *shas]
    env = child_environment(drop_prefixes=("GIT_",), GIT_TERMINAL_PROMPT="0")
    fetching.fetch(argv, run=pushing.completed(wire.run), timeout=FETCH_TIMEOUT, env=env)


def clone_diff(repo: str, number: str, clone: Path) -> str | None:
    source = pull_source(repo, number)
    if source is None:
        return None
    env = object_environment()

    def git(*args: str) -> str | None:
        argv = ["git", "--no-optional-locks", "--no-replace-objects", "--no-lazy-fetch", f"--attr-source={source.head}",
                "-c", "core.quotePath=false", "-c", "core.attributesFile=/dev/null",
                "-C", str(clone), *args]
        done = wire.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=30, env=env, check=False)
        return done.stdout if done.returncode == 0 else None

    prefixes = ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
    origins = {f"{prefix}{repo}{suffix}" for prefix in prefixes for suffix in ("", ".git")}
    if (git("remote", "get-url", "--all", "origin") or "").strip() not in origins:
        return None
    attributes = Path((git("rev-parse", "--path-format=absolute", "--git-path", "info/attributes") or "").strip())
    if not attributes.is_absolute() or not empty_local_attributes(attributes):
        return None
    if git("rev-parse", "--is-shallow-repository") != "false\n":
        return None
    missing = [sha for sha in (source.base, source.head) if git("cat-file", "-e", f"{sha}^{{commit}}") is None]
    if missing:
        fetch_commits(clone, missing)
    for sha in (source.base, source.head):
        if git("rev-parse", "--verify", f"{sha}^{{commit}}") != f"{sha}\n":
            return None
    merge_base = (git("merge-base", "--all", source.base, source.head) or "").strip()
    if not SHA.fullmatch(merge_base):
        return None
    comparison = hzlib.ghj("api", f"repos/{repo}/compare/{source.base}...{source.head}?per_page=1")
    remote_base = comparison.get("base_commit") if isinstance(comparison, dict) else None
    remote_merge_base = comparison.get("merge_base_commit") if isinstance(comparison, dict) else None
    if (not isinstance(remote_base, dict) or remote_base.get("sha") != source.base
            or not isinstance(remote_merge_base, dict) or remote_merge_base.get("sha") != merge_base):
        return None
    diff_args = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative", "--find-renames", "--ignore-submodules=none")
    names = git(*diff_args, "--name-only", "-z", merge_base, source.head, "--")
    if names is None or not names.endswith("\0"):
        return None
    files = names[:-1].split("\0")
    if not all(files) or not len(files) == len(set(files)) == source.changed_files:
        return None
    patch = git(*diff_args, "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3",
                merge_base, source.head, "--")
    if not patch or not patch.startswith("diff --git ") or not empty_local_attributes(attributes) or pull_source(repo, number) != source:
        return None
    return patch


def diff_text(repo: str, number: str) -> str | None:
    try:
        args = ("pr", "diff", number, "-R", repo)
        diff = hzlib._gh_process(*args, timeout=hzlib.gh_timeout(args))
        if diff.returncode == 0:
            return diff.stdout if diff.stdout.strip() else None
        if DIFF_LIMIT_ERROR in diff.stderr and "PullRequest.diff too_large" in diff.stderr.splitlines():
            return large_diff(repo, number)
    except (OSError, ValueError, wire.ProcessTimeout):
        return None
    return None


def numbers(line: str, wanted: re.Pattern) -> list[tuple[str, float]]:
    return [(m.group("key").lower(), float(m.group("n"))) for m in NUMBER_KEY.finditer(line) if wanted.search(m.group("key"))]


def hunks(diff: str) -> list[tuple[str, list]]:
    """(path, hunk) for every hunk; a hunk is a list of (sign, line number, text), old numbers for `-`, new for `+` and
    for the context lines (sign " ")."""
    found: list[tuple[str, list]] = []
    path, current, old, new = "", None, 0, 0
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            path, current = raw.rsplit(" b/", 1)[-1], None
            continue
        if raw.startswith("--- ") and current is None:
            if raw[4:] != "/dev/null":
                path = raw[6:] if raw.startswith("--- a/") else raw[4:]
            continue
        if raw.startswith("+++ ") and current is None:
            if raw[4:] != "/dev/null":
                path = raw[6:] if raw.startswith("+++ b/") else raw[4:]
            continue
        match = HUNK.match(raw)
        if match:
            old, new = int(match.group(1)), int(match.group(2))
            current = []
            found.append((path, current))
            continue
        if current is None or not raw:
            continue
        sign, text = raw[0], raw[1:]
        if sign == "+":
            current.append(("+", new, text))
            new += 1
        elif sign == "-":
            current.append(("-", old, text))
            old += 1
        elif sign == " ":
            current.append((" ", new, text))
            old, new = old + 1, new + 1
    return found


ASSERTION = re.compile(r"\bassert|\bexpect\(|\bpytest\.raises\b|\bt\.(?:Error|Fatal)|\brequire\.")
DEF_OR_CLASS = re.compile(r"^(\s*)(?:async\s+)?(?:def|class)\s")


def fingerprint(hunk: list[tuple[str, int, str]], at: int) -> tuple[str, ...]:
    """The body of the test defined at `hunk[at]` as far as the hunk shows it: its own side's and the context lines
    (stripped, non-empty) up to the next test, def or class at the same or a lower indentation. Empty when the hunk
    shows no assertion of it: such a test is never taken for a rename."""
    sign, _, text = hunk[at]
    indent = len(text) - len(text.lstrip())
    body = []
    for other, _, line in hunk[at + 1:]:
        if other not in (sign, " "):
            continue
        found = DEF_OR_CLASS.match(line)
        if TEST_DEF.match(line) or (found and len(found.group(1)) <= indent):
            break
        if line.strip():
            body.append(line.strip())
    return tuple(body) if any(ASSERTION.search(line) for line in body) else ()


def renamed(removed: list[tuple[str, int, str, str, tuple[str, ...]]], added: list[tuple[str, tuple[str, ...]]]) -> set[int]:
    """Indexes of removed tests that an added test with the same visible body replaces, each added test used once."""
    pool = [body for _, body in added if body]
    paired = set()
    for index, (_, _, _, _, body) in enumerate(removed):
        if body and body in pool:
            pool.remove(body)
            paired.add(index)
    return paired


def compare(path: str, hunk: list, wanted: re.Pattern, rule: str, worse) -> list[tuple]:
    """Pair removed and added numbers by key within a hunk, in order; flag a pair that got `worse`."""
    removed: dict[str, list[float]] = {}
    for sign, _, text in hunk:
        if sign == "-":
            for key, n in numbers(text, wanted):
                removed.setdefault(key, []).append(n)
    found = []
    for sign, line, text in hunk:
        if sign != "+":
            continue
        for key, n in numbers(text, wanted):
            if removed.get(key):
                before = removed[key].pop(0)
                if worse(n, before):
                    found.append((path, line, rule, f"{key} {before:g} -> {n:g}: {text.strip()[:90]}"))
    return found


def scan(diff: str) -> list[tuple]:
    """Every finding as (path, line, rule, text)."""
    found, removed_tests, added_names, added_tests = [], [], set(), []
    for path, hunk in hunks(diff):
        if path.endswith(DOC_FILES):
            continue
        if path in QUARANTINE_FILES or path in QUARANTINE_WIRING:
            changed = [(line, text) for sign, line, text in hunk if sign in "+-" and text.strip()
                       and (path in QUARANTINE_FILES or "quarantine" in text.lower())]
            if changed:
                line, text = changed[0]
                found.append((path, line, "quarantine", f"quarantine lane changed ({len(changed)} line(s)): {text.strip()[:70]}"))
        found += compare(path, hunk, TIMEOUT_KEY, "timeout", lambda new, old: new > old)
        found += compare(path, hunk, THRESHOLD_KEY, "threshold", lambda new, old: new < old)
        for at, (sign, line, text) in enumerate(hunk):
            test = TEST_DEF.match(text)
            name = test and next(g for g in test.groups() if g)
            if sign == "-" and name:
                removed_tests.append((path, line, name, text.strip(), fingerprint(hunk, at)))
            elif sign == "+" and name:
                added_names.add(name)
                added_tests.append((name, fingerprint(hunk, at)))
            if sign == "+":
                for rule, pattern in ADDED_RULES:
                    if pattern.search(text):
                        found.append((path, line, rule, text.strip()[:100]))
                        break
    gone = [test for test in removed_tests if test[2] not in added_names]
    moved = renamed(gone, [test for test in added_tests if test[0] not in {t[2] for t in removed_tests}])
    found += [(p, l, "deleted", f"test removed: {t[:90]}") for i, (p, l, _, t, _) in enumerate(gone) if i not in moved]
    return sorted(set(found), key=lambda f: (f[0], f[1], f[2]))


def check(repo: str, number: str) -> list[tuple] | None:
    """Findings for a PR, or None when the diff can't be read."""
    diff = diff_text(repo, number)
    return None if diff is None else scan(diff)


def render(label: str, found: list[tuple] | None) -> str:
    if found is None:
        return f"UNREADABLE {label}: no complete verified PR diff"
    if not found:
        return f"PASS {label}"
    return "\n".join([f"FLAG {label}: {len(found)} change(s) that weaken a check"] + [f"  {p}:{l}  {rule}  {t}" for p, l, rule, t in found])


def main(argv: list[str]) -> int:
    try:
        repo, number, key = hzlib.split_key(argv)
    except ValueError:
        sys.exit("usage: sm head guard <pr> | plugins <pr> | acme <pr> | sf <pr>")
    found = check(repo, number)
    print(render(key, found))
    return 2 if found is None else 1 if found else 0

