"""The choice of the release PR (open before merged, closed ignored, two open refuse, a fork's never counts)."""

from __future__ import annotations

import json

import pytest

from steuermaschine_heinzel.native.release_lib import runner as runner_lib


def prs(monkeypatch, listed):
    monkeypatch.setattr(runner_lib.hzlib, "ghj", lambda *a, **k: listed)


def test_the_open_pr_wins_over_a_closed_one_of_a_dropped_candidate(monkeypatch):
    prs(monkeypatch, [{"number": 1, "state": "CLOSED"}, {"number": 2, "state": "OPEN"}])
    assert runner_lib.release_pr("v0.9.42") == {"number": 2, "state": "OPEN"}
    prs(monkeypatch, [{"number": 2, "state": "OPEN"}, {"number": 1, "state": "CLOSED"}])
    assert runner_lib.release_pr("v0.9.42") == {"number": 2, "state": "OPEN"}


def test_a_closed_pr_alone_is_no_release_pr_and_a_merged_one_is(monkeypatch):
    prs(monkeypatch, [{"number": 1, "state": "CLOSED"}])
    assert runner_lib.release_pr("v0.9.42") is None
    prs(monkeypatch, [{"number": 1, "state": "CLOSED"}, {"number": 3, "state": "MERGED"}])
    assert runner_lib.release_pr("v0.9.42") == {"number": 3, "state": "MERGED"}
    prs(monkeypatch, [])
    assert runner_lib.release_pr("v0.9.42") is None


def test_a_fork_pr_with_the_release_branch_name_is_not_the_release_pr(monkeypatch):
    seen = {}

    def ghj(*argv, **k):
        seen["argv"] = argv
        return [{"number": 1, "state": "CLOSED", "isCrossRepository": False}, {"number": 99, "state": "OPEN", "isCrossRepository": True}]

    monkeypatch.setattr(runner_lib.hzlib, "ghj", ghj)
    assert runner_lib.release_pr("v0.9.42") is None  # only the fork's PR is open: no release PR of ours
    assert "isCrossRepository" in seen["argv"][seen["argv"].index("--json") + 1]
    prs(monkeypatch, [{"number": 99, "state": "OPEN", "isCrossRepository": True}, {"number": 2, "state": "OPEN", "isCrossRepository": False}])
    assert runner_lib.release_pr("v0.9.42")["number"] == 2


def test_the_drop_proof_ignores_a_fork_pr_of_the_same_branch_name(monkeypatch):
    import io
    import urllib.error

    def refuse(url, timeout=0):
        raise urllib.error.HTTPError(url, 404, "nf", {}, io.BytesIO())

    nodes = [{"number": 99, "state": "OPEN", "headRefName": "release/v0.9.42", "isCrossRepository": True},
             {"number": 5, "state": "CLOSED", "headRefName": "release/v0.9.42", "isCrossRepository": False}]
    reply = json.dumps({"data": {"repository": {"ref": None, "branch": None, "release": None, "pullRequests": {"nodes": nodes}}}})
    monkeypatch.setattr(runner_lib.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(runner_lib.hzlib, "gh", lambda *a, **k: (0, reply))
    monkeypatch.setattr(runner_lib, "drop_active_runs", lambda head: [])
    assert runner_lib.drop_identity("0.9.42") == {"open": [], "closed": [5], "branch": False}  # the fork's PR would be closed by --close-pr


def test_two_open_pull_requests_on_the_release_branch_refuse(monkeypatch):
    prs(monkeypatch, [{"number": 1, "state": "OPEN"}, {"number": 2, "state": "OPEN"}])
    with pytest.raises(runner_lib.Stop, match=r"more than one open release PR for v0.9.42 \(#1, #2\)"):
        runner_lib.release_pr("v0.9.42")


def test_a_failed_merge_with_only_a_closed_pr_stops_instead_of_crashing(monkeypatch):
    prs(monkeypatch, [{"number": 1, "state": "OPEN"}])
    monkeypatch.setattr(runner_lib, "pending_waiver", lambda v: None)
    monkeypatch.setattr(runner_lib.hzlib, "load", lambda name: type("T", (), {"train": staticmethod(lambda *a, **k: (False, "red"))}))
    calls = iter([{"number": 1, "state": "OPEN"}, None])
    monkeypatch.setattr(runner_lib, "release_pr", lambda tag: next(calls))
    with pytest.raises(runner_lib.Stop, match="not merged: red"):
        runner_lib.merge_release_pr("v0.9.42")
