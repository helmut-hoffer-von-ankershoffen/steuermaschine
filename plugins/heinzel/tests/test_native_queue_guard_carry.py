"""An operator guard authorization is bound to the PR's own change, not to its head (bead u4fit).

Core #1303, #1307 and #1320 (2026-12-17) went "diverged ... its guard authorization is bound to the head ...: the queue
does not update it" three times in 2 h; each needed `sm pr update` by hand and a full CI run. Now the authorization
records the digest of the PR's own diff (against the merge base with main); the queue updates such a row like any
other, and `sm pr update` carries the authorization to its merge of main only while that digest (and the diff guard's
findings) are unchanged. A new commit or a conflict resolution that changes the PR's lines drops it."""

import json

import pytest
from test_native_pr_update import HEAD as PR_HEAD
from test_native_pr_update import MERGE, WT, _with, git, queued, rows  # noqa: F401 - fixtures
from test_native_queue_auto_arm_rules import tick
from test_native_queue_branch_update import alarms, diverged, green_main, spawned  # noqa: F401 - fixtures
from test_native_queue_commands import HEAD, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine.testing import invoke
from steuermaschine_heinzel.native.queue_lib import branch_update, hzlib, main_plan
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

CORE = hzlib.CORE
OTHER = "c" * 40
PATCH = "@@ -10,3 +10,4 @@ def run():\n     a = 1\n+    b = 2\n     return a\n"


def compare(*files):
    return {"status": "ahead", "files": [{"filename": name, "status": "modified", "sha": sha, "patch": patch} for name, sha, patch in files]}


def digest_of(monkeypatch, answer):
    monkeypatch.setattr(hzlib, "ghj", lambda *args, default=None: answer)
    return qd.own_diff_digest(CORE, HEAD)


def test_a_merge_of_main_that_only_moves_or_surrounds_the_prs_lines_keeps_the_digest(monkeypatch):
    before = digest_of(monkeypatch, compare(("app.py", "1" * 40, PATCH)))
    # main added lines above the PR's hunk (its line numbers move, its blob differs) and changed other files: the
    # compare against the new merge base lists only the PR's own change, so the digest is the same
    moved = PATCH.replace("@@ -10,3 +10,4 @@", "@@ -40,3 +40,4 @@")
    assert before and digest_of(monkeypatch, compare(("app.py", "2" * 40, moved))) == before


@pytest.mark.parametrize("after", [
    compare(("app.py", "1" * 40, PATCH.replace("+    b = 2", "+    b = 3"))),  # a conflict resolution changed the PR's line
    compare(("app.py", "1" * 40, PATCH), ("new.py", "3" * 40, "@@ -0,0 +1 @@\n+x\n")),  # a new commit of its own
])
def test_a_change_of_the_prs_own_lines_changes_the_digest(monkeypatch, after):
    assert digest_of(monkeypatch, after) != digest_of(monkeypatch, compare(("app.py", "1" * 40, PATCH)))


@pytest.mark.parametrize("answer", [None, {}, {"files": []}, compare(*[(f"f{i}", "1" * 40, PATCH) for i in range(300)])])
def test_an_unreadable_or_truncated_diff_has_no_digest(monkeypatch, answer):
    assert digest_of(monkeypatch, answer) == ""


def test_a_file_without_a_patch_stands_by_its_bytes(monkeypatch):
    one = digest_of(monkeypatch, {"files": [{"filename": "logo.png", "status": "modified", "sha": "1" * 40}]})
    assert one and one != digest_of(monkeypatch, {"files": [{"filename": "logo.png", "status": "modified", "sha": "2" * 40}]})


def test_only_an_authorization_without_its_own_diff_digest_binds_the_head():
    carried = {"guard_authorization": {"reason": "read the diff", "own_diff": "d" * 64}, "guarded_head": HEAD}
    assert branch_update.bound(carried) == ""
    assert "guard authorization is bound to the head" in branch_update.bound({**carried, "guard_authorization": {"reason": "r"}})
    assert "override" in branch_update.bound({**carried, "override": {"gate": "main-red"}})  # another head-bound decision still binds


def authorized(own_diff="d" * 64, head=HEAD):
    return {"head": head, "base": OTHER, "digest": "f", "reason": "operator read the diff", "findings": [], "own_diff": own_diff}


def test_main_moves_and_the_queue_updates_the_authorized_pr_itself(rt, gh, monkeypatch, spawned, green_main):  # noqa: F811
    queue_one(rt, expected_head=HEAD, guard_authorization=authorized())
    gh.on("pr list", [])
    gh.on("pr view 801", {**PR, "baseRefOid": OTHER[::-1]})  # main moved: the base it was given at is gone
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", **kw: diverged(pr, head))
    assert tick(rt).exit_code == 0
    row = items(rt)[-1]
    assert spawned == [["pr", "update", "801"]] and row["status"] == "queued" and "the queue's update runs" in row["detail"]
    assert row["guard_authorization"]["own_diff"] == "d" * 64


def test_a_moved_head_is_never_updated_under_the_authorization(rt, gh, monkeypatch, spawned, green_main):  # noqa: F811
    queue_one(rt, expected_head=HEAD, guard_authorization=authorized())
    gh.on("pr list", [])
    gh.on("pr view 801", {**PR, "headRefOid": OTHER})  # a commit was pushed since the authorization
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", **kw: diverged(pr, head))
    assert tick(rt).exit_code == 0
    assert not spawned and "the queue's update runs" not in items(rt)[-1]["detail"]


def update_with(rt, monkeypatch, own_diff_after):  # noqa: F811
    from steuermaschine_heinzel.native import queue as area

    sent = []
    monkeypatch.setattr(area, "_changed", lambda action, argv, prs, after=None: sent.append(argv) or area.QueueChanged(action=action, prs=prs, lines=["queued steuermaschine #109"]))
    module = area._queue
    read = []
    monkeypatch.setattr(area, "_queue", lambda: _with(module(), guard_findings=lambda r, n: ([], ""), findings_digest=lambda f: "f",
                                                      own_diff_digest=lambda repo, head: read.append(head) or own_diff_after))
    return invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT, "--expected-head", PR_HEAD]), sent, read


def test_a_clean_merge_of_main_keeps_the_authorization(rt, git, monkeypatch):  # noqa: F811
    queued(rt, expected_head=PR_HEAD, guard_authorization=authorized(head=PR_HEAD))
    out, sent, read = update_with(rt, monkeypatch, "d" * 64)
    assert out.exit_code == 0, out
    assert read == [MERGE]  # the own diff is read at exactly the pushed merge
    assert sent[-1] == ["add", "--expected-head", MERGE, "--authorize-guard", "operator read the diff", "sm", "109"]


@pytest.mark.parametrize("own_diff_after", ["e" * 64, ""])  # changed (a conflict resolution, a new commit), or unreadable
def test_a_changed_own_diff_drops_the_authorization(rt, git, monkeypatch, own_diff_after):  # noqa: F811
    queued(rt, expected_head=PR_HEAD, guard_authorization=authorized(head=PR_HEAD))
    out, sent, _read = update_with(rt, monkeypatch, own_diff_after)
    assert out.exit_code == 0, out
    assert not sent and "the authorization is dropped" in out.stdout
    assert f"--expected-head {MERGE} --authorize-guard" in out.stdout
    assert json.loads(json.dumps(rows(rt)))[0]["guarded_head"] == PR_HEAD  # the row stays at the old head


def test_the_admission_records_the_own_diff_of_the_authorized_head(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(hzlib, "ghj", lambda *args, default=None: (
        {"headRefOid": HEAD, "commits": [{"oid": HEAD}]} if "headRefOid,commits" in args else
        compare(("app.py", "1" * 40, PATCH)) if args and "compare/main..." in str(args[-1]) else default))
    monkeypatch.setattr(hzlib, "note", lambda text: None)
    monkeypatch.setattr(qd, "pr_head", lambda repo, number: HEAD)
    monkeypatch.setattr(qd, "pr_open_state", lambda repo, number: "OPEN")
    monkeypatch.setattr(qd, "guard_findings", lambda repo, number: ([], "PASS"))
    monkeypatch.setattr(qd, "guard_base", lambda repo, number: OTHER)
    assert qd.main(["add", "--expected-head", HEAD, "--authorize-guard", "operator triage", "steuermaschine", "5"]) == 0
    auth = qd.load()["items"][0]["guard_authorization"]
    assert auth["head"] == HEAD and auth["own_diff"] == qd.own_diff_digest(hzlib.SM, HEAD) != ""


@pytest.mark.parametrize(("head", "auth", "updated"), [
    (HEAD, authorized(), True),
    (OTHER, authorized(), False),  # a commit pushed since: the authorization never moves to it
    (HEAD, authorized(own_diff=""), False),  # no own-diff digest: bound to its head as before
])
def test_the_merge_rule_hands_only_the_authorized_head_to_the_update(monkeypatch, head, auth, updated):
    from types import SimpleNamespace

    from steuermaschine_heinzel.native.queue_lib import auto_arm

    q = SimpleNamespace(plan_guard=lambda item, earlier, refusal: lambda: False, authorization_current=lambda item: False,
                        pr_head=lambda repo, number: head)
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", **kw: diverged(pr, head))
    reason, wait = auto_arm.merge_rule(q, {"repo": CORE, "pr": "801", "guard_authorization": auth}, HEAD)
    assert branch_update.diverged(reason) is updated and not wait
    assert updated or reason == "operator guard authorization changed or is unreadable; reassess and requeue"
