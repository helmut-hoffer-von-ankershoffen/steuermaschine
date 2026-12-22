"""The auto-revert of a red Core main (queue_lib/auto_revert.py), against a fake queue module, `gh` and `git`."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import auto_revert, hzlib, wire

CORE = hzlib.CORE
RED, GREEN = "a" * 40, "b" * 40
OWNER = hzlib.OWNER
EMAIL = f"1826050+{OWNER}@users.noreply.github.com"  # the owner identity of the revert commit
AUTHOR_EMAIL = "2222+someone-else@users.noreply.github.com"  # the reverted PR's author: never used


def run(sha, conclusion, rid, attempt=1):
    return {"status": "completed", "conclusion": conclusion, "databaseId": rid, "headSha": sha, "attempt": attempt, "displayTitle": "x"}


class Queue(SimpleNamespace):
    def __init__(self, jobs_known=False):
        state = {"items": []}
        super().__init__(state=state, logs=[], known=jobs_known, guard=[])

    def guard_findings(self, repo, number):
        return self.guard, ""

    def ci_workflow(self):
        return "ci.yml"

    def valid_main_run(self, row):
        return True

    def attempt_jobs(self, rid, attempt):
        return [{"name": "Test", "status": "completed", "conclusion": "failure"}]

    def main_attempt_failures(self, rid, sha, jobs):
        return ["Test"], {"Test": "bead-x" if self.known else None}, ""

    def load(self):
        return json.loads(json.dumps(self.state))

    def save(self, data):
        self.state.clear()
        self.state.update(data)

    def update(self, **fields):
        self.state.update(fields)

    def log(self, text):
        self.logs.append(text)

    def state_lock(self):
        import contextlib

        return contextlib.nullcontext()


@pytest.fixture
def world(monkeypatch):
    calls, gits, alarms = [], [], []
    answers = {
        "run list": [run(RED, "failure", 2), run(GREEN, "success", 1)],
        f"repos/{CORE}/commits/{RED}": {"commit": {"message": "feat(web): a change (#801)\n\nbody", "author": {"name": "someone else", "email": AUTHOR_EMAIL}}},
        "pr view 801": {"headRefName": "feat/x", "mergeCommit": {"oid": RED}},
        "pr list": [],
        "pr create": "https://github.com/x/y/pull/950\n",
        "pr view 950": {"headRefOid": "c" * 40},
    }

    def gh(*args):
        line = " ".join(args)
        calls.append(line)
        hit = next((answers[k] for k in sorted(answers, key=len, reverse=True) if k in line), None)
        if hit is None:
            return 1, ""
        return 0, hit if isinstance(hit, str) else json.dumps(hit)

    def fake_run(argv, *a, **kw):
        gits.append((argv, kw.get("env") or {}))
        return subprocess.CompletedProcess(argv, 0, "c" * 40 if "rev-parse" in argv else "", "")

    monkeypatch.setattr(hzlib, "gh", gh)
    monkeypatch.setattr(hzlib, "note", lambda text: None)
    monkeypatch.setattr(wire, "run", fake_run)
    monkeypatch.setattr(wire, "raise_alarm", lambda key, level, text, source="queue": alarms.append((key, level, text)))
    monkeypatch.setattr(auto_revert.main_lanes, "split_runs", lambda rows: (rows, []))
    return SimpleNamespace(calls=calls, gits=gits, alarms=alarms, answers=answers)


def test_main_turned_red_on_a_merge_with_an_unknown_failure_opens_one_revert_pr_as_the_owner(world):
    q = Queue()
    text = auto_revert.check(q)
    assert "revert PR #950 opened" in text
    creates = [c for c in world.calls if c.startswith("pr create")]
    assert creates and "--head revert/pr-801" in creates[0] and "--title revert: feat(web): a change (#801)" in creates[0]
    argvs = [" ".join(argv) for argv, _ in world.gits]
    assert any(f"revert --no-commit {RED}" in a for a in argvs)
    push = next(a for a in argvs if " push " in a)
    assert push.endswith("push origin HEAD:refs/heads/revert/pr-801") and "--force" not in push and "-f " not in push
    assert all("--no-verify" not in a for a in argvs)
    commit = next(a for a in argvs if " commit " in a)
    assert f"user.email={EMAIL}" in commit and f"user.name={OWNER}" in commit and f"--author {OWNER} <{EMAIL}>" in commit
    assert all("someone" not in a for a in argvs)  # finding 4: never the reverted PR's author
    row = q.state["items"][-1]
    assert (row["key"], row["status"], row["guarded_head"]) == ("950", "queued", "c" * 40)  # the queue arms auto-merge on it
    assert world.alarms and world.alarms[0][:2] == ("main-red:2", "ALERT")
    assert auto_revert.check(q) == "" and len([c for c in world.calls if c.startswith("pr create")]) == 1  # never twice per run


def test_a_known_flake_is_not_reverted(world):
    assert auto_revert.check(Queue(jobs_known=True)) == "" and not world.gits and not world.alarms


def test_main_red_before_the_commit_is_not_reverted(world):
    world.answers["run list"] = [run(RED, "failure", 2), run(GREEN, "failure", 1)]
    assert auto_revert.check(Queue()) == "" and not world.gits


@pytest.mark.parametrize(("change", "why"), [
    ({"message": "release: 0.9.56 (#801)"}, "release, integration or revert commit"),
    ({"message": "revert: feat: x (#801)"}, "release, integration or revert commit"),
    ({"message": "Merge branch main"}, "not the squash merge of a PR"),
    ({"head": "release/0.9.56"}, "a release PR (release/0.9.56)"),
    # L4 (0.9.59): the integration PR #1009 was reverted after a flaky main job
    ({"head": "integrate/0.9.59"}, "an integration PR (integrate/0.9.59)"),
    ({"message": "feat: integrate Heinzel 0.9.59 (#801)"}, "release, integration or revert commit"),
    ({"message": "chore(release): v0.9.59 (#801)"}, "release, integration or revert commit"),
])
def test_what_the_tool_never_reverts_raises_only_the_alarm(world, change, why):
    commit = world.answers[f"repos/{CORE}/commits/{RED}"]["commit"]
    commit["message"] = change.get("message", commit["message"])
    if "head" in change:
        world.answers["pr view 801"]["headRefName"] = change["head"]
    text = auto_revert.check(Queue())
    assert "no auto-revert" in text and why in text and not world.gits and world.alarms
    assert "(Test)" in text and world.alarms[0][1] == "ALERT" and "(Test)" in world.alarms[0][2]  # names the failing job
    assert not [c for c in world.calls if c.startswith("pr create")]


def test_an_existing_revert_branch_pr_is_not_opened_again(world):
    world.answers["pr list"] = [{"number": 950}]
    assert "has a PR already" in auto_revert.check(Queue()) and not world.gits


def test_the_subject_keeps_the_72_character_rule():
    subject = auto_revert.subject_of("feat(web): " + "x" * 90, "801")
    assert len(subject) == 72 and subject.startswith("revert: feat(web): ") and subject.endswith("... (#801)")


def test_a_revert_pr_that_touches_guarded_paths_is_not_queued_for_arming(world):
    """Finding 3 of PR 70: the diff guard reads the revert PR like any other; findings mean no queue row."""
    q = Queue()
    q.guard = [("a", "b", ".github/workflows/ci.yml")]
    text = auto_revert.check(q)
    assert "revert PR #950 opened but NOT queued" in text and ".github/workflows/ci.yml" in text and q.state["items"] == []
    q2 = Queue()
    q2.guard = None  # an unreadable diff is also a stop
    world.answers["pr list"] = []
    q2.state["auto_reverts"] = {}
    assert "NOT queued" in auto_revert.check(q2) and q2.state["items"] == []


def test_a_green_main_clears_the_alerts_of_older_red_runs_only(world, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import stall

    cleared = []
    monkeypatch.setattr(stall, "load", lambda: {"main-red:2": {}, "main-red:9": {}, "prs:stale": {}})
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": cleared.append(key))
    world.answers["run list"] = [run(GREEN, "success", 5), run(RED, "failure", 2)]
    assert auto_revert.check(Queue()) == "" and cleared == ["main-red:2"]


def recovered(world, monkeypatch, guarded=False):
    from steuermaschine_heinzel.native.queue_lib import main_tip, stall

    q = Queue()
    if guarded:
        q.guard = [("a", "b", "guarded")]
    auto_revert.check(q)
    created = next(line for line in world.calls if line.startswith("pr create"))
    title, body = created.split("--title ")[1].split(" --body ")
    world.calls.clear()
    world.green = dict(run(RED, "success", 2, attempt=2), event="push")
    world.answers["run list"] = [world.green, run(GREEN, "success", 1)]
    world.answers["git/ref/heads/main"] = {"object": {"sha": RED}}
    world.source = dict(id=2, head_sha=RED, event="push", head_branch="main", path=".github/workflows/ci.yml",
                        status="completed", conclusion="success", run_attempt=2)
    world.pull = dict(number=950, state="OPEN", headRefOid="c" * 40, headRefName="revert/pr-801", baseRefName="main",
                      isCrossRepository=False, isDraft=False, author={"login": OWNER}, title=title, body=body, autoMergeRequest=None)
    world.cleared = []
    world.closed = True
    world.disarmed = True
    world.before_close = lambda: None
    world.after_close = lambda: None
    monkeypatch.setattr(wire, "clear_alarm", world.cleared.append)
    monkeypatch.setattr(stall, "load", lambda: {})
    world.tip = main_tip.TipVerdict("green", "full proof", RED, world.green.copy())
    monkeypatch.setattr(main_tip, "read", lambda q: world.tip)
    gh = hzlib.gh

    def fake(*args):
        line = " ".join(args)
        if line.startswith("pr merge 950"):
            assert "--disable-auto" in args
            world.calls.append(line)
            if world.disarmed:
                world.pull["autoMergeRequest"] = None
            return int(not world.disarmed), ""
        if line.startswith("pr close 950"):
            world.calls.append(line)
            if world.closed:
                world.pull["state"] = "CLOSED"
            world.after_close()
            return int(not world.closed), ""
        if line.startswith("pr view 950"):
            world.calls.append(line)
            return 0, json.dumps(world.pull)
        if line == f"api repos/{CORE}/actions/runs/2":
            world.calls.append(line)
            world.before_close()
            return 0, json.dumps(world.source)
        return gh(*args)

    monkeypatch.setattr(hzlib, "gh", fake)
    return q


@pytest.mark.parametrize("guarded", [True, False])
def test_exact_green_rerun_closes_the_unchanged_owned_revert_once(world, monkeypatch, guarded):
    q = recovered(world, monkeypatch, guarded)
    world.pull["autoMergeRequest"] = {"enabled": True}
    assert auto_revert.check(q) == auto_revert.check(q) == ""
    writes = [line for line in world.calls if line.startswith(("pr merge", "pr close"))]
    assert len(writes) == 2 and "--disable-auto" in writes[0]
    assert f"--comment Main CI run 2 passed on attempt 2 at {RED}" in writes[1]
    assert q.state["items"] == [] and q.state["auto_reverts"]["2"]["recovered"] == 2
    assert world.cleared == ["main-red:2"]


@pytest.mark.parametrize("change", [
    {"number": 951}, {"author": {"login": "other"}}, {"isCrossRepository": True}, {"isDraft": True}, {"state": "MERGED"},
    {"baseRefName": "dev"}, {"headRefName": "fix/other"}, {"headRefOid": "e" * 40}, {"title": "repurposed"}, {"body": "edited"},
])
def test_a_repurposed_or_moved_revert_is_never_touched(world, monkeypatch, change):
    q = recovered(world, monkeypatch)
    world.pull.update(change, autoMergeRequest={"enabled": True})
    auto_revert.check(q)
    assert not any(line.startswith(("pr close", "pr merge")) for line in world.calls)
    assert q.state["items"] and not world.cleared


@pytest.mark.parametrize("source", [
    {"id": 3}, {"run_attempt": 1}, {"run_attempt": 3}, {"status": "in_progress"}, {"conclusion": "failure"}, {"head_sha": GREEN},
    {"event": "workflow_dispatch"}, {"path": ".github/workflows/other.yml"}, {"head_branch": "dev"},
])
def test_the_exact_source_must_still_be_green_before_closing(world, monkeypatch, source):
    q = recovered(world, monkeypatch)
    world.source.update(source)
    auto_revert.check(q)
    assert not any(line.startswith("pr close") for line in world.calls)
    assert q.state["items"] and not world.cleared


@pytest.mark.parametrize("case", ["legacy", "tip", "tip-moved", "other-run", "other-sha", "no-new-attempt", "new-head", "requeued", "operator", "disarm", "close", "late-add"])
def test_a_stale_or_incomplete_recovery_does_not_remove_queue_rows(world, monkeypatch, case):
    from dataclasses import replace

    q = recovered(world, monkeypatch)
    item = q.state["items"][0]
    if case == "legacy":
        del q.state["auto_reverts"]["2"]["head"]
    if case == "tip":
        world.tip = replace(world.tip, state="unknown")
    if case == "tip-moved":
        world.answers["git/ref/heads/main"]["object"]["sha"] = GREEN
    if case == "other-run":
        world.green["databaseId"] = 3
    if case == "other-sha":
        world.green["headSha"] = GREEN
    if case == "no-new-attempt":
        world.green["attempt"] = 1
    if case == "new-head":
        world.before_close = lambda: world.pull.update(headRefOid="d" * 40)
    if case == "requeued":
        world.before_close = lambda: item.pop("revert_run")
    if case == "operator":
        world.before_close = lambda: item.update(reviewed_head=item["guarded_head"])
    if case == "disarm":
        world.pull["autoMergeRequest"] = {"enabled": True}
        world.disarmed = False
    if case == "close":
        world.closed = False
    if case == "late-add":
        world.after_close = lambda: item.pop("revert_run")
    auto_revert.check(q)
    assert any(line.startswith("pr close") for line in world.calls) == (case in {"close", "late-add"})
    assert q.state["items"] and not world.cleared and "recovered" not in q.state["auto_reverts"]["2"]


def test_a_revert_only_arms_while_its_exact_failed_attempt_stands(world, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import revert_recovery

    q = recovered(world, monkeypatch)
    item = q.state["items"][0]
    assert not revert_recovery.hold(q, {"pr": "801"})
    assert revert_recovery.hold(q, item)
    world.source.update(run_attempt=1, conclusion="failure")
    assert not revert_recovery.hold(q, item)
    world.source.update(status="queued")
    assert revert_recovery.hold(q, item)
    world.source.clear()
    assert revert_recovery.hold(q, item)


def test_the_created_head_must_match_the_local_commit(world):
    world.answers["pr view 950"] = {"headRefOid": "f" * 40}
    q = Queue()
    assert "NOT queued" in auto_revert.check(q) and not q.state["items"]
    assert "pr" not in q.state["auto_reverts"]["2"]


def test_a_recovered_revert_is_disarmed_before_the_normal_merge_rule(world, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import auto_arm

    q = recovered(world, monkeypatch)
    world.pull["autoMergeRequest"] = {"enabled": True}
    item = q.state["items"][0]
    q.deps_met = lambda *a: True
    q.update = lambda key, **kw: item.update(kw)
    monkeypatch.setattr(auto_arm, "authors", lambda: {OWNER.lower()})
    monkeypatch.setattr(auto_arm, "green_checks", lambda *a: False)
    monkeypatch.setattr(auto_arm, "hold_reason", lambda *a: "")
    auto_arm.one(q, item, [item])
    assert world.pull["autoMergeRequest"] is None and "auto-revert source main run 2" in item["detail"]


def test_a_closed_revert_is_confirmed_without_a_second_close_or_comment(world, monkeypatch):
    q = recovered(world, monkeypatch)
    world.pull["state"] = "CLOSED"
    auto_revert.check(q)
    assert q.state["items"] == [] and world.cleared == ["main-red:2"]
    assert not any(line.startswith("pr close") for line in world.calls)


def test_a_concurrent_queue_add_is_not_replaced_by_an_automatic_revert(world):
    q = Queue()
    item = {"key": "950", "status": "queued", "reviewed_head": "d" * 40}
    q.state["items"].append(item)
    assert "queued independently" in auto_revert.check(q)
    assert q.state["items"] == [item] and "pr" not in q.state["auto_reverts"]["2"]
