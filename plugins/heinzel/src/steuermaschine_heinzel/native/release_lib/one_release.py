"""The one GitHub release of a tag, a draft too, and whether it was ever public.

Not through the release list: for a token that may write, GitHub shows ALL drafts there before the first published release (24 on
23 December 2026, one more for each candidate that is hidden), so one page says nothing, and every page is more each day. The
question for the tag alone answers 404 for a draft as for nothing. GraphQL knows drafts and tells "none" from "no answer"; the
date of a hidden release it leaves out, and that one stands in REST, under the release's number.

Who needs the newest published ones asks `gh release list --exclude-drafts`, which goes by date.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

QUERY = "query($owner: String!, $repo: String!, $tag: String!) { repository(owner: $owner, name: $repo) { release(tagName: $tag) { databaseId } } }"
MARKER = "acceptance.json"  # the verdict that Core's release tail puts on a public release
Ask = Callable[[list[str]], Any]
"""One `gh api` call by its arguments, as JSON; None when it gave no answer, "not found" included."""


class Unread(Exception):
    """GitHub gave no clear answer: nobody may take it for "there is none"."""


def named(ask: Ask, repo: str, tag: str) -> dict[str, Any] | None:
    """The release of TAG in REPO as REST gives it, a published one before a draft; None when there is none.

    Raises:
        Unread: There is no clear answer.
    """
    public = ask([f"repos/{repo}/releases/tags/{tag}"])
    if isinstance(public, dict) and public.get("tag_name") == tag:
        return public
    owner, _, name = repo.partition("/")
    answer = ask(["graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}", "-f", f"repo={name}", "-f", f"tag={tag}"])
    data = answer.get("data") if isinstance(answer, dict) and not answer.get("errors") else None
    found = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(found, dict) or "release" not in found:
        raise Unread(f"whether {repo} has a release {tag} cannot be read")
    if found["release"] is None:
        return None
    number = found["release"].get("databaseId") if isinstance(found["release"], dict) else None
    row = ask([f"repos/{repo}/releases/{number}"]) if type(number) is int else None
    if not isinstance(row, dict) or row.get("tag_name") != tag:
        raise Unread(f"the release {tag} of {repo} cannot be read")
    return row


def was_public(row: dict[str, Any]) -> bool:
    """Whether people could install ROW, now or before: Core hides superseded candidates as drafts, and they keep their date of
    publication and the marker of their acceptance. A draft that a failed Publish left has neither."""
    return row.get("draft") is not True or bool(row.get("published_at")) or any(isinstance(a, dict) and a.get("name") == MARKER for a in row.get("assets") or [])
