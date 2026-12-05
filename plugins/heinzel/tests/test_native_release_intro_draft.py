"""A release PR opened without --intro gets the release train's draft from the commit subjects."""

from __future__ import annotations

from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.release_lib import edge


def answers(monkeypatch, latest, compared):
    monkeypatch.setattr(hzlib, "ghj", lambda *args, **_kw: latest if args[1].endswith("/latest") else compared)
    monkeypatch.setattr(hzlib, "say", lambda _line: None)


def commits(*messages, total=None):
    return {"commits": [{"commit": {"message": m}} for m in messages], "total_commits": len(messages) if total is None else total}


def test_the_draft_names_the_user_facing_changes(monkeypatch):
    answers(monkeypatch, {"tag_name": "v1.0.0"}, commits("fix: keep a plugin (#3)", "ci: faster", "chore(release): v1.0.0"))
    assert edge.draft_intro("o/core") == "Keep a plugin."


def test_nothing_is_drafted_without_a_complete_read_of_releasable_commits(monkeypatch):
    for latest, compared in ((None, None), ({"tag_name": "v1.0.0"}, None), ({"tag_name": "v1.0.0"}, commits("ci: x")),
                             ({"tag_name": "v1.0.0"}, commits("fix: x", total=300))):
        answers(monkeypatch, latest, compared)
        assert edge.draft_intro("o/core") == ""
