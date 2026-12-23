"""Every GitHub release of a repository, page by page.

For a token that may write, GitHub's REST list shows ALL drafts before the first published release, however old they are (24 of
them on 23 December 2026, one more for each candidate that is hidden). So one page of it says nothing about what is public.
Who needs only the published ones asks `gh release list --exclude-drafts`, which goes by date.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

PER_PAGE, PAGES = 100, 30


def every(get: Callable[[str], Any]) -> list[dict[str, Any]] | None:
    """All releases, drafts included, through GET (one path of the repository as JSON); None when a page cannot be read or the
    list does not end within PAGES."""
    rows: list[dict[str, Any]] = []
    for page in range(1, PAGES + 1):
        listed = get(f"releases?per_page={PER_PAGE}" + (f"&page={page}" if page > 1 else ""))
        if not isinstance(listed, list) or not all(isinstance(row, dict) for row in listed):
            return None
        rows += listed
        if len(listed) < PER_PAGE:
            return rows
    return None
