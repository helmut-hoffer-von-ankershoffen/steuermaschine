"""PRs of a repository without a merge queue: the queue tick merges what `sm ship` opened (queue_lib/direct.py)."""

from types import SimpleNamespace

import pytest

from steuermaschine.defaults import FileStore
from steuermaschine.testing import fake_providers
from steuermaschine_heinzel.native import auto_merge, go
from steuermaschine_heinzel.native.queue_lib import auto_arm, direct, hzlib

REPO, HEAD = "o/tool", "a" * 40


def setup(monkeypatch, view, action="idle"):
    store = fake_providers().store
    passes: list[dict] = []
    gh = SimpleNamespace(try_json=lambda argv, timeout: (view, ""))
    monkeypatch.setattr(go, "world", lambda: SimpleNamespace(gh=gh))

    def queue_auto(**options):
        passes.append(options)
        return SimpleNamespace(rows=[SimpleNamespace(action=action, why="")])

    monkeypatch.setattr(auto_merge, "queue_auto", queue_auto)
    direct.remember(store, REPO, 7, HEAD)
    return SimpleNamespace(providers=SimpleNamespace(store=store)), passes


def left(rt):
    return rt.providers.store.load(direct.KIND, direct.NAME)


def test_a_shipped_pr_waits_until_the_merge_pass_merges_it(monkeypatch):
    rt, passes = setup(monkeypatch, {"state": "OPEN", "headRefOid": HEAD})
    direct.tick(rt, lambda text: None)
    assert passes == [{"live": True, "dispatch": False, "repo": REPO, "pr": 7}] and left(rt) == {f"{REPO}#7": HEAD}


def test_a_merged_pr_is_forgotten(monkeypatch):
    rt, _ = setup(monkeypatch, {"state": "OPEN", "headRefOid": HEAD}, action="merged")
    direct.tick(rt, lambda text: None)
    assert left(rt) == {}


def test_a_moved_head_is_forgotten_and_never_merged(monkeypatch):
    rt, passes = setup(monkeypatch, {"state": "OPEN", "headRefOid": "b" * 40})
    direct.tick(rt, lambda text: None)
    assert passes == [] and left(rt) == {}


def pr_view(*labels, head=HEAD, branch="fix/x"):
    return {"labels": [{"name": name} for name in labels], "headRefName": branch, "headRefOid": head}


def test_a_held_pr_is_forgotten_by_the_tick_and_released_for_one_head_only(monkeypatch, real_hold):
    """steuermaschine #281 (21 Dec 2026) merged green before the findings of its review were fixed."""
    rt, passes = setup(monkeypatch, {"state": "OPEN", "headRefOid": HEAD})
    store, clock = rt.providers.store, fake_providers().clock
    direct.hold(store, clock, REPO, HEAD, number=7)
    direct.tick(rt, lambda text: None)
    assert passes == [] and left(rt) == {}
    assert "sm ship --hold" in direct.refusal_of(store, REPO.upper(), "7", pr_view()) and direct.refusal_of(store, REPO, 8, pr_view()) == ""
    monkeypatch.setattr(direct, "read", lambda repo, number: pr_view(direct.LABEL))
    direct.release(store, clock, REPO, 7, HEAD)
    assert direct.refusal(store, REPO, 7) == ""  # the label stays; the record releases this head
    assert "sm ship --hold" in direct.refusal_of(store, REPO, 7, pr_view(direct.LABEL, head="b" * 40))
    with pytest.raises(direct.HoldFailed, match="stays held"):
        direct.release(store, clock, REPO, 7, "b" * 40)


@pytest.mark.parametrize("content", [None, "", "{bad", "null", "[]", "[1]", "{}", '{"o/tool#7": "x"}', '{"o/tool#7": null}'])
def test_no_state_file_releases_a_known_hold(tmp_path, content):
    """Review B1.3: with the file deleted, or `[]` in it, the held PR merged."""
    store, clock = FileStore(tmp_path), fake_providers().clock
    direct.hold(store, clock, REPO, HEAD, number=7)
    path = tmp_path / "state" / direct.KIND / f"{direct.NAME_HELD}.json"
    assert path.exists()
    path.unlink() if content is None else path.write_text(content)
    assert "held" in direct.refusal_of(store, REPO, 7, pr_view(direct.LABEL))
    if content in ("", "{bad", "null", "[1]", '{"o/tool#7": "x"}', '{"o/tool#7": null}'):  # damaged: held without the label too
        assert direct.refusal_of(store, REPO, 7, pr_view()).startswith(direct.UNREADABLE)
        with pytest.raises(direct.HoldFailed, match="damaged"):
            direct.hold(store, clock, REPO, HEAD, number=8)


@pytest.mark.parametrize("view", [None, [], {}, {**pr_view(), "labels": None}, {**pr_view(), "headRefOid": ""}, {**pr_view(), "headRefName": ""}])
def test_an_unreadable_pr_is_held_and_core_is_not_governed(view):
    assert direct.refusal_of(None, REPO, 7, view).startswith(direct.UNREADABLE)
    assert direct.refusal_of(None, hzlib.CORE, 7, view) == "" and direct.refusal(None, hzlib.PLUGINS, 7) == ""


def test_a_branch_held_before_its_pr_exists_holds_the_pr_that_appears(monkeypatch):
    store, clock = fake_providers().store, fake_providers().clock
    direct.hold(store, clock, REPO, HEAD, branch="fix/x")
    assert "sm ship --hold" in direct.refusal_of(store, REPO, 7, pr_view()) and direct.refusal_of(store, REPO, 8, pr_view(branch="fix/y")) == ""
    direct.hold(store, clock, REPO, HEAD, number=7, branch="fix/x")
    assert set(store.load(direct.KIND, direct.NAME_HELD)) == {f"{REPO}#7"}


def test_a_hold_waits_for_a_running_merge_call_and_says_when_it_could_not_be_set():
    store, clock = fake_providers().store, fake_providers().clock
    with store.lock(direct.MERGE_LOCK), pytest.raises(direct.HoldFailed, match="still running"):
        direct.hold(store, clock, REPO, HEAD, number=7)
    assert sum(clock.slept) >= direct.MERGE_LOCK_WAIT


@pytest.mark.parametrize(("answer", "shown"), [((0, '[{"name": "sm-hold"}]'), True), ((0, "[]"), False), ((1, ""), False), ((0, "{bad"), False)])
def test_the_label_counts_only_when_github_shows_it(monkeypatch, answer, shown):
    monkeypatch.setattr(direct.hzlib, "gh", lambda *args: answer)
    assert direct.mark(REPO, 7) is shown


def test_the_queue_never_arms_or_merges_a_held_pr(monkeypatch, real_hold):
    calls = []
    monkeypatch.setattr(direct, "read", lambda repo, number: pr_view(direct.LABEL))
    monkeypatch.setattr(auto_arm.hzlib, "gh", lambda *args: calls.append(args) or (0, ""))
    done, why = auto_arm.arm(hzlib.SM, "7", HEAD)
    assert not done and "sm ship --hold" in why and calls == []
    assert "sm ship --hold" in auto_arm.hold_reason(None, {"repo": hzlib.SM, "pr": "7"})  # an armed one is disarmed by this
    store = fake_providers().store
    monkeypatch.setattr(direct, "running_store", lambda: store)
    with store.lock(direct.MERGE_LOCK):
        assert "being written" in auto_arm.arm(hzlib.SM, "7", HEAD)[1]


def test_the_release_command_names_the_queue_word_or_nothing():
    assert direct.release_command(hzlib.SM, 9, HEAD) == f"sm queue add sm 9 --expected-head {HEAD}"
    assert direct.release_command("o/unknown", 9) == ""
    assert direct.running_store() is None  # outside a command
