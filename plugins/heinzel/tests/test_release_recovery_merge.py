"""The only write is the protected, immutable, unwaived merge requested by --apply."""
from types import SimpleNamespace

import pytest

from steuermaschine.engine import Refuse
from steuermaschine_heinzel.native import release_recovery_merge as recovery

CORE = recovery.hzlib.CORE
HEAD, BASE, TREE, TAG, OLD = (char * 40 for char in "abcde")
ARGS = ("0.9.58", TAG, OLD, 12, 100, HEAD, BASE, TREE, 13)


@pytest.fixture
def facts(monkeypatch):
    repo = f"repos/{CORE}"
    pr = {"state": "open", "draft": False, "title": "chore(release): v0.9.58", "auto_merge": None,
          "head": {"repo": {"full_name": CORE}, "ref": "release/v0.9.58", "sha": HEAD},
          "base": {"repo": {"full_name": CORE}, "ref": "main", "sha": BASE}}
    source = {"sha": HEAD, "commit": {"tree": {"sha": TREE}}, "parents": [{"sha": BASE}]}
    variable = {"name": "HEINZEL_MAC_CANDIDATE_RUN", "value": "13"}
    main = {"protected": True, "name": "main", "commit": {"sha": BASE}}
    reads = {f"{repo}/pulls/100": pr, f"{repo}/commits/{HEAD}": source, f"{repo}/branches/main": main,
             f"{repo}/actions/variables/HEINZEL_MAC_CANDIDATE_RUN": variable}
    rows = [{"number": 100}]
    proof = {"event": "pull_request", "run_id": 13, "run_attempt": 1, "head": HEAD, "base": BASE, "tree": TREE}
    hold = SimpleNamespace(reason=f"Core 0.9.58 unpublished-tag recovery: hold exact candidate base {BASE}", excepted=[])
    old = []
    monkeypatch.setattr(recovery.recovery_preflight, "verify", lambda *args: old.append(args))
    monkeypatch.setattr(recovery.runner, "pending_waiver", lambda version: None)
    monkeypatch.setattr(recovery.queue_hold, "current", lambda: hold)
    monkeypatch.setattr(recovery.rejection, "api", reads.__getitem__)
    monkeypatch.setattr(recovery.hzlib, "ghj", lambda *args, **kwargs: rows)
    monkeypatch.setattr(recovery.candidate_policy, "verify_pr", lambda pr: proof)

    return SimpleNamespace(**locals())


def test_preview(facts):
    assert not recovery.recovery_merge(*ARGS, apply=False).merged
    assert facts.old == [ARGS[:4]]


@pytest.mark.parametrize(("field", "key", "value"), [
    ("pr", "draft", True), ("pr", "auto_merge", {}), ("pr", "state", "closed"),
    ("pr", "title", "other"), ("source", "parents", []), ("proof", "run_attempt", 2),
    ("proof", "run_id", 12), ("proof", "tree", HEAD), ("proof", "event", "workflow_dispatch"),
    ("proof", "owner_waiver", {}), ("main", "protected", False), ("main", "commit", {"sha": HEAD}),
    ("variable", "value", "12"),
])
def test_refuses_changed_identity(facts, field, key, value):
    getattr(facts, field)[key] = value
    with pytest.raises(Refuse):
        recovery.recovery_merge(*ARGS, apply=True)


def test_duplicate_canonical_pr(facts):
    facts.rows.append({"number": 101})
    with pytest.raises(Refuse):
        recovery.recovery_merge(*ARGS, apply=True)


@pytest.mark.parametrize("change", ["missing", "other", "excepted", "waiver"])
def test_hold_and_waiver(facts, monkeypatch, change):
    if change == "missing":
        monkeypatch.setattr(recovery.queue_hold, "current", lambda: None)
    elif change == "excepted":
        facts.hold.excepted.append("other/repo#1")
    elif change == "other":
        facts.hold.reason = "different hold"
    else:
        monkeypatch.setattr(recovery.runner, "pending_waiver", lambda version: {"job": "tests"})
    with pytest.raises(Refuse):
        recovery.recovery_merge(*ARGS, apply=True)


@pytest.mark.parametrize("changed", [False, True])
def test_apply_rechecks_before_protected_write(facts, monkeypatch, changed):
    def train(repo, pr, *, queue_core, expected_head, pre_merge_guard, immediate_merge, immutable_recovery):
        assert (repo, pr, expected_head) == (CORE, "100", HEAD)
        assert queue_core and immediate_merge and immutable_recovery
        if changed:
            facts.variable["value"] = "99"
        return pre_merge_guard(), ""
    monkeypatch.setattr(recovery.binding, "moved", lambda name: SimpleNamespace(train=train))
    if changed:
        with pytest.raises(Refuse):
            recovery.recovery_merge(*ARGS, apply=True)
    else:
        assert recovery.recovery_merge(*ARGS, apply=True).merged
    assert facts.old == [ARGS[:4], ARGS[:4]]
