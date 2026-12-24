"""No stall after a release merge (21 Dec 2026): Core's rc19 merge 5364c9f4 had the tree of the candidate head 92eb93e8,
whose run 50906357151 was green, and still nothing was armed for 57 minutes until main's own runs repeated it; then every
queued PR was "diverged" although main had gained only a release commit.

Rule A: the candidate of the same tree proves main's tip (candidate_main). Rule B: a head that lacks only pure rc bumps
keeps its checks (bump_gain, main_plan.gap). Both fail closed."""

import base64
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_native_queue_main_tip as tips
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import ARM, PR, gh, invoke, nothing_real, queue_one, rt  # noqa: F401 - fixtures
from test_native_queue_merge_rule import HEAD, MAIN, World, approve, gap, obligate  # noqa: F401 - gap is a fixture
from test_pipeline_head_admit import native

from steuermaschine_heinzel.native.queue_lib import (
    auto_arm,
    branch_update,
    candidate_main,
    core_facts,
    core_policy,
    hzlib,
    main_plan,
    main_tip,
    queue_daemon,
)
from steuermaschine_heinzel.native.queue_lib import release_candidate as rc
from steuermaschine_heinzel.native.release_lib import base_lanes, runner

FIXTURES = Path(__file__).parent / "fixtures" / "release"
NIGHT = json.loads((FIXTURES / "main_rc19_5364c9f4.json").read_text())
TIP, TESTED, BASE = NIGHT["tip"], NIGHT["head"], NIGHT["base"]
RUN = NIGHT["candidate"]["id"]
JOBS = f"actions/runs/{RUN}/attempts/1/jobs?per_page=100&page=1"


# -- rule A -----------------------------------------------------------------------------------------------------------

def listed(run, status="in_progress", conclusion=None, attempt=1):
    """A run of main as `gh run list` prints it, by default still running (22:16 UTC that night)."""
    return {"status": status, "conclusion": conclusion, "databaseId": run["id"], "headSha": run["head_sha"], "attempt": attempt,
            "event": run["event"], "displayTitle": run["display_title"]}


class Night(tips.World):
    """GitHub at the first tick after the release merge; `table` answers every other REST path."""

    def __init__(self, monkeypatch, runs=None, pin=None):
        super().__init__(monkeypatch, [listed(NIGHT["push"])] if runs is None else runs, {}, tip=TIP, pin=pin)
        data = copy.deepcopy(NIGHT)
        self.calls = []
        self.table = {
            f"commits/{TIP}": data["merge"], f"commits/{TESTED}": data["tested"], "pulls/1440": data["pr"],
            f"actions/workflows/ci.yml/runs?head_sha={TESTED}&per_page=100&page=1": {"total_count": 1, "workflow_runs": [data["candidate"]]},
            f"actions/runs/{RUN}": data["candidate"], JOBS: {"total_count": len(data["jobs"]), "jobs": data["jobs"]},
        }
        self.policy = core_policy.parse((json.dumps(data["policy"]) + "\n").encode(), TESTED)
        monkeypatch.setattr(core_facts, "at", lambda commit: self.policy)

    def ghj(self, *args, default=None):
        path = args[1].removeprefix(f"repos/{hzlib.CORE}/") if args[0] == "api" else ""
        self.calls.append(path or args[0])
        return self.table[path] if path in self.table else super().ghj(*args, default=default)


def test_the_night_main_is_green_by_its_candidate_at_once(monkeypatch, real_main_tip):
    world = Night(monkeypatch)
    q = world.q()
    assert main_tip.judged(q) == "green"
    said = f"main green by candidate run {RUN}, same tree as release head 92eb93e8 (v0.9.99rc19)"
    assert said in main_tip.LAST[-1].line() and [said in line for line in world.logged] == [True]
    first = len(world.calls)
    assert main_tip.judged(q) == "green" and len(world.logged) == 1  # said once, and the evidence is kept by SHA
    assert first <= 10 and len(world.calls) - first == 2  # the ref and the run list


def test_the_push_run_done_and_the_macos_lane_still_running_is_green(monkeypatch, real_main_tip):
    world = Night(monkeypatch, [listed(NIGHT["lane"]), listed(NIGHT["push"], "completed", "success")])
    world.jobs = {NIGHT["push"]["id"]: tips.full_run_jobs(NIGHT["push"]["id"], TIP)}
    assert main_tip.judged(world.q()) == "green"


@pytest.mark.parametrize("runs", [
    [listed(NIGHT["push"], "completed", "failure")],
    [listed(NIGHT["lane"], "completed", "failure"), listed(NIGHT["push"])],
    [listed(NIGHT["push"], "completed", "cancelled")],
    [listed(NIGHT["lane"], "completed", "cancelled"), listed(NIGHT["push"])],
    [listed(NIGHT["push"], attempt=2)],  # a rerun of a run that ended red
])
def test_a_run_on_the_tip_that_did_not_end_green_always_wins(monkeypatch, real_main_tip, runs):
    world = Night(monkeypatch, runs)
    world.jobs = {NIGHT["push"]["id"]: tips.full_run_jobs(NIGHT["push"]["id"], TIP, tips.LINUX[0]), NIGHT["lane"]["id"]: tips.lane_jobs(1, TIP)}
    assert main_tip.judged(world.q()) == "red"


def test_an_older_pinned_failure_holds_nothing_after_a_release_merge_and_its_record_stays(monkeypatch, real_main_tip):
    """22 Dec 2026: rc23 merged with its candidate's tree, the pin of an older commit was still recorded, and the next
    green PR waited for main's own runs. The release driver counted the same tip green at once."""
    world = Night(monkeypatch, pin=tips.OLD_PIN)
    q = world.q()
    assert main_tip.judged(q) == "green" and not main_tip.unproven()
    assert f"newer than the pinned failure run {tips.OLD_PIN['databaseId']}" in main_tip.LAST[-1].line()
    assert world.data["main_failure"] == tips.OLD_PIN  # a candidate never clears a record
    q.main_state, q.strict_red_recovery = lambda: main_tip.judged(q), lambda: False
    assert auto_arm.main_hold(q, {"repo": hzlib.CORE, "pr": "801"}) == ""  # the next green PR is armed at once


@pytest.mark.parametrize("change", [
    {"databaseId": RUN + 1}, {"databaseId": RUN}, {"databaseId": None}, {"databaseId": str(RUN - 1)}, {"headSha": TIP}, {"headSha": ""},
    {"cancelled_schedule": True},
])
def test_a_pin_the_candidate_does_not_supersede_holds(monkeypatch, real_main_tip, change):
    pin = {**tips.OLD_PIN, **change}
    world = Night(monkeypatch, pin=pin)
    assert main_tip.judged(world.q()) == "red" and world.data["main_failure"] == pin
    assert "the pinned failure run" in main_tip.LAST[-1].reason


def test_an_older_pin_with_a_red_batch_or_an_unreadable_candidate_holds(monkeypatch, real_main_tip):
    world = Night(monkeypatch, pin=tips.OLD_PIN)
    world.data["red_batch"] = {"prs": ["1"]}
    assert main_tip.judged(world.q()) == "red"
    world.data["red_batch"] = {}
    world.table.pop(f"commits/{TESTED}")
    assert main_tip.judged(world.q()) == "red" and "unreadable" in main_tip.LAST[-1].reason


def test_another_failure_pinned_while_the_candidate_is_read_holds(monkeypatch, real_main_tip):
    world, newer = Night(monkeypatch, pin=tips.OLD_PIN), {**tips.OLD_PIN, "databaseId": RUN + 1}
    policy = world.policy
    monkeypatch.setattr(core_facts, "at", lambda commit: world.data.update(main_failure=newer) or policy)
    assert main_tip.judged(world.q()) == "red" and world.data["main_failure"] == newer and main_tip.unproven()


def job_of(world, name):
    return next(j for j in world.table[JOBS]["jobs"] if j["name"] == name)


def drop(world, name):
    rows = [j for j in world.table[JOBS]["jobs"] if j["name"] != name]
    world.table[JOBS] = {"total_count": len(rows), "jobs": rows}


@pytest.mark.parametrize(("change", "why"), [
    (lambda w: w.table[f"commits/{TESTED}"]["commit"]["tree"].update(sha="d" * 40), "another tree"),
    (lambda w: w.table[f"commits/{TESTED}"].update(parents=[{"sha": "d" * 40}]), "another parent"),
    (lambda w: job_of(w, "macOS tests").update(conclusion="failure"), "candidate job failed"),
    (lambda w: job_of(w, "Test (ubuntu-24.04, Python 3.15, unit)").update(conclusion="skipped"), "candidate job failed"),
    (lambda w: drop(w, "macOS web end-to-end"), "missing, extra"),
    (lambda w: w.table[f"actions/runs/{RUN}"].update(conclusion="failure"), "has not passed"),
    (lambda w: w.table[f"actions/runs/{RUN}"].update(event="workflow_dispatch"), "not the release PR's CI run"),
    (lambda w: w.table["pulls/1440"].update(merge_commit_sha="d" * 40), "not the PR main's tip merged"),
    (lambda w: w.table["pulls/1440"].update(title="feat: x"), "not the release PR"),
    (lambda w: w.table.pop("pulls/1440"), "not the PR"),
    (lambda w: w.table.pop(JOBS), "malformed candidate job page"),
    (lambda w: w.table.pop(f"commits/{TESTED}"), "unreadable"),
    (lambda w: w.table.update({f"commits/{TESTED}": {"sha": TESTED, "commit": 1}}), "unreadable"),
])
def test_missing_or_other_evidence_leaves_main_unproven_and_names_why(monkeypatch, real_main_tip, change, why):
    world = Night(monkeypatch)
    change(world)
    assert main_tip.judged(world.q()) == "red"
    assert why in main_tip.LAST[-1].reason and main_tip.LAST[-1].pending["databaseId"] == NIGHT["push"]["id"]


@pytest.mark.parametrize("field", ["main_failure", "red_batch"])
def test_a_failure_recorded_while_the_candidate_is_read_stays_and_holds(monkeypatch, real_main_tip, field):
    """Review of 51fb1d38, 1: the pin written during the reads was erased and main read green."""
    world, recorded = Night(monkeypatch), {**tips.OLD_PIN}
    policy = world.policy

    def pinned_meanwhile(commit):
        world.data[field] = recorded
        return policy

    monkeypatch.setattr(core_facts, "at", pinned_meanwhile)
    assert main_tip.judged(world.q()) == "red"
    assert world.data[field] == recorded and main_tip.unproven() and not world.logged


@pytest.mark.parametrize("named", [False, True])
def test_a_policy_that_skips_three_of_the_four_macos_jobs_is_not_enough(monkeypatch, real_main_tip, named):
    """Review of 51fb1d38, 2: one macOS job was enough. NAMED: the policy itself lists the macOS jobs of a full base."""
    world = Night(monkeypatch)
    for name in candidate_main.MACOS_JOBS - {"macOS tests"}:
        job_of(world, name).update(conclusion="skipped")
        world.policy.jobs["pull_request"][name] = "skipped"
    if named:
        object.__setattr__(world.policy, "focused_base", {"push": frozenset(), "macos": candidate_main.MACOS_JOBS})
    assert main_tip.judged(world.q()) == "red"
    assert "macOS apps and CLI end-to-end, macOS supervised" in main_tip.LAST[-1].reason


def test_a_definite_refusal_is_read_once_and_an_unreadable_one_again(monkeypatch, real_main_tip):
    """Review of 51fb1d38, 3: a refused candidate cost 7 calls on every tick."""
    world = Night(monkeypatch)
    q = world.q()
    listing = world.table.pop(JOBS)
    assert main_tip.judged(q) == "red"  # unreadable: never kept
    world.table[JOBS] = listing
    world.table[f"actions/runs/{RUN}"].update(conclusion="failure")
    assert main_tip.judged(q) == "red" and "has not passed" in main_tip.LAST[-1].reason
    world.calls.clear()
    assert main_tip.judged(q) == "red" and "has not passed" in main_tip.LAST[-1].reason
    assert len(world.calls) == 2  # the ref and the run list


def test_a_full_candidate_without_macos_jobs_proves_nothing(monkeypatch, real_main_tip):
    """A policy whose full inventory names no macOS job (Core before it moved them into the candidate)."""
    world = Night(monkeypatch)
    for name in [j["name"] for j in NIGHT["jobs"] if "macos" in j["name"].lower()]:
        drop(world, name)
        world.policy.jobs["pull_request"].pop(name, None)
    assert main_tip.judged(world.q()) == "red" and "Linux and macOS jobs" in main_tip.LAST[-1].reason


def test_an_ordinary_merge_is_no_release_and_is_read_once(monkeypatch, real_main_tip):
    world = Night(monkeypatch)
    world.table[f"commits/{TIP}"]["commit"]["message"] = "fix: x (#1440)"
    q = world.q()
    assert [main_tip.judged(q), main_tip.judged(q)] == ["red", "red"]
    assert world.calls.count(f"commits/{TIP}") == 1 and "candidate" not in main_tip.LAST[-1].reason


def focus_night(monkeypatch, pin=None):
    """The night with the focused candidate: its release PR ran a few jobs, its base ran the rest."""
    world = Night(monkeypatch, pin=pin)
    ran = {"CI OK", "Build", "Lint, contracts and types"}
    inventory = {j["name"]: "success" if j["name"] in ran else "skipped" for j in NIGHT["jobs"]}
    lanes = {"Quarantine registry", "Quarantine plan", "Quarantine (${{ matrix.os }})", "Browser journey (Xvfb)"}
    for row in world.table[JOBS]["jobs"]:
        row["conclusion"] = row["conclusion"] if row["name"] in lanes else inventory[row["name"]]
    drop(world, "macOS smoke")
    focused = {n: c for n, c in inventory.items() if n not in lanes | {"macOS smoke"}}
    world.policy.focused["pull_request"] = focused
    object.__setattr__(world.policy, "focused_base", {"push": frozenset({"Build"}), "macos": frozenset({"macOS tests"})})
    object.__setattr__(world.policy, "focused_scope", rc.RELEASE_BUMP)
    return world


@pytest.mark.parametrize("base_why", [None, "main's macOS lane on the release base has not started"])
def test_a_focused_candidate_counts_only_with_its_green_base(monkeypatch, real_main_tip, base_why):
    world = focus_night(monkeypatch)
    monkeypatch.setattr(rc, "release_focus", lambda get, base, head, version, policy: rc.Focus(
        dict.fromkeys(rc.RELEASE_BUMP, "modified"), base_why, None, rc.RELEASE_BUMP) if base == BASE else None)
    assert main_tip.judged(world.q()) == ("red" if base_why else "green")
    assert ("not tested by main" if base_why else "focused candidate run") in main_tip.LAST[-1].reason


BASE_RUNS = f"actions/workflows/ci.yml/runs?head_sha={BASE}&per_page=100"
ENDED, BEGUN, AFTER = "2026-12-21T20:59:59Z", "2026-12-21T21:00:00Z", "2026-12-21T21:50:00Z"


def on_base(run, event="push", conclusion="success", created=BEGUN, title=None):
    return {"id": run, "event": event, "display_title": title or f"CI {BASE}", "head_sha": BASE, "head_branch": "main", "status": "completed",
            "conclusion": conclusion, "run_attempt": 1, "created_at": created}


def base_night(monkeypatch, pin=None, ended=ENDED):
    """The focused night with its base's real run reading; only the content of the release diff is given."""
    world = focus_night(monkeypatch, pin)
    push, lane = RUN - 20, RUN - 19
    world.rows = [on_base(push), on_base(lane, "workflow_dispatch", created=AFTER, title=f"CI macOS main {BASE}")]
    world.table[BASE_RUNS] = {"total_count": 2, "workflow_runs": world.rows}
    for run, name in ((push, "Build"), (lane, "macOS tests")):
        world.table[f"actions/runs/{run}/attempts/1/jobs?per_page=100&page=1"] = {"total_count": 1, "jobs": [
            {"id": 1, "name": name, "run_id": run, "run_attempt": 1, "head_sha": BASE, "status": "completed", "conclusion": "success"}]}
    if pin:
        world.table[f"actions/runs/{pin['databaseId']}"] = {"id": pin["databaseId"], "status": "completed", "updated_at": ended}
    monkeypatch.setattr(rc, "release_diff", lambda get, base, head: dict.fromkeys(rc.RELEASE_BUMP, "modified"))
    monkeypatch.setattr(rc, "release_content", lambda *a: None)
    return world


def add_run(world, run):
    world.rows.append(run)
    world.table[BASE_RUNS] = {"total_count": len(world.rows), "workflow_runs": world.rows}


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("number", [RUN - 25, RUN - 5])
def test_a_daily_run_that_failed_on_the_base_is_never_passed_over(monkeypatch, real_main_tip, pinned, number):
    """Review of 0753f4f0: the daily full run on the base started before the focused candidate and failed in a job the
    candidate skips ("Plugin template"); run numbers alone called it older, and without a pin nothing named it."""
    red = {**tips.OLD_PIN, "databaseId": number, "headSha": BASE, "event": "schedule"}
    world = base_night(monkeypatch, red if pinned else None, ended=AFTER)
    add_run(world, on_base(number, "schedule", "failure"))
    q = world.q()
    assert main_tip.judged(q) == "red" and f"main's schedule run {number} on the release base" in main_tip.LAST[-1].reason
    q.main_state, q.strict_red_recovery = lambda: main_tip.judged(q), lambda: False
    q.red_main_fixes = q.fix_forward_ready = q.red_main_exceptions = lambda items: []
    q.main_tip = main_tip
    assert "has not completed" in auto_arm.main_hold(q, {"repo": hzlib.CORE, "pr": "801", "key": "801"})


def test_a_daily_run_that_fails_after_the_focused_pass_was_kept_holds_from_then_on(monkeypatch, real_main_tip):
    world = base_night(monkeypatch)
    q = world.q()
    assert main_tip.judged(q) == main_tip.judged(q) == "green"
    add_run(world, on_base(RUN - 5, "schedule", "failure"))
    assert main_tip.judged(q) == "red" and "its base is not tested" in main_tip.LAST[-1].reason
    world.table.pop(BASE_RUNS)
    assert main_tip.judged(q) == "red"  # unreadable holds too


def lane_attempt(world, attempt, jobs):
    """The jobs of one attempt of the lane on the tip, for the queue's reader and the paged one."""
    run = NIGHT["lane"]["id"]
    rows = [{"id": i, "name": n, "run_id": run, "run_attempt": attempt, "head_sha": TIP, "status": "completed", "conclusion": c}
            for i, (n, c) in enumerate(jobs.items(), start=1)]
    for query in ("per_page=100", "per_page=100&page=1"):
        world.table[f"actions/runs/{run}/attempts/{attempt}/jobs?{query}"] = {"total_count": len(rows), "jobs": rows}


@pytest.mark.parametrize(("latest", "first", "expected"), [
    ({"macOS tests": "skipped"}, {"macOS tests": "failure"}, "red"),  # it ran short and did not repeat the failed Mac test
    ({"macOS tests": "skipped"}, None, "red"),  # attempt 1 cannot be read
    (None, {"macOS tests": "success"}, "red"),
    ({"macOS tests": "skipped"}, {"macOS tests": "skipped", "Secret scan": "failure"}, "green"),
    ({"macOS tests": "success"}, {"macOS tests": "failure"}, "green"),  # the rerun repeated it
])
def test_the_candidate_never_hides_a_macos_failure_of_an_earlier_attempt(monkeypatch, real_main_tip, latest, first, expected):
    """Review of b5d60b23: without a pin rule A saw only the green end of the rerun, in the queue and in the release driver."""
    runs = [listed(NIGHT["lane"], "completed", "success", attempt=2), listed(NIGHT["push"])]
    world = Night(monkeypatch, runs)
    for attempt, jobs in ((2, latest), (1, first)):
        if jobs is not None:
            lane_attempt(world, attempt, {**jobs, "CI OK": "success"})
    assert main_tip.judged(world.q()) == expected
    assert ("ran no macOS job" in main_tip.LAST[-1].reason) is (expected == "red")
    rows = [NIGHT["lane"] | {"status": "completed", "conclusion": "success", "run_attempt": 2}, NIGHT["push"] | {"status": "in_progress", "conclusion": None}]
    world.table[f"actions/workflows/ci.yml/runs?head_sha={TIP}&per_page=100"] = {"total_count": 2, "workflow_runs": rows}
    assert runner.candidate_proves(TIP) is (expected == "green")


def test_a_pin_that_ended_before_both_base_runs_began_does_not_hold_a_focused_candidate(monkeypatch, real_main_tip):
    world = base_night(monkeypatch, tips.OLD_PIN)
    assert main_tip.judged(world.q()) == "green" and world.data["main_failure"] == tips.OLD_PIN


@pytest.mark.parametrize("ended", [BEGUN, AFTER, None, "", "yesterday", 5])
def test_a_pin_not_proven_older_than_the_base_runs_holds_a_focused_candidate(monkeypatch, real_main_tip, ended):
    """It ended after a base run began (also: an old run rerun later), or its time cannot be read."""
    world = base_night(monkeypatch, tips.OLD_PIN, ended=ended)
    assert main_tip.judged(world.q()) == "red" and "is not proven older" in main_tip.LAST[-1].reason


@pytest.mark.parametrize("change", [
    lambda w: w.table.pop(f"actions/runs/{tips.OLD_PIN['databaseId']}"),
    lambda w: w.table[f"actions/runs/{tips.OLD_PIN['databaseId']}"].update(status="in_progress"),
    lambda w: w.rows[0].pop("created_at"),
    lambda w: w.rows[1].update(created_at="soon"),
    lambda w: w.rows[0].update(created_at="2026-12-01T00:00:00Z"),
    lambda w: w.data["main_failure"].update(databaseId=RUN - 19),
])
def test_missing_times_or_a_pin_that_is_a_base_run_hold(monkeypatch, real_main_tip, change):
    world = base_night(monkeypatch, dict(tips.OLD_PIN))
    change(world)
    assert main_tip.judged(world.q()) == "red" and "is not proven older" in main_tip.LAST[-1].reason


def test_a_base_that_turns_unreadable_while_the_pin_is_weighed_holds(monkeypatch, real_main_tip):
    world = base_night(monkeypatch, tips.OLD_PIN)
    found = candidate_main.Evidence(RUN, TESTED, "0.9.99rc19", True, BASE)
    world.table.pop(BASE_RUNS)
    with pytest.raises(rc.CandidateError, match="cannot be weighed"):
        main_tip.weigh_pin(tips.OLD_PIN, TIP, found, main_tip.api)


@pytest.mark.parametrize(("runs", "expected"), [
    ([NIGHT["push"] | {"status": "in_progress", "conclusion": None}], TIP),
    ([NIGHT["push"], NIGHT["lane"] | {"status": "in_progress", "conclusion": None}], TIP),
    ([NIGHT["push"] | {"conclusion": "cancelled"}], None),
    (None, None),
])
def test_the_next_cut_starts_on_the_candidate_unless_a_run_on_the_tip_is_not_green(monkeypatch, runs, expected):
    world = Night(monkeypatch)
    world.table[f"actions/workflows/ci.yml/runs?head_sha={TIP}&per_page=100"] = runs and {"total_count": len(runs), "workflow_runs": runs}
    monkeypatch.setattr(runner, "main_tip_sha", lambda: TIP)
    monkeypatch.setattr(runner, "main_tip_green", lambda tip: bool(runs) and runs[0]["conclusion"] == "success")
    assert runner.green_tip() == expected


def test_the_release_pr_still_merges_on_the_own_lanes_of_its_base_only(monkeypatch):
    world = Night(monkeypatch)
    pending = [NIGHT["push"] | {"status": "in_progress", "conclusion": None}]
    world.table[f"actions/workflows/ci.yml/runs?head_sha={TIP}&per_page=100"] = {"total_count": 1, "workflow_runs": pending}
    assert "is in_progress" in base_lanes.check(TIP, runner.core_api)


# -- rule B -----------------------------------------------------------------------------------------------------------

CASE = next(c for c in json.loads((FIXTURES / "focused_bump_cases.json").read_text())["cases"] if c["expect"] == "focused")
FORK = "c" * 40
BUMP = "chore(release): v0.9.99rc17 (#1410)"


def commit(sha, parent, message=BUMP):
    return {"sha": sha, "parents": [{"sha": parent}], "commit": {"message": message}}


class Moved(World):
    """Main moved from FORK, the PR's merge base, to MAIN by one rc bump; `files` are the bump's."""

    def __init__(self, bump=None, commits=None, **options):
        super().__init__(status="diverged", **options)
        self.main, self.fork = MAIN, FORK
        self.bump = copy.deepcopy(CASE["files"]) if bump is None else bump
        self.gained = {"status": "ahead", "behind_by": 0, "ahead_by": 1, "commits": [commit(MAIN, FORK)] if commits is None else commits}
        self.pull, self.behind, self.calls = {"mergeable": True}, 1, []

    def __call__(self, *args):
        text = " ".join(args)
        self.calls.append(text)
        if "git/ref/heads/main" in text:
            return 0, json.dumps({"object": {"sha": self.main}})
        if args[:2] == ("pr", "view"):
            return 0, json.dumps({"headRefOid": self.head, "baseRefOid": self.fork, "statusCheckRollup": self.rollup})
        if text.endswith(f"/compare/{self.main}...{self.head}"):
            return 0, json.dumps({"status": self.status, "behind_by": self.behind, "merge_base_commit": {"sha": self.fork}})
        if text.endswith(f"/compare/{self.fork}...{self.main}"):
            files = [{"filename": name, "status": row["status"]} for name, row in self.bump.items()]
            return (0, json.dumps(self.gained | {"files": files})) if self.gained else (1, "")
        if text.endswith("/pulls/803"):  # GitHub keeps the base of the PR's last push
            code, out = super().__call__(*args)
            return code, json.dumps(json.loads(out) | {"base": {"sha": self.fork, "ref": "main"}} | self.pull)
        path, _, ref = text.partition("contents/")[2].partition("?ref=")
        if path in self.bump and "raw" not in text:
            body = self.bump[path]["head" if ref == self.main else "base"]
            return 0, json.dumps({"type": "file", "encoding": "base64", "content": base64.b64encode(body.encode()).decode()})
        return super().__call__(*args)


def edited(path, old, new):
    files = copy.deepcopy(CASE["files"])
    assert old in files[path]["head"]
    files[path]["head"] = files[path]["head"].replace(old, new)
    return files


def test_a_head_that_lacks_only_a_pure_rc_bump_keeps_its_checks(gap):  # noqa: F811
    world = Moved()
    assert gap(world) == ""
    assert main_plan.BUMPED["803"] == f"main gained only the bump to 0.9.99rc17 ({MAIN[:8]})"
    assert main_plan._checked["803"] == MAIN  # the merge still refuses when main moves again
    first = len(world.calls)
    world.calls.clear()
    assert gap(world) == ""
    assert len(world.calls) < first and not [c for c in world.calls if f"compare/{FORK}" in c]  # judged once per SHA


REFUSED = {
    "one more line": (lambda: Moved(edited("pyproject.toml", "croniter>=6", "croniter>=7")), "changes more than the version bump"),
    "one more file": (lambda: Moved(CASE["files"] | {"src/heinzel/x.py": {"base": "a", "head": "b", "status": "modified"}}), "more than the release files"),
    "a file deleted": (lambda: Moved(CASE["files"] | {"CHANGELOG.md": {"base": "a", "head": "", "status": "removed"}}), "more than the release files"),
    "a final": (lambda: Moved(commits=[commit(MAIN, FORK, "chore(release): v0.9.99 (#1410)")]), "no rc release bump"),
    "another commit": (lambda: Moved(commits=[commit(MAIN, FORK, "fix: x (#9)")]), "no rc release bump"),
    "another version": (lambda: Moved(commits=[commit(MAIN, FORK, "chore(release): v0.9.99rc18 (#9)")]), "not the release version"),
    "a merge commit": (lambda: Moved(commits=[commit(MAIN, FORK) | {"parents": [{"sha": FORK}, {"sha": HEAD}]}]), "not one line"),
    "the PR touches the changelog": (lambda: Moved(files=["CHANGELOG.md"]), "the PR changes CHANGELOG.md"),
    "the PR touches a version file": (lambda: Moved(files=["src/heinzel/a.py", "pyproject.toml"]), "the PR changes pyproject.toml"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_anything_else_stays_diverged_and_is_updated(gap, case):  # noqa: F811
    make, why = REFUSED[case]
    reason = gap(make())
    assert branch_update.diverged(reason) and why in reason and "803" not in main_plan.BUMPED
    assert "cannot" not in reason  # auto_arm.merge_rule: a wait, not an update


@pytest.mark.parametrize(("field", "value"), [
    ("gained", None), ("behind", 2), ("behind", None), ("pull", {"mergeable": False}), ("pull", {"mergeable": True, "head": {"sha": "e" * 40}}),
])
def test_unreadable_compares_and_conflicts_stay_diverged(gap, field, value):  # noqa: F811
    world = Moved()
    setattr(world, field, value)
    assert branch_update.diverged(gap(world))


def test_a_gain_that_is_no_bump_is_read_once_and_an_unreadable_one_again(gap):  # noqa: F811
    """Review of 51fb1d38, 3: a refused range cost one more compare per PR on every tick."""
    world = Moved(commits=[commit(MAIN, FORK, "fix: x (#9)")])
    gained, world.gained = world.gained, None
    assert "unreadable" in gap(world)
    world.gained = gained
    assert "no rc release bump" in gap(world)
    world.calls.clear()
    reason = gap(world)
    assert branch_update.diverged(reason) and "no rc release bump" in reason
    assert not [c for c in world.calls if f"compare/{FORK}" in c]


def test_a_mergeability_github_still_computes_waits_a_tick(gap):  # noqa: F811
    world = Moved()
    world.pull = {"mergeable": None}
    assert "cannot say yet" in gap(world)


def test_the_required_checks_and_the_protected_review_stay_required(gap):  # noqa: F811
    assert "required checks not green" in gap(Moved(rollup=[]))
    reason = gap(Moved(files=[".github/workflows/ci.yml"]))
    assert "no verdict is recorded" in reason and not branch_update.diverged(reason)


def test_a_full_pr_proof_bound_to_mains_tip_keeps_the_head_diverged_and_says_so(gap):  # noqa: F811
    """full_pr.verify accepts only a run on main's current tip: the one exclusion that depends on the base."""
    obligate(gap.rt)
    reason = gap(Moved(), authorized_base=FORK)
    assert branch_update.diverged(reason) and "its checks do not carry over: its local check left the whole suite to PR CI" in reason


# #1444 on 22 Dec 2026, 01:47 UTC: 58 green checks at NIGHT_HEAD, tested on rc19's successor 6a7a9a6f; main had gained rc20.
NIGHT_HEAD, NIGHT_BASE, RC20 = ("e2546cdfde7654507247e0d9d3b93a4519712f1f", "6a7a9a6fe89b054a7814ca61ea4d5d7f9c63d1aa",
                                "4d0ec2d2ecf94de332ddd671d13ab52581a27d7f")
FINDINGS = ["changes .github/workflows/ci.yml"]


def night_1444(**options):
    """The PR's protected files (of 161 changed ones, none a release file) and the rc20 bump, whose shape is CASE's."""
    bump = json.loads(json.dumps(CASE["files"]).replace("0.9.99rc16", "0.9.99rc19").replace("0.9.99rc17", "0.9.99rc20"))
    world = Moved(bump, [commit(RC20, NIGHT_BASE, "chore(release): v0.9.99rc20 (#1446)")], head=NIGHT_HEAD,
                  files=[".github/workflows/ci.yml", "scripts/release_candidate.py", "scripts/perf_bench.py"], **options)
    world.main, world.fork = RC20, NIGHT_BASE
    return world


@pytest.fixture
def judged(gap, monkeypatch):  # noqa: F811
    """(merge rule of the tick, what `sm queue why` reads) for the authorized #1444 in WORLD."""
    def run(world, base=NIGHT_BASE, found=FINDINGS):
        monkeypatch.setattr(hzlib, "gh", world)
        monkeypatch.setattr(hzlib, "requires_independent_review", lambda repo: False)
        monkeypatch.setattr(queue_daemon, "guard_findings", lambda repo, number: (found, ""))
        auth = {"head": NIGHT_HEAD, "base": base, "digest": queue_daemon.findings_digest(FINDINGS), "own_diff": "d" * 64, "reason": "read"}
        item = {"key": "1444", "pr": "803", "repo": hzlib.CORE, "guarded_head": NIGHT_HEAD, "guard_authorization": auth}
        with native(gap.rt):
            return auto_arm.merge_rule(SimpleNamespace(**vars(queue_daemon)), item, NIGHT_HEAD), queue_daemon.merge_rule_now(item)

    return run


def test_the_night_1444_keeps_its_authorization_and_its_checks_over_the_rc20_bump(judged):
    assert judged(night_1444()) == (("", False), "")
    assert main_plan.BUMPED["803"] == "main gained only the bump to 0.9.99rc20 (4d0ec2d2)"


@pytest.mark.parametrize(("options", "why"), [
    ({"base": "e" * 40}, "operator authorization changed"),  # given on another base than the PR's
    ({"found": ["another finding"]}, "operator authorization changed"),
    ({"found": None}, "operator authorization changed"),
])
def test_an_authorization_that_does_not_hold_is_updated_and_read_again(judged, options, why):
    (reason, wait), shown = judged(night_1444(), **options)
    assert branch_update.diverged(reason) and why in reason and not wait and shown == reason


def test_an_authorization_never_covers_more_than_bumps(judged):
    world = night_1444()
    world.gained["commits"] = [commit(RC20, NIGHT_BASE, "fix: x (#9)")]
    (reason, wait), shown = judged(world)
    assert branch_update.diverged(reason) and not wait
    assert "its checks do not carry over: main gained 4d0ec2d2, which is no rc release bump" in shown == reason


def test_an_authorization_on_a_base_below_the_merge_base_does_not_count(gap, monkeypatch):  # noqa: F811
    monkeypatch.setattr(hzlib, "requires_independent_review", lambda repo: False)
    assert "no verdict is recorded" in gap(night_1444(), head=NIGHT_HEAD, authorized_base="e" * 40)


def test_a_review_of_the_exact_head_counts_over_a_bump(gap):  # noqa: F811
    paths = [".github/workflows/ci.yml", "scripts/release_candidate.py"]
    world = night_1444()
    assert "no verdict is recorded" in gap(world, head=NIGHT_HEAD)
    approve(gap.rt, paths, head=NIGHT_HEAD)
    assert gap(world, head=NIGHT_HEAD) == ""


def test_queue_why_names_the_failed_condition(rt, gh, real_main_plan, monkeypatch):  # noqa: F811
    world = Moved(files=["CHANGELOG.md"], head=PR["headRefOid"])
    monkeypatch.setattr(hzlib, "gh", lambda *args: world(*args) if "/801" not in " ".join(args) else world(*[a.replace("/801", "/803") for a in args]))
    queue_one(rt)
    shown = invoke(rt, ["queue", "why"]).stdout
    assert "diverged against main" in shown and "its checks do not carry over: main gained only the bump to 0.9.99rc17" in shown
    assert "and the PR changes CHANGELOG.md too" in shown


def test_the_night_a_changelog_only_recut_is_no_pure_bump(gap):  # noqa: F811
    """5364c9f4 recut rc19 over the bump 26317ba1: only CHANGELOG.md moved, which the strict classifier refuses."""
    assert [f["filename"] for f in NIGHT["gained"]["files"]] == ["CHANGELOG.md"]
    world = Moved(bump={"CHANGELOG.md": {"base": "a\n", "head": "b\n", "status": "modified"}},
                  commits=[commit(MAIN, FORK, NIGHT["merge"]["commit"]["message"])])
    reason = gap(world)
    assert branch_update.diverged(reason) and "more than the release files: ['CHANGELOG.md']" in reason


def test_candidate_evidence_is_forgotten_between_tests():
    assert not candidate_main._FOUND


# -- what the operator reads ------------------------------------------------------------------------------------------

def test_the_arm_and_queue_why_name_the_bump(rt, gh, monkeypatch):  # noqa: F811
    from steuermaschine_heinzel import state as statedir

    said = "main gained only the bump to 0.9.99rc17 (bbbbbbbb)"

    def passed(pr, head="", *, authorized_base="", authorized_blobs=None):
        main_plan.BUMPED[pr] = said
        return ""

    monkeypatch.setattr(main_plan, "gap", passed)
    monkeypatch.setattr(main_plan, "BUMPED", {})
    gh.on("pr list", []).on("pr merge", "")
    queue_one(rt)
    assert tick(rt).exit_code == 0 and merges(gh) == [ARM]
    assert f"auto-merge armed at {ARM.split()[-3][:8]} ({said})" in (statedir.root() / "queue.log").read_text()
    assert f"item 801: its checks still count: {said}" in invoke(rt, ["queue", "why"]).stdout
