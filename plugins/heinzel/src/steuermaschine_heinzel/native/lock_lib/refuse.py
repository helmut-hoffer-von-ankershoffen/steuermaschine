"""Full local gates that `sm gate run` refuses (exit 2) unless --allow-full is given: the Mini must not run full coverage/preflight.

Refused: make pr (always: also with NO_PREFLIGHT=1 or --allow-full; the route is `sm head pr`) / preflight / check / coverage, pytest without a path argument,
vitest run without a file filter. Allowed: pytest tests/..., vitest run src/..., make check-fast, git push, anything else."""
import os
import shlex
from itertools import pairwise
from pathlib import Path

ROUTE = ("Allowed route: `sm head pr BEAD TITLE` (checks and prints what it would run), then the same with `--live`; `sm check` (lint, types, parity and the focused unit tests of the change, "
         "about 2 minutes, at any load); focused tests (`sm gate run -- pytest tests/path_test.py`, `sm gate run -- pnpm ... vitest run src/file.test.ts`, "
         "`sm gate run -- make check-fast`); hosted PR CI is the full gate. "
         "Override only with --allow-full (coordinator's call; never for make pr); a full local run also needs --full and waits for an idle machine.")
NEVER_MAKE_PR = "`make pr` is never run on this machine (with or without NO_PREFLIGHT=1)"
FULL_MAKE = {"pr", "preflight", "check", "coverage"}
PATHLESS_OPTS_WITH_VALUE = {"--ignore", "--deselect", "-n", "-k", "-m", "-p", "-c", "--maxfail", "--timeout", "-o", "--cov", "--cov-report", "--durations",
                            "--workers", "--maxWorkers", "--reporter", "--config", "-C", "--dir", "--filter", "-F", "--session-timeout"}


def _unwrap(argv):
    """Drop leading `env [A=b ...]` and A=b words; return (env assignments, rest)."""
    env, words = {}, list(argv)
    if words[:1] == ["env"]:
        words = words[1:]
    while words and "=" in words[0] and not words[0].startswith("-") and words[0].split("=", 1)[0].isidentifier():
        k, v = words.pop(0).split("=", 1)
        env[k] = v
    return env, words


def _positionals(args):
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-"):
            skip = "=" not in a and a in PATHLESS_OPTS_WITH_VALUE
        else:
            out.append(a)
    return out


WHOLE_TREE = {".", "./", "tests", "tests/", "./tests", "./tests/", "src", "src/", "./src", "./src/", "web", "web/"}
UV_VALUE_OPTS = {"--with", "--python", "-p", "--project", "--directory", "--extra", "--group", "--with-requirements", "--env-file"}


def _strip_uv(words):
    """`uv run [opts] CMD...` -> CMD...; a --script run is not a gate."""
    rest, out, i = words[2:], [], 0
    while i < len(rest):
        w = rest[i]
        if w == "--script":
            return None
        if w == "--":
            return rest[i + 1:]
        if w.startswith("-"):
            i += 2 if (w in UV_VALUE_OPTS) else 1
            continue
        return rest[i:]
    return out


def _check(words, env, environ):
    if not words:
        return None
    words = list(words)
    if words[:1] == ["env"] or ("=" in words[0] and words[0].split("=", 1)[0].isidentifier()):
        e2, words = _unwrap(words)
        env = {**env, **e2}
        return _check(words, env, environ)
    head = os.path.basename(words[0])
    if (head in ("bash", "sh", "zsh") and "-c" in words[1:]) or (head in ("bash", "sh", "zsh") and any(w.startswith("-") and w.endswith("c") and not w.startswith("--") for w in words[1:])):
        idx = max(i for i, w in enumerate(words) if w.startswith("-") and not w.startswith("--") and w.endswith("c"))
        if idx + 1 < len(words):
            return _shell_string(words[idx + 1], env, environ)
        return None
    if head == "uv" and words[1:2] == ["run"]:
        inner = _strip_uv(words)
        return _check(inner, env, environ) if inner else None
    if head in ("nice", "time", "caffeinate") and len(words) > 1:
        return _check([w for w in words[1:] if not w.startswith("-")], env, environ)
    if head == "make":
        targets = [w for w in words[1:] if not w.startswith("-") and "=" not in w]
        hit = [t for t in targets if t in FULL_MAKE or t == "test" or t.startswith("test-")]
        if "pr" in hit:
            return NEVER_MAKE_PR
        return f"`make {hit[0]}` runs the full preflight/coverage/test suite" if hit else None
    pytest_rest = None
    if head in ("pytest", "py.test"):
        pytest_rest = words[1:]
    elif head.startswith("python") and words[1:3] == ["-m", "pytest"]:
        pytest_rest = words[3:]
    if pytest_rest is not None:
        pos = _positionals(pytest_rest)
        if not any(("/" in p or p.endswith(".py") or "::" in p or p in ("tests", "src")) and p not in WHOLE_TREE for p in pos):
            return "`pytest` without a specific test path runs the whole suite"
    if head in ("pnpm", "npm", "npx", "yarn", "bun") or "vitest" in words:
        pos = _positionals(words[1:])
        if "vitest" in words:
            rest = [p for p in _positionals(words[words.index("vitest") + 1:]) if p != "run"]
            if not rest or all(p in WHOLE_TREE for p in rest):
                return "`vitest` without a file filter runs every test"
        elif (pos and pos[0] in ("test", "t")) or pos[:2] == ["run", "test"] or pos[:2] == ["exec", "test"]:
            extra = pos[1:] if pos[0] in ("test", "t") else pos[2:]
            if not extra:
                return f"`{head} test` runs the whole JS suite"
    return None


def _shell_string(text, env, environ):
    import re
    for part in re.split(r"&&|\|\||;|\|", text):
        try:
            words = shlex.split(part)
        except ValueError:
            continue
        why = _check(words, env, environ)
        if why:
            return why
    return None


def refusal(argv, environ):
    """The reason text when the command is a full local gate, else None. `environ` is the caller's environment
    (kept for the callers; no variable allows `make pr` any more)."""
    env, words = _unwrap(argv)
    return _check(words, env, environ)


# --- the desktop tests: never on this machine ------------------------------------------------------------------------

DESKTOP_TESTS = ("desktop_installation_test.py", "desktop_framework_wrap_test.py")
DESKTOP_BLOCKED = ("the selection contains a desktop test ({name}); it provokes the macOS 'damaged' dialog on the owner's "
                   "screen and runs only in hosted CI (--allow-full never admits it)")
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".tox", ".mypy_cache", ".ruff_cache"}


def _pytest_runs(words, depth=0):
    """Every pytest argument list in the command, through the wrappers `_check` unwraps."""
    if not words or depth > 8:
        return
    words = list(words)
    if words[:1] == ["env"] or ("=" in words[0] and words[0].split("=", 1)[0].isidentifier()):
        yield from _pytest_runs(_unwrap(words)[1], depth + 1)
        return
    head = os.path.basename(words[0])
    if head in ("bash", "sh", "zsh"):
        flags = [i for i, w in enumerate(words) if w.startswith("-") and not w.startswith("--") and w.endswith("c")]
        if flags and flags[-1] + 1 < len(words):
            import re
            for part in re.split(r"&&|\|\||;|\||\n", words[flags[-1] + 1]):
                try:
                    yield from _pytest_runs(shlex.split(part), depth + 1)
                except ValueError:
                    continue
        return
    if head == "uv" and words[1:2] == ["run"]:
        yield from _pytest_runs(_strip_uv(words) or [], depth + 1)
        return
    if head in ("nice", "time", "caffeinate", "timeout", "exec") and len(words) > 1:
        yield from _pytest_runs([w for w in words[1:] if not w.startswith("-")][int(head == "timeout"):], depth + 1)
        return
    if head in ("pytest", "py.test"):
        yield words[1:]
    elif head.startswith("python") and words[1:3] == ["-m", "pytest"]:
        yield words[3:]


def _ignored(args: list[str], base: Path) -> set[Path]:
    """The files a pytest run leaves out by name (`--ignore=FILE`, `--ignore FILE`)."""
    named = [a.partition("=")[2] for a in args if a.startswith("--ignore=")]
    named += [value for flag, value in pairwise(args) if flag == "--ignore"]
    return {(base / name).resolve() for name in named}


def _desktop_paths(path: Path) -> list[Path]:
    """The desktop tests the path selects: the file itself, or every one below a folder."""
    if path.name in DESKTOP_TESTS:
        return [path]
    found: list[Path] = []
    if path.is_dir():
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            found += [Path(root) / name for name in DESKTOP_TESTS if name in files]
    return found


def desktop_files(argv: list[str], cwd: str | os.PathLike[str] | None) -> list[str]:
    """The desktop tests the pytest runs in the command select and do not leave out by name, relative to `cwd`, sorted
    (the order of a directory listing differs between file systems)."""
    base, found = Path(cwd or "."), set()
    for args in _pytest_runs(_unwrap(argv)[1]):
        skipped = _ignored(args, base)
        for p in [p.split("::", 1)[0] for p in _positionals(args)] or ["."]:
            found |= {os.path.relpath(hit, base) for hit in _desktop_paths(base / p) if hit.resolve() not in skipped}
    return sorted(found)


def desktop_refusal(argv: list[str], cwd: str | os.PathLike[str] | None) -> str | None:
    """The reason text when a pytest run in the command selects a desktop test: a named file, a folder (expanded)
    that holds one, or no path at all (the whole suite below `cwd`). A file left out by name (`--ignore`) does not count. Else None."""
    names = sorted({os.path.basename(path) for path in desktop_files(argv, cwd)})
    return DESKTOP_BLOCKED.format(name=", ".join(names)) if names else None
