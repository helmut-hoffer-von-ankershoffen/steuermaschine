"""Answers GitHub cannot change any more, kept on disk and never asked again.

The queue asked for the jobs of the same finished run attempts about 60 times in every tick. Inside `with kept():` the
process runner answers these reads from a file in the state directory; everything else passes through untouched:

- the jobs of one run attempt, once every job is completed and the last one ended `SETTLED` ago (GitHub creates a
  dependent job only when its needs are done, so a young all-completed list may still grow). A list read in pages is
  judged as a whole, and its pages are kept together: one finished page says nothing about the others;
- the log of one job (there is none before the job ended);
- a `compare` of two full commit ids, and `contents` at a full commit id.

Only exit 0 is kept. A file not read for `KEEP` is deleted. Where the state directory is unusable nothing is kept.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

from steuermaschine.engine import Refuse
from steuermaschine.native import runtime

from .. import state as statedir

SETTLED = 3600  # seconds after the last job of an attempt ended
KEEP = 7 * 24 * 3600
LIMIT = 8 * 1024 * 1024
SHA = "[0-9a-f]{40}"
ATTEMPT_JOBS = re.compile(r"actions/runs/\d+/attempts/\d+/jobs")
PAGE = re.compile(r"&page=(\d+)$")
JOB_LOG = re.compile(r"actions/jobs/\d+/logs")
COMPARE = re.compile(rf"compare/{SHA}\.\.\.{SHA}")
CONTENTS = re.compile(r"contents/.+")
PLAIN_FLAGS = {"--allow-escape-sequences"}
VALUE_FLAGS = {"-H", "--header", "--hostname", "-X", "--method"}


def endpoint(argv: list[str]) -> tuple[str, str]:
    """(path below repos/OWNER/NAME/, query) of a plain `gh api` GET; ("", "") for anything else (also `--jq`, fields
    and pagination: the rules below read the whole JSON answer)."""
    words = [str(word) for word in argv]
    if len(words) < 3 or words[0].rsplit("/", 1)[-1] != "gh" or words[1] != "api":
        return "", ""
    paths: list[str] = []
    rest = iter(words[2:])
    for word in rest:
        if word in VALUE_FLAGS:
            value = next(rest, "")
            if word in ("-X", "--method") and value.upper() != "GET":
                return "", ""
        elif word in PLAIN_FLAGS:
            continue
        elif word.startswith("-"):
            return "", ""
        else:
            paths.append(word)
    if len(paths) != 1:
        return "", ""
    url = urlsplit(paths[0])
    parts = url.path.lstrip("/").split("/", 3)
    if len(parts) != 4 or parts[0] != "repos":
        return "", ""
    return parts[3], url.query


def candidate(argv: list[str]) -> bool:
    path, query = endpoint(argv)
    if ATTEMPT_JOBS.fullmatch(path) or JOB_LOG.fullmatch(path) or COMPARE.fullmatch(path):
        return True
    return bool(CONTENTS.fullmatch(path)) and bool(re.fullmatch(SHA, (parse_qs(query).get("ref") or [""])[0]))


def permanent(argv: list[str], out: str, now: float) -> bool:
    """Whether OUT, the answer to a candidate read, can never change."""
    path, _ = endpoint(argv)
    if JOB_LOG.fullmatch(path):
        return bool(out)
    try:
        data = json.loads(out)
        if not ATTEMPT_JOBS.fullmatch(path):
            return bool(data)
        jobs = data["jobs"]
        if not jobs or data["total_count"] != len(jobs) or any(job["status"] != "completed" for job in jobs):
            return False
        last = max(datetime.fromisoformat(job["completed_at"].replace("Z", "+00:00")).timestamp() for job in jobs)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    return now - last >= SETTLED


class Kept:
    """A process runner in front of another: permanent answers come from disk."""

    def __init__(self, inner: Any, folder: Path) -> None:
        self._inner, self._folder = inner, folder
        self._pages: dict[tuple[str, ...], dict[int, tuple[Path, str]]] = {}  # job lists read page by page

    @property
    def real(self) -> Any:
        """The runner that starts processes (the moved code asks which one it is)."""
        return getattr(self._inner, "real", self._inner)

    def run(self, argv: list[str], cwd: str | None = None, timeout: float | None = None, env: dict[str, Any] | None = None) -> Any:
        if not candidate(argv):
            return self._inner.run(argv, cwd=cwd, timeout=timeout, env=env)
        words = ["gh", *(str(word) for word in argv[1:])]
        file = self._folder / hashlib.sha256(json.dumps(words).encode()).hexdigest()
        with contextlib.suppress(OSError, UnicodeError):
            out = file.read_text(encoding="utf-8")
            with contextlib.suppress(OSError):
                os.utime(file)
                self._again(words, file, out)
            return SimpleNamespace(rc=0, out=out, err="")
        found = self._inner.run(argv, cwd=cwd, timeout=timeout, env=env)
        out = getattr(found, "out", "")
        if getattr(found, "rc", 1) == 0 and len(out) <= LIMIT:
            whole = {file: out} if permanent(argv, out, time.time()) else self._page(words, file, out)
            with contextlib.suppress(OSError, UnicodeError):
                for part, text in whole.items():
                    self._save(part, text)
        return found

    def _again(self, words: list[str], file: Path, out: str) -> None:
        """Remember a page read from disk; a page of its list whose file is gone is kept again, whichever it was."""
        for part, text in self._page(words, file, out).items():
            if not part.exists():
                self._save(part, text)

    def _page(self, words: list[str], file: Path, out: str) -> dict[Path, str]:
        """Remember OUT, one page of a job list; the files of all its pages once they are one permanent list, else {}."""
        number = next((int(found[1]) for word in words if (found := PAGE.search(word))), 0)
        if not number or not ATTEMPT_JOBS.fullmatch(endpoint(words)[0]):
            return {}
        pages = self._pages.setdefault(tuple(PAGE.sub("", word) for word in words), {})
        pages[number] = file, out
        try:
            read = [json.loads(text) for _, text in pages.values()]
            jobs = [job for page in read for job in page["jobs"]]
            if len({page["total_count"] for page in read}) != 1 or len({job["id"] for job in jobs}) != len(jobs):
                return {}
        except (ValueError, KeyError, TypeError):
            return {}
        whole = json.dumps({"total_count": read[0]["total_count"], "jobs": jobs})
        return dict(pages.values()) if permanent(words, whole, time.time()) else {}

    def _save(self, file: Path, out: str) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=self._folder, prefix=".")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(out)
        Path(temporary).replace(file)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def prune(folder: Path, now: float) -> None:
    with contextlib.suppress(OSError):
        for file in folder.iterdir():
            if now - file.stat().st_mtime > KEEP:
                file.unlink()


@contextlib.contextmanager
def kept() -> Iterator[None]:
    """Permanent GitHub answers from disk for the rest of the block (inside a native command; outside it, nothing)."""
    try:
        providers = runtime().providers
        folder = statedir.path("gh-kept")
    except (RuntimeError, OSError, Refuse):  # outside a command, or unmigrated state: nothing is kept
        yield
        return
    inner = providers.commands
    if isinstance(inner, Kept):
        yield
        return
    prune(folder, time.time())
    providers.commands = Kept(inner, folder)
    try:
        yield
    finally:
        providers.commands = inner
