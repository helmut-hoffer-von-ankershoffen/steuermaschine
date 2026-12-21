"""PRs `sm ship` opened in a repository without a merge queue: the queue tick merges each at the shipped commit.

Without this a green PR of sm or the records repository waited until someone ran `sm queue auto --live` by hand
(steuermaschine #123, 2026-12-03). The merge itself is that command's one-PR pass, with all of its rules.

`sm ship --hold` holds a PR instead (NAME_HELD): neither this tick nor `sm queue auto` merges it, whatever is pushed to it
later, until `sm queue add WORD N --expected-head SHA` releases exactly that head (steuermaschine #281, 2026-12-21, merged
green before the findings of its review were fixed).
"""

from __future__ import annotations

import importlib
from typing import Any

from . import hzlib

KIND, NAME, NAME_HELD = "direct-merge", "pending", "held"


def _id(repo: str, number: int | str) -> str:
    return f"{repo.lower()}#{number}"


def release_command(repo: str, number: int | str, head: str = "SHA") -> str:
    """The one command that releases a held PR; "" for a repository `sm queue add` has no word for."""
    word = next((w for w, r in hzlib.queue_repos().items() if w and r.lower() == repo.lower()), "")
    return f"sm queue add {word} {number} --expected-head {head}" if word else ""


def hold(store: Any, repo: str, number: int, head: str) -> None:
    """Hold REPO#NUMBER (HEAD: the head it was held at, for the reader) and forget an earlier ask to merge it."""
    with store.lock(f"{KIND}.{NAME_HELD}"):
        store.save(KIND, NAME_HELD, {**(store.load(KIND, NAME_HELD) or {}), _id(repo, number): head})
    with store.lock(f"{KIND}.{NAME}"):
        pending = store.load(KIND, NAME) or {}
        if any(_id(*key.rsplit("#", 1)) == _id(repo, number) for key in pending):
            store.save(KIND, NAME, {k: v for k, v in pending.items() if _id(*k.rsplit("#", 1)) != _id(repo, number)})


def held(store: Any, repo: str, number: int | str) -> str:
    """Why REPO#NUMBER may not merge ('' when it is not held)."""
    if _id(repo, number) not in (store.load(KIND, NAME_HELD) or {}):
        return ""
    return f"held by sm ship --hold; release it: {release_command(repo, number)}"


def unhold(store: Any, repo: str, number: int | str) -> bool:
    """Release a held PR; whether it was held."""
    with store.lock(f"{KIND}.{NAME_HELD}"):
        known = dict(store.load(KIND, NAME_HELD) or {})
        if known.pop(_id(repo, number), None) is None:
            return False
        store.save(KIND, NAME_HELD, known)
    return True


def running_store() -> Any:
    """The store of the running command; None outside one (a moved function called directly holds nothing)."""
    from steuermaschine.native import runtime

    try:
        return runtime().providers.store
    except RuntimeError:
        return None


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
