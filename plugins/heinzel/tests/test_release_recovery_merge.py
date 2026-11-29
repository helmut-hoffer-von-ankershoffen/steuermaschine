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
    monkeypatch.setattr(recovery.binding, "conf", lambda: {"queue_records_dir": "/records"})
    monkeypatch.setattr(recovery.rejection, "api", reads.__getitem__)
    monkeypatch.setattr(recovery.hzlib, "ghj", lambda *args, **kwargs: rows)
    calls = []
    monkeypatch.setattr(recovery.candidate_policy, "verify_pr", lambda pr, waiver=None: calls.append(waiver) or proof)

    return SimpleNamespace(**locals())


def test_preview(facts):
    assert not recovery.recovery_merge(*ARGS, apply=False).merged
    assert facts.old == [ARGS[:4]]


@pytest.mark.parametrize(("field", "key", "value"), [
    ("pr", "draft", True), ("pr", "auto_merge", {}), ("pr", "state", "closed"),
    ("pr", "title", "other"), ("source", "parents", []), ("proof", "run_attempt", 2),
    ("proof", "run_id", 12), ("proof", "tree", HEAD), ("proof", "event", "workflow_dispatch"),
    ("proof", "owner_waiver", {"job": ["x"], "bead": "omr0c", "run_id": 13}), ("main", "protected", False), ("main", "commit", {"sha": HEAD}),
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


JOBS = ["Test (macos-latest, Python 3.15, integration)", "End-to-end cli (macos-latest)"]
WAIVER = {"waive_job": JOBS, "waiver_bead": "omr0c", "owner_quote": "Waive and rerun (Recommended)"}


def test_explicit_owner_waiver_is_checked_against_the_recorded_proof(facts):
    facts.proof["owner_waiver"] = {"job": JOBS, "bead": "omr0c", "run_id": 13, "owner_quote": WAIVER["owner_quote"]}
    result = recovery.recovery_merge(*ARGS, apply=False, **WAIVER)
    assert facts.calls == [{"job": JOBS, "bead": "omr0c", "owner_quote": WAIVER["owner_quote"]}]
    assert result.waiver["bead"] == "omr0c" and "owner waiver" in result.render()[1]


@pytest.mark.parametrize(("key", "value"), [("job", JOBS[:1]), ("bead", "other"), ("run_id", 12)])
def test_owner_waiver_must_match_the_recorded_waiver(facts, key, value):
    facts.proof["owner_waiver"] = {"job": JOBS, "bead": "omr0c", "run_id": 13} | {key: value}
    with pytest.raises(Refuse):
        recovery.recovery_merge(*ARGS, apply=False, **WAIVER)


def test_owner_waiver_needs_a_recorded_waiver_and_every_option(facts):
    with pytest.raises(Refuse):
        recovery.recovery_merge(*ARGS, apply=False, **WAIVER)
    with pytest.raises(Refuse):
        recovery.recovery_merge(*ARGS, apply=False, waive_job=JOBS, waiver_bead="omr0c", owner_quote=" ")


def test_waiver_binds_the_records_checkout_before_its_known_check(facts):
    from steuermaschine_heinzel.native.queue_lib import edge
    edge.configure(None)
    facts.proof["owner_waiver"] = {"job": JOBS, "bead": "omr0c", "run_id": 13, "owner_quote": WAIVER["owner_quote"]}
    recovery.recovery_merge(*ARGS, apply=False, **WAIVER)
    assert str(edge.records_dir()) == "/records"


def test_unreadable_evidence_and_an_unconfirmed_merge_refuse(facts, monkeypatch):
    del facts.main["commit"]
    with pytest.raises(Refuse, match="recovery evidence unavailable"):
        recovery.recovery_merge(*ARGS, apply=False)
    facts.main["commit"] = {"sha": BASE}
    monkeypatch.setattr(recovery.binding, "moved", lambda name: SimpleNamespace(train=lambda *a, **k: (False, "checks pending")))
    with pytest.raises(Refuse, match="did not receive a confirmed merge: checks pending"):
        recovery.recovery_merge(*ARGS, apply=True)


def test_the_result_renders_its_status_and_waiver():
    merged = recovery.RecoveryMerge(version="0.9.58", pr=100, head=HEAD, base=BASE, tree=TREE, candidate_run=13, merged=True,
                                    waiver={"job": JOBS, "bead": "omr0c"})
    lines = merged.render()
    assert lines[0].startswith("Merged: v0.9.58 PR #100") and lines[1].startswith("owner waiver: " + JOBS[0])
    assert recovery.RecoveryMerge(version="0.9.58", pr=100, head=HEAD, base=BASE, tree=TREE, candidate_run=13).render()[0].startswith("Verified")
