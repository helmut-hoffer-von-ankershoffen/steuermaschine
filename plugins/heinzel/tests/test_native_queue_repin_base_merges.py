"""update-prs.yml merges main into a queued PR branch: when that is all that happened, the queue keeps the (reviewed) pin
on the new head instead of marking the PR "needs work: head moved after the diff guard read it". GitHub is a table."""

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

PINNED, NEW, BASE_TIP, OWN = "1" * 40, "2" * 40, "3" * 40, "4" * 40
REPO = hzlib.PLUGINS


@pytest.fixture
def world(monkeypatch):
    w = {"head": NEW, "commits": [{"sha": NEW, "parents": [{"sha": PINNED}, {"sha": BASE_TIP}]}], "on_main": "ahead",
         "own": ["catalog/a.py"], "moved": ["web/b.ts"], "found": [], "updates": [], "notes": []}

    def ghj(*args, default=None):
        path = args[1]
        if path.endswith(f"compare/{PINNED}...{w['head']}"):
            return {"status": "ahead", "total_commits": len(w["commits"]), "commits": w["commits"], "files": [{"filename": f} for f in w["moved"]]}
        if path.endswith("...main"):
            return {"status": w["on_main"]}
        if path.endswith(f"compare/main...{PINNED}"):
            return {"files": [{"filename": f} for f in w["own"]]}
        return default

    monkeypatch.setattr(hzlib, "ghj", ghj)
    monkeypatch.setattr(hzlib, "note", w["notes"].append)
    monkeypatch.setattr(qd, "pr_head", lambda repo, number: w["head"])
    monkeypatch.setattr(qd, "guard_findings", lambda repo, number: (w["found"], "shown"))
    monkeypatch.setattr(qd, "update", lambda key, **fields: w["updates"].append((key, fields)))
    monkeypatch.setattr(qd, "log", lambda text: None)
    return w


def item(**more):
    return {"key": "plugins #136", "repo": REPO, "pr": "136", "guarded_head": PINNED, **more}


def test_a_merge_of_main_alone_carries_a_reviewed_pin_to_the_new_head(world):
    reviewed = item(reviewed_head=PINNED)
    world["found"] = [("ci.yml", 4, "coe", "continue-on-error: true")]  # the reviewed findings; the PR's files did not change
    assert qd.repin_base_merges(reviewed, PINNED) == NEW
    assert reviewed["reviewed_head"] == NEW and reviewed["guarded_head"] == NEW
    assert world["updates"] == [("plugins #136", {"guarded_head": NEW, "reviewed_head": NEW})] and "only main merged in" in world["notes"][0]


def test_a_guarded_pin_moves_only_when_the_guard_passes_again(world):
    assert qd.repin_base_merges(item(), PINNED) == NEW
    world["found"] = [("ci.yml", 4, "coe", "continue-on-error: true")]
    assert qd.repin_base_merges(item(), PINNED) == PINNED


@pytest.mark.parametrize("change", ["own commit", "parent off main", "pr file touched", "guard unreadable", "authorized", "unmoved", "moved again"])
def test_anything_but_a_clean_base_merge_keeps_the_pin(world, change):
    pinned = item(reviewed_head=PINNED)
    if change == "own commit":
        world["commits"] = [*world["commits"], {"sha": OWN, "parents": [{"sha": NEW}]}]
    elif change == "parent off main":
        world["on_main"] = "diverged"
    elif change == "pr file touched":
        world["moved"] = ["catalog/a.py", "web/b.ts"]
    elif change == "guard unreadable":
        world["found"] = None
    elif change == "authorized":
        pinned["guard_authorization"] = {"head": PINNED}
    elif change == "unmoved":
        world["head"] = PINNED
    else:
        heads = iter([NEW, OWN])
        qd.pr_head = lambda repo, number: next(heads)  # restored by monkeypatch: the fixture set it
    assert qd.repin_base_merges(pinned, PINNED) == PINNED and world["updates"] == []
