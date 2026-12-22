"""The three channels Dev, Beta and Stable, and the only place that still reads the old word for Dev.

hz up to 0.9.99rc32 stores its Dev channel as `edge`; later versions store `dev`. Core's repository variable
RELEASE_CHANNELS may hold the old word too, and so may a kept agent report. They are read here and nowhere else, and the
old word is never written or shown.

Its end: remove OLD and its uses when all three Macs run an hz above 0.9.99rc32, RELEASE_CHANNELS no longer holds the
word, and the newest performance sample that holds it is older than `performance_keep_days` (90 days).
"""

from __future__ import annotations

import re

OLD = "edge"  # the old word: see the end above
DEV = "dev"
CANDIDATES = "rc"
"""The word in RELEASE_CHANNELS that switches release candidates X.Y.ZrcN to their own branch. `dev` switches on the hourly
Dev builds and says nothing about candidates."""
PLAIN_NUMBERS = "beta"
"""With this word Core cuts a candidate as a plain X.Y.Z, whatever else the variable names."""


def current(stored: str) -> str:
    """hz's stored channel as it is named today."""
    return DEV if stored == OLD else stored


def renamed(text: str) -> str:
    """An activity or a worker's alias (`/root/NAME-1`) of a kept agent report, with today's word."""
    return re.sub(rf"(?<![a-z]){OLD}(?![a-z])", DEV, text)


def plain_numbers(value: str | None) -> bool:
    """Whether RELEASE_CHANNELS makes Core cut candidates as plain X.Y.Z."""
    return PLAIN_NUMBERS in re.split(r"[,\s]+", value or "")


def cuts_candidates(value: str) -> tuple[bool, str]:
    """(ready, why not): whether RELEASE_CHANNELS makes Core cut candidates on their own branch that sm can follow."""
    words = set(re.split(r"[,\s]+", value))
    if PLAIN_NUMBERS in words:
        return False, f"with {PLAIN_NUMBERS} Core cuts plain numbers X.Y.Z, and sm cannot follow those yet, only X.Y.ZrcN"
    return bool({CANDIDATES, OLD} & words), ""
