"""update-prs.yml merges main into a queued PR branch: when that is all that happened, the queue keeps the (reviewed) pin
on the new head instead of marking the PR "needs work: head moved after the diff guard read it". GitHub is a table."""

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

PINNED, NEW, BASE_TIP, OWN = "1" * 40, "2" * 40, "3" * 40, "4" * 40
REPO = hzlib.PLUGINS
REVIEWED = [("ci.yml", 4, "coe", "continue-on-error: true")]


def side(**files):
    return [{"filename": name.replace("__", "/").replace("_dot_", "."), "status": "modified", "sha": sha} for name, sha in files.items()]


@pytest.fixture
def world(monkeypatch):
    w = {"head": NEW, "commits": [{"sha": NEW, "parents": [{"sha": PINNED}, {"sha": BASE_TIP}]}], "on_main": "ahead",
         "pinned_side": side(catalog__a_dot_py="aa"), "new_side": side(catalog__a_dot_py="aa"),
         "found": [], "updates": [], "notes": []}

    def ghj(*args, default=None):
        path = args[1]
        if path.endswith(f"compare/{PINNED}...{w['head']}"):
            return {"status": "ahead", "total_commits": len(w["commits"]), "commits": w["commits"]}
        if path.endswith(f"compare/main...{PINNED}"):
            return {"files": w["pinned_side"]}
        if path.endswith(f"compare/main...{w['head']}"):
            return {"files": w["new_side"]}
        if path.endswith("...main"):
            return {"status": w["on_main"]}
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


def reviewed_item():
    return item(reviewed_head=PINNED, guard_digest=qd.findings_digest(REVIEWED))


def test_a_merge_of_main_alone_carries_a_reviewed_pin_with_its_recorded_findings(world):
    reviewed = reviewed_item()
    world["found"] = list(REVIEWED)  # the findings the review read, on a byte-identical PR-side diff
    assert qd.repin_base_merges(reviewed, PINNED) == NEW
    assert reviewed["reviewed_head"] == NEW and reviewed["guarded_head"] == NEW
    assert world["updates"] == [("plugins #136", {"guarded_head": NEW, "reviewed_head": NEW})] and "only main merged in" in world["notes"][0]


def test_a_guarded_pin_moves_only_when_the_guard_passes_again(world):
    assert qd.repin_base_merges(item(), PINNED) == NEW
    world["found"] = list(REVIEWED)
    assert qd.repin_base_merges(item(), PINNED) == PINNED


def test_the_reviewers_evil_merge_that_rewrites_ci_yml_and_adds_findings_keeps_the_pin(world):
    """Review of #107: a hand-made "merge main" also rewrote .github/workflows/ci.yml with continue-on-error."""
    world["new_side"] = [*world["pinned_side"], {"filename": ".github/workflows/ci.yml", "status": "modified", "sha": "ee"}]
    world["found"] = [*REVIEWED, (".github/workflows/ci.yml", 9, "coe", "continue-on-error: true")]
    reviewed = reviewed_item()
    assert qd.repin_base_merges(reviewed, PINNED) == PINNED and reviewed["reviewed_head"] == PINNED and world["updates"] == []


@pytest.mark.parametrize("change", ["new file", "changed blob", "new findings", "no recorded digest"])
def test_a_reviewed_pin_never_moves_over_a_different_diff_or_unread_findings(world, change):
    reviewed = reviewed_item()
    world["found"] = list(REVIEWED)
    if change == "new file":
        world["new_side"] = [*world["new_side"], {"filename": "web/new.ts", "status": "added", "sha": "ff"}]
    elif change == "changed blob":
        world["new_side"] = side(catalog__a_dot_py="ab")
    elif change == "new findings":
        world["found"] = [*REVIEWED, ("catalog/a.py", 2, "timeout", "timeout: 1")]
    else:
        reviewed.pop("guard_digest")
    assert qd.repin_base_merges(reviewed, PINNED) == PINNED and world["updates"] == []


@pytest.mark.parametrize("change", ["own commit", "parent off main", "unreadable side", "guard unreadable", "authorized", "unmoved", "moved again"])
def test_anything_but_a_clean_base_merge_keeps_the_pin(world, monkeypatch, change):
    pinned = reviewed_item()
    world["found"] = list(REVIEWED)
    if change == "own commit":
        world["commits"] = [*world["commits"], {"sha": OWN, "parents": [{"sha": NEW}]}]
    elif change == "parent off main":
        world["on_main"] = "diverged"
    elif change == "unreadable side":
        world["new_side"] = None
    elif change == "guard unreadable":
        world["found"] = None
    elif change == "authorized":
        pinned["guard_authorization"] = {"head": PINNED}
    elif change == "unmoved":
        world["head"] = PINNED
    else:
        heads = iter([NEW, OWN])
        monkeypatch.setattr(qd, "pr_head", lambda repo, number: next(heads))
    assert qd.repin_base_merges(pinned, PINNED) == PINNED and world["updates"] == []
