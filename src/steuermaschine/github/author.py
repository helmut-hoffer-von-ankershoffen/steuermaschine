"""Whose address stands in a commit that GitHub makes: a merged pull request, or main merged into a branch.

Without one in the call GitHub takes the account's main address, and a public repository shows it for ever, however
careful the commits were that were pushed. So every such call names a noreply address, or it is not made
(tests/test_merge_author.py goes over every call in this repository).
"""

from __future__ import annotations

import re

NOREPLY = re.compile(r"(?:\d+\+)?[A-Za-z0-9-]+(?:\[bot\])?@users\.noreply\.github\.com")
SETTING = '"Keep my email addresses private" (https://github.com/settings/emails)'
# Also as a link or raw JSON writes it. An unbroken run of characters is read once: it starts at its beginning and gives nothing back,
# or a long word without an address would be read again from each of its characters.
ADDRESS = re.compile(r"(?<![\w.+\[\]-])(?:[\w.+\[\]-]++(?:@|%40|\\u0040)(?:localhost\b|[\w-]++(?:\.[\w-]++)++))++")
REFUSED = re.compile(r"invalid email address", re.IGNORECASE)


def is_bot(actor: object) -> bool | None:
    """Whether a GitHub GraphQL actor is a bot, or None without a known author type."""
    if not isinstance(actor, dict):
        return None
    kind = actor.get("__typename")
    login = actor.get("login")
    if kind == "Bot" or (isinstance(login, str) and login.endswith("[bot]")):
        return True
    return False if kind in ("User", "Organization", "Mannequin") else None


def checked(address: str, source: str) -> tuple[str, str]:
    """(ADDRESS, "") for a GitHub noreply address, else ("", why). The reason never repeats it: it may be a private one."""
    address = address.strip()
    if NOREPLY.fullmatch(address):
        return address, ""
    fault = "is no GitHub noreply address" if address else "is not set"
    return "", f"{source} {fault}: the merge would show a private address; it takes ID+LOGIN@users.noreply.github.com"


def masked(words: str) -> str:
    """WORDS without an address, not with a noreply one either. Before a cut, never after it: half an address is not known as one."""
    return ADDRESS.sub("[address]", words)


def explained(words: str) -> str:
    """GitHub's WORDS for a person: `masked`, and for a refused author address with the setting of the account that allows it."""
    words = masked(words)
    return f"{words}: the account takes it once {SETTING} is on" if REFUSED.search(words) and SETTING not in words else words
