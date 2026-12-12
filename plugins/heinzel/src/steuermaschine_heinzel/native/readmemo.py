"""One answer per GitHub read within one read-only command.

`sm why` asked GitHub about 50 times one after another, a third of them the same question again (main's runs, one run's
jobs, one PR's head), because each part of the answer reads for itself. Inside `with memo():` the process runner
answers a repeated gh read from the first answer; two threads asking the same read at once wait for one call. Only
reads are kept (`gh api` without a write method or fields, a GraphQL query that is no mutation, `gh pr|run|release
view|list`, `gh pr checks|diff`), and only answers with exit 0. Writes and every other process pass through.

Never around a write or a loop that waits for GitHub to change: the memo would answer the wait with the old read.
Parallel reads: `parallel(...)` runs callables in threads that see the same runtime (and so the same memo).
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from steuermaschine.native import runtime

from . import kept as keep

READS = {("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "diff"), ("run", "view"), ("run", "list"), ("release", "view"), ("release", "list")}
WRITE_FLAGS = {"-f", "-F", "--field", "--raw-field", "--input"}


def is_read(argv: list[str]) -> bool:
    """Whether ARGV is a gh call that only reads GitHub."""
    words = [str(word) for word in argv]
    if not words or words[0].rsplit("/", 1)[-1] != "gh":
        return False
    rest = words[1:]
    if tuple(rest[:2]) in READS:
        return True
    if rest[:1] != ["api"]:
        return False
    method = next((rest[i + 1].upper() for i, word in enumerate(rest[:-1]) if word in ("-X", "--method")), "GET")
    if "graphql" in rest:
        query = next((word for word in rest if word.startswith("query=")), "")
        return method in ("GET", "POST") and not query.removeprefix("query=").lstrip().startswith("mutation")
    return method == "GET" and not WRITE_FLAGS & set(rest)


def key_of(argv: list[str]) -> tuple[str, ...]:
    """The question a gh read asks: the program path, `--hostname github.com` and `--method GET` change nothing."""
    words = ["gh", *(str(word) for word in argv[1:])]
    out: list[str] = []
    skip = 0
    for i, word in enumerate(words):
        if skip:
            skip -= 1
            continue
        if (word == "--hostname" and words[i + 1:i + 2] == ["github.com"]) or (word in ("-X", "--method") and words[i + 1:i + 2] == ["GET"]):
            skip = 1
            continue
        out.append(word)
    return tuple(out)


class Memo:
    """A process runner in front of another: repeated gh reads are answered once."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._done: dict[tuple[Any, ...], Any] = {}
        self._locks: dict[tuple[Any, ...], threading.Lock] = {}
        self._guard = threading.Lock()
        self.calls = 0  # gh reads that went to GitHub
        self.saved = 0  # gh reads answered from an earlier answer

    def run(self, argv: list[str], cwd: str | None = None, timeout: float | None = None, env: dict[str, Any] | None = None) -> Any:
        if not is_read(argv):
            return self._inner.run(argv, cwd=cwd, timeout=timeout, env=env)
        key = (key_of(argv), cwd)
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            if key in self._done:
                self.saved += 1
                return self._done[key]
            found = self._inner.run(argv, cwd=cwd, timeout=timeout, env=env)
            self.calls += 1
            if getattr(found, "rc", 1) == 0:
                self._done[key] = found
            return found

    def prefetch(self, calls: list[list[str]], timeout: float | None = None, wait: bool = True) -> None:
        """Ask the reads among CALLS at the same time, so the code that asks them one by one later finds the answers.
        `wait=False`: return at once; a later ask of one of them waits for its answer instead of asking again."""
        held: list[tuple[list[str], tuple[Any, ...], threading.Lock]] = []
        for call in calls:
            key = (key_of(call), None)
            if not is_read(call) or key in self._done:
                continue
            with self._guard:
                lock = self._locks.setdefault(key, threading.Lock())
            if lock.acquire(blocking=False):  # held until the answer is in: an ask of the same read waits for it
                held.append((call, key, lock))
        if not held:
            return
        pool = ThreadPoolExecutor(max_workers=min(8, len(held)))
        futures = [pool.submit(self._fill, call, key, lock, timeout) for call, key, lock in held]
        pool.shutdown(wait=False)
        if wait:
            for future in futures:
                future.result()

    def _fill(self, call: list[str], key: tuple[Any, ...], lock: threading.Lock, timeout: float | None) -> None:
        try:
            found = self._inner.run(call, timeout=timeout)
            self.calls += 1
            if getattr(found, "rc", 1) == 0:
                self._done[key] = found
        finally:
            lock.release()

    def __getattr__(self, name: str) -> Any:  # run_bytes, passthrough ...: the runner's own
        return getattr(self._inner, name)


@contextlib.contextmanager
def memo() -> Iterator[Memo | None]:
    """Repeated gh reads answered once, for the rest of the block (inside a native command; outside it, nothing)."""
    try:
        providers = runtime().providers
    except RuntimeError:
        yield None
        return
    if isinstance(providers.commands, Memo):
        yield providers.commands
        return
    with keep.kept():  # what cannot change any more is not asked again by the next command either
        inner = providers.commands
        providers.commands = found = Memo(inner)
        try:
            yield found
        finally:
            providers.commands = inner


def parallel(*calls: Callable[[], Any]) -> list[Any]:
    """Each call in its own thread, with the caller's runtime; the results (or the exceptions they raised) in order."""
    def one(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except Exception as error:  # the caller decides what a failed part means
            return error

    with ThreadPoolExecutor(max_workers=max(1, len(calls))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, one, call) for call in calls]
        return [future.result() for future in futures]
