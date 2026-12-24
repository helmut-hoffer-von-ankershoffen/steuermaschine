"""The words a flow line uses for the repositories."""

from __future__ import annotations

from ..queue_lib import hzlib

SHOWN = ("core", "plugins", "sm", "apple", "management")  # the words the view knows
NAMES = {hzlib.CORE.lower(): "core", hzlib.PLUGINS.lower(): "plugins", hzlib.SM.lower(): "sm"}


def word(repo: str) -> str:
    """`core` for OWNER/heinzel, `plugins`, `sm`, else the repository's name without `heinzel-`."""
    slug = repo.lower()
    return NAMES.get(slug) or slug.rpartition("/")[2].removeprefix("heinzel-")
