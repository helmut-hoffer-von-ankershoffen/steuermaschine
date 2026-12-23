"""The commits GitHub makes for sm, each with the owner's noreply address as its author (`steuermaschine.github.author`).

`gh pr merge` takes the address as `--author-email`. GitHub's REST calls for a merge and for a branch take none, and
neither does its update-branch; the GraphQL calls here do. `mergePullRequest` merges now or refuses, as the REST call
does: it never enqueues for later. `gh` is the caller's own (`hzlib.gh`, `merge_train.gh`): (exit code, output).
"""

from __future__ import annotations

import json
from collections.abc import Callable

from steuermaschine.github import author

from . import hzlib

Gh = Callable[..., tuple[int, str]]
SUBJECT = "chore: merge origin/main"  # as `sm pr update` writes it: GitHub's own subject tripped the private-term deny-list
MERGE_NOW = """mutation($pr: ID!, $head: GitObjectID!, $email: String!, $subject: String) {
  mergePullRequest(input: {pullRequestId: $pr, expectedHeadOid: $head, mergeMethod: SQUASH, authorEmail: $email, commitHeadline: $subject}) {
    pullRequest { state } } }"""
MERGE_BRANCH = """mutation($repository: ID!, $base: String!, $head: String!, $message: String!, $email: String!) {
  mergeBranch(input: {repositoryId: $repository, base: $base, head: $head, commitMessage: $message, authorEmail: $email}) {
    mergeCommit { oid } } }"""


def read() -> tuple[str, str]:
    """(the owner's noreply address, "") or ("", why nothing may be merged)."""
    return author.checked(hzlib.OWNER_EMAIL, "OWNER_EMAIL of queue_lib/hzlib.py")


def merge_now(gh: Gh, repo: str, pr: str, head: str, subject: str = "") -> tuple[int, str]:
    """Squash PR at exactly HEAD, now or not at all. Without a SUBJECT GitHub's default title stands."""
    email, why = read()
    if why:
        return 1, why
    code, node = gh("pr", "view", pr, "-R", repo, "--json", "id", "--jq", ".id")
    if code or not node.strip():
        return code or 1, f"the id of PR {pr} cannot be read; nothing was merged"
    return gh("api", "graphql", "-f", f"query={MERGE_NOW}", "-f", f"pr={node.strip()}", "-f", f"head={head}", "-f", f"email={email}",
              *(("-f", f"subject={subject}") if subject else ()))


def merge_branch(gh: Gh, repo: str, base: str, head: str, message: str) -> tuple[int, str, str]:
    """Merge HEAD (a branch or a commit) into the branch BASE: (exit code, output, the merge commit or "")."""
    email, why = read()
    if why:
        return 1, why, ""
    code, node = gh("api", f"repos/{repo}", "--jq", ".node_id")
    if code or not node.strip():
        return code or 1, f"the id of {repo} cannot be read; nothing was merged", ""
    code, out = gh("api", "graphql", "-f", f"query={MERGE_BRANCH}", "-f", f"repository={node.strip()}", "-f", f"base={base}",
                   "-f", f"head={head}", "-f", f"message={message}", "-f", f"email={email}")
    try:
        commit = json.loads(out)["data"]["mergeBranch"]["mergeCommit"]["oid"] if code == 0 else ""
    except (ValueError, KeyError, TypeError):
        commit = ""  # merged nothing, or an answer nobody can read
    return code, out, commit if isinstance(commit, str) else ""
