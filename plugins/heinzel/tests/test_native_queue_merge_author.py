"""queue_lib.merge_author: what GitHub merges for sm carries the owner's noreply address, or is not merged."""

import json

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, merge_author

HEAD = "a" * 40


class Gh:
    def __init__(self, node=(0, "node\n"), answer=(0, "{}")):
        self.node, self.answer, self.calls = node, answer, []

    def __call__(self, *args):
        self.calls.append(args)
        return self.answer if args[:2] == ("api", "graphql") else self.node


def variables(call):
    return dict(word.split("=", 1) for word in call[5::2])


def test_the_owners_address_is_a_noreply_one():
    assert merge_author.read() == (hzlib.OWNER_EMAIL, "")


def test_a_merge_now_is_pinned_squashed_and_has_the_author():
    gh = Gh()
    assert merge_author.merge_now(gh, "o/r", "7", HEAD, "chore(release): v1") == (0, "{}")
    assert gh.calls[0] == ("pr", "view", "7", "-R", "o/r", "--json", "id", "--jq", ".id")
    assert "expectedHeadOid: $head, mergeMethod: SQUASH, authorEmail: $email" in gh.calls[1][3]
    assert variables(gh.calls[1]) == {"pr": "node", "head": HEAD, "email": hzlib.OWNER_EMAIL, "subject": "chore(release): v1"}
    merge_author.merge_now(gh, "o/r", "7", HEAD)
    assert "subject" not in variables(gh.calls[3])  # GitHub's default title, as before


@pytest.mark.parametrize(("answer", "commit"), [
    ((0, json.dumps({"data": {"mergeBranch": {"mergeCommit": {"oid": HEAD}}}})), HEAD),
    ((0, json.dumps({"data": {"mergeBranch": {"mergeCommit": None}}})), ""),
    ((0, "no json"), ""),
    ((0, json.dumps({"data": {"mergeBranch": {"mergeCommit": {"oid": 5}}}})), ""),
    ((1, json.dumps({"data": {"mergeBranch": {"mergeCommit": {"oid": HEAD}}}})), ""),
])
def test_a_branch_merge_returns_its_commit_or_none(answer, commit):
    gh = Gh(answer=answer)
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (*answer, commit)
    assert variables(gh.calls[1]) == {"repository": "node", "base": "fix/x", "head": "main", "message": "m", "email": hzlib.OWNER_EMAIL}


@pytest.mark.parametrize("node", [(1, "HTTP 502"), (0, " \n")])
def test_an_unread_id_merges_nothing(node):
    gh = Gh(node=node)
    assert merge_author.merge_now(gh, "o/r", "7", HEAD) == (1, "the id of PR 7 cannot be read; nothing was merged")
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (1, "the id of o/r cannot be read; nothing was merged", "")
    assert not [call for call in gh.calls if call[:2] == ("api", "graphql")]


@pytest.mark.parametrize("address", ["", "someone@example.com"])
def test_without_a_noreply_address_github_is_not_even_asked(monkeypatch, address):
    monkeypatch.setattr(hzlib, "OWNER_EMAIL", address)
    gh = Gh()
    code, why = merge_author.merge_now(gh, "o/r", "7", HEAD)
    assert merge_author.merge_branch(gh, "o/r", "fix/x", "main", "m") == (1, why, "")
    assert code == 1 and why.startswith("OWNER_EMAIL of queue_lib/hzlib.py is n") and "example.com" not in why and not gh.calls
