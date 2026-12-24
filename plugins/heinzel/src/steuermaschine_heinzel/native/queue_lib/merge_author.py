"""The commits GitHub makes for sm, each with the owner's noreply address as its author (`steuermaschine.github.author`).

`gh pr merge` takes the address as `--author-email`. GitHub's REST calls for a merge and for a branch take none, and
neither does its update-branch; the GraphQL calls here do. `mergePullRequest` merges now or refuses, as the REST call
does: it never enqueues for later. `gh` is the caller's own (`hzlib.gh`, `merge_train.gh`): (exit code, output).

GitHub refuses an address that the account doesn't allow. sm asks before the first merge of a tick whether it does, so
that a closed setting is one ALERT and not a failed merge of every PR. A yes is kept for a day, a no is asked again.
The question can be unreadable or its yes wrong: then the first merge that GitHub refuses for the address raises the same
ALERT at once, and a merge that GitHub takes ends it, not another yes.
The answer holds the account's private addresses: `gh` passes on true or false, nothing else reaches sm.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from collections.abc import Callable

from steuermaschine.github import author

from ... import state as statedir
from . import hzlib, stall_wake, wire

Gh = Callable[..., tuple[int, str]]
SETTING = author.SETTING
ALARM = "merge-author"
KEPT = "merge-author.json"
DAY = 86400.0
UP_TO_DATE = "it has all of that already"
CLOSED = f"nothing is merged: GitHub takes no noreply address from this account until {SETTING} is on"
ASK = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { viewerPossibleCommitEmails } }"""
SUBJECT = "chore: merge origin/main"  # as `sm pr update` writes it: GitHub's own subject tripped the private-term deny-list
MERGE_NOW = """mutation($pr: ID!, $head: GitObjectID!, $email: String!, $subject: String) {
  mergePullRequest(input: {pullRequestId: $pr, expectedHeadOid: $head, mergeMethod: SQUASH, authorEmail: $email, commitHeadline: $subject}) {
    pullRequest { state } } }"""
MERGE_BRANCH = """mutation($repository: ID!, $base: String!, $head: String!, $message: String!, $email: String!) {
  mergeBranch(input: {repositoryId: $repository, base: $base, head: $head, commitMessage: $message, authorEmail: $email}) {
    mergeCommit { oid } } }"""


_ANSWERS: dict[str, tuple[float, str]] = {}  # REPO: (when asked, why not), for one tick


def begin() -> None:
    """A new tick: a no of the last one is asked again."""
    _ANSWERS.clear()


def read(repo: str) -> tuple[str, str]:
    """(the owner's noreply address, "") or ("", why nothing may be merged in REPO)."""
    email, why = author.checked(hzlib.OWNER_EMAIL, "OWNER_EMAIL of queue_lib/hzlib.py")
    why = why or closed(repo, email)
    return ("", why) if why else (email, "")


def closed(repo: str, email: str) -> str:
    """Why GitHub would refuse EMAIL as an author in REPO, with one ALERT for all of them; "" when it takes it.

    An answer that cannot be read holds nothing back: every call names the address, and GitHub refuses a wrong one."""
    hit = _ANSWERS.get(repo)
    if hit and time.monotonic() - hit[0] < hzlib.RULES_TTL:
        return hit[1]
    now, kept, of = time.time(), _kept(), _of(email)
    row = kept.get(repo)
    mine = row if isinstance(row, dict) and row.get("of") == of else {}
    if isinstance(mine.get("until"), int | float) and now < mine["until"] <= now + DAY:
        return ""
    allowed = asks(repo, email)
    why = CLOSED if allowed is False else ""
    _ANSWERS[repo] = (time.monotonic(), why)
    with contextlib.suppress(Exception):  # the reason stands in the queue anyway; an alarm that cannot be written stops nothing
        if why:
            wire.raise_alarm(ALARM, "ALERT", f"MERGES STAND STILL: {why}; the next tick asks again and goes on by itself")
        elif allowed and "refused" not in mine:  # after a refusal a yes proves nothing: only a merge does (`taken`)
            stall_wake.write_json(statedir.root() / KEPT, {**kept, repo: {"of": of, "until": now + DAY}})
            wire.clear_alarm(ALARM)
    return why


def asks(repo: str, email: str) -> bool | None:
    """Whether the account may author a commit of REPO with EMAIL; None when GitHub cannot be read."""
    owner, _, name = repo.partition("/")
    code, out = hzlib.gh("api", "graphql", "-f", f"query={ASK}", "-f", f"owner={owner}", "-f", f"name={name}", "--jq",
                         f'.data.repository.viewerPossibleCommitEmails | if (. // []) == [] then "unknown" else any(ascii_downcase == {json.dumps(email.lower())}) end')
    return {"true": True, "false": False}.get(out.strip()) if code == 0 else None


def _of(email: str) -> str:
    """What stands for EMAIL in a file."""
    return hashlib.sha256(email.encode()).hexdigest()[:12]


def _kept() -> dict[str, object]:
    try:
        data = json.loads((statedir.root() / KEPT).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def refusal(repo: str, out: str) -> str:
    """Why GitHub refused, in its own words and on one line: the messages of an API answer, which come last in it, or
    what `gh` said. A refused address names the setting and raises the ALERT, and the kept yes for REPO no longer counts."""
    try:
        body = json.loads(out)
        rows = body.get("errors") or [body]
        words = "; ".join(str(row["message"]) for row in rows if row.get("message"))
    except (ValueError, AttributeError, TypeError, KeyError):
        words = ""
    words = author.explained(words or next((line for line in reversed(out.splitlines()) if line.strip()), "").strip())
    if author.REFUSED.search(words):
        _ANSWERS.pop(repo, None)
        with contextlib.suppress(Exception):
            wire.raise_alarm(ALARM, "ALERT", f"MERGES STAND STILL: GitHub refuses the address of the merge's author. {words}; "
                                             "every tick tries again, and the first merge that GitHub takes ends this alert")
        with contextlib.suppress(OSError):
            stall_wake.write_json(statedir.root() / KEPT, {**_kept(), repo: {"of": _of(hzlib.OWNER_EMAIL), "refused": time.time()}})
    return words


def taken() -> None:
    """GitHub took a merge with the address: that ends the ALERT, also one of a no that cannot be asked again, and the marks of
    a refusal in every repository, for the setting is the account's."""
    kept = _kept()
    left = {name: row for name, row in kept.items() if not (isinstance(row, dict) and "refused" in row)}
    with contextlib.suppress(Exception):
        wire.clear_alarm(ALARM)
        if left != kept:
            stall_wake.write_json(statedir.root() / KEPT, left)


def merge_now(gh: Gh, repo: str, pr: str, head: str, subject: str = "") -> tuple[int, str]:
    """Squash PR at exactly HEAD, now or not at all: (exit code, output or why not). Without a SUBJECT GitHub's default title stands."""
    email, why = read(repo)
    if why:
        return 1, why
    code, node = gh("pr", "view", pr, "-R", repo, "--json", "id", "--jq", ".id")
    if code or not node.strip():
        return code or 1, f"the id of PR {pr} cannot be read; nothing was merged"
    code, out = gh("api", "graphql", "-f", f"query={MERGE_NOW}", "-f", f"pr={node.strip()}", "-f", f"head={head}", "-f", f"email={email}",
                   *(("-f", f"subject={subject}") if subject else ()))
    if code:
        return code, refusal(repo, out)
    taken()
    return code, out


def merge_branch(gh: Gh, repo: str, base: str, head: str, message: str) -> tuple[int, str, str]:
    """Merge HEAD (a branch or a commit) into the branch BASE: (exit code, output or why not, the merge commit or "")."""
    email, why = read(repo)
    if why:
        return 1, why, ""
    code, node = gh("api", f"repos/{repo}", "--jq", ".node_id")
    if code or not node.strip():
        return code or 1, f"the id of {repo} cannot be read; nothing was merged", ""
    code, out = gh("api", "graphql", "-f", f"query={MERGE_BRANCH}", "-f", f"repository={node.strip()}", "-f", f"base={base}",
                   "-f", f"head={head}", "-f", f"message={message}", "-f", f"email={email}")
    if code:
        return code, refusal(repo, out), ""
    try:
        commit = json.loads(out)["data"]["mergeBranch"]["mergeCommit"]["oid"]
    except (ValueError, KeyError, TypeError):
        commit = ""  # merged nothing, or an answer nobody can read
    if not isinstance(commit, str) or not commit:
        return code, out, ""
    taken()
    return code, out, commit


def nothing_new(code: int, out: str) -> bool:
    """Whether `merge_branch` made no commit because BASE has all of HEAD."""
    return '"mergeCommit":null' in out.replace(" ", "") if code == 0 else "already merged" in out.lower()
