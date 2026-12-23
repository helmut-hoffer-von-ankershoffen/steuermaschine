"""Why a run of Core's cut workflow failed, in its own words, and whether GitHub was the cause and not our code.

On 23 Dec 2026 one unanswered GitHub read ended the cut of v0.9.99rc42; the queue log said "ended with exit 0" and an ALERT
asked for a fix on main. `read` takes the failed step and the last words before its error from the run's own log. GitHub was the
cause only when every failed job says so: the one line that ended its step is a read of GitHub without an answer, a server
error, a rate limit or a broken connection, or GitHub never gave the job a runner or lost it. A hiccup before that line, which
Core's scripts got over by asking again, counts for nothing. A clear no (HTTP 4xx), a refusal of Core's scripts, a command
that is not GitHub's, anything that looks like a test, and words nobody knows are never GitHub's fault.

Review unit: this file.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from ..queue_lib import cut_off, setup_failure
from .candidate_capacity import NOT_ACQUIRED

BAD = ("failure", "timed_out")
NEAR = 6  # lines up to the error that ends the step: where a script or an action says why
LONGEST = 300  # characters of the words
ERROR = "##[error]"
EXIT = re.compile(r"Process completed with exit code \d+\.|The process '.*' failed with exit code \d+")
NOT_READY = "Not ready: "
SAYS = re.compile(r"(?:tool error|refused|wait|error|fatal|gh|not ready|\w+(?:Error|Exception)): ", re.IGNORECASE)
"""How a line starts that says why: Core's release scripts, git, gh and an exception of Python."""
REFUSED = re.compile(r"(?:refused|wait): ")
CLEAR_NO = re.compile(r"(?:\bHTTP|returned error:) 4(?!08|29)\d\d\b", re.IGNORECASE)
RATE_LIMIT = re.compile(r"rate limit|abuse detection", re.IGNORECASE)
NO_ANSWER = re.compile(
    r"(?:\bHTTP|returned error:) (?:408|429|5\d\d)\b|\(50[0234]\)|Bad Gateway|Service Unavailable|Gateway Time-?out|Internal Server Error"
    r"|timed? ?out|connection (?:was )?(?:reset|refused|closed)|\bE(?:CONNRESET|CONNREFUSED|TIMEDOUT|NOTFOUND|AI_AGAIN)\b|: (?:unexpected )?EOF$"
    r"|error connecting to|could not resolve host|hung up|unexpected disconnect", re.IGNORECASE)
ASKED_AGAIN = "GitHub gave no usable answer, asked again"
"""Core's own line before it asks GitHub once more (`scripts/release_candidate.py`)."""
COMMAND = re.compile(r"Command '?\[(.*)\]'? (?:returned|timed out)")
OF_GITHUB = re.compile(r"'(?:[^']*/)?(?:gh', 'api'|git', (?:'-C', '[^']*', )?'fetch')")
"""The commands Core's scripts repeat, as Python writes them: a read of GitHub and `git fetch`."""
GITHUB_READ = re.compile(r"tool error: .*(?:/gh'|'gh'), 'api', .* returned non-zero exit status 1\.(?: It said nothing\.)?$")
"""Core's scripts, about a read of GitHub that failed without a word of why."""


class CutFailure(NamedTuple):
    why: str  # the failed steps with their last words; "" when no job failed
    github: bool


def steps(log: str) -> dict[str, list[str]]:
    """{job: the lines of its failed steps} of a `gh run view --log-failed` text (JOB, STEP and the line, between tabs)."""
    found: dict[str, list[str]] = {}
    for line in log.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            found.setdefault(parts[0], []).append(cut_off.COLOUR.sub("", setup_failure.STAMP.sub("", parts[2])).strip())
    return found


def near(lines: list[str]) -> list[str]:
    """The lines up to the last error, which carry the reason, without GitHub's marks and its bare exit codes."""
    end = max((n for n, line in enumerate(lines) if line.startswith(ERROR)), default=len(lines) - 1)
    said = [line.removeprefix(ERROR) for line in lines[max(0, end - NEAR):end + 1]]
    return [line for line in said if line and not EXIT.fullmatch(line) and not line.startswith("##[")]


def reason(said: list[str]) -> str:
    """The line that says why: the last one that starts like a message, else the last one at all."""
    return next((line for line in reversed(said) if SAYS.match(line)), said[-1] if said else "")


def no_answer(line: str, asked_again: bool) -> bool:
    """Whether LINE, which ended a step, says that GitHub did not answer. A read that Core ASKED_AGAIN to the end counts with any words."""
    if command := COMMAND.search(line):
        if not OF_GITHUB.match(command[1]):
            return False
        if asked_again:
            return True
    return bool(NO_ANSWER.search(line) or RATE_LIMIT.search(line) or GITHUB_READ.match(line))


def by_github(lines: list[str], said: list[str]) -> bool:
    """Whether the step with LINES, and SAID as its last words, ended because GitHub did not answer."""
    if any(setup_failure.TESTS.search(line) for line in lines) or any(REFUSED.match(line) for line in said):
        return False
    if any(CLEAR_NO.search(line) and not RATE_LIMIT.search(line) for line in said):
        return False
    why, asked_again = reason(said), any(ASKED_AGAIN in line for line in said)
    whys = [line for line in lines if line.startswith(NOT_READY)] if why.startswith(NOT_READY) else [why]  # one line for each setting
    return all(no_answer(line, asked_again) for line in whys)


def no_runner(messages: list[str]) -> str:
    """GitHub's own word that it gave the job no runner or lost it; "" when any other failure stands beside it."""
    ours = [message for message in messages if message == NOT_ACQUIRED or message.startswith(cut_off.GITHUB_FAULTS)]
    return ours[0][:LONGEST] if ours and len(ours) == len(messages) else ""


def read(gh: Any, repo: str, run: int) -> CutFailure | None:
    """Why RUN of the cut workflow failed; None while its jobs or its log cannot be read."""
    data, _ = gh.try_json(["api", f"repos/{repo}/actions/runs/{run}/jobs?filter=latest&per_page=100"])
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        return None
    failed = [job for job in jobs if job.get("conclusion") in BAD]
    if not failed:
        return CutFailure("", False)
    log = gh.run(["run", "view", str(run), "-R", repo, "--log-failed"], timeout=120)
    said = steps(log.out) if not log.rc else {}
    told, github = [], True
    for job in failed:
        name = str(job.get("name"))
        broken = [str(step.get("name")) for step in job.get("steps") or [] if isinstance(step, dict) and step.get("conclusion") in BAD]
        if broken:
            if name not in said:
                return None  # GitHub writes the log some seconds after the end
            last = near(said[name])
            told.append(f"{broken[0]}: {reason(last)[:LONGEST]}")
            github = github and by_github(said[name], last)
            continue
        rows, _ = gh.try_json(["api", f"repos/{repo}/check-runs/{job.get('id')}/annotations?per_page=100"])
        if not isinstance(rows, list):
            return None
        lost = no_runner([str(row.get("message") or "") for row in rows if isinstance(row, dict) and row.get("annotation_level") == "failure"])
        told.append(f"{name}: {lost or 'it failed without a failed step'}")
        github = github and bool(lost)
    return CutFailure("; ".join(told), github)
