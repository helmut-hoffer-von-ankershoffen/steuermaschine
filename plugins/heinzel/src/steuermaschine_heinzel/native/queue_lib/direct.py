"""PRs `sm ship` opened in a repository without a merge queue: the queue tick merges each at the shipped commit.

Without this a green PR of sm or the records repository waited until someone ran `sm queue auto --live` by hand
(steuermaschine #123, 2026-12-03). The merge itself is that command's one-PR pass, with all of its rules.

`sm ship --hold` holds a PR instead: neither this tick, `sm queue auto` nor a queue entry merges it until `sm queue add WORD N
--expected-head SHA` releases exactly that head; any later head is held again (steuermaschine #281, 2026-12-21, merged green
before the findings of its review were fixed). The hold is kept twice, and either one holds:
- the label LABEL on the PR: it survives a lost state file, counts on every Mac, and stays on after a release;
- the record NAME_HELD in the store ({"head", "released"} per PR; per branch while the PR is not open yet), written before
  the push. Only a record can say `released`, so a lost file holds a labelled PR again.
Whatever cannot be read (the PR, the record) is held. `refusal` reads both afresh; every merge call asks it directly before
the merge, under MERGE_LOCK, which setting a hold takes too: a hold is never set between the question and the merge.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import re
from collections.abc import Iterator
from typing import Any

from steuermaschine.protocols import Busy

from . import hzlib

KIND, NAME, NAME_HELD = "direct-merge", "pending", "held"
LABEL = "sm-hold"
MERGE_LOCK = f"{KIND}.merge"
MERGE_LOCK_WAIT = 330  # seconds a hold waits for a merge call that runs now (hzlib.GH_WRITE_TIMEOUT and a margin)
VIEW = "labels,headRefName,headRefOid"
UNREADABLE = "hold state unreadable, so it is held"


class HoldFailed(Exception):
    """The hold could not be written: nothing may go on as if it held."""


def governs(repo: str) -> bool:
    """Whether REPO's PRs can be held: every repository but the ones with a merge queue of their own."""
    return repo.lower() not in {r.lower() for r in hzlib.SHORT.values()}


def _id(repo: str, number: int | str) -> str:
    return f"{repo.lower()}#{number}"


def _branch_id(repo: str, branch: str) -> str:
    return f"{repo.lower()}:{branch}"


def release_command(repo: str, number: int | str, head: str = "SHA") -> str:
    """The one command that releases a held PR; "" for a repository `sm queue add` has no word for."""
    word = next((w for w, r in hzlib.queue_repos().items() if w and r.lower() == repo.lower()), "")
    return f"sm queue add {word} {number} --expected-head {head}" if word else ""


def _records(store: Any) -> dict[str, Any] | None:
    """The hold records; None when the file is there and is not what `hold` wrote."""
    if store is None:
        return {}
    try:
        data = store.load(KIND, NAME_HELD)
    except (OSError, ValueError, TypeError):
        return None
    if data is None:
        return {}
    return data if all(isinstance(v, dict) and {"head", "released"} <= v.keys() for v in data.values()) else None


def refusal_of(store: Any, repo: str, number: int | str, view: Any) -> str:
    """Why REPO#NUMBER, as VIEW (`gh pr view --json` with VIEW's fields) shows it, may not merge at that head; "" when it may."""
    if not governs(repo):
        return ""
    view = view if isinstance(view, dict) else {}
    labels, branch, head = view.get("labels"), view.get("headRefName"), str(view.get("headRefOid") or "")
    if not isinstance(labels, list) or not branch or not re.fullmatch(r"[0-9a-f]{40}", head):
        return f"{UNREADABLE}: {repo}#{number} could not be read"
    known = _records(store)
    if known is None:
        return f"{UNREADABLE}: the record {KIND}/{NAME_HELD}.json in sm's state directory is damaged; remove it (the label {LABEL} still holds), then sm ship --hold again"
    record, unopened = known.get(_id(repo, number)), _branch_id(repo, branch) in known
    marked = any(isinstance(row, dict) and row.get("name") == LABEL for row in labels)
    if not marked and record is None and not unopened:
        return ""
    if record is not None and record["released"] == head and not unopened:
        return ""
    return f"held by sm ship --hold; release it: {release_command(repo, number)}"


def read(repo: str, number: int | str) -> Any:
    return hzlib.ghj("pr", "view", str(number), "-R", repo, "--json", VIEW, default=None)


def refusal(store: Any, repo: str, number: int | str) -> str:
    """`refusal_of` a fresh read of the PR."""
    if not governs(repo):
        return ""
    return refusal_of(store, repo, number, read(repo, number))


@contextlib.contextmanager
def _changing(store: Any, clock: Any) -> Iterator[None]:
    """MERGE_LOCK, waited for while a merge call runs."""
    until = clock.now() + MERGE_LOCK_WAIT
    while True:
        try:
            with store.lock(MERGE_LOCK):
                yield
            return
        except Busy as busy:
            if clock.now() >= until:
                raise HoldFailed(f"a merge call is still running ({busy}): nothing was held") from None
            clock.sleep(1)


def hold(store: Any, clock: Any, repo: str, head: str, *, number: int | None = None, branch: str = "") -> None:
    """Record the hold of REPO#NUMBER, or of BRANCH while its PR is not open yet, and forget an earlier ask to merge it."""
    with _changing(store, clock):
        known = _records(store)
        if known is None:
            raise HoldFailed(f"the record {KIND}/{NAME_HELD}.json in sm's state directory is damaged: remove it, then this command again")
        known[_branch_id(repo, branch) if number is None else _id(repo, number)] = {"head": head, "released": ""}
        if number is not None and branch:
            known.pop(_branch_id(repo, branch), None)
        store.save(KIND, NAME_HELD, known)
    if number is None:
        return
    with store.lock(f"{KIND}.{NAME}"):
        pending = store.load(KIND, NAME) or {}
        store.save(KIND, NAME, {k: v for k, v in pending.items() if _id(*k.rsplit("#", 1)) != _id(repo, number)})


def mark(repo: str, number: int) -> bool:
    """Put LABEL on the PR (GitHub creates the label when the repository has none); whether GitHub shows it now."""
    code, out = hzlib.gh("api", "--method", "POST", f"repos/{repo}/issues/{number}/labels", "-f", f"labels[]={LABEL}")
    try:
        return code == 0 and any(row["name"] == LABEL for row in json.loads(out))
    except (ValueError, KeyError, TypeError):
        return False


def release(store: Any, clock: Any, repo: str, number: int | str, head: str) -> None:
    """Let REPO#NUMBER merge at HEAD, and at no other head."""
    view = read(repo, number)
    with _changing(store, clock):
        known = _records(store)
        if known is None or not isinstance(view, dict) or view.get("headRefOid") != head:
            raise HoldFailed(f"{repo}#{number} stays held: the hold record or the PR at {head[:12]} could not be read")
        known.pop(_branch_id(repo, str(view.get("headRefName") or "")), None)
        known[_id(repo, number)] = {"head": head, "released": head}
        store.save(KIND, NAME_HELD, known)


def released(store: Any, repo: str, number: int | str) -> str:
    """The head REPO#NUMBER was released at, or ""."""
    return str(((_records(store) or {}).get(_id(repo, number)) or {}).get("released") or "")


def running() -> tuple[Any, Any]:
    """The store and clock of the running command; HoldFailed outside one."""
    from steuermaschine.native import runtime

    try:
        found = runtime().providers
    except RuntimeError:
        raise HoldFailed("no running command: the hold record cannot be written") from None
    return found.store, found.clock


def running_store() -> Any:
    """The store of the running command; None outside one (a moved function called directly: the label alone holds)."""
    try:
        return running()[0]
    except HoldFailed:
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
