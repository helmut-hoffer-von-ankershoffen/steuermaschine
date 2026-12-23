"""A queued PR of another repository (sm, plugins) with green checks that is only BEHIND main is updated by the queue
and queued again at the new head (bead 767ww). The shape is the incident's: sm #216, #218 and #219 sat "queued, not
armed: checks not settled" for about 3 h on 2026-12-16/17 while `sm why sm 219` said github=BEHIND and "not queued";
only `sm pr update N --repo sm` by hand moved them."""

import json

import pytest
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import HEAD, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures

from steuermaschine_heinzel.native.queue_lib import auto_arm, branch_update, hzlib, wire

SM, PLUGINS = hzlib.SM, hzlib.PLUGINS
TIP, NEXT_TIP = "a" * 40, "b" * 40
BEHIND = {**PR, "mergeStateStatus": "BEHIND"}
RED = {**BEHIND, "statusCheckRollup": [{**PR["statusCheckRollup"][0], "conclusion": "FAILURE"}, *PR["statusCheckRollup"][1:]]}


def main_at(gh, repo, sha):  # noqa: F811
    return gh.on(f"repos/{repo}/git/ref/heads/main", {"ref": "refs/heads/main", "object": {"sha": sha, "type": "commit"}})


@pytest.fixture
def alarms(monkeypatch):
    raised = []
    monkeypatch.setattr(wire, "raise_alarm", lambda key, level, text, source="queue": raised.append((key, level, text)) or {})
    monkeypatch.setattr(wire, "clear_alarm", lambda key, source="queue": True)
    return raised


class Started(list):
    """The updates the queue started (argv from `pr`), and the pids still running."""

    running: set


@pytest.fixture
def spawned(monkeypatch, alarms):
    started, running = Started(), set()

    def spawn(argv, log):
        at = argv.index("update")
        started.append(argv[at - 1:])
        running.add(4000 + len(started))
        return 4000 + len(started)

    monkeypatch.setattr(branch_update, "spawn", spawn)
    monkeypatch.setattr(branch_update, "alive", lambda pid: pid in running)
    started.running = running
    return started


def lane_pr(rt, gh, number="219", repo=SM, word="sm", view=BEHIND, **fields):  # noqa: F811
    queue_one(rt, key=f"{word} #{number}", pr=number, repo=repo, **fields)
    gh.on(f"pr view {number}", view)
    return f"{word} #{number}"


def row(rt, key):  # noqa: F811
    return next(i for i in items(rt) if i["key"] == key)


def state(rt):  # noqa: F811
    return json.loads(rt.state_file.read_text())


@pytest.mark.parametrize(("repo", "word"), [(SM, "sm"), (PLUGINS, "plugins")])
def test_a_green_behind_pr_of_a_lane_is_updated_once_and_stays_queued_with_its_flags(rt, gh, spawned, repo, word):  # noqa: F811
    gh.on("pr list", [])
    main_at(gh, repo, TIP)
    key = lane_pr(rt, gh, repo=repo, word=word, bead="767ww", after=["sm #1"])
    gh.on("pr view 1", {"state": "MERGED"})
    assert tick(rt).exit_code == 0
    found = row(rt, key)
    assert spawned == [["pr", "update", "219", "--repo", word, "--expected-head", HEAD]]
    assert found["status"] == "queued" and found["bead"] == "767ww" and found["after"] == ["sm #1"]
    assert "not armed: behind main; the queue's update runs (log: " in found["detail"] and "checks not settled" not in found["detail"]
    assert state(rt)["branch_update_lanes"][key]["tip"] == TIP and not merges(gh)
    assert tick(rt).exit_code == 0  # in flight: never a second one
    assert len(spawned) == 1


def test_a_guard_authorization_bound_to_the_head_is_not_updated_and_the_line_says_so(rt, gh, spawned, alarms):  # noqa: F811
    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh, guard_authorization={"reason": "reviewed", "digest": "d"})
    assert tick(rt).exit_code == 0
    detail = row(rt, key)["detail"]
    assert not spawned and row(rt, key)["status"] == "queued"
    assert detail == (f"not armed: behind main and its guard authorization is bound to the head {HEAD[:8]}: the queue does not "
                      "update it; update it by hand (sm pr update 219 --repo sm), review and queue it again")
    assert auto_arm.clearing_command(None, row(rt, key)) == "sm pr update 219 --repo sm (then review the updated head and queue it again)"


def test_a_red_behind_pr_is_never_updated(rt, gh, spawned, monkeypatch):  # noqa: F811
    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    monkeypatch.setattr(hzlib, "failed_runs", lambda rollup: [])
    key = lane_pr(rt, gh, view=RED)
    assert tick(rt).exit_code == 0
    assert not spawned and row(rt, key)["status"] == "needs work" and row(rt, key)["detail"].startswith("checks CI OK")


def test_keep_lane_refuses_a_red_head_itself(rt, gh, spawned):  # noqa: F811
    """Fail closed below the caller: keep_lane itself never starts an update when GREEN is false."""
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native import queue as area

    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh)
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        detail = branch_update.keep_lane(area._queue(), row(rt, key), RED, green=False)
    assert not spawned and detail == "not armed: behind main and its checks are not green: the queue never updates a red PR"


def test_at_most_two_updates_in_flight_the_third_waits_queued(rt, gh, spawned):  # noqa: F811
    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    keys = [lane_pr(rt, gh, number=n) for n in ("216", "218", "219")]
    assert tick(rt).exit_code == 0
    assert [s[2] for s in spawned] == ["216", "218"]
    third = row(rt, keys[2])
    assert third["status"] == "queued" and "once one of 2 updates in flight ends (sm #216, sm #218)" in third["detail"]
    spawned.running.clear()  # both ended and were queued again at their new heads, whose checks are green
    for key in keys[:2]:
        data = state(rt)
        next(i for i in data["items"] if i["key"] == key)["guarded_head"] = "c" * 40
        rt.state_file.write_text(json.dumps(data))
    gh.on("pr view 216", {**PR, "headRefOid": "c" * 40}).on("pr view 218", {**PR, "headRefOid": "c" * 40})
    assert tick(rt).exit_code == 0
    assert [s[2] for s in spawned] == ["216", "218", "219"]


def test_one_update_per_main_tip_and_again_when_main_moves(rt, gh, spawned):  # noqa: F811
    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh)
    assert tick(rt).exit_code == 0 and len(spawned) == 1
    spawned.running.clear()
    with open(state(rt)["branch_update_lanes"][key]["log"], "w") as out:
        out.write("sm #219: already contains origin/main; nothing to do\n")
    assert tick(rt).exit_code == 0  # ended without a new head, main already merged: no failure; not again at this tip
    assert len(spawned) == 1 and row(rt, key)["status"] == "queued"
    assert "updated it once at main aaaaaaaa already" in row(rt, key)["detail"] and "sm pr update 219 --repo sm" in row(rt, key)["detail"]
    main_at(gh, SM, NEXT_TIP)
    assert tick(rt).exit_code == 0
    assert len(spawned) == 2 and state(rt)["branch_update_lanes"][key]["tip"] == NEXT_TIP


def test_a_failed_update_takes_the_row_out_naming_the_conflict(rt, gh, spawned):  # noqa: F811
    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh)
    assert tick(rt).exit_code == 0
    with open(state(rt)["branch_update_lanes"][key]["log"], "w") as out:
        out.write("sm: origin/main does not merge cleanly into fix/x: conflicts in src/x.py; nothing was pushed\n"
                  "  resolve it in /w: git merge origin/main, commit as `chore: merge origin/main`, then git push\n")
    spawned.running.clear()  # it ended; the row is still at the old head
    for _ in range(2):
        assert tick(rt).exit_code == 0
    found = row(rt, key)
    assert found["status"] == "needs work" and "conflicts in src/x.py" in found["detail"]
    assert found["detail"].startswith(f"behind main; the queue's update of {HEAD[:8]} failed: ")
    assert "resolve it by hand: sm pr update 219 --repo sm" in found["detail"]
    assert len(spawned) == 1 and key not in state(rt).get("branch_update_lanes", {})


def test_an_update_that_github_never_answered_starts_again_at_the_same_main_a_few_times(rt, gh, spawned):  # noqa: F811
    """Nothing is wrong with the PR: it keeps its place, and only an hour of silence takes it out."""
    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh)
    said = "cannot fetch origin: GitHub did not answer, asked 3 times (timed out after 300s: git); nothing was merged or pushed"
    for started in range(1, branch_update.MAX_STARTS + 1):
        assert tick(rt).exit_code == 0
        assert len(spawned) == started and row(rt, key)["status"] == "queued"
        with open(state(rt)["branch_update_lanes"][key]["log"], "a") as out:
            out.write(f"sm: {said}\n  waiting on GitHub; run the same command again\n")
        spawned.running.clear()
    assert tick(rt).exit_code == 0
    assert len(spawned) == branch_update.MAX_STARTS and row(rt, key)["status"] == "needs work" and said in row(rt, key)["detail"]


def test_an_update_that_dies_after_one_that_did_not_begin_is_not_started_a_third_time(rt, gh, spawned):  # noqa: F811
    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh)
    assert tick(rt).exit_code == 0
    with open(state(rt)["branch_update_lanes"][key]["log"], "a") as out:
        out.write("sm: cannot fetch origin: GitHub did not answer, asked 3 times (x); nothing was merged or pushed\n")
    for _ in range(2):
        spawned.running.clear()
        assert tick(rt).exit_code == 0
    assert len(spawned) == 2 and row(rt, key)["status"] == "needs work" and "failed: no output" in row(rt, key)["detail"]


def test_an_armed_behind_pr_is_disarmed_before_its_update(rt, gh, spawned):  # noqa: F811
    gh.on("pr list", []).on("pr merge", "")
    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh, view={**BEHIND, "autoMergeRequest": {"enabledAt": "x"}})
    assert tick(rt).exit_code == 0
    assert any("--disable-auto" in line for line in merges(gh)) and len(spawned) == 1 and row(rt, key)["status"] == "queued"


def test_an_unreadable_main_tip_waits_and_names_the_command(rt, gh, spawned):  # noqa: F811
    gh.on("pr list", [])
    key = lane_pr(rt, gh)
    assert tick(rt).exit_code == 0
    assert not spawned and "main's tip cannot be read" in row(rt, key)["detail"] and row(rt, key)["status"] == "queued"


def test_load_keeps_the_lanes_in_flight(rt, gh, spawned):  # noqa: F811
    """The lesson of bead epebc: a state key load() drops is a guard that never holds."""
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native import queue as area

    gh.on("pr list", [])
    main_at(gh, SM, TIP)
    key = lane_pr(rt, gh)
    assert tick(rt).exit_code == 0
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        assert key in area._queue().load()["branch_update_lanes"]
