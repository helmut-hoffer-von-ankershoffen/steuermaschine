"""The queue tick asks for regenerated references where it would otherwise take a Core PR out: behind main, or
conflicting. The regeneration itself is in test_native_queue_references.py."""

import pytest
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import HEAD, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine_heinzel.native.queue_lib import main_plan, references

BEHIND = "merge rule: #801 (e9c94381) is behind against main 11111111: update the branch and let CI test it again"


@pytest.fixture
def asked(monkeypatch):
    calls = []

    def refresh(q, item, pinned, answer=True):
        calls.append((item["pr"], pinned))
        return calls.answer

    class Calls(list):
        answer = True

    calls = Calls()
    monkeypatch.setattr(references, "refresh", refresh)
    return calls


@pytest.mark.parametrize(("refreshed", "status"), [(True, "queued"), (False, "needs work")])
def test_behind_main_asks_for_fresh_references_before_it_gives_up(rt, gh, monkeypatch, asked, refreshed, status):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", []).on("pr merge 801", "")
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": BEHIND)
    asked.answer = refreshed
    assert tick(rt).exit_code == 0
    assert asked == [("801", HEAD)] and items(rt)[-1]["status"] == status and not merges(gh)


@pytest.mark.parametrize(("refreshed", "status"), [(True, "queued"), (False, "needs work")])
def test_a_conflict_asks_for_fresh_references_before_it_gives_up(rt, gh, asked, refreshed, status):  # noqa: F811
    queue_one(rt)
    gh.on("pr list", []).on("pr merge 801", "").on("pr view 801", {**PR, "mergeStateStatus": "DIRTY"})
    asked.answer = refreshed
    assert tick(rt).exit_code == 0
    assert asked == [("801", HEAD)] and items(rt)[-1]["status"] == status and not merges(gh)
