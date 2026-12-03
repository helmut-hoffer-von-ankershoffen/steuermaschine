"""PRs `sm ship` opened in a repository without a merge queue: the queue tick merges each at the shipped commit.

Without this a green PR of sm or the records repository waited until someone ran `sm queue auto --live` by hand
(steuermaschine #123, 2026-12-03). The merge itself is that command's one-PR pass, with all of its rules.
"""

from __future__ import annotations

import importlib
from typing import Any

KIND, NAME = "direct-merge", "pending"


def remember(store: Any, repo: str, number: int, head: str) -> None:
    """Ask the tick to merge REPO#NUMBER once it is ready, at HEAD only."""
    with store.lock(f"{KIND}.{NAME}"):
        pending = store.load(KIND, NAME) or {}
        pending[f"{repo}#{number}"] = head
        store.save(KIND, NAME, pending)


def forget(store: Any, key: str, head: str) -> None:
    with store.lock(f"{KIND}.{NAME}"):
        pending = store.load(KIND, NAME) or {}
        if pending.get(key) == head:  # a newer ship of the same PR stays
            del pending[key]
            store.save(KIND, NAME, pending)


def tick(rt: Any, log: Any) -> None:
    """One look at every remembered PR; a closed PR or a moved head is forgotten (shipping again remembers it)."""
    auto = importlib.import_module("steuermaschine_heinzel.native.auto_merge")  # by name: the merge pass is its own write unit
    gh = importlib.import_module(__package__.rpartition(".")[0] + ".go").world().gh
    for key, head in dict(rt.providers.store.load(KIND, NAME) or {}).items():
        repo, _, number = key.partition("#")
        view, why = gh.try_json(["pr", "view", number, "-R", repo, "--json", "state,headRefOid"], timeout=30)
        if why or not isinstance(view, dict):
            continue  # unreadable is not closed: the next tick reads again
        if view.get("state") != "OPEN" or view.get("headRefOid") != head:
            forget(rt.providers.store, key, head)
            continue
        for row in auto.queue_auto(live=True, dispatch=False, repo=repo, pr=int(number)).rows:
            log(f"direct merge {key}: {row.action} {row.why}".rstrip())
            if row.action == "merged":
                forget(rt.providers.store, key, head)
