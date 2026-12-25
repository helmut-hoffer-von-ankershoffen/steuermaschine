"""Whether a failed job's log shows that only a tool download failed during setup, so no test ran.

Narrow on purpose: the job's one error is the exit of the command, the lines just above it are the setup script's
download failure with a server-side HTTP status (403 rate limit, 429, 5xx; never 404, which a wrong pin gives), and
nothing in the whole log shows a test run. The coverage floor of a run whose Coverage job did not pass is DERIVED:
it repeats that job and is judged by it; the Coverage job likewise repeats a failed Coverage tests part.
"""

from __future__ import annotations

import re

STAMP = re.compile(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ")
DOWNLOAD = re.compile(r"^✗ [\w.+ -]+: download failed \(HTTP Error (?:403|429|50[0234]);")
EXIT = re.compile(r"##\[error\]Process completed with exit code \d+\.")
TESTS = re.compile(r"test session starts|^FAILED |^E {2,}|AssertionError|\b\d+ (?:passed|failed)\b|Running \d+ tests?\b")
DERIVED = (  # first error of a job that only repeats the Coverage tests parts (the Coverage job, then the Coverage floor)
    "##[error]Coverage floor FAILED (not met): the Coverage job ended with ",
    "##[error]coverage-tests ended with ",
)
STOOD_DOWN = "##[error]Linux already refused this run: "  # a Mac job of a pull request that ended because a Linux test had failed
NEAR = 5  # lines between the download failure and the error that ends the job


def lines_of(log: str) -> list[str]:
    return [STAMP.sub("", line) for line in log.splitlines()]


def download(log: str) -> bool:
    lines = lines_of(log)
    errors = [number for number, line in enumerate(lines) if line.startswith("##[error]")]
    if len(errors) != 1 or not EXIT.fullmatch(lines[errors[0]].strip()) or any(TESTS.search(line) for line in lines):
        return False
    return any(DOWNLOAD.match(line) for line in lines[max(0, errors[0] - NEAR):errors[0]])


def derived(log: str) -> bool:
    errors = [line for line in lines_of(log) if line.startswith("##[error]")]
    return bool(errors) and errors[0].startswith(DERIVED)


def stood_down(log: str) -> bool:
    """The job's first error is that Linux had refused the run: it says nothing of its own. A test that failed before it does."""
    return next((line for line in lines_of(log) if line.startswith("##[error]")), "").startswith(STOOD_DOWN)
