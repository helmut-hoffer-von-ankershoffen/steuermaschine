"""Test isolation for the whole repository, structural: no test can touch this machine's real files.

1. Every test runs with HOME, the XDG directories and the steuermaschine state home pointing into a temporary
   sandbox, and without the settings variables of the developer's shell.
2. Opening a file for writing under the real home directory, outside this checkout and outside the temporary
   directories, fails the test at the line that does it.
3. The real files a test once damaged are fingerprinted before and after the session; a change fails the run.
4. The one process runner refuses a real `git push` or GitHub write under pytest (steuermaschine.defaults.Subprocess).
5. The machine's load never decides a test: `os.getloadavg` answers a quiet machine. The run lock starts no heavy
   command above its start bar, so a test that reaches it would wait or pass by the hour of the day. A test of the
   load itself sets its own (`RunLock(load=...)`, or its own patch of `os.getloadavg`).
"""

from __future__ import annotations

import builtins
import hashlib
import io
import os
import pwd
import tempfile
import time
from pathlib import Path

import pytest

REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
ROOT = Path(__file__).resolve().parent
TEMP = tuple(str(Path(p).resolve()) for p in {tempfile.gettempdir(), "/tmp", "/private/tmp", "/var/folders", "/private/var/folders"} if Path(p).exists())
# Fingerprinted before and after the session. The live tracking document is NOT here: people and agents edit it while a
# gate runs, which failed gates that no test caused. Writes to it are still refused by the guards below (open, and the
# rename/replace an atomic writer uses), and no setting defaults to it.
WATCHED = [REAL_HOME / ".config" / "steuermaschine" / "config.toml"]


def _allowed(path: str) -> bool:
    try:
        full = str(Path(path).resolve())
    except OSError:
        return True
    if not full.startswith(str(REAL_HOME)):
        return True
    return full.startswith(str(ROOT)) or full.startswith(TEMP) or "/.cache/uv/" in full or "/site-packages/" in full or "/__pycache__/" in full


def _guarded(real):
    def opener(file, mode="r", *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and any(c in str(mode) for c in "wax+") and not _allowed(os.fspath(file)):
            raise PermissionError(f"test isolation: a test opened a real file of this machine for writing: {file}. "
                                  "Use tmp_path; settings must not default to a real path.")
        return real(file, mode, *args, **kwargs)

    return opener



def _guarded_move(real):
    """os.replace / os.rename onto a real file of this machine: how an atomic writer would bypass the open guard."""

    def move(src, dst, *args, **kwargs):
        if isinstance(dst, (str, os.PathLike)) and not _allowed(os.fspath(dst)):
            raise PermissionError(f"test isolation: a test replaced a real file of this machine: {dst}. Use tmp_path.")
        return real(src, dst, *args, **kwargs)

    return move

def _fingerprint() -> dict:
    """The content digest of each watched file (None: absent). Content, not mtime: a person or a tool that rewrites the
    file with the same bytes while a gate runs is no change a test made (bead t84w)."""
    out = {}
    for path in WATCHED:
        try:
            out[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            out[str(path)] = None
    return out


def pytest_configure(config):
    """A sandbox home already while modules are collected: a module that resolves a state path when it is imported
    (the moved libraries do) never sees the real home. Each test then gets its own sandbox (_sandbox_home)."""
    session = Path(tempfile.mkdtemp(prefix="sm-test-session-home-"))
    for name, value in (("HOME", session), ("XDG_CONFIG_HOME", session / ".config"), ("XDG_STATE_HOME", session / ".local" / "state"),
                        ("XDG_CACHE_HOME", session / ".cache"), ("STEUERMASCHINE_HOME", session / ".local" / "state" / "steuermaschine")):
        os.environ[name] = str(value)


@pytest.fixture(scope="session", autouse=True)
def _real_files_untouched():
    before = _fingerprint()
    real_open, real_io_open = builtins.open, io.open
    real_replace, real_rename = os.replace, os.rename
    builtins.open = io.open = _guarded(real_open)
    os.replace, os.rename = _guarded_move(real_replace), _guarded_move(real_rename)
    yield
    builtins.open, io.open = real_open, real_io_open
    os.replace, os.rename = real_replace, real_rename
    changed = [path for path, mark in _fingerprint().items() if mark != before[path]]
    assert not changed, f"test isolation: the test session changed real files of this machine: {changed}"


@pytest.fixture(autouse=True)
def _quiet_machine(monkeypatch):
    monkeypatch.setattr(os, "getloadavg", lambda: (1.0, 1.0, 1.0))


@pytest.fixture(autouse=True)
def _utc_zone(monkeypatch):
    """Text output shows local time with its zone (steuermaschine.localtime): the zone of a test is UTC, never the machine's."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(autouse=True)
def _sandbox_home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(home / ".local" / "state" / "steuermaschine"))
    for name in list(os.environ):
        if name.startswith("SM_") or name in ("STEUERMASCHINE_PLUGIN", "STEUERMASCHINE_PROJECT", "STEUERMASCHINE_USER_CONFIG", "STEUERMASCHINE_RELEASE", "STEUERMASCHINE_PINNED") or name.startswith("HZ_"):
            monkeypatch.delenv(name, raising=False)
    # the worker caps an outer `sm gate run` exports: a caller's lower value wins, so they would change what tests see
    for name in ("VITEST_MAX_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS", "PYTEST_XDIST_AUTO_NUM_WORKERS"):
        monkeypatch.delenv(name, raising=False)
    yield home


def pytest_collection_modifyitems(config, items):
    """SM_TEST_SHARD=i/n runs shard i of n: whole files, balanced by test count (largest first), the same on every shard."""
    spec = os.environ.get("SM_TEST_SHARD")
    if not spec:
        return
    index, total = (int(x) for x in spec.split("/"))
    counts: dict[str, int] = {}
    for item in items:
        counts[str(item.path)] = counts.get(str(item.path), 0) + 1
    load = [0] * total
    owner: dict[str, int] = {}
    for path, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        target = load.index(min(load))
        owner[path] = target
        load[target] += n
    keep = [i for i in items if owner[str(i.path)] == index - 1]
    config.hook.pytest_deselected(items=[i for i in items if owner[str(i.path)] != index - 1])
    items[:] = keep
