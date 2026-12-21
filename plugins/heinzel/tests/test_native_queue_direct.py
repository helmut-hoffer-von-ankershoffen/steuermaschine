"""PRs of a repository without a merge queue: the queue tick merges what `sm ship` opened (queue_lib/direct.py)."""

from types import SimpleNamespace

from steuermaschine.testing import fake_providers
from steuermaschine_heinzel.native import auto_merge, go
from steuermaschine_heinzel.native.queue_lib import direct, hzlib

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


def test_a_held_pr_is_not_merged_by_the_tick_or_the_merge_pass_until_released(monkeypatch):
    """steuermaschine #281 (21 Dec 2026) merged green before the findings of its review were fixed."""
    rt, passes = setup(monkeypatch, {"state": "OPEN", "headRefOid": HEAD})
    store = rt.providers.store
    direct.hold(store, REPO, 7, HEAD)
    direct.tick(rt, lambda text: None)
    assert passes == [] and left(rt) == {} and "sm ship --hold" in direct.held(store, REPO.upper(), "7")
    assert direct.held(store, REPO, 8) == "" and not direct.unhold(store, REPO, 8)
    assert direct.unhold(store, REPO, 7) and direct.held(store, REPO, 7) == ""


def test_the_release_command_names_the_queue_word_or_nothing():
    assert direct.release_command(hzlib.SM, 9, HEAD) == f"sm queue add sm 9 --expected-head {HEAD}"
    assert direct.release_command("o/unknown", 9) == ""
    assert direct.running_store() is None  # outside a command nothing is held
