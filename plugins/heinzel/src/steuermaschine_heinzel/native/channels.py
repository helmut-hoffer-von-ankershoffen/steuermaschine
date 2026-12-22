"""The three channels Dev, Beta and Stable, and the only place that still reads the old word for Dev.

hz up to 0.9.99rc32 stores its Dev channel as `edge`; later versions store `dev`. Core's repository variable
RELEASE_CHANNELS may hold the old word too. Both are read here and nowhere else, and never written or shown.

Its end: remove OLD and its uses when all three Macs run an hz above 0.9.99rc32, RELEASE_CHANNELS no longer holds the
word, and the newest performance sample that holds it is older than `performance_keep_days` (90 days).
"""

from __future__ import annotations

import re

OLD = "edge"  # the old word: see the end above
DEV = "dev"
CANDIDATE_WORDS = ("beta", "rc")
"""The words in RELEASE_CHANNELS that switch release candidates to their own branch. `dev` is not one of them: it switches
on the hourly Dev builds."""


def current(stored: str) -> str:
    """hz's stored channel as it is named today."""
    return DEV if stored == OLD else stored


def cuts_candidates(value: str) -> bool:
    """Whether RELEASE_CHANNELS switches candidates to their own release branch."""
    return bool({*CANDIDATE_WORDS, OLD} & set(re.split(r"[,\s]+", value)))
