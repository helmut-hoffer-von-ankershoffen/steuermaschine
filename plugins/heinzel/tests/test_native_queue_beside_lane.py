"""A merge beside main's Mac lane, on the night it was decided for (23 December 2026, #1479 merged as 9739015a at 04:58:35).

The runs are GitHub's: push run 51242563181 (04:58:39 to 05:06:45) and lane 51242701120 (04:59:36 to 05:20:33) on the tip,
51233992618 and 51234136371, both green, on 9e5c5fe1 below it. #1482 had taken in the tip at 04:58:56 and stood there "not
armed: main's CI run 51242701120 on main's tip 9739015a has not completed"."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from test_native_queue_auto_arm_rules import merges, tick
from test_native_queue_commands import ARM, HEAD, PR, gh, items, nothing_real, queue_one, rt  # noqa: F401 - fixtures
from test_native_queue_main_tip import LINUX, full_run_jobs, lane_jobs, skipped_run_jobs

from steuermaschine_heinzel.native.queue_lib import auto_arm, batch_queue, beside_lane, branch_update, core_facts, hzlib, main_plan, main_tip, settled, wire

TIP, BELOW, BENEATH = "9739015ae3984da60051e36e56af1a290ff5aa07", "9e5c5fe13b5a5c0013c93164bb0d7b51669648ef", "6e4680b57f07873646a7bac07ee5ecd772bd9c8b"
PUSH, LANE, PUSH_BELOW, LANE_BELOW = 51242563181, 51242701120, 51233992618, 51234136371
DIVERGED = "merge rule: #801 (e9c94381) is diverged against main 9739015a: update the branch and let CI test it again"


def at(clock):
    return datetime.fromisoformat(f"2026-12-23T{clock}+00:00").timestamp()


def run(number, sha, begun, ended="", *, conclusion="success", now="", lane=False, attempt=1):
    done = bool(ended) and (not now or at(ended) <= at(now))
    return {"status": "completed" if done else "in_progress", "conclusion": conclusion if done else None, "databaseId": number, "headSha": sha, "attempt": attempt,
            "event": "workflow_dispatch" if lane else "push", "displayTitle": f"{'CI macOS main' if lane else 'CI batch admission'} {sha}", "createdAt": f"2026-12-23T{begun}Z"}


class Main:
    """Core's main as GitHub shows it at the time NOW."""

    def __init__(self, gh, monkeypatch):  # noqa: F811
        self.gh, self.now, self.setting, self.created, self.status = gh, "04:07:00", None, "", ""
        monkeypatch.setattr(hzlib, "GH_RETRY_PAUSES", ())
        self.rows = {PUSH: (TIP, "03:58:39", "04:06:45", {}), LANE: (TIP, "03:59:36", "04:20:33", {"lane": True}),
                     PUSH_BELOW: (BELOW, "03:03:48", "03:11:54", {}), LANE_BELOW: (BELOW, "03:04:42", "03:26:00", {"lane": True})}
        self.files = [{"filename": "src/heinzel/x.py", "status": "modified", "sha": "f" * 40}]
        self.compare, self.failed, self.left_out = "ahead", {}, set()
        gh.on("git/ref/heads/main", lambda argv: {"ref": "refs/heads/main", "object": {"sha": TIP, "type": "commit"}}).on("run list", lambda argv: self.listing())
        gh.on("/jobs", self.jobs).on("pr list", []).on("pr merge", "").on("/compare/", lambda argv: {"status": self.compare})
        gh.on("/pulls/801", lambda argv: {"state": "open", "head": {"sha": HEAD}, "base": {"ref": "main", "sha": TIP}, "changed_files": len(self.files)})
        gh.on("/pulls/801/files", lambda argv: [self.files]).on("contents/", 404)
        for sha, parent, number in ((TIP, BELOW, 1479), (BELOW, BENEATH, 1480), (BENEATH, "d" * 40, 1476)):
            gh.on(f"commits/{sha}", {"sha": sha, "parents": [{"sha": parent}], "commit": {"message": f"fix: something (#{number})\n\nmore"}, "files": [{"filename": "src/x.py", "status": "modified"}]})
        monkeypatch.setattr(beside_lane, "time", SimpleNamespace(time=lambda: at(self.now)))
        setting = wire.setting
        monkeypatch.setattr(wire, "setting", lambda name: self.setting if name == beside_lane.SWITCH else setting(name))

    def listing(self):
        found = [run(n, sha, begun, ended, now=self.now, **more) for n, (sha, begun, ended, more) in self.rows.items() if at(begun) <= at(self.now)]
        return sorted([{**r, "createdAt": self.created or r["createdAt"], "status": self.status if self.status and r["databaseId"] == LANE else r["status"]} for r in found],
                      key=lambda r: -r["databaseId"])

    def jobs(self, argv):
        number = next(n for n in self.rows if f"/runs/{n}/" in " ".join(argv))
        sha, lane = self.rows[number][0], self.rows[number][3].get("lane")
        found = (lane_jobs if lane else full_run_jobs)(number, sha, self.failed.get(number, ""))
        found = [job for job in found if job["name"] not in self.left_out]
        return {"total_count": len(found), "jobs": found}

    def change(self, number, **more):
        sha, begun, ended, old = self.rows[number]
        self.rows[number] = (more.pop("sha", sha), more.pop("begun", begun), more.pop("ended", ended), {**old, **more})


@pytest.fixture
def main(gh, monkeypatch, real_main_tip):  # noqa: F811
    return Main(gh, monkeypatch)


@pytest.fixture
def spawned(monkeypatch):
    started = []
    monkeypatch.setattr(branch_update, "spawn", lambda argv, log: started.append(argv[argv.index("update") + 1]) or 4242)
    monkeypatch.setattr(branch_update, "alive", lambda pid: pid == 4242)
    return started


def detail(rt):  # noqa: F811
    return items(rt)[-1]["detail"]


# ---- B: the merge ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("clock", "armed", "said"), [
    ("03:58:36", False, "main"),  # no run on the tip yet
    ("04:00:00", False, "has not proven the Linux side"),  # both run
    ("04:06:00", False, "has not proven the Linux side"),
    ("04:07:00", True, "auto-merge armed"),  # the push run is green; it was armed at 04:20:33 before
    ("04:21:00", True, "auto-merge armed")])
def test_the_recorded_night_arms_the_next_pr_when_the_push_run_is_green(rt, gh, main, clock, armed, said):  # noqa: F811
    main.now = clock
    queue_one(rt)
    assert tick(rt).exit_code == 0
    assert merges(gh) == ([ARM] if armed else []) and said in detail(rt)


def rollup(*extra):
    return {**PR, "statusCheckRollup": [*PR["statusCheckRollup"], *extra]}


MAC = {"name": "macOS tests", "status": "COMPLETED", "completedAt": "2026-12-23T03:59:00Z"}
HELD = {  # each condition alone, broken in the recorded night at 04:07
    "1 the push run still runs": (lambda m: m.change(PUSH, ended="04:30:00"), "has not proven the Linux side"),
    "1 the push run left a cell out": (lambda m: m.left_out.add(LINUX[0]), "has not proven the Linux side"),
    "2 no lane": (lambda m: m.rows.pop(LANE), "main"),
    "2 two lanes": (lambda m: m.rows.update({LANE + 1: (TIP, "04:01:00", "", {"lane": True})}), "2 Mac lanes"),
    "2 the lane runs again": (lambda m: m.change(LANE, attempt=2), "has ended or runs again"),
    "2 the lane was cancelled": (lambda m: m.change(LANE, ended="04:05:00", conclusion="cancelled"), "did not end green"),
    "2 the lane is older than an hour": (lambda m: m.change(LANE, begun="03:06:59"), "is 60 min old"),
    "2 nobody knows its age": (lambda m: setattr(m, "created", "yesterday"), "is of unknown age"),
    "3 the lane below is open too": (lambda m: m.change(LANE_BELOW, ended="04:40:00"), f"waits behind another one ({LANE_BELOW})"),
    "3 the lane below never started": (lambda m: m.rows.pop(LANE_BELOW), "9e5c5fe1, is not fully proven either"),
    "3 the lane below was replaced": (lambda m: m.change(LANE_BELOW, ended="03:10:00", conclusion="cancelled"), "9e5c5fe1, is not fully proven either"),
    "3 the push run below failed": (lambda m: (m.change(PUSH_BELOW, conclusion="failure"), m.failed.update({PUSH_BELOW: LINUX[0]})), "9e5c5fe1, is not fully proven either"),
    "4 the PR lacks the tip": (lambda m: setattr(m, "compare", "diverged"), "it does not contain main's tip"),
    "4 the compare cannot be read": (lambda m: setattr(m, "compare", None), "it does not contain main's tip"),
    "4 its Mac job is red": (lambda m: m.gh.on("pr view 801", rollup({**MAC, "conclusion": "FAILURE"})), "main"),
    "4 its Mac job was cancelled": (lambda m: m.gh.on("pr view 801", rollup({**MAC, "conclusion": "CANCELLED"})), "its Mac job macOS tests is not green"),
    "4 its Mac job still runs": (lambda m: m.gh.on("pr view 801", rollup({**MAC, "status": "IN_PROGRESS", "conclusion": ""})), "its Mac job macOS tests is not green"),
    "5 the switch is off": (lambda m: setattr(m, "setting", False), "the setting queue_beside_lane is off"),
    **{f"the PR changes {name}": (lambda m, name=name: setattr(m, "files", [{"filename": name, "status": "modified", "sha": "f" * 40}]), f"it changes {name}, which decides what CI or a release does")
       for name in (".github/workflows/docs.yml", ".github/actions/setup-uv/action.yml", ".github/browser-image/Dockerfile", ".github/known-flakes.toml", "contexts.toml", "Makefile",
                    # review of c1635989, B1: Core's own selector, its gates and its release scripts
                    "scripts/affected.py", "scripts/main_batch.py", "scripts/coverage_floor.py", "scripts/sonar_ratings.py", "scripts/quarantine.py", "tests/quarantine.toml",
                    "apple/scripts/testflight", "apple/scripts/notary.py", "apple/scripts/package-macos", "desktop/ci/package.mjs", "scripts/build.py", "hatch_build.py")},
    "its files cannot be read": (lambda m: m.gh.on("/pulls/801/files", 502), "unreadable"),
    "2 the lane waits behind another one": (lambda m: setattr(m, "status", "pending"), "waits behind another one, and a merge would replace it"),
    # GitHub said `queued` of a lane that waited for a runner; what it says of one behind another lane nobody has seen
    "2 another lane of main is open, whatever the words are": (lambda m: (setattr(m, "status", "queued"), m.rows.update({LANE - 9: (BENEATH, "03:59:00", "", {"lane": True})})),
                                                               f"waits behind another one ({LANE - 9}), and a merge would replace it"),
    "2 the lane begins in the future": (lambda m: setattr(m, "created", "2026-12-23T04:30:00Z"), "is of unknown age"),
}


@pytest.mark.parametrize("name", HELD)
def test_each_condition_alone_keeps_the_pr_waiting_as_before(rt, gh, main, name):  # noqa: F811
    change, said = HELD[name]
    change(main)
    queue_one(rt)
    assert tick(rt).exit_code == 0
    assert not merges(gh) and said in detail(rt), detail(rt)


@pytest.mark.parametrize("name", ["conftest.py", "tests/conftest.py", "pyproject.toml", "web/src/app.tsx", "docs/scripts/x.md"])
def test_what_decides_nothing_about_ci_or_a_release_may_go(rt, gh, main, name):  # noqa: F811
    main.files = [{"filename": name, "status": "modified", "sha": "f" * 40}]
    main.gh.on("pr view 801", rollup({**MAC, "conclusion": "SUCCESS"}, {**MAC, "name": "macOS web end-to-end", "conclusion": "SKIPPED"}))
    queue_one(rt)
    assert tick(rt).exit_code == 0 and merges(gh) == [ARM]


@pytest.mark.parametrize(("event", "docs_only", "proven"), [("push", False, True), ("workflow_dispatch", False, False), ("push", True, False)])
def test_only_the_tips_own_push_run_proves_its_linux_side(event, docs_only, proven):
    """Not a run somebody dispatched, and not the run of the commit below a documents-only tip."""
    at_commit = BELOW if docs_only else TIP
    runs, jobs = [{**run(5, at_commit, "03:00:00", "03:10:00"), "event": event}], {5: full_run_jobs(5, at_commit)}
    if docs_only:
        runs, jobs = [run(6, TIP, "03:20:00", "03:21:00"), *runs], {**jobs, 6: skipped_run_jobs(6, TIP)}
    lane = run(7, at_commit, "03:01:00", lane=True)
    verdict = main_tip.judge(TIP, runs, [lane], lambda row: jobs[row["databaseId"]], lambda sha: core_facts.at(sha), lambda sha: BELOW if docs_only and sha == TIP else "")
    assert verdict.state == main_tip.NONE and "proves Linux only" in verdict.reason and bool(verdict.linux) is proven


def test_a_recorded_failure_of_main_holds_also_beside_a_lane(rt, gh, main):  # noqa: F811
    queue_one(rt)
    data = json.loads(rt.state_file.read_text())
    rt.state_file.write_text(json.dumps({**data, "main_failure": {"databaseId": LANE - 5, "headSha": BENEATH, "conclusion": "failure", "status": "completed"}}))
    assert tick(rt).exit_code == 0 and not merges(gh)


@pytest.mark.parametrize("record", [{"main_failure": {}, "red_batch": {"prs": ["790"], "shas": [], "at": 1}}])
def test_a_red_batch_of_main_holds_too(main, record):
    assert beside_lane.lane_only(queue_of(main, **record), at(main.now))[1] == "a failure of main is recorded"


def test_only_one_core_pr_goes_in_a_tick(rt, gh, main):  # noqa: F811
    """Review of c1635989, B2: GitHub merges the first one at once, the list of armed ones is empty again, and the second goes too."""
    gh.on("pr view 802", PR).on("/pulls/802", lambda argv: {"state": "open", "head": {"sha": HEAD}, "base": {"ref": "main", "sha": TIP}, "changed_files": len(main.files)})
    gh.on("/pulls/802/files", lambda argv: [main.files])
    queue_one(rt)
    queue_one(rt, key="802", pr="802")
    assert tick(rt).exit_code == 0
    assert merges(gh) == [ARM] and detail(rt) == "not armed: #801 went in this tick; the next one judges main's new tip"
    assert tick(rt).exit_code == 0 and len(merges(gh)) == 2  # one more in the next: the fake GitHub merges nothing and lists none


def test_the_next_tick_of_the_same_process_lets_another_one_go(monkeypatch):
    """The loop is one process for hours: what went in a tick must be forgotten in the next one."""
    seen = []
    monkeypatch.setattr(auto_arm, "arm_all", lambda q, items: seen.append(list(auto_arm.WENT)) or auto_arm.WENT.append("801"))
    q = SimpleNamespace(load=lambda: {"items": []}, log=lambda text: None, main_tip=SimpleNamespace(begin=lambda: None, end=lambda: None))
    auto_arm.tick(q)
    auto_arm.tick(q)
    assert seen == [[], []]


def test_main_is_read_again_right_before_the_arm(rt, gh, main, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", **more: main_plan._checked.update({str(pr): TIP}) or "")
    monkeypatch.setattr(main_plan, "main_tip", lambda: "d" * 40)  # GitHub merged another one just now
    queue_one(rt)
    assert tick(rt).exit_code == 0
    assert not merges(gh) and "main moved from 9739015a to dddddddd after #801 was checked" in detail(rt)


def test_a_documents_only_tip_waits_for_the_lane_below_and_says_so(rt, gh, main):  # noqa: F811
    """The homepage starts no lane of its own: the text was "main's latest run is not green; only a PR that fixes it is armed"."""
    docs = "d" * 40
    monkey = main.rows
    main.rows = {**monkey, LANE + 5: (docs, "04:06:50", "04:06:55", {})}
    gh.on("git/ref/heads/main", {"ref": "refs/heads/main", "object": {"sha": docs, "type": "commit"}})
    gh.on(f"commits/{docs}", {"sha": docs, "parents": [{"sha": TIP}], "commit": {"message": "docs: x (#1483)"}, "files": [{"filename": "docs/x.md", "status": "modified"}]})
    found = skipped_run_jobs(LANE + 5, docs)
    gh.on(f"/runs/{LANE + 5}/attempts/1/jobs", {"total_count": len(found), "jobs": found})
    queue_one(rt)
    assert tick(rt).exit_code == 0
    assert not merges(gh) and f"main's CI run {LANE} below main's tip 9739015a has not completed; arming waits for it" in detail(rt)


def test_an_armed_pr_is_switched_off_when_the_lane_ends_red_and_the_commit_is_named(rt, gh, main):  # noqa: F811
    main.change(LANE, ended="04:06:50", conclusion="failure")
    gh.on("pr view 801", {**PR, "autoMergeRequest": {"enabledAt": "2026-12-23T04:06:46Z"}})
    queue_one(rt, detail="auto-merge armed")
    assert tick(rt).exit_code == 0
    assert merges(gh) and all("--disable-auto" in line for line in merges(gh))
    assert "it comes from 9739015a (#1479); 9e5c5fe1 below is fully proven" in main_tip.LAST[-1].line()
    main_tip.BLAME.clear()  # another process, or the loop after a restart: the failure is recorded by now
    assert tick(rt).exit_code == 0 and json.loads(rt.state_file.read_text())["main_failure"]["databaseId"] == LANE
    assert "it comes from 9739015a (#1479); 9e5c5fe1 below is fully proven" in main_tip.LAST[-1].line()


def test_a_red_lane_over_a_commit_whose_lane_was_replaced_names_both(rt, gh, main):  # noqa: F811
    main.change(LANE, ended="04:06:50", conclusion="failure")
    main.change(LANE_BELOW, ended="03:10:00", conclusion="cancelled")
    main.rows |= {1000: (BENEATH, "01:43:00", "01:52:00", {}), 1001: (BENEATH, "01:44:00", "02:24:00", {"lane": True})}
    queue_one(rt)
    assert tick(rt).exit_code == 0 and not merges(gh)
    assert "it comes from 9739015a (#1479) or 9e5c5fe1 (#1480); 6e4680b5 below is fully proven" in main_tip.LAST[-1].line()


def test_for_everybody_else_such_a_tip_is_as_unproven_as_before(rt, gh, main):  # noqa: F811
    """The candidate, the promotion, the timer and the revert ask `main_state` and `main_tip`: neither calls it green."""
    queue_one(rt)
    assert tick(rt).exit_code == 0 and merges(gh) == [ARM]
    assert main_tip.LAST[-1].state == main_tip.NONE and main_tip.unproven() and "proves Linux only" in main_tip.LAST[-1].reason


# ---- A: the update -----------------------------------------------------------------------------------------------------

def lacks_the_tip(monkeypatch, main):
    main.compare = "diverged"
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", **more: DIVERGED.replace("801", str(pr)))


@pytest.mark.parametrize("clock", ["03:58:40", "04:00:00", "04:07:00"])
def test_the_next_pr_takes_in_the_new_tip_at_once(rt, gh, main, monkeypatch, spawned, clock):  # noqa: F811
    """#1480, #1476 and #1475 did so 10 to 170 minutes after the lane had ended."""
    lacks_the_tip(monkeypatch, main)
    main.now = clock
    queue_one(rt)
    assert tick(rt).exit_code == 0
    assert spawned == ["801"] and not merges(gh) and "the queue's update runs" in detail(rt)
    assert json.loads(rt.state_file.read_text())[beside_lane.EARLY] == {"tip": TIP, "keys": ["801"]}


@pytest.mark.parametrize(("change", "said"), [
    (lambda m: setattr(m, "now", "03:58:37"), "main"), (lambda m: m.change(PUSH, conclusion="failure"), "main"),
    (lambda m: m.change(LANE, ended="04:05:00", conclusion="failure"), "main"), (lambda m: m.change(LANE, ended="04:05:00", conclusion="cancelled"), "did not end green"),
    (lambda m: setattr(m, "setting", False), "has not completed"), (lambda m: m.gh.on("pr view 801", {**PR, "statusCheckRollup": []}), "main")])
def test_no_update_on_a_tip_that_failed_has_no_run_or_for_a_pr_that_is_not_green(rt, gh, main, monkeypatch, spawned, change, said):  # noqa: F811
    lacks_the_tip(monkeypatch, main)
    change(main)
    queue_one(rt)
    assert tick(rt).exit_code == 0 and spawned == [] and said in detail(rt)


def queue_of(main, **state):
    data = dict(state)
    q = SimpleNamespace(load=lambda: data, update=lambda key=None, **fields: data.update(fields), log=lambda text: None)
    main_tip.LAST[:] = [main_tip.TipVerdict(main_tip.NONE, "x", TIP)]
    main_tip.READ[:] = [main_tip.Reading(TIP, [r for r in main.listing() if r["headSha"] == TIP], lambda sha: None, lambda sha: None)]
    return q


def test_at_most_two_take_in_a_tip_before_it_is_proven_and_a_new_tip_counts_anew(main):
    q = queue_of(main)
    for key in ("1", "2"):
        assert beside_lane.early(q, {"key": key}) == ""
        beside_lane.note(q, key)
        beside_lane.note(q, key)
    assert beside_lane.early(q, {"key": "3"}) == "2 have taken it in already" == beside_lane.early(q) and beside_lane.early(q, {"key": "2"}) == ""
    main_tip.LAST[:] = [main_tip.TipVerdict(main_tip.GREEN, "x", TIP)]
    assert beside_lane.early(q, {"key": "3"}) == ""
    other = {**q.load(), beside_lane.EARLY: {"tip": BELOW, "keys": ["1", "2"]}}
    assert beside_lane.early(queue_of(main, **other), {"key": "3"}) == ""
    assert "a failure of main is recorded" in beside_lane.early(queue_of(main, main_failure={"databaseId": 1}))


def test_the_loop_looks_at_main_while_a_pr_waits_for_a_run_of_it():
    """The push run that lets a PR merge beside the lane was seen only at the next tick, up to five minutes later."""
    row = {"repo": hzlib.CORE, "status": "queued", "pr": "801", "detail": f"not armed: main's CI run {PUSH} on main's tip 9739015a has not completed; arming waits for it (x)"}
    (head,) = settled.waiting([row], None, hzlib.CORE, lambda: "CI OK")
    assert (head.label, head.ref, head.each) == ("main", "main", True) and settled.waiting([{**row, "status": "merged"}], None, hzlib.CORE, lambda: 1 / 0) == []
    look, push, lane = settled.Look(), {"id": 5, "head_sha": TIP, "status": "completed", "conclusion": "success"}, {"id": 4, "head_sha": TIP, "status": "in_progress", "conclusion": None}
    look._runs = lambda *args: ([push, lane], 2)
    assert look.ended([head]) == "CI OK of main is green" and look.ended([head]) == ""
    lane.update(status="completed", conclusion="failure")
    assert look.ended([head]) == "CI OK of main is red (failure)" and look.ended([head]) == ""


# ---- a batch -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("early", "unproven", "formed"), [("", True, True), ("2 have taken it in already", True, False), ("", False, False)])
def test_a_batch_forms_on_a_tip_that_only_waits_for_its_lane(monkeypatch, early, unproven, formed):
    rows = [{"repo": batch_queue.hzlib.CORE, "status": "queued", "key": key} for key in ("1", "2")]
    q = SimpleNamespace(load=dict, main_state=lambda: "red")
    for name, value in (("candidates", lambda q, items: (rows, [])), ("limit", lambda: 5), ("squash_body", lambda: True)):
        monkeypatch.setattr(batch_queue, name, value)
    monkeypatch.setattr(batch_queue.auto_arm, "freeze_without_candidate", lambda repo: "")
    monkeypatch.setattr(batch_queue.auto_arm, "armed_on_github", lambda repo: [])
    monkeypatch.setattr(beside_lane, "early", lambda q, item=None: early)
    monkeypatch.setattr(main_tip, "unproven", lambda: unproven)
    assert batch_queue.blocked(q, rows) == ("" if formed else "main is not green")


def test_the_batchs_own_run_counts_as_the_tested_head(rt, gh, main):  # noqa: F811
    members = [{"key": "790", "pr": "790", "head": "a" * 40, "title": "fix: a"}, {"key": "791", "pr": "791", "head": "b" * 40, "title": "fix: b"}]
    gh.on("pr view 790", {"state": "OPEN", "headRefOid": "a" * 40}).on("pr view 791", {"state": "OPEN", "headRefOid": "b" * 40})
    for member in members:
        queue_one(rt, key=member["key"], pr=member["pr"], guarded_head=member["head"], in_batch="801")
    queue_one(rt, batch_members=members, batch_base=TIP, batch_branch="batch/x", batch_opened=int(at("04:00:00")) + 10**9)
    assert tick(rt).exit_code == 0 and merges(gh) == [ARM]
