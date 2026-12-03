"""PRs of a repository without a merge queue: the queue tick merges what `sm ship` opened (queue_lib/direct.py)."""

from types import SimpleNamespace

from steuermaschine.testing import fake_providers
from steuermaschine_heinzel.native import auto_merge, go
from steuermaschine_heinzel.native.queue_lib import direct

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
