"""One local update suggestion after RC tag handoff. No tick, queue writes or remote writes."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import queue_daemon as q
from steuermaschine_heinzel.native.queue_lib import rc_prep as prep

TIP, HEAD, BASE, TREE = (c * 40 for c in "abcd")
VERSION = "1.2.3rc4"


@pytest.fixture
def case(monkeypatch, tmp_path):
    item = dict(key="11", repo=prep.hzlib.CORE, status="queued", pr="11", guarded_head=HEAD, guard_digest=q.findings_digest([]))
    data = {"items": [dict(item, pr="10", key="10", reviewed_head=HEAD), item, dict(item, pr="12", key="12")]}
    receipt = {"version": VERSION, "freeze_lifted_at": "2026-12-19T13:12:07Z", "release_pr_opened": {"head": "e" * 40},
               "candidate_ci": dict(tree=TREE, base=BASE, head="e" * 40, run_attempt=1, event="pull_request")}
    path = tmp_path / "release" / f"v{VERSION}.json"
    path.parent.mkdir()
    path.write_text(json.dumps(receipt))
    tag = {"sha": TIP, "parents": [{"sha": BASE}], "commit": {"tree": {"sha": TREE}}}
    pull = dict(head=dict(sha=HEAD), base=dict(sha=TIP), state="open", draft=False, mergeable=True, auto_merge=None)
    runs = [dict(headSha=TIP, databaseId=25, attempt=1, event="push", status="in_progress", conclusion="")]
    facts = {f"commits/refs/tags/v{VERSION}": tag, "git/ref/heads/main": {"object": {"sha": TIP}},
             f"compare/{TIP}...{HEAD}": {"status": "diverged"}, "pulls/11": pull}
    monkeypatch.setattr(prep.state, "root", lambda: tmp_path)
    monkeypatch.setattr(q, "load", lambda: deepcopy(data))
    monkeypatch.setattr(q, "ci_workflow", lambda: "ci.yml")
    monkeypatch.setattr(prep, "api", facts.__getitem__)
    monkeypatch.setattr(prep.hzlib, "ghj", lambda *a, **kw: runs if a[:2] == ("run", "list") and TIP in a else None)
    monkeypatch.setattr(prep.auto_arm, "freeze_without_candidate", lambda repo: "")
    monkeypatch.setattr(prep.auto_arm, "armed_on_github", lambda repo: [])
    monkeypatch.setattr(prep.queue_hold, "current", lambda: None)
    monkeypatch.setattr(prep.batch_queue, "member_facts", lambda module, row: {} if row["pr"] == "11" else "protected")
    return SimpleNamespace(data=data, facts=facts, pull=pull, runs=runs, path=path, tag=tag, receipt=receipt)


def plan(case, now=50000):
    before = deepcopy(case.data)
    text = prep.suggest(q, case.data, VERSION, now)
    assert case.data == before
    return text


def test_only_first_eligible_local_update_when_either_lane_pending(case):
    text = plan(case)
    assert TIP in text and text.endswith(f"sm pr update 11 --expected-head {HEAD} --no-push")
    case.runs.append(dict(case.runs[0], event="workflow_dispatch", displayTitle="CI macOS main " + TIP, databaseId=26))
    case.runs[0].update(status="completed", conclusion="success")
    assert plan(case) == text
    case.runs[1].update(status="completed", conclusion="success")
    assert "sm pr update" not in plan(case)


@pytest.mark.parametrize("change", [
    lambda c: c.runs[0].update(attempt=2),
    lambda c: c.runs[0].update(status="completed", conclusion="failure"),
    lambda c: c.runs[0].update(headSha=BASE),
    lambda c: c.runs.clear(),
    lambda c: c.pull.update(mergeable=None),
    lambda c: c.pull.update(auto_merge={}),
    lambda c: c.pull["head"].update(sha=BASE),
    lambda c: c.pull["base"].update(sha=BASE),
    lambda c: c.facts[f"compare/{TIP}...{HEAD}"].update(status="ahead"),
    lambda c: c.data.update(branch_update={"key": "other"}),
    lambda c: c.data.update(branch_update_history={"11": {"failed": HEAD}}),
    lambda c: c.data["items"][1].update(guard_authorization={"own_diff": "sha"}),
    lambda c: c.data["items"][1].update(in_batch="10"),
    lambda c: c.path.write_text("bad"),
    lambda c: c.path.write_text(json.dumps(dict(c.receipt, accepted=False))),
    lambda c: (c.path.parent.parent / "release.json").write_text("{}"),
    lambda c: c.tag["commit"]["tree"].update(sha=TIP),
    lambda c: c.tag["parents"].clear(),
    lambda c: c.facts["git/ref/heads/main"]["object"].update(sha=BASE),
])
def test_no_recommendation_without_proof(case, change):
    change(case)
    assert "sm pr update" not in plan(case)


def test_late_move_or_hold_suppresses_command(case, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(q, "load", lambda: {})
        assert "sm pr update" not in plan(case)
    frozen = iter(["", "frozen"])
    monkeypatch.setattr(prep.auto_arm, "freeze_without_candidate", lambda repo: next(frozen))
    assert "sm pr update" not in plan(case)


def test_rejection_or_mismatched_macos_target_waits(case):
    case.runs.append(dict(case.runs[0], event="workflow_dispatch", displayTitle="CI macOS main " + BASE, databaseId=26))
    assert "sm pr update" not in plan(case)
    case.runs.pop()
    case.path.write_text(json.dumps(dict(case.receipt, release_status="REJECTING")))
    assert "sm pr update" not in plan(case)


def test_update_budget_uses_provider_time_even_when_machine_clock_is_ahead(case):
    start = 50000
    case.data[prep.branch_update.HISTORY] = {"11": {"starts": [start] * prep.branch_update.MAX_STARTS}}
    end = start + prep.branch_update.STARTS_WINDOW
    assert "sm pr update" not in plan(case, start - 1)
    assert "sm pr update" not in plan(case, end - 1)
    assert "sm pr update 11" in plan(case, end)
