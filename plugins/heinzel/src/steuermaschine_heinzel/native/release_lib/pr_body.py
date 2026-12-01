"""The release PR body: the release notes, or a short form when they are over GitHub's body limit (L5, bead g66wj).

GitHub refuses a pull request body over 65536 characters (createPullRequest fails). A longer body keeps the intro, one
`### Section (N)` line per section with its count of top-level entries and a link to CHANGELOG.md on the release branch,
which holds the full notes and becomes the GitHub release notes.
"""

from __future__ import annotations

import re
from typing import Any

LIMIT = 65536  # characters GitHub accepts in a pull request body
MARGIN = 1024  # headroom below the limit: GitHub counts some characters differently from Python
INTRO_LIMIT = 8000
SECTION = re.compile(r"^###\s+(.+?)\s*$")
ENTRY = re.compile(r"^[-*]\s+\S")


def changelog_url(repository: str, tag: str) -> str:
    return f"https://github.com/{repository}/blob/release/{tag}/CHANGELOG.md"


def summary(notes: str, repository: str, tag: str) -> str:
    """The intro (text before the first section), each section with its entry count, and the CHANGELOG.md link."""
    intro: list[str] = []
    sections: list[list[Any]] = []
    for line in notes.splitlines():
        found = SECTION.match(line)
        if found:
            sections.append([found.group(1), 0])
        elif sections:
            sections[-1][1] += bool(ENTRY.match(line))
        else:
            intro.append(line)
    text = "\n".join(intro).strip()
    if len(text) > INTRO_LIMIT:
        text = text[:INTRO_LIMIT].rsplit(" ", 1)[0] + " ..."
    parts = [text] if text else []
    if sections:
        parts.append("\n".join(f"### {name} ({count})" for name, count in sections))
    parts.append(f"The full release notes, every change by section, are in [CHANGELOG.md]({changelog_url(repository, tag)}) "
                 "on this branch; they are too long for a pull request body and become the GitHub release notes.")
    return "\n\n".join(parts) + "\n"


def release_pr_body(notes: str, repository: str, tag: str) -> str:
    """`notes` unchanged when GitHub accepts them as a PR body, else their summary."""
    return notes if len(notes) <= LIMIT - MARGIN else summary(notes, repository, tag)
