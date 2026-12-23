"""Whose address stands in a commit that GitHub makes: a merged pull request, or main merged into a branch.

Without one in the call GitHub takes the account's main address, and a public repository shows it for ever, however
careful the commits were that were pushed. So every such call names a noreply address, or it is not made
(tests/test_merge_author.py goes over every call in this repository).
"""

from __future__ import annotations

import re

NOREPLY = re.compile(r"(?:\d+\+)?[A-Za-z0-9-]+(?:\[bot\])?@users\.noreply\.github\.com")


def checked(address: str, source: str) -> tuple[str, str]:
    """(ADDRESS, "") for a GitHub noreply address, else ("", why). The reason never repeats it: it may be a private one."""
    address = address.strip()
    if NOREPLY.fullmatch(address):
        return address, ""
    fault = "is no GitHub noreply address" if address else "is not set"
    return "", f"{source} {fault}: the merge would show a private address; it takes ID+LOGIN@users.noreply.github.com"
