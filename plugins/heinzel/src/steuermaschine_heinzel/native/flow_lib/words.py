"""The words of a change: what it does, from its own description, and why it waits, shortened to what a person needs."""

from __future__ import annotations

import re
from collections.abc import Iterator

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


MOST_SAID, LEAST_SAID = 140, 12
_UNSEEN = re.compile(r"<!--.*?-->|^[ \t]*(```|~~~).*?^[ \t]*\1[^\n]*$", re.DOTALL | re.MULTILINE)
# lines that say nothing to a person: headings, tables, quotes, pictures, tasks, trailers, subjects of commits, and what only names a number
_ASIDE = re.compile(r"(?:#|\||>|!\[|[-*+] \[[ x]\]|[-=_*]{3,}$|(?:combines|integrates|bead|generated with|[a-z-]+-by:)\b|(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?|see)\s+\S*#\d"
                    r"|(?:feat|fix|chore|docs|refactor|perf|test|ci|build|style|revert)(?:\([^)]*\))?!?: )", re.IGNORECASE)
_MARKER = re.compile(r"(?:[-*+]|\d+[.)])\s+")
_MARKS = ((re.compile(r"!\[[^\]]*\]\([^)]*\)|</?[a-z][^>]*>", re.IGNORECASE), ""), (re.compile(r"\[([^\]]+)\](?:\([^)]*\)|\[[^\]]*\])"), r"\1"),
          (re.compile(r"(\*\*|__|`+)(.+?)\1"), r"\2"), (re.compile(r"(?<!\w)([*_])(\S.*?)\1(?!\w)"), r"\2"))
# never shown: an address, a login, a link, a path, a file, a commit, the name of a function, the option of a command
_PRIVATE = re.compile(r"@\w|\w@|://|\bwww\.|\b\d{1,3}(?:\.\d{1,3}){3}\b|(?:^|[\s(\"'])(?:~|\.{1,2})?/\w|\w/[\w.-]+/|\w/[\w-]+\.\w|\\"
                      r"|\b[\w-]+\.(?:py|jsx?|tsx?|mjs|css|html|md|jsonl?|toml|ya?ml|sh|swift|txt|lock|plist)\b|\b(?=[a-f]*\d)[0-9a-f]{7,40}\b|[a-z0-9]_[a-z0-9]|(?:^|\s)--[a-z]|[A-Z]=")


def _paragraphs(text: str) -> Iterator[str]:
    """The running text of a description, each paragraph and each point of a list on one line."""
    found: list[str] = []
    for line in [*(line.strip() for line in _UNSEEN.sub("\n", text).splitlines()), ""]:
        begins = _MARKER.match(line)
        if found and (not line or begins or _ASIDE.match(line)):
            yield " ".join(found)
            found = []
        if line and not _ASIDE.match(line):
            found.append(line[begins.end():] if begins else line)


def said(text: str) -> str:
    """What a change does, in one line for a person: the first sentence of its description TEXT without Markdown, at most MOST_SAID
    characters. "" when the text has none, or when that sentence names an address, a login, a path, a commit or code: it is left out, not mended."""
    for paragraph in _paragraphs(str(text or "")):
        for pattern, kept in _MARKS:
            paragraph = pattern.sub(kept, paragraph)
        sentence = re.split(r"(?<=[.!?])\s+(?=[^a-z\s])", paragraph.strip(), maxsplit=1)[0].rstrip(". ")
        if len(sentence) < LEAST_SAID or sentence.endswith(":"):  # a word alone, or only the way into a list
            continue
        if _PRIVATE.search(sentence):
            return ""
        return sentence if len(sentence) <= MOST_SAID else sentence[: MOST_SAID - 1].rsplit(" ", 1)[0].rstrip(",;:( ") + "…"
    return ""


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
