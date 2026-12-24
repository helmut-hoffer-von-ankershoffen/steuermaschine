"""New, not moved: the queue re-checks a needs-work row at its unchanged pinned head and requeues it once its checks are
green (RCA 2026-11-13, PR #803: a re-judged merge gate went green and the queue said "nothing queued")."""

import json

import pytest
from steuermaschine_heinzel import state as statedir

PIN = "2c6e817a" + "0" * 32
CORE = "helmut-hoffer-von-ankershoffen/heinzel"


def check(name, conclusion="SUCCESS", status="COMPLETED"):
    return {"name": name, "status": status, "conclusion": conclusion, "detailsUrl": ""}


@pytest.fixture
def queue(tool, home, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import hzlib

    monkeypatch.setenv("HZ_QUEUE_STATE", str(statedir.root() / "queue.json"))
    q = tool("hz-queue")
    train = tool("hz-merge-train")
    merges = []
    monkeypatch.setattr(train, "train", lambda repo, pr, **kw: merges.append((pr, kw)) or (True, "abc12345"))
    monkeypatch.setattr(hzlib, "load", lambda name: train)
    monkeypatch.setattr(hzlib, "note", lambda text: None)
    monkeypatch.setattr(hzlib, "sleep", lambda s: None)
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: {"review"})
    monkeypatch.setattr(q, "main_state", lambda: "green")
    q.merges, q.lib = merges, hzlib
    return q


def needs_work(q, detail="checks merge-gate; no failing test found in the log", pin=PIN, **extra):
    item = {"key": "803", "repo": CORE, "pr": "803", "status": "needs work", "detail": detail, "after": [], "reviewed_head": pin, "noted": "needs work", **extra}
    q.save({"items": [item]})


def view(monkeypatch, q, head=PIN, gate="SUCCESS", state="OPEN", draft=False, gate_status="COMPLETED"):
    seen = []

    def ghj(*args, default=None):
        seen.append(args)
        return {"state": state, "isDraft": draft, "headRefOid": head, "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [check("CI OK"), check("merge-gate", gate, gate_status), check("coverage-floor"), check("review", "FAILURE")]}

    monkeypatch.setattr(q.lib, "ghj", ghj)
    return seen


def test_tick_does_not_change_repository_rulesets(queue, monkeypatch, home):
    loaded = []
    original = queue.lib.load
    monkeypatch.setattr(queue.lib, "load", lambda name: loaded.append(name) or original(name))
    monkeypatch.setattr(queue, "_main_rerun", lambda **kw: None)
    queue.train_tick(now=10_000)
    assert "merge_gate" not in loaded


def test_a_green_needs_work_row_at_its_pinned_head_is_requeued_and_merges(queue, monkeypatch, home):
    needs_work(queue)
    view(monkeypatch, queue)
    queue.train_tick(now=10_000)
    item = queue.load()["items"][0]
    assert item["status"] == "merged" and [(key, {k: v for k, v in kw.items() if k != "pre_merge_guard"}) for key, kw in queue.merges] == [("803", {"queue_core": True, "expected_head": PIN})]
    assert all(callable(kw.get("pre_merge_guard")) for _, kw in queue.merges)  # the main-plan guard rides along (stale-main-plan)
    assert f"803: requeued: checks green again at the pinned head {PIN[:8]}" in (statedir.root() / "queue.log").read_text()


@pytest.mark.parametrize(("change", "row"), [
    ({"gate": "FAILURE"}, {}),
    ({"gate": "", "gate_status": "IN_PROGRESS"}, {}),  # still judging
    ({"head": "f" * 40}, {}),
    ({"state": "CLOSED"}, {}),
    ({"draft": True}, {}),
    ({}, {"pin": None}),
    ({}, {"detail": "merge conflicts"}),
    ({}, {"detail": "reviewed head changed; independent review and requeue required"}),
])
def test_a_row_stays_needs_work_unless_its_pin_holds_and_every_check_is_green(queue, monkeypatch, change, row):
    needs_work(queue, **row)
    view(monkeypatch, queue, **change)
    queue.train_tick(now=10_000)
    item = queue.load()["items"][0]
    assert item["status"] == "needs work" and not queue.merges
    assert json.dumps(item).count("requeued") == 0


def test_a_failing_recheck_never_stops_the_tick(queue, monkeypatch, home):
    needs_work(queue)

    def broken(*args, default=None):
        raise RuntimeError("gh down")

    monkeypatch.setattr(queue.lib, "ghj", broken)
    queue.train_tick(now=10_000)
    assert "needs-work re-check failed: RuntimeError('gh down')" in (statedir.root() / "queue.log").read_text()
    assert queue.load()["items"][0]["status"] == "needs work"


GUARDED = "f046b580" + "0" * 32


def rerun_rollup(monkeypatch, q, head=GUARDED, rerun_status="IN_PROGRESS", rerun_conclusion=""):
    """#1149 (2026-12-09): End-to-end web-1 failed at 18:40, its rerun started at 19:00 and is running."""
    failed = check("End-to-end web-1", "FAILURE") | {"startedAt": "2026-12-09T18:30:00Z", "completedAt": "2026-12-09T18:40:00Z"}
    again = {"name": "End-to-end web-1", "status": rerun_status, "conclusion": rerun_conclusion, "detailsUrl": "",
             "startedAt": "2026-12-09T19:00:00Z", "completedAt": "0001-01-01T00:00:00Z"}
    monkeypatch.setattr(q.lib, "ghj", lambda *a, default=None: {"state": "OPEN", "isDraft": False, "headRefOid": head,
                                                                 "statusCheckRollup": [failed, check("CI OK"), again]})


def guarded_row(q, **extra):
    item = {"key": "1149", "repo": CORE, "pr": "1149", "status": "needs work", "after": [], "guarded_head": GUARDED, "reviewed_head": "",
            "fixes_main": True, "detail": "checks End-to-end web-1 (ubuntu-24.04), CI OK; tests t.py::test_x", **extra}
    q.save({"items": [item]})


def test_a_rerun_at_the_same_head_keeps_the_entry_and_its_flags(queue, monkeypatch, home):
    guarded_row(queue)
    rerun_rollup(monkeypatch, queue)
    queue.recheck_needs_work(queue.load()["items"], queue.lib.load("merge_train"), rerun=True)
    item = queue.load()["items"][0]
    assert item["status"] == "queued" and item["fixes_main"] and item["guarded_head"] == GUARDED
    assert f"1149: requeued: checks run again at the pinned head {GUARDED[:8]}" in (statedir.root() / "queue.log").read_text()


@pytest.mark.parametrize(("rerun", "head", "status", "conclusion"), [
    (False, GUARDED, "IN_PROGRESS", ""),  # the retired train requeues only green reviewed pins
    (True, "e" * 40, "IN_PROGRESS", ""),  # a new head is a new diff: ship it again
    (True, GUARDED, "COMPLETED", "FAILURE"),  # the rerun failed again
])
def test_no_requeue_without_a_rerun_at_the_pinned_head(queue, monkeypatch, home, rerun, head, status, conclusion):
    guarded_row(queue)
    rerun_rollup(monkeypatch, queue, head, status, conclusion)
    queue.recheck_needs_work(queue.load()["items"], queue.lib.load("merge_train"), rerun=rerun)
    assert queue.load()["items"][0]["status"] == "needs work"


def test_the_live_tick_requeues_a_rerun_entry(queue, monkeypatch, home):
    guarded_row(queue)
    seen = []
    monkeypatch.setattr(queue, "recheck_needs_work", lambda items, merge, rerun=False: seen.append(rerun))
    for name in ("_main_rerun", "renew_beads", "record_asks", "record_beadlint", "merge_direct", "record_flaky_main", "record_stale"):
        monkeypatch.setattr(queue, name, lambda *a, **k: None)
    for module in ("unacquired", "held_main", "closed_rows", "red_alarm"):
        monkeypatch.setattr(getattr(queue, module), "tick", lambda q: None)
    from steuermaschine_heinzel.native.queue_lib import auto_arm

    monkeypatch.setattr(auto_arm, "tick", lambda q: None)
    queue.tick(now=10_000)
    assert seen == [True]


@pytest.mark.parametrize("changed", [False, True])
def test_freeze_timeout_preserves_review_and_rechecks_head_next_tick(queue, monkeypatch, changed):
    train = queue.lib.load("merge_train")
    attempt = train.train
    queue.save({"items": [{"key": "803", "repo": CORE, "pr": "803", "status": "queued", "reviewed_head": PIN, "after": []}]})
    view(monkeypatch, queue)
    monkeypatch.setattr(train, "train", lambda *a, **kw: (False, train.FREEZE_TIMEOUT))
    queue.train_tick(now=10_000)
    row = queue.load()["items"][0]
    assert (row["status"], row["reviewed_head"], row["detail"]) == ("queued", PIN, train.FREEZE_TIMEOUT)
    monkeypatch.setattr(train, "train", attempt)
    view(monkeypatch, queue, head="b" * 40 if changed else PIN)
    queue.train_tick(now=20_000)
    row = queue.load()["items"][0]
    assert row["reviewed_head"] == PIN
    if changed:
        assert row["status"] == "needs work" and not queue.merges
    else:
        assert row["status"] == "merged" and queue.merges[0][1]["expected_head"] == PIN
        assert callable(queue.merges[0][1]["pre_merge_guard"])


def test_other_freeze_diagnostics_do_not_automatically_requeue(queue, monkeypatch):
    train = queue.lib.load("merge_train")
    queue.save({"items": [{"key": "803", "repo": CORE, "pr": "803", "status": "queued", "reviewed_head": PIN, "after": []}]})
    view(monkeypatch, queue)
    monkeypatch.setattr(train, "train", lambda *a, **kw: (False, "merge freeze appeared during final evidence validation"))
    queue.train_tick(now=10_000)
    assert queue.load()["items"][0]["status"] == "needs work"


def test_a_pr_waits_in_the_queue_while_the_account_refuses_the_address(queue, monkeypatch):
    """Nothing is wrong with the PR, so it is not `needs work`: the next tick merges it once the setting is on."""
    train = queue.lib.load("merge_train")
    attempt = train.train
    queue.save({"items": [{"key": "803", "repo": CORE, "pr": "803", "status": "queued", "reviewed_head": PIN, "after": []}]})
    view(monkeypatch, queue)
    why = f"state CLEAN; gh pr merge exited 1: Invalid email address: the account takes it once {train.merge_author.SETTING} is on"
    monkeypatch.setattr(train, "train", lambda *a, **kw: (False, why))
    queue.train_tick(now=10_000)
    row = queue.load()["items"][0]
    assert (row["status"], row["reviewed_head"], row["detail"]) == ("queued", PIN, why)
    monkeypatch.setattr(train, "train", attempt)
    queue.train_tick(now=20_000)
    assert queue.load()["items"][0]["status"] == "merged" and queue.merges[0][1]["expected_head"] == PIN
