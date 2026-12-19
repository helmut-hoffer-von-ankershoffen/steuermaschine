"""`sm ci backfill`: the pure plan (yield, reserve, caps, one ref per unit) and the command on a scripted `gh`.

Runner names, repositories and test ids are fictional; no process outside the scripted runner starts."""

import json
from datetime import datetime

import pytest
import test_native_queue_commands as queue_tests

from steuermaschine.engine import Refuse
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import backfill
from steuermaschine_heinzel.native.backfill_lib import plan

gh, nothing_real, rt = queue_tests.gh, queue_tests.nothing_real, queue_tests.rt
NOW = 1_800_000_000.0
MAIN = "a" * 40
CORE = queue_tests.CORE
LABELS = frozenset({"self-hosted", "heinzel-mac-ci", "heinzel-mac", "heinzel-mac-release"})


def name(minutes_ago: float, slot: int = 1, host: str = "pro") -> str:
    return f"ghr-{host}-{slot}-" + datetime.fromtimestamp(NOW - minutes_ago * 60).strftime("%Y%m%d-%H%M%S")


def idle(n: int, minutes: float = 10, labels=LABELS) -> tuple[plan.Runner, ...]:
    return tuple(plan.Runner(name(minutes, slot=i), True, False, labels) for i in range(n))


def facts(**kw) -> plan.Facts:
    return plan.Facts(**{"now": NOW, "runners": idle(5), "real_jobs": (), "api_remaining": 4000, **kw})


LANES = backfill.lane_units("main-lane", "main", MAIN, ["cli", "web-1"], 2, "main")
FLAKY = backfill.flaky_units(["tests/x_test.py::test_a@1/3", "tests/y_test.py::test_b"], MAIN, 20, 6.0)


def test_the_runner_name_carries_the_vm_start():
    assert plan.started_at(name(7)) == pytest.approx(NOW - 420)
    assert plan.started_at("someone-else") is None and plan.started_at("ghr-x-1-20261399-000000") is None


def test_every_unit_gets_a_ref_of_its_own_because_core_runs_one_focused_run_per_ref():
    branches = {u.validation_branch() for u in FLAKY + LANES}
    assert len(branches) == 4 and all(b.startswith("validation/backfill-") and b.endswith(f"-{MAIN[:8]}") for b in branches)


def test_idle_vms_beyond_the_reserve_take_units_by_priority_in_parallel():
    got = plan.decide(facts(), FLAKY + LANES, plan.Limits(max_in_flight=3))
    assert (got.idle, got.eligible, [u.kind for u in got.start]) == (5, 3, ["flaky", "flaky", "main-lane"]) and not got.hold


def test_a_vm_idle_for_less_than_the_threshold_does_not_count():
    young = (plan.Runner(name(1, slot=8), True, False, LABELS), plan.Runner(name(1, slot=9), True, False, LABELS))
    assert plan.eligible(facts(runners=idle(1) + young), plan.Limits(reserve=1)) == (3, 1)  # a young VM is the reserve
    assert plan.eligible(facts(runners=idle(1)), plan.Limits(reserve=1))[1] == 0  # the reserve keeps the last idle VM


def test_backfill_runs_without_a_vm_yet_use_up_the_room_so_the_reserve_holds():
    waiting = (plan.InFlight(1, "a", "v1", "queued", NOW), plan.InFlight(2, "b", "v2", "queued", NOW))
    assert plan.eligible(facts(runners=idle(3)), plan.Limits(reserve=1))[1] == 2
    assert plan.eligible(facts(runners=idle(3), in_flight=waiting), plan.Limits(reserve=1))[1] == 0


def test_a_waiting_real_job_cancels_queued_backfill_and_frees_vms_newest_first():
    flying = (plan.InFlight(1, "a", "v", "queued", NOW - 60), plan.InFlight(2, "b", "v", "in_progress", NOW - 600),
              plan.InFlight(3, "c", "v", "in_progress", NOW - 60))
    got = plan.decide(facts(runners=(), real_jobs=(LABELS,), in_flight=flying), LANES, plan.Limits())
    assert got.cancel == [1, 3] and not got.start and "yields" in got.hold
    got = plan.decide(facts(runners=idle(1), real_jobs=(LABELS,), in_flight=flying), LANES, plan.Limits())
    assert got.cancel == [1]  # an idle VM takes the real job: nothing running is cancelled
    assert plan.yield_to(facts(in_flight=flying)) == []  # no real job waits: nothing yields


def test_a_release_that_waits_for_this_host_cancels_every_backfill_run_and_starts_none():
    """heinzel-management-l0mt7: backfill VMs kept the load above the release's start bar until it gave up after 1800 s."""
    flying = (plan.InFlight(1, "a", "v", "queued", NOW - 60), plan.InFlight(2, "b", "v", "in_progress", NOW - 600))
    claim = "an exclusive run (a release or critical-path push) waits for the load to fall"
    got = plan.decide(facts(runners=idle(5), in_flight=flying, exclusive=claim), LANES, plan.Limits(reserve=1))
    assert got.cancel == [1, 2] and not got.start and got.hold == f"{claim}: backfill yields"
    assert f"cancel backfill run 2: {claim}" in got.lines()
    assert plan.decide(facts(runners=idle(5), in_flight=flying), LANES, plan.Limits(reserve=1, max_in_flight=4)).start  # without it: units start


def test_an_idle_vm_without_the_jobs_label_does_not_count_as_free():
    ci_only = idle(1, labels=frozenset({"self-hosted", "heinzel-mac-ci"}))
    running = (plan.InFlight(5, "a", "v", "in_progress", NOW),)
    got = plan.decide(facts(runners=ci_only, real_jobs=(frozenset({"heinzel-mac-release"}),), in_flight=running), LANES, plan.Limits())
    assert got.cancel == [5]


@pytest.mark.parametrize(("kw", "said"), [
    ({"api_remaining": 900}, "below the floor"),
    ({"api_remaining": None}, "unknown"),
    ({"real_jobs": None}, "could not be read"),
    ({"self_hosted": False}, "SELF_HOSTED_MAC is off"),
    ({"load_per_core": None}, "load could not be read"),
    ({"load_per_core": 2.0}, "load 2.00"),
    ({"units_today": 120}, "units today"),
    ({"in_flight": (plan.InFlight(1, "x", "v", "in_progress", NOW), plan.InFlight(2, "y", "w", "in_progress", NOW))}, "in flight"),
    ({"runners": idle(4, minutes=2)}, "no VM idle"),
])
def test_caps_hold_every_start(kw, said):
    got = plan.decide(facts(**kw), LANES, plan.Limits())
    assert not got.start and said in got.hold


def test_a_unit_waits_its_cooldown_and_never_runs_twice_at_once():
    flying = (plan.InFlight(1, LANES[0].key, "v", "in_progress", NOW),)
    got = plan.decide(facts(in_flight=flying, done={LANES[1].key: NOW - 3600}), LANES, plan.Limits(max_in_flight=3))
    assert not got.start and "nothing due" in got.hold


def test_flaky_rounds_come_from_the_fail_rate_capped_and_parametrized_ids_are_skipped():
    units = backfill.flaky_units(["tests/a.py::t@1/3", "tests/b.py::t@1%", "tests/c.py::t[x]", "../x", "tests/d.py::t@nope"], MAIN, 20, 6)
    assert [(u.tests[0], u.repeat) for u in units] == [("tests/a.py::t", 9), ("tests/b.py::t", 20), ("tests/d.py::t", 10)]


# ----------------------------------------------------------------------------- the command on a scripted gh
def runner(n: str, busy=False):
    return {"name": n, "status": "online", "busy": busy, "labels": [{"name": label} for label in sorted(LABELS)]}


def drives(monkeypatch, yes=True):
    monkeypatch.setattr(backfill.driver, "current", lambda: type("F", (), {"drives": yes, "refusal": lambda self, what: f"not the driver: {what}"})())


def script(rt, gh, monkeypatch):
    monkeypatch.setattr(rt.providers.clock, "now", lambda: NOW, raising=False)
    gh.on("rate_limit", {"resources": {"core": {"remaining": 4000, "limit": 5000}}})
    gh.on("actions/runners", {"runners": [runner(name(10, 1)), runner(name(10, 2)), runner(name(10, 3)), runner(name(10, 4), busy=True)]})
    gh.on("actions/runs?status=", {"workflow_runs": []})
    gh.on("git/ref/heads/main", {"object": {"sha": MAIN}})
    gh.on("actions/variables/SELF_HOSTED_MAC", {"value": "on"})
    gh.on("api user", {"login": "someone", "id": 42})
    gh.on(f"git/commits/{MAIN}", {"tree": {"sha": "t" * 40}})
    gh.on("-X POST repos/" + CORE + "/git/commits", lambda argv: json.dumps({"sha": "b" * 40, "tree": {"sha": "t" * 40}}))
    gh.on("-X POST repos/" + CORE + "/git/refs", {})
    gh.on("actions/runs?branch=", {"workflow_runs": []})
    rt.settings.of("heinzel")["backfill_kinds"] = ["main-lane"]
    rt.settings.of("heinzel")["backfill_reserve"] = 1
    monkeypatch.setattr(backfill, "_load_per_core", lambda: 0.1)
    monkeypatch.setattr(backfill, "_exclusive_claim", lambda: "")  # no release waits on this host's run lock
    return gh


@pytest.fixture
def scripted(rt, gh, monkeypatch):
    script(rt, gh, monkeypatch)
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    drives(monkeypatch)
    return gh


def dispatcher(monkeypatch, *answers):
    calls = []

    def fake(cmd, **kw):
        calls.append(kw)
        answer = answers[min(len(calls), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return type("Done", (), {"run": answer, "lines": []})()

    monkeypatch.setattr(backfill, "call", fake)
    return calls


def apply(rt):
    out = invoke(rt, ["--format", "json", "ci", "backfill", "--apply"])
    assert out.exit_code == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def state(rt):
    return rt.providers.store.load(backfill.KIND, backfill.KEY)


def release_hold():
    root = queue_tests.statedir.root()
    (root / "release-holds").mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "release-holds" / ("b" * 32)).write_text("1.2.3rc1")
    (root / "release.json").write_text(json.dumps({"freeze_token": "b" * 32, "version": "1.2.3rc1"}))


def tracked(rt, gh, **changes):
    branch = "validation/backfill-flaky-0123456789-aaaaaaaa"
    row = {"run": 7, "key": "k", "branch": branch, "at": NOW - 60}
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"in_flight": [row], "made": {branch: {"sha8": "bbbbbbbb", "key": "k"}}})
    run = {"id": 7, "status": "in_progress", "event": "workflow_dispatch", "head_sha": "b" * 40,
           "head_branch": branch, "path": ".github/workflows/focused-job.yml"}
    gh.on("actions/runs/7", {**run, **changes}).on("actions/runs/7/cancel", {})


def test_release_freeze_wakes_the_driver_and_yields_only_tracked_work(rt, scripted):
    rt.settings.of("heinzel")["daemon_loops"] = ["backfill"]
    tracked(rt, scripted)
    before = state(rt)
    assert invoke(rt, ["daemon", "queue"]).exit_code == 0
    assert not any("/cancel" in line for line in scripted.writes())
    release_hold()
    scripted.calls.clear()
    woke = invoke(rt, ["--format", "json", "daemon", "queue"])
    assert woke.exit_code == 0 and json.loads(woke.stdout)["wake"] == "merge freeze started"
    assert [line for line in scripted.writes() if "/actions/" in line] == [f"api -X POST repos/{CORE}/actions/runs/7/cancel"]
    assert state(rt) == before  # the regular tick records the result and cleans up


@pytest.mark.parametrize("changes", [{"head_branch": "release/v1.2.3rc1"}, {"head_sha": MAIN}, {"path": ".github/workflows/ci.yml"},
                                     {"event": "push"}, {"status": "completed"}, {"id": 99}])
def test_release_yield_rechecks_run_identity_and_status_before_cancelling(rt, scripted, changes):
    tracked(rt, scripted, **changes)
    release_hold()
    doc = apply(rt)
    assert doc["cancel"] == doc["start"] == scripted.writes() == []


def test_a_release_freeze_blocks_new_backfill_even_without_queued_jobs(rt, scripted, monkeypatch):
    release_hold()
    calls = dispatcher(monkeypatch, 101)
    doc = apply(rt)
    assert "release freeze" in doc["hold"] and doc["start"] == calls == scripted.writes() == []


def test_release_yield_is_read_only_in_a_dry_run(rt, scripted):
    tracked(rt, scripted)
    release_hold()
    doc = invoke(rt, ["--format", "json", "ci", "backfill"])
    assert json.loads(doc.stdout)["cancel"] == [7] and scripted.writes() == []


@pytest.mark.parametrize("reason", ["disabled", "incident", "busy", "unmatched"])
def test_queue_respects_the_opt_in_lock_and_release_ownership(rt, scripted, reason):
    from contextlib import nullcontext

    tracked(rt, scripted)
    if reason != "disabled":
        rt.settings.of("heinzel")["daemon_loops"] = ["backfill"]
    release_hold()
    if reason == "incident":
        (queue_tests.statedir.root() / "merge-freeze").touch()
    if reason == "unmatched":
        (queue_tests.statedir.root() / "release-holds" / ("b" * 32)).write_text("1.2.3rc2")
    with rt.providers.store.lock(backfill.LOCK) if reason == "busy" else nullcontext():
        assert invoke(rt, ["daemon", "queue"]).exit_code == 0
    assert not any("/cancel" in line for line in scripted.writes())


@pytest.mark.parametrize("scope", ["incident", "uncertain"])
def test_nonrelease_freeze_holds_dispatch_without_cancelling(rt, scripted, monkeypatch, scope):
    tracked(rt, scripted)
    release_hold()
    if scope == "incident":
        (queue_tests.statedir.root() / "merge-freeze").touch()
    else:
        (queue_tests.statedir.root() / "release.json").write_text("{")
    calls = dispatcher(monkeypatch, 101)
    doc = apply(rt)
    assert scope in doc["hold"] and doc["start"] == doc["cancel"] == calls == scripted.writes() == []


def test_a_queue_hold_still_yields_backfill_without_running_the_merge_tick(rt, scripted):
    rt.settings.of("heinzel")["daemon_loops"] = ["backfill"]
    tracked(rt, scripted)
    assert invoke(rt, ["queue", "hold", "--reason", "pause merges"]).exit_code == 0
    release_hold()
    scripted.calls.clear()
    result = invoke(rt, ["--format", "json", "daemon", "queue"])
    assert result.exit_code == 0
    doc = json.loads(result.stdout)
    assert doc["held"] == "pause merges" and not doc["ran"]
    assert scripted.writes() == [f"api -X POST repos/{CORE}/actions/runs/7/cancel"]


def test_freeze_lifted_during_the_run_lookup_stops_the_cancellation(rt, scripted, monkeypatch):
    tracked(rt, scripted)
    answers = iter(["release", "open"])
    monkeypatch.setattr(backfill, "_freeze_scope", lambda: next(answers))
    assert apply(rt)["cancel"] == scripted.writes() == []


@pytest.mark.parametrize("scope", ["release", "incident", "uncertain"])
def test_freeze_during_planning_prevents_dispatch_under_the_lock(rt, scripted, monkeypatch, scope):
    answers = iter(["open", scope])
    monkeypatch.setattr(backfill, "_freeze_scope", lambda: next(answers))
    calls = dispatcher(monkeypatch, 101)
    assert scope in apply(rt)["hold"] and not calls


def test_freeze_while_creating_the_branch_stops_dispatch_and_cleans_up(rt, scripted, monkeypatch):
    rt.settings.of("heinzel")["backfill_max_in_flight"] = 1
    branch = backfill.lane_units("main-lane", "main", MAIN, ["cli"], 2, "main")[0].validation_branch()
    scripted.on(f"git/ref/heads/{branch}", {"object": {"sha": "b" * 40}})
    scripted.on(f"git/refs/heads/{branch}", "")
    answers = iter(["open", "open", "uncertain"])
    monkeypatch.setattr(backfill, "_freeze_scope", lambda: next(answers))
    calls = dispatcher(monkeypatch, 101)
    doc = apply(rt)
    assert doc["started"][0]["refused"] == "uncertain freeze before dispatch"
    assert not calls and doc["deleted"] == [branch] and not state(rt)["made"]


def test_freeze_while_a_busy_pool_is_checked_still_yields_the_running_backfill(rt, scripted, monkeypatch):
    tracked(rt, scripted)
    scripted.on("actions/runners", {"runners": [runner(name(10), busy=True)]})
    answers = iter(["open", "release", "release"])
    monkeypatch.setattr(backfill, "_freeze_scope", lambda: next(answers))
    doc = apply(rt)
    assert doc["start"] == [] and doc["cancel"] == doc["in_flight"] == [7]
    assert scripted.writes() == [f"api -X POST repos/{CORE}/actions/runs/7/cancel"]


def test_the_dry_run_prints_the_plan_and_writes_nothing(rt, scripted):
    out = invoke(rt, ["--format", "json", "ci", "backfill"])
    assert out.exit_code == 0, out.stdout + out.stderr
    doc = json.loads(out.stdout)
    assert (doc["applied"], doc["idle"], doc["eligible"], doc["start"]) == (False, 3, 2, [f"main:cli@{MAIN[:12]}", f"main:supervised@{MAIN[:12]}"])
    assert scripted.writes() == [] and state(rt) is None


def test_apply_makes_one_branch_per_unit_with_a_noreply_author_and_dispatches_on_it(rt, scripted, monkeypatch):
    calls = dispatcher(monkeypatch, 101, 102)
    doc = apply(rt)
    assert [s["run"] for s in doc["started"]] == [101, 102]
    units = backfill.lane_units("main-lane", "main", MAIN, ["cli", "supervised"], 2, "main")
    assert calls == [{"branch": units[0].validation_branch(), "suite": "cli"}, {"branch": units[1].validation_branch(), "suite": "supervised"}]
    commit = next(w for w in scripted.writes() if "/git/commits" in w)
    assert "author[email]=42+someone@users.noreply.github.com" in commit and f"parents[]={MAIN}" in commit and "message=chore: validation only" in commit
    assert [r["run"] for r in state(rt)["in_flight"]] == [101, 102] and set(state(rt)["made"]) == {u.validation_branch() for u in units}


def test_a_refusal_after_the_branch_push_deletes_the_branch_and_retries_later(rt, scripted, monkeypatch):
    rt.settings.of("heinzel")["backfill_max_in_flight"] = 1
    unit = backfill.lane_units("main-lane", "main", MAIN, ["cli"], 2, "main")[0]
    scripted.on(f"git/ref/heads/{unit.validation_branch()}", {"object": {"sha": "b" * 40}})
    scripted.on(f"git/refs/heads/{unit.validation_branch()}", "")
    dispatcher(monkeypatch, Refuse("refusing: 5 focused runs already in flight"))
    doc = apply(rt)
    assert doc["started"][0]["refused"].startswith("refusing: 5 focused") and doc["deleted"] == [unit.validation_branch()]
    kept = state(rt)
    assert kept["made"] == {} and kept["in_flight"] == [] and kept["done"][unit.key] == NOW - 24 * 3600 + backfill.RETRY_SECONDS


def test_an_error_in_a_later_start_keeps_the_earlier_run_in_state(rt, scripted, monkeypatch):
    dispatcher(monkeypatch, 101, RuntimeError("boom"))
    doc = apply(rt)
    assert doc["started"][0]["run"] == 101 and doc["started"][1]["refused"] == "boom"
    assert [r["run"] for r in state(rt)["in_flight"]] == [101]


def test_a_cancelled_or_timed_out_run_is_due_again_and_a_finished_one_is_done(rt, scripted, monkeypatch):
    rows = [{"run": 5, "key": "a", "branch": "validation/x", "at": NOW - 900, "cooldown": 24.0},
            {"run": 6, "key": "b", "branch": "validation/y", "at": NOW - 900, "cooldown": 24.0},
            {"run": 7, "key": "c", "branch": "validation/z", "at": NOW - 900, "cooldown": 24.0}]
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"in_flight": rows})
    scripted.on("actions/runs/5", {"status": "completed", "conclusion": "cancelled"})
    scripted.on("actions/runs/6", {"status": "completed", "conclusion": "timed_out"})
    scripted.on("actions/runs/7", {"status": "completed", "conclusion": "failure"})
    rt.settings.of("heinzel")["backfill_kinds"] = []
    dispatcher(monkeypatch, 101)
    apply(rt)
    done = state(rt)["done"]
    retry = NOW - 24 * 3600 + backfill.RETRY_SECONDS
    assert (done["a"], done["b"], done["c"]) == (retry, retry, NOW)
    assert [r["conclusion"] for r in state(rt)["results"]] == ["cancelled", "timed_out", "failure"]


def test_apply_cancels_backfill_while_a_real_job_waits_and_never_counts_its_own_runs(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"in_flight": [{"run": 7, "key": "k", "branch": "validation/x", "at": NOW - 60}],
                                                          "made": {"validation/x": {"sha8": "bbbbbbbb", "key": "k"}}})
    scripted.on("actions/runs/7", {"status": "queued"})
    scripted.on("actions/runs?status=in_progress", {"workflow_runs": [{"id": 7}, {"id": 9}]})
    scripted.on("actions/runs/9/jobs", {"jobs": [{"status": "queued", "labels": ["self-hosted", "heinzel-mac-ci"]}]})
    scripted.on("actions/runs/7/cancel", {})
    doc = apply(rt)
    assert (doc["real_queued"], doc["cancel"]) == (1, [7]) and any("/actions/runs/7/cancel" in w for w in scripted.writes())


def test_apply_cancels_backfill_and_starts_nothing_while_a_release_waits_for_this_host(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"in_flight": [{"run": 7, "key": "k", "branch": "validation/x", "at": NOW - 60}],
                                                          "made": {"validation/x": {"sha8": "bbbbbbbb", "key": "k"}}})
    scripted.on("actions/runs/7", {"status": "in_progress"})
    scripted.on("actions/runs/7/cancel", {})
    monkeypatch.setattr(backfill, "_exclusive_claim", lambda: "an exclusive run (a release or critical-path push) holds the machine")
    calls = dispatcher(monkeypatch, 101)
    doc = apply(rt)
    assert doc["cancel"] == [7] and doc["start"] == [] and calls == [] and "backfill yields" in doc["hold"]
    assert any("/actions/runs/7/cancel" in w for w in scripted.writes())


def test_the_claim_is_read_from_the_run_lock_and_an_unreadable_lock_claims_nothing(monkeypatch):
    from steuermaschine.commands import gate

    monkeypatch.setattr(gate, "lock_of", lambda: type("L", (), {"exclusive_claim": lambda self: "a release holds it"})())
    assert backfill._exclusive_claim() == "a release holds it"

    def broken():
        raise OSError("no lock directory")

    monkeypatch.setattr(gate, "lock_of", broken)
    assert backfill._exclusive_claim() == ""


@pytest.mark.parametrize("answer", [404, {"workflow_runs": [{"id": n} for n in range(100)]}])
def test_an_unreadable_or_cut_off_run_list_holds(rt, scripted, monkeypatch, answer):
    scripted.on("actions/runs?status=queued", answer)
    calls = dispatcher(monkeypatch, 101)
    doc = apply(rt)
    assert calls == [] and doc["hold"] == "the waiting jobs could not be read"


def test_below_the_floor_with_nothing_in_flight_no_further_read_is_spent(rt, scripted, monkeypatch):
    scripted.on("rate_limit", {"resources": {"core": {"remaining": 100, "limit": 5000}}})
    doc = apply(rt)
    assert "below the floor" in doc["hold"] and [c for c in scripted.lines() if "rate_limit" not in c] == []


def test_self_hosted_off_holds(rt, scripted, monkeypatch):
    scripted.on("actions/variables/SELF_HOSTED_MAC", {"value": "off"})
    calls = dispatcher(monkeypatch, 101)
    assert "SELF_HOSTED_MAC is off" in apply(rt)["hold"] and calls == []


def test_an_orphan_branch_is_adopted_with_its_run_or_deleted(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"made": {"validation/a": {"sha8": "bbbbbbbb", "key": "ka"},
                                                                   "validation/b": {"sha8": "cccccccc", "key": "kb"}}})
    scripted.on("actions/runs?branch=validation%2Fa", {"workflow_runs": [{"id": 31, "status": "in_progress"}]})
    scripted.on("actions/runs/31", {"status": "in_progress"})
    scripted.on("git/ref/heads/validation/b", {"object": {"sha": "c" * 40}})
    scripted.on("git/refs/heads/validation/b", "")
    rt.settings.of("heinzel")["backfill_kinds"] = []
    doc = apply(rt)
    assert doc["in_flight"] == [31] and doc["deleted"] == ["validation/b"]
    assert [r["key"] for r in state(rt)["in_flight"]] == ["ka"] and list(state(rt)["made"]) == ["validation/a"]


def test_a_delete_github_refuses_keeps_the_record(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"made": {"validation/old": {"sha8": "cccccccc"}}})
    scripted.on("git/ref/heads/validation/old", {"object": {"sha": "c" * 40}})
    scripted.on("git/refs/heads/validation/old", 422)
    rt.settings.of("heinzel")["backfill_kinds"] = []
    doc = apply(rt)
    assert doc["deleted"] == [] and any(line.startswith("not deleted validation/old") for line in doc["lines"])
    assert "validation/old" in state(rt)["made"]


def test_a_branch_moved_by_someone_else_is_forgotten_not_deleted(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"made": {"validation/old": {"sha8": "cccccccc"}}})
    scripted.on("git/ref/heads/validation/old", {"object": {"sha": "e" * 40}})
    rt.settings.of("heinzel")["backfill_kinds"] = []
    apply(rt)
    assert state(rt)["made"] == {} and not [w for w in scripted.writes() if "DELETE" in w]


def test_a_second_apply_while_one_holds_the_lock_does_nothing(rt, scripted, monkeypatch):
    with rt.providers.store.lock(backfill.LOCK):
        doc = apply(rt)
    assert doc["hold"] == "another backfill holds its lock" and scripted.calls == []


def test_apply_off_the_driver_does_nothing(rt, scripted, monkeypatch):
    drives(monkeypatch, yes=False)
    doc = apply(rt)
    assert doc["hold"] == "not the driver: the backfill" and scripted.calls == []


def test_candidates_are_core_prs_queued_for_merge_at_their_guarded_head(rt, gh, monkeypatch):
    scripted = script(rt, gh, monkeypatch)  # the real registry: `sm queue list` reads the queue's state file
    head = {"ref": "fix/x", "sha": queue_tests.HEAD, "repo": {"full_name": CORE}}
    queue_tests.queue_one(rt)
    queue_tests.queue_one(rt, key="plugins#802", pr="802", repo="helmut-hoffer-von-ankershoffen/heinzel-plugins")
    scripted.on("pulls/801", {"state": "open", "head": head})
    scripted.on("pulls/802", {"state": "open", "head": {**head, "ref": "other"}})
    rt.settings.of("heinzel")["backfill_kinds"] = ["candidate"]
    doc = json.loads(invoke(rt, ["--format", "json", "ci", "backfill"]).stdout)
    assert doc["start"] == [f"pr:fix/x:cli@{queue_tests.HEAD[:12]}", f"pr:fix/x:supervised@{queue_tests.HEAD[:12]}"]
    assert not any("pulls/802" in line for line in scripted.lines())  # a plugins PR number is never read as a Core PR


@pytest.mark.parametrize("head", [{"ref": "fix/x", "sha": queue_tests.HEAD, "repo": {"full_name": "someone/fork"}},
                                  {"ref": "fix/x", "sha": "f" * 40, "repo": {"full_name": CORE}}])
def test_a_fork_head_or_a_moved_head_is_no_candidate(rt, gh, monkeypatch, head):
    from steuermaschine.native import NativeRuntime, using

    entry = type("E", (), {"status": "queued", "pr": "801", "repo": CORE, "guarded_head": queue_tests.HEAD, "reviewed_head": ""})()
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    monkeypatch.setattr(backfill, "call", lambda cmd, **kw: type("L", (), {"entries": [entry]})())
    gh.on("pulls/801", {"state": "open", "head": head})
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        assert backfill._queued_prs(backfill.Gh(gh, repo=CORE), CORE) == []


def test_a_missing_command_or_a_refused_queue_read_gives_no_candidates(monkeypatch):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine.testing import fake_providers

    with using(NativeRuntime(fake_providers(), {}, None)):
        with pytest.raises(Refuse, match="sm queue list is not loaded"):
            backfill._registry("queue list")
        assert backfill._queued_prs(None, CORE) == []  # type: ignore[arg-type]
    entries = [type("E", (), {"status": "merged", "pr": "1"})(), type("E", (), {"status": "queued", "pr": "x"})()]
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    monkeypatch.setattr(backfill, "call", lambda cmd, **kw: type("L", (), {"entries": entries})())
    assert backfill._queued_prs(None, CORE) == []  # type: ignore[arg-type]


def test_the_load_is_read_from_this_host_and_an_unreadable_one_is_none(monkeypatch):
    assert (backfill._load_per_core() or 0.0) >= 0.0

    def broken():
        raise OSError("no load average")

    monkeypatch.setattr(backfill.os, "getloadavg", broken)
    assert backfill._load_per_core() is None


@pytest.mark.parametrize(("rule", "answer", "said"), [
    ("api user", 401, "cannot read the signed-in GitHub account"),
    (f"git/commits/{MAIN}", 404, f"cannot read commit {MAIN[:8]}"),
    ("-X POST repos/" + CORE + "/git/commits", {"sha": "nope"}, "was not made"),
    ("-X POST repos/" + CORE + "/git/refs", 422, "was not created"),
])
def test_a_failed_branch_step_starts_nothing_and_leaves_no_record(rt, scripted, monkeypatch, rule, answer, said):
    rt.settings.of("heinzel")["backfill_max_in_flight"] = 1
    scripted.on(rule, answer)
    calls = dispatcher(monkeypatch, 101)
    doc = apply(rt)
    assert calls == [] and said in doc["started"][0]["refused"] and state(rt)["made"] == {}


def test_a_dispatch_without_a_run_id_deletes_the_branch(rt, scripted, monkeypatch):
    rt.settings.of("heinzel")["backfill_max_in_flight"] = 1
    rt.settings.of("heinzel")["backfill_kinds"] = ["flaky"]
    rt.settings.of("heinzel")["backfill_tests"] = ["tests/x_test.py::test_a"]
    unit = backfill.flaky_units(["tests/x_test.py::test_a"], MAIN, 20, 6.0)[0]
    scripted.on(f"git/ref/heads/{unit.validation_branch()}", {"object": {"sha": "b" * 40}})
    scripted.on(f"git/refs/heads/{unit.validation_branch()}", "")
    calls = dispatcher(monkeypatch, None)
    doc = apply(rt)
    assert calls == [{"branch": unit.validation_branch(), "test": ["tests/x_test.py::test_a"], "repeat": 10}]
    assert doc["started"][0]["refused"] == "no run id from the dispatch" and doc["deleted"] == [unit.validation_branch()]


def test_a_finished_run_is_journaled_and_its_branch_deleted_and_the_dry_run_only_reads(rt, scripted, monkeypatch):
    rows = [{"run": 5, "key": "a", "branch": "validation/x", "at": NOW - 900, "cooldown": 24.0}]
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"in_flight": rows, "made": {"validation/x": {"sha8": "bbbbbbbb", "key": "a"}}})
    scripted.on("actions/runs/5", {"status": "completed", "conclusion": "success"})
    scripted.on("git/ref/heads/validation/x", {"object": {"sha": "b" * 40}})
    scripted.on("git/refs/heads/validation/x", "")
    dry = json.loads(invoke(rt, ["--format", "json", "ci", "backfill"]).stdout)
    assert dry["in_flight"] == [] and scripted.writes() == [] and state(rt)["in_flight"] == rows
    rt.settings.of("heinzel")["backfill_kinds"] = []
    doc = apply(rt)
    assert doc["deleted"] == ["validation/x"] and state(rt)["done"]["a"] == NOW


def test_without_a_gate_variable_nothing_is_read_for_it(rt, scripted, monkeypatch):
    rt.settings.of("heinzel")["backfill_gate_variable"] = ""
    dispatcher(monkeypatch, 101, 102)
    apply(rt)
    assert not any("actions/variables" in line for line in scripted.lines())


def test_an_unreadable_jobs_list_or_an_orphan_lookup_failure_is_handled(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"made": {"validation/a": {"sha8": "bbbbbbbb", "key": "ka"}}})
    scripted.on("actions/runs?branch=", 502)
    scripted.on("actions/runs?status=queued", {"workflow_runs": [{"id": 9}]})
    scripted.on("actions/runs/9/jobs", 502)
    doc = apply(rt)
    assert doc["hold"] == "the waiting jobs could not be read" and "validation/a" in state(rt)["made"]


def test_slow_e2e_repeats_finish_in_batches_before_cooldown(rt, scripted, monkeypatch):
    test = "tests/e2e/web_test.py::test_mobile"
    rt.settings.of("heinzel").update(backfill_kinds=["flaky"], backfill_tests=[test + "@0.15"])
    unit = backfill.flaky_units([test + "@0.15"], MAIN, 20, 6)[0]
    scripted.on(f"git/ref/heads/{unit.validation_branch()}", {"object": {"sha": "b" * 40}})
    scripted.on(f"git/refs/heads/{unit.validation_branch()}", "")
    calls = dispatcher(monkeypatch, *range(101, 111))
    apply(rt)
    assert calls[0]["repeat"] == 2
    for run in range(101, 111):
        scripted.on(f"actions/runs/{run}", {"status": "completed", "conclusion": "success"})
        monkeypatch.setattr(rt.providers.clock, "now", lambda run=run: NOW + 540 * (run - 100))
        apply(rt)
    assert [c["repeat"] for c in calls] == [2] * 10
    done = state(rt)["done"]
    assert done[unit.key] == NOW + 5400
    # The cooldown is per test so a busy main cannot trigger another complete sample on every push.
    # Only the cost estimate and unfinished progress are specific to the tested commit.
    changed = backfill.flaky_units([test + "@0.15"], "c" * 40, 20, 6)[0]
    due_at = NOW + 5400 + 6 * 3600
    assert not plan.due(changed, facts(now=due_at - 1, done=done))
    assert plan.due(changed, facts(now=due_at, done=done))


def test_fast_batches_grow_but_never_mix_commits_or_exceed_the_remaining_target():
    def unit(sha):
        return backfill.flaky_units(["tests/e2e/a.py::t@1/3"], sha, 20, 6)[0]

    candidate = unit(MAIN)
    data = {"batches": {}, "done": {}}
    for size in (2, 4):
        batch = backfill._batch(candidate, data)
        assert batch["size"] == size
        backfill._finish_batch(data, {"batch": batch, "key": candidate.key, "at": NOW}, "success", NOW + 100)
    assert backfill._batch(candidate, data)["size"] == 3
    changed_target = backfill.flaky_units(["tests/e2e/a.py::t@1/5"], MAIN, 20, 6)[0]
    for changed in (unit("c" * 40), changed_target):
        probe = backfill._batch(changed, data)
        assert (probe["done"], probe["size"]) == (0, 2)


@pytest.mark.parametrize(("conclusion", "done", "size"), [("failure", 0, 1), ("timed_out", 2, 1), ("cancelled", 2, 2)])
def test_interrupted_batches_never_count_and_do_not_erase_the_retry_or_cooldown(conclusion, done, size):
    unit = backfill.flaky_units(["tests/e2e/a.py::t"], MAIN, 20, 6)[0]
    data = {"batches": {unit.key: {"sha": MAIN, "target": 10, "done": 2, "limit": 2}}, "done": {unit.key: NOW}}
    row = {"batch": backfill._batch(unit, data), "key": unit.key, "at": NOW - 910}
    backfill._finish_batch(data, row, conclusion, NOW)
    batch = backfill._batch(unit, data)
    assert (batch["done"], batch["size"]) == (done, size)
    assert data["done"][unit.key] == NOW
