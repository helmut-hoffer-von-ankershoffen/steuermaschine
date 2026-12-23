"""One read of the remote (`git fetch`, `git ls-remote`) that is asked again when GitHub did not answer.

A connection can hang or break while nothing is wrong: on 23 December a `git fetch` hung for two minutes at the end of seven
minutes of checks and ended the ship; the same fetch took 3.5 s a moment later. A read changes nothing on GitHub, so `fetch`
starts it again:

- after no answer only: it was stopped by its limit, or its words name the network or a server error (`NO_ANSWER`, `LOST`). A
  clear no (no such branch, no access) is the answer.
- the first tries get a short limit, because an answer takes seconds. The last one gets the caller's own, so that a big fetch over
  a slow line still comes through.
- when no try was answered, `lost` says so, and the caller can end with "the same command later" (exit 75).

A push is never repeated from here: `pushing` does that, and only when the remote head proves that nothing arrived.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .protocols import Result

TRIES = 3
SHORT = 40  # seconds a try gets, except the last one
PAUSE = 2.0
STOPPED = 124  # what the process runner answers for a command that its limit ended
NOT_ANSWERED = "GitHub did not answer"
NO_ANSWER = re.compile(
    r"(?:\bHTTP|returned error:) (?:408|429|5\d\d)\b|\(50[0234]\)|Bad Gateway|Service Unavailable|Gateway Time-?out|Internal Server Error"
    r"|timed? ?out|connection (?:was )?(?:reset|refused|closed)|\bE(?:CONNRESET|CONNREFUSED|TIMEDOUT|NOTFOUND|AI_AGAIN)\b|: (?:unexpected )?EOF$"
    r"|error connecting to|could not resolve host|hung up|unexpected disconnect", re.IGNORECASE)
"""How `git`, `gh` and Node say that a server gave no usable answer; a line of a log that says it too."""
LOST = re.compile(r"^(?:Connection to \S+ closed by remote host|Connection (?:closed|reset) by \S+|client_loop: send disconnect"
                  r"|Timeout, server \S+ not responding|Read from remote host \S+: |fatal: the remote end hung up unexpectedly)", re.MULTILINE)
"""How ssh and git say that a connection that stood was lost."""


@dataclass(frozen=True)
class Fetched(Result):
    """The last try. `lost`: the plain sentence when GitHub answered none of them, else empty."""

    lost: str = ""


def unanswered(argv: list[str], done: Any) -> bool:
    """Whether DONE, a failed ARGV, says that GitHub gave no answer. The names in ARGV do not count: a branch can be called fix/timeout."""
    text = f"{done.err}\n{done.out}"
    for word in argv:
        if "/" in word:
            text = text.replace(word, "")
    return done.rc == STOPPED or bool(LOST.search(text) or any(NO_ANSWER.search(line) for line in text.splitlines()))


def fetch(argv: list[str], *, run: Callable[..., Any], timeout: int = 120, **options: Any) -> Fetched:
    """Run ARGV, a git command that only reads from the remote, at most TRIES times. TIMEOUT: the limit of the last try."""
    for tried in range(1, TRIES + 1):
        if tried > 1:
            time.sleep(PAUSE)
        limit = timeout if tried == TRIES else min(SHORT, timeout)
        try:
            done = run(argv, timeout=limit, **options)
        except subprocess.TimeoutExpired:  # a runner with the exceptions of `subprocess`
            done = Result(STOPPED, "", f"timed out after {limit}s: {argv[0]}")
        if done.rc == 0 or not unanswered(argv, done):
            return Fetched(done.rc, done.out, done.err)
    said = next((line.strip() for line in reversed(f"{done.out}\n{done.err}".splitlines()) if line.strip()), f"exit {done.rc}")
    return Fetched(done.rc, done.out, done.err, f"{NOT_ANSWERED}, asked {TRIES} times ({said[:200]})")
