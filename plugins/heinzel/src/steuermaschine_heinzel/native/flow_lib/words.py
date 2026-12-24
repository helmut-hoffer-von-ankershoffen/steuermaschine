"""Why a change waits, in plain words: the queue's and the build timer's own reasons, shortened to what a person needs."""

from __future__ import annotations

import re

from steuermaschine.github.author import masked

# (what the reason says, what is shown, whether it holds a change at once and not only when it takes long)
_REASONS: tuple[tuple[re.Pattern[str], str, bool], ...] = tuple((re.compile(pattern, re.IGNORECASE), shown, hard) for pattern, shown, hard in (
    (r"merge freeze", "merging is stopped until the freeze is lifted", True),
    (r"main's latest run is not green|main is red", "main's CI is red", True),
    (r"main's CI run \d+ .*has not completed", "main's CI has not finished", False),
    (r"main CI evidence is unknown|main's .*cannot be read", "main's CI could not be read", False),
    (r"merge conflict", "it conflicts with main", True),
    (r"guard authorization is bound", "main moved on and it needs a new approval", True),
    (r"diverged (?:from|against) main|behind main", "main moved on and its checks have to run again", False),
    (r"(?:in|waits for) batch #(\d+)", r"it waits for the combined pull request #\1", False),
    (r"#(\d+) (?:is armed|went in this tick)", r"#\1 merges first", False),
    (r"required check contexts missing", "a required check did not report", True),
    (r"checks not settled|checks pending|still running|has not run yet|mergeStateStatus UNKNOWN", "its checks still run", False),
    (r"^checks? (.+?)(?:;|$)", r"red: \1", True),
    (r"auto-merge armed", "GitHub merges it as soon as it can", False),
))
_NOISE = re.compile(r"^(?:not armed|skipped|merge rule|refused)\s*:\s*")
_CODES = re.compile(r"\b[0-9a-f]{8,40}\b|\brun \d{6,}\b")


def plain(reason: str) -> tuple[str, bool]:
    """(REASON for a person, without a full stop; whether it holds the change until somebody acts). ("", False) for none."""
    text = masked(str(reason or "")).strip()
    if not text or re.fullmatch(r"[0-9a-f]{7,40}", text):
        return "", False
    for pattern, shown, hard in _REASONS:
        if found := pattern.search(text):
            return found.expand(shown)[:200].rstrip(". ") if "\\" in shown else shown, hard
    text = re.sub(r"\s{2,}", " ", _CODES.sub("", _NOISE.sub("", text))).split("; ")[0].split("\n")[0]
    return text[:200].strip().rstrip(".:, "), False


def span(minutes: float | None) -> str:
    """12 min, 3 h 20 min, 4 days; "" when it is not known."""
    if minutes is None:
        return ""
    if minutes < 90:
        return f"{round(minutes)} min"
    if minutes < 48 * 60:
        hours, rest = divmod(round(minutes), 60)
        return f"{hours} h {rest} min" if rest else f"{hours} h"
    return f"{round(minutes / 1440)} days"
