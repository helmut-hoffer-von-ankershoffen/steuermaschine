"""`sm ci backfill`: the pure plan (yield, reserve, caps, one throwaway per tip) and the command on a scripted `gh`.

Runner names, repositories and test ids are fictional; no process outside the scripted runner starts."""

import json
from datetime import datetime

import pytest
import test_native_queue_commands as queue_tests

from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import backfill
from steuermaschine_heinzel.native.backfill_lib import plan

gh, nothing_real, rt = queue_tests.gh, queue_tests.nothing_real, queue_tests.rt
NOW = 1_800_000_000.0
MAIN = "a" * 40


def name(minutes_ago: float, slot: int = 1, host: str = "pro") -> str:
    return f"ghr-{host}-{slot}-" + datetime.fromtimestamp(NOW - minutes_ago * 60).strftime("%Y%m%d-%H%M%S")


def idle(n: int, minutes: float = 10) -> tuple[plan.Runner, ...]:
    return tuple(plan.Runner(name(minutes, slot=i), True, False) for i in range(n))


def facts(**kw) -> plan.Facts:
    return plan.Facts(**{"now": NOW, "runners": idle(4), "real_queued": 0, "api_remaining": 4000, **kw})


LANES = backfill.lane_units("main-lane", "main", MAIN, ["cli", "web-1"], 2, "main")
FLAKY = backfill.flaky_units(["tests/x_test.py::test_a@1/3", "tests/y_test.py::test_b"], MAIN, 20, 6.0)


def test_the_runner_name_carries_the_vm_start():
    assert plan.started_at(name(7)) == pytest.approx(NOW - 420)
    assert plan.started_at("someone-else") is None and plan.started_at("ghr-x-1-20261399-000000") is None


def test_idle_vms_beyond_the_reserve_take_units_by_priority_and_one_throwaway_per_tip():
    got = plan.decide(facts(), FLAKY + LANES, plan.Limits())
    # 4 idle, reserve 1 -> 3; all units share main's tip, which has no validation branch yet: only one starts
    assert (got.idle, got.eligible, [u.key for u in got.start]) == (4, 3, ["flaky:tests/x_test.py::test_a"])
    made = frozenset({FLAKY[0].validation_branch()})
    got = plan.decide(facts(made=made), FLAKY + LANES, plan.Limits())
    assert [u.kind for u in got.start] == ["flaky", "flaky", "main-lane"] and not got.hold


def test_a_vm_idle_for_less_than_the_threshold_does_not_count():
    young = (plan.Runner(name(1, slot=8), True, False), plan.Runner(name(1, slot=9), True, False))
    assert plan.eligible(facts(runners=idle(1) + young), plan.Limits()) == (3, 1)  # only the long-idle VM; a young one is the reserve
    assert plan.eligible(facts(runners=idle(2) + young[:1]), plan.Limits()) == (3, 2)
    assert plan.eligible(facts(runners=idle(1)), plan.Limits())[1] == 0  # the reserve keeps the last idle VM


def test_a_waiting_real_job_cancels_queued_backfill_and_frees_vms_newest_first():
    flying = (plan.InFlight(1, "a", "v", "queued", NOW - 60), plan.InFlight(2, "b", "v", "in_progress", NOW - 600),
              plan.InFlight(3, "c", "v", "in_progress", NOW - 60))
    got = plan.decide(facts(runners=(), real_queued=1, in_flight=flying), LANES, plan.Limits())
    assert got.cancel == [1, 3] and not got.start and "yields" in got.hold
    got = plan.decide(facts(runners=idle(1), real_queued=1, in_flight=flying), LANES, plan.Limits())
    assert got.cancel == [1]  # an idle VM takes the real job: nothing running is cancelled
    assert plan.yield_to(facts(in_flight=flying)) == []  # no real job waits: nothing yields


@pytest.mark.parametrize(("kw", "limits", "said"), [
    ({"api_remaining": 900}, plan.Limits(), "below the floor"),
    ({"api_remaining": None}, plan.Limits(), "unknown"),
    ({"load_per_core": 2.0}, plan.Limits(), "load 2.00"),
    ({"units_today": 120}, plan.Limits(), "units today"),
    ({"in_flight": (plan.InFlight(1, "x", "v", "in_progress", NOW),)}, plan.Limits(max_in_flight=1), "in flight"),
    ({"runners": idle(4, minutes=2)}, plan.Limits(), "no VM idle"),
])
def test_caps_hold_every_start(kw, limits, said):
    got = plan.decide(facts(**kw), LANES, limits)
    assert not got.start and said in got.hold


def test_a_unit_waits_its_cooldown_and_never_runs_twice_at_once():
    made = frozenset({LANES[0].validation_branch()})
    flying = (plan.InFlight(1, LANES[0].key, "v", "in_progress", NOW),)
    got = plan.decide(facts(made=made, in_flight=flying, done={LANES[1].key: NOW - 3600}), LANES, plan.Limits())
    assert not got.start and "nothing due" in got.hold


def test_flaky_rounds_come_from_the_fail_rate_capped_and_parametrized_ids_are_skipped():
    units = backfill.flaky_units(["tests/a.py::t@1/3", "tests/b.py::t@1%", "tests/c.py::t[x]", "../x", "tests/d.py::t@nope"], MAIN, 20, 6)
    assert [(u.tests[0], u.repeat) for u in units] == [("tests/a.py::t", 9), ("tests/b.py::t", 20), ("tests/d.py::t", 10)]


def runner(n: str, busy=False):
    return {"name": n, "status": "online", "busy": busy, "labels": [{"name": "self-hosted"}, {"name": "heinzel-mac-ci"}]}


@pytest.fixture
def scripted(rt, gh, monkeypatch):
    monkeypatch.setattr(rt.providers.clock, "now", lambda: NOW, raising=False)
    gh.on("rate_limit", {"resources": {"core": {"remaining": 4000, "limit": 5000}}})
    gh.on("actions/runners", {"runners": [runner(name(10, 1)), runner(name(10, 2)), runner(name(10, 3), busy=True)]})
    gh.on("actions/runs?status=", {"workflow_runs": []})
    gh.on("git/ref/heads/main", {"object": {"sha": MAIN}})
    rt.settings.of("heinzel")["backfill_kinds"] = ["main-lane"]
    monkeypatch.setattr(backfill, "_load_per_core", lambda: 0.1)
    return gh


def test_the_dry_run_prints_the_plan_and_writes_nothing(rt, scripted):
    out = invoke(rt, ["--format", "json", "ci", "backfill"])
    assert out.exit_code == 0, out.stdout + out.stderr
    doc = json.loads(out.stdout)
    assert (doc["applied"], doc["idle"], doc["eligible"], doc["start"]) == (False, 2, 1, [f"main:cli@{MAIN[:12]}"])
    assert scripted.writes() == []


def test_apply_starts_through_ci_one_dispatch_and_reuses_the_validation_branch(rt, scripted, monkeypatch):
    calls = []

    class Done:
        def __init__(self, run, lines):
            self.run, self.lines = run, lines

    def fake_call(cmd, **kw):
        calls.append(kw)
        branch = f"validation/main-{MAIN[:8]}"
        return Done(100 + len(calls), [f"validation branch {branch} @ bbbbbbbb (empty commit on main @ {MAIN[:8]})"] if kw["throwaway"] else [])

    monkeypatch.setattr(backfill, "call", fake_call)
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    monkeypatch.setattr(backfill.driver, "current", lambda: type("F", (), {"drives": True})())
    first = json.loads(invoke(rt, ["--format", "json", "ci", "backfill", "--apply"]).stdout)
    assert [s["run"] for s in first["started"]] == [101]
    assert calls[0] == {"branch": "main", "throwaway": True, "force": True, "suite": "cli"}
    scripted.on("actions/runs/101", {"status": "in_progress"})
    second = json.loads(invoke(rt, ["--format", "json", "ci", "backfill", "--apply"]).stdout)
    assert second["in_flight"] == [101] and [s["run"] for s in second["started"]] == [102]
    assert calls[1] == {"branch": f"validation/main-{MAIN[:8]}", "throwaway": False, "force": False, "suite": "supervised"}


def test_apply_cancels_backfill_while_a_real_job_waits(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"in_flight": [{"run": 7, "key": "k", "branch": "validation/x", "at": NOW - 60}]})
    scripted.on("actions/runs/7", {"status": "queued"})
    scripted.on("actions/runs?status=in_progress", {"workflow_runs": [{"id": 7}, {"id": 9}]})  # 7 is backfill: not real work
    scripted.on("actions/runs/9/jobs", {"jobs": [{"status": "queued", "labels": ["self-hosted", "heinzel-mac-ci"]}]})
    scripted.on("actions/runs/7/cancel", {})
    monkeypatch.setattr(backfill.driver, "current", lambda: type("F", (), {"drives": True})())
    doc = json.loads(invoke(rt, ["--format", "json", "ci", "backfill", "--apply"]).stdout)
    assert (doc["real_queued"], doc["cancel"]) == (1, [7]) and any("/actions/runs/7/cancel" in w for w in scripted.writes())


def test_apply_off_the_driver_does_nothing(rt, scripted, monkeypatch):
    monkeypatch.setattr(backfill.driver, "current", lambda: type("F", (), {"drives": False, "refusal": lambda self, what: f"not the driver: {what}"})())
    doc = json.loads(invoke(rt, ["--format", "json", "ci", "backfill", "--apply"]).stdout)
    assert doc["hold"] == "not the driver: the backfill" and scripted.calls == []


def test_the_cleanup_deletes_only_moved_validation_branches_it_made(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"made": {"validation/main-oldoldol": {"sha8": "cccccccc"},
                                                                    "validation/main-otherone": {"sha8": "dddddddd"}}})
    scripted.on("git/ref/heads/validation/main-oldoldol", {"object": {"sha": "c" * 40}})
    scripted.on("git/ref/heads/validation/main-otherone", {"object": {"sha": "e" * 40}})  # moved by someone else: kept on GitHub
    scripted.on("git/refs/heads/validation/main-oldoldol", "")
    monkeypatch.setattr(backfill, "call", lambda cmd, **kw: type("D", (), {"run": None, "lines": []})())
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    monkeypatch.setattr(backfill.driver, "current", lambda: type("F", (), {"drives": True})())
    doc = json.loads(invoke(rt, ["--format", "json", "ci", "backfill", "--apply"]).stdout)
    assert doc["deleted"] == ["validation/main-oldoldol"]
    assert [w for w in scripted.writes() if "DELETE" in w] == [f"api -X DELETE repos/{queue_tests.CORE}/git/refs/heads/validation/main-oldoldol"]


def test_candidate_units_come_from_prs_queued_for_merge(rt, scripted):
    queue_tests.queue_one(rt)
    scripted.on("pulls/801", {"state": "open", "head": {"ref": "fix/x", "sha": queue_tests.HEAD}})
    rt.settings.of("heinzel")["backfill_kinds"] = ["candidate"]
    doc = json.loads(invoke(rt, ["--format", "json", "ci", "backfill"]).stdout)
    assert doc["start"] == [f"pr:fix/x:cli@{queue_tests.HEAD[:12]}"]


def test_a_finished_run_leaves_flight_and_a_refused_unit_is_tried_again_later(rt, scripted, monkeypatch):
    from steuermaschine.engine import Refuse

    rt.settings.of("heinzel")["backfill_kinds"] = ["flaky"]
    rt.settings.of("heinzel")["backfill_tests"] = ["tests/x_test.py::test_a@5%"]
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"in_flight": [{"run": 5, "key": "old", "branch": "validation/y", "at": NOW - 900}]})
    scripted.on("actions/runs/5", {"status": "completed", "conclusion": "failure"})
    seen = []

    def refuse(cmd, **kw):
        seen.append(kw)
        raise Refuse("refusing: 5 focused runs already in flight")

    monkeypatch.setattr(backfill, "call", refuse)
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    monkeypatch.setattr(backfill.driver, "current", lambda: type("F", (), {"drives": True})())
    doc = json.loads(invoke(rt, ["--format", "json", "ci", "backfill", "--apply"]).stdout)
    assert doc["in_flight"] == [] and doc["started"][0]["refused"].startswith("refusing: 5 focused")
    assert seen == [{"branch": "main", "throwaway": True, "force": True, "test": ["tests/x_test.py::test_a"], "repeat": 20}]
    state = rt.providers.store.load(backfill.KIND, backfill.KEY)
    assert state["results"] == [{"run": 5, "key": "old", "conclusion": "failure"}] and state["done"]["old"] == NOW
    assert state["done"]["flaky:tests/x_test.py::test_a"] == NOW - 6 * 3600 + backfill.RETRY_SECONDS


def test_a_delete_github_refuses_keeps_the_record(rt, scripted, monkeypatch):
    rt.providers.store.save(backfill.KIND, backfill.KEY, {"made": {"validation/main-oldoldol": {"sha8": "cccccccc"}}})
    scripted.on("git/ref/heads/validation/main-oldoldol", {"object": {"sha": "c" * 40}})
    scripted.on("git/refs/heads/validation/main-oldoldol", 422)
    monkeypatch.setattr(backfill, "call", lambda cmd, **kw: type("D", (), {"run": None, "lines": []})())
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    monkeypatch.setattr(backfill.driver, "current", lambda: type("F", (), {"drives": True})())
    doc = json.loads(invoke(rt, ["--format", "json", "ci", "backfill", "--apply"]).stdout)
    assert doc["deleted"] == [] and any(line.startswith("not deleted validation/main-oldoldol") for line in doc["lines"])
    assert "validation/main-oldoldol" in rt.providers.store.load(backfill.KIND, backfill.KEY)["made"]


def test_the_load_per_core_is_read_from_this_host():
    assert backfill._load_per_core() >= 0.0


def test_a_missing_command_or_a_refused_queue_read_gives_no_candidates(monkeypatch):
    from steuermaschine.engine import Refuse
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine.testing import fake_providers

    with using(NativeRuntime(fake_providers(), {}, None)):
        with pytest.raises(Refuse, match="sm queue list is not loaded"):
            backfill._registry("queue list")
        assert backfill._queued_prs(None) == []  # type: ignore[arg-type]
    entries = [type("E", (), {"status": "merged", "pr": "1"})(), type("E", (), {"status": "queued", "pr": "x"})()]
    monkeypatch.setattr(backfill, "_registry", lambda path: path)
    monkeypatch.setattr(backfill, "call", lambda cmd, **kw: type("L", (), {"entries": entries})())
    assert backfill._queued_prs(None) == []  # type: ignore[arg-type]


def test_no_load_reading_counts_as_no_load(monkeypatch):
    def broken():
        raise OSError("no load average")

    monkeypatch.setattr(backfill.os, "getloadavg", broken)
    assert backfill._load_per_core() == 0.0
