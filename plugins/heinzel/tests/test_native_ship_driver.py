"""`sm ship`: the derived inputs of `head admit`, the hand-over to the pipeline, and `--wait`. Fake providers only."""

from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_pipeline_head_admit import HEAD, native, runtime

from steuermaschine.engine import Options, Refuse, Report, Wait
from steuermaschine.github.testing import FakeGh
from steuermaschine.helpdoc import disorder, missing
from steuermaschine_heinzel.native import ship_driver
from steuermaschine_heinzel.native.queue import QueueEntry, QueueList
from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.ship_lib import early
from steuermaschine_heinzel.pipelines import common


@pytest.fixture(autouse=True)
def clean_overrides():
    common.OVERRIDE.clear()
    yield
    common.OVERRIDE.clear()


def entries(*rows: tuple[int, str, str]) -> Any:
    return lambda **_kw: QueueList(entries=[QueueEntry(key=str(n), repo="core", pr=str(n), status=s, detail=d) for n, s, d in rows])


class FakeEngine:
    def __init__(self, report: Report | None = None):
        self.calls: list[tuple[Any, str, Options]] = []
        self.report = report or Report("t", "head.admit", HEAD, "x", "finished", "done")

    def advance(self, pl: Any, arg: str, opts: Options) -> Report:
        self.calls.append((pl, arg, opts))
        return self.report


def worktree(tmp_path: Path) -> str:
    (tmp_path / "wt").mkdir(exist_ok=True)
    return str(tmp_path / "wt")


# ----------------------------------------------------------------------------- derivation
# ----------------------------------------------------------------------------- the hand-over
def drive(tmp_path, monkeypatch, set_=None, fake=None, **options):
    rt = runtime(tmp_path)
    fake = fake or FakeEngine()
    monkeypatch.setattr(ship_driver, "engine", lambda: fake)
    with native(rt):
        return fake, ship_driver.ship(options.pop("target", None) or worktree(tmp_path), live=options.pop("live", False), approved="", author="", set_=set_,
                                      wait=options.pop("wait", None), no_queue=options.pop("no_queue", False), hold=options.pop("hold", False),
                                      authorize_guard=options.pop("authorize_guard", None), suite=options.pop("suite", ""),
                                      suite_reason=options.pop("suite_reason", ""), fixes_main=options.pop("fixes_main", False), plan_only=options.pop("plan_only", False))


def test_the_driver_hands_the_given_inputs_to_the_pipeline_unchanged(tmp_path, monkeypatch):
    fake, result = drive(tmp_path, monkeypatch, set_=["bead=abc", "title=fix: x"], live=True)
    (pl, arg, opts), = fake.calls
    assert pl.id == "head.admit" and arg == worktree(tmp_path) and opts.live
    assert opts.inputs == {"bead": "abc", "title": "fix: x", "no_queue": "", "suite_ci": "", "suite_local": "", "authorize_guard": "", "fixes_main": ""} and result.exit_code == 0 and not result.merged


def test_authorize_guard_is_handed_to_the_pipeline_for_this_run_only(tmp_path, monkeypatch):
    fake, _ = drive(tmp_path, monkeypatch, set_=["bead=abc", "title=fix: x"], live=True, authorize_guard=" weakened check triaged ")
    (_, _, opts), = fake.calls
    assert opts.inputs["authorize_guard"] == "weakened check triaged"


GREEN = {"status": "completed", "conclusion": "success", "headSha": "a" * 40, "displayTitle": "CI", "event": "push"}


@pytest.mark.parametrize(("recorded", "rows", "red", "said"), [
    ({}, [GREEN | {"databaseId": 2}], False,
     "main is not red: no failure is recorded, and the newest push run and the newest Mac lane that ended were green"),
    ({"main_failure": {"databaseId": 7, "headSha": "b" * 40}}, None, True, "main is red: run 7 at bbbbbbbb failed"),  # GitHub is not even asked
    ({"sonar_main": {"alarm": True, "sha": "b" * 40, "run": 9}}, None, True, "main is red: the Sonar ratings of main"),
    ({"main_failure": {}}, [GREEN | {"databaseId": 3, "conclusion": "failure"}, GREEN | {"databaseId": 2}], True, "main is red: run 3 at aaaaaaaa failure"),
    ({}, [GREEN | {"databaseId": 3, "status": "in_progress", "conclusion": ""}, GREEN | {"databaseId": 2}], False,
     "main is not red: no failure is recorded, and the newest push run and the newest Mac lane that ended were green; still going: run 3 at aaaaaaaa"),
    ({}, [GREEN | {"databaseId": 3, "status": "queued", "conclusion": ""}, GREEN | {"databaseId": 2, "conclusion": "cancelled"}], False,
     "main is not red: no failure is recorded, and none of its newest runs has ended with a result; still going: run 3 at aaaaaaaa"),
    ({}, [], True, "GitHub does not say whether main is red")])
def test_only_a_red_main_has_a_repair_and_no_answer_is_no_refusal(tmp_path, monkeypatch, recorded, rows, red, said):
    from steuermaschine_heinzel.native import queue
    from steuermaschine_heinzel.native.queue_lib import core_facts, sonar_main

    data = {sonar_main.STATE if key == "sonar_main" else key: value for key, value in recorded.items()}
    monkeypatch.setattr(queue, "_queue", lambda: SimpleNamespace(load=lambda: data))
    monkeypatch.setattr(core_facts, "safe", lambda: SimpleNamespace(workflow_file="x.yml"))
    gh = FakeGh() if rows is None else FakeGh().on("run list", rows)
    rt = runtime(tmp_path, gh)
    with native(rt):
        found, why = ship_driver.red_main(rt)
    assert (found, why.startswith(said)) == (red, True), why
    assert red or why == said
    assert bool(gh.calls) == (rows is not None)


def test_a_policy_that_cannot_be_read_is_no_answer_either(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import queue
    from steuermaschine_heinzel.native.queue_lib import core_facts

    monkeypatch.setattr(queue, "_queue", lambda: SimpleNamespace(load=dict))
    monkeypatch.setattr(core_facts, "safe", lambda: None)
    rt = runtime(tmp_path)
    with native(rt):
        assert ship_driver.red_main(rt)[0] and "cannot be read" in ship_driver.red_main(rt)[1]


def test_without_a_red_main_nothing_is_held_and_nothing_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(ship_driver, "red_main", lambda rt: (False, "main is not red: x"))
    fake = Looking()
    with pytest.raises(Refuse, match="main is not red: x") as no:
        drive(tmp_path, monkeypatch, fake=fake, live=True, fixes_main=True)
    assert not fake.calls and no.value.next_cmd == f"sm ship {worktree(tmp_path)} --live"


@pytest.fixture
def red(monkeypatch):
    monkeypatch.setattr(ship_driver, "red_main", lambda rt: (True, "main is red: x"))


class Looking(FakeEngine):
    """An engine that notes which repair goes first while the pipeline runs."""

    def advance(self, pl: Any, arg: str, opts: Options) -> Report:
        self.first = ship_driver.lock.lock_of().repairing()
        return super().advance(pl, arg, opts)


def test_the_repair_of_main_goes_first_while_it_is_checked_and_pushed_and_not_a_moment_longer(tmp_path, monkeypatch, red):
    waited: list[str] = []
    monkeypatch.setattr(ship_driver, "_pr", lambda store, pl, key: 812)
    monkeypatch.setattr(ship_driver, "wait_for_merge", lambda number, minutes: waited.append(ship_driver.lock.lock_of().repairing()))
    fake, _ = drive(tmp_path, monkeypatch, fake=Looking(), live=True, fixes_main=True, wait=5)
    assert fake.first == str(Path(worktree(tmp_path)).resolve()) and waited == [""] and fake.calls[0][2].inputs["fixes_main"] == "yes"
    fake, _ = drive(tmp_path, monkeypatch, fake=Looking(), live=True)
    assert fake.first == "" and fake.calls[0][2].inputs["fixes_main"] == ""


def test_a_repair_that_stops_gives_the_machine_free(tmp_path, monkeypatch, red):
    class Stops(Looking):
        def advance(self, pl: Any, arg: str, opts: Options) -> Report:
            super().advance(pl, arg, opts)
            raise Refuse("NOT READY", "fix it")

    fake = Stops()
    with pytest.raises(Refuse, match="NOT READY"):
        drive(tmp_path, monkeypatch, fake=fake, fixes_main=True)
    assert fake.first
    with native(runtime(tmp_path)):
        assert ship_driver.lock.lock_of().repairing() == ""


@pytest.mark.parametrize("options", [{"target": "812"}, {"plan_only": True}, {"origin": "sm"}])
def test_fixes_main_is_for_a_worktree_of_core(tmp_path, monkeypatch, options):
    if origin := options.pop("origin", None):
        monkeypatch.setattr(ship_driver, "other_repo", lambda rt, wt: origin)
    with pytest.raises(Refuse, match="--fixes-main ships the repair of Core's main from its worktree") as no:
        drive(tmp_path, monkeypatch, fixes_main=True, **options)
    assert no.value.code == 2


@pytest.mark.parametrize(("options", "set_"), [
    ({"authorize_guard": "  "}, None),
    ({"authorize_guard": "x", "target": "812"}, None),
    ({"authorize_guard": "x", "no_queue": True}, None),
    ({"authorize_guard": "x"}, ["reviewed=review: R"]),
    ({"authorize_guard": "x"}, ["authorize_guard=y"]),
])
def test_authorize_guard_is_refused_where_no_pushed_head_carries_it(tmp_path, monkeypatch, options, set_):
    with pytest.raises(Refuse, match="--authorize-guard needs a written reason") as stop:
        drive(tmp_path, monkeypatch, set_=set_, live=True, **options)
    assert stop.value.code == 2
    if options.get("target") == "812":  # the hint names the command that works for an open PR, never `sm ship N --authorize-guard`
        assert stop.value.next_cmd.startswith('sm queue add 812 --expected-head SHA --authorize-guard "REASON"') and "sm ship" not in stop.value.next_cmd


def test_the_suite_is_left_to_ci_only_with_a_reason_and_for_this_run(tmp_path, monkeypatch):
    fake, _ = drive(tmp_path, monkeypatch, set_=["bead=abc", "title=fix: x"], live=True, suite="ci", suite_reason=" hotfix, users wait ")
    assert fake.calls[0][2].inputs["suite_ci"] == "hotfix, users wait"
    fake, _ = drive(tmp_path, monkeypatch, set_=["bead=abc", "title=fix: x"], live=True, suite="local")
    assert (fake.calls[0][2].inputs["suite_ci"], fake.calls[0][2].inputs["suite_local"]) == ("", "yes")
    fake, _ = drive(tmp_path, monkeypatch, set_=["bead=abc", "title=fix: x"], live=True)
    assert (fake.calls[0][2].inputs["suite_ci"], fake.calls[0][2].inputs["suite_local"]) == ("", "")


@pytest.mark.parametrize("options", [{"suite": "ci"}, {"suite": "ci", "suite_reason": "short"}, {"suite_reason": "a reason alone"}, {"suite": "no", "suite_reason": "long enough"},
                                     {"suite": "ci", "suite_reason": "long enough", "target": "812"}, {"suite": "local", "target": "812"},
                                     {"suite": "local", "suite_reason": "long enough"}])
def test_a_suite_option_that_says_two_things_or_no_reason_is_refused(tmp_path, monkeypatch, options):
    with pytest.raises(Refuse, match="--suite takes `local`") as stop:
        drive(tmp_path, monkeypatch, set_=["title=fix: x"], live=True, **options)
    assert stop.value.code == 2


def test_an_unknown_input_name_is_refused(tmp_path, monkeypatch):
    with pytest.raises(Refuse, match="NAME one of"):
        drive(tmp_path, monkeypatch, set_=["nope=1"])


def test_a_stop_of_the_pipeline_is_returned_as_it_is_and_never_waits(tmp_path, monkeypatch):
    stop = Report("t", "head.admit", HEAD, "x", "review", "protected review", next="sm ship WT", exit_code=0)
    _, result = drive(tmp_path, monkeypatch, fake=FakeEngine(stop), wait=5)
    assert result.status == "review" and result.next == "sm ship WT" and not result.merged


# ----------------------------------------------------------------------------- --wait
def waiting(tmp_path, monkeypatch, view, listing, minutes=10):
    rt = runtime(tmp_path, gh=FakeGh().on("pr view 7", view))
    common.OVERRIDE["queue list"] = listing
    monkeypatch.setattr(ship_driver, "engine", lambda: FakeEngine())
    with native(rt):
        rt.providers.store.save("runs.head.admit", HEAD, {"data": {"pr": 7}, "inputs": {}})
        return rt, ship_driver.ship(worktree(tmp_path), live=True, approved="", author="", set_=None, wait=minutes, no_queue=False)


def test_wait_ends_zero_when_the_pr_merged(tmp_path, monkeypatch):
    _rt, result = waiting(tmp_path, monkeypatch, json.dumps({"state": "MERGED"}), entries((7, "queued", "")))
    assert result.merged and result.pr == 7 and result.exit_code == 0 and "MERGED" in "\n".join(result.render())


def test_wait_polls_the_queue_until_it_merges(tmp_path, monkeypatch):
    seen = iter(["queued", "queued", "merged"])
    rt, result = waiting(tmp_path, monkeypatch, json.dumps({"state": "OPEN"}), lambda **_kw: entries((7, next(seen), ""))())
    assert result.merged and rt.providers.clock.slept == [ship_driver.POLL_SECONDS] * 2


@pytest.mark.parametrize("moves", [False, True])
def test_wait_holds_no_writers_lock_and_ends_early_only_when_another_sm_moved_the_state(tmp_path, monkeypatch, moves):
    import fcntl
    from types import SimpleNamespace

    from steuermaschine import native as native_mod

    live, free = ["/releases/a"], []
    monkeypatch.setattr(native_mod, "_release", lambda: live[-1])
    real = ship_driver.writers_paused

    @contextlib.contextmanager
    def switched():
        with real():
            with lock.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the switch gets in at once
                free.append(True)
            if len(free) == 2:
                live.append("/releases/b")
                if moves:
                    log = outer.project.home / native_mod.STATE_LOG
                    log.write_text("1 /old/queue -> /new/queue\n")
                    os.utime(log, (outer.providers.clock.now(),) * 2)
            yield

    monkeypatch.setattr(ship_driver, "writers_paused", switched)
    outer = SimpleNamespace(project=SimpleNamespace(home=tmp_path / "home-of-sm"), providers=runtime(tmp_path).providers)
    lock = outer.project.home / native_mod.WRITERS_LOCK
    states = iter(["queued"] * 4 + ["merged"])
    with native_mod.writing(outer, SimpleNamespace(path="ship", writes=True)), \
            pytest.raises(Wait, match="another sm is live now") if moves else contextlib.nullcontext():
        _, result = waiting(tmp_path, monkeypatch, json.dumps({"state": "OPEN"}), lambda **_kw: entries((7, next(states), ""))(), minutes=30)
        assert result.merged  # in the version it began with
    assert free == [True] * (2 if moves else 4)


def test_wait_reaches_its_ceiling_with_exit_75(tmp_path, monkeypatch):
    with pytest.raises(Wait, match="not merged after 3 minutes"):
        waiting(tmp_path, monkeypatch, json.dumps({"state": "OPEN"}), entries((7, "queued", "")), minutes=3)


def test_wait_refuses_with_the_reason_for_a_closed_pr(tmp_path, monkeypatch):
    with pytest.raises(Refuse, match="closed without a merge") as caught:
        waiting(tmp_path, monkeypatch, json.dumps({"state": "CLOSED"}), entries((7, "queued", "")))
    assert caught.value.code == 1


@pytest.mark.parametrize("rows,why", [((7, "needs work", "checks red"), "needs work .checks red."), ((8, "queued", ""), "not in the queue any more")])
def test_wait_refuses_when_the_queue_dropped_it(tmp_path, monkeypatch, rows, why):
    with pytest.raises(Refuse, match=why):
        waiting(tmp_path, monkeypatch, json.dumps({"state": "OPEN"}), entries(rows))


def test_an_unreadable_pr_falls_back_to_the_queue(tmp_path, monkeypatch):
    _, result = waiting(tmp_path, monkeypatch, 1, entries((7, "merged", "")))
    assert result.merged


def test_a_repository_is_required_for_the_wait(tmp_path):
    rt = runtime(tmp_path)
    rt.settings["repo"] = ""
    with native(rt), pytest.raises(Refuse, match="no repository"):
        ship_driver.outcome(7)


# ----------------------------------------------------------------------------- before the first check
def flagged_worktree(tmp_path, monkeypatch, problems):
    said: list[str] = []
    rt = runtime(tmp_path, gh=FakeGh().on("rev-parse --abbrev-ref HEAD", "fix/x\n").on("--find-renames origin/main...HEAD", "the branch diff\n"))
    # the guard's own rules have their own tests: here it answers with one finding for the branch's diff
    monkeypatch.setattr(early.diff_guard, "scan", lambda diff: [("ci.yml", 2, "coe", "a weakened line")] if "branch diff" in diff else [])
    rt.say = said.append  # type: ignore[attr-defined]
    monkeypatch.setattr(early.deps, "commit_meta", lambda wt, ref="": (problems, 1))
    return rt, said


def test_a_long_commit_subject_and_a_guard_flag_are_refused_together_before_any_check(tmp_path, monkeypatch):
    rt, _ = flagged_worktree(tmp_path, monkeypatch, ["commit 1 subject: 80 chars > 72"])
    with native(rt), pytest.raises(Refuse, match="stopped before any check") as no:
        early.report(rt, worktree(tmp_path), meta=True, reviewed=False)
    assert "80 chars > 72" in no.value.message and "ci.yml:2  coe" in no.value.message and no.value.code == 2


def test_a_guard_flag_alone_is_said_and_never_authorized(tmp_path, monkeypatch):
    rt, _ = flagged_worktree(tmp_path, monkeypatch, [])
    said: list[str] = []
    monkeypatch.setattr(rt, "say", said.append, raising=False)
    with native(rt):
        early.report(rt, worktree(tmp_path), meta=True, reviewed=False)
    assert "--authorize-guard" in said[-1] and not any("queue add" in " ".join(c) for c in rt.providers.commands.calls)
    said.clear()
    with native(rt):
        early.report(rt, worktree(tmp_path), meta=True, reviewed=True)
    assert said == []


def test_a_preflight_that_cannot_run_yet_is_said_and_left_to_the_push_step(tmp_path, monkeypatch):
    rt, _ = flagged_worktree(tmp_path, monkeypatch, [])
    said: list[str] = []
    monkeypatch.setattr(rt, "say", said.append, raising=False)

    def unreadable(wt, ref=""):
        raise Refuse("terms unreadable")

    monkeypatch.setattr(early.deps, "commit_meta", unreadable)
    with native(rt):
        assert early.meta_problems(rt, worktree(tmp_path)) == []
    assert "not checked yet" in said[0]


# ----------------------------------------------------------------------------- help
def test_the_help_is_in_contract_form():
    text = ship_driver.ship.__sm_native__.help
    assert missing(text) == "" and disorder(text, "sm") == ""
    assert ship_driver.ship.__sm_native__.writes  # R3: no per-command review file any more


def test_wait_with_a_finished_run_and_no_pr_refuses(tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    monkeypatch.setattr(ship_driver, "engine", lambda: FakeEngine())
    with native(rt), pytest.raises(Refuse, match="no PR is recorded"):
        ship_driver.ship(worktree(tmp_path), live=True, approved="", author="", set_=None, wait=5, no_queue=False)


def test_an_unreadable_github_and_no_queue_entry_is_unknown_not_dropped(tmp_path, monkeypatch):
    with pytest.raises(Wait, match=r"unknown|could not be read"):
        waiting(tmp_path, monkeypatch, 1, entries((8, "queued", "")), minutes=2)


def test_wait_ends_with_exit_75_when_a_promote_is_switching(tmp_path, monkeypatch):
    monkeypatch.setattr(ship_driver, "switch_pending", lambda commands, now: 4242)
    with pytest.raises(Wait, match=r"promote \(pid 4242\) is switching"):
        waiting(tmp_path, monkeypatch, json.dumps({"state": "OPEN"}), entries((7, "queued", "")))


def test_the_approved_digest_and_the_author_reach_the_pipeline(tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    fake = FakeEngine()
    monkeypatch.setattr(ship_driver, "engine", lambda: fake)
    with native(rt):
        ship_driver.ship(worktree(tmp_path), live=True, approved="d" * 64, author="builder-1", set_=None, wait=None, no_queue=False)
    assert fake.calls[0][2].approved == "d" * 64 and fake.calls[0][2].author == "builder-1"


@pytest.mark.parametrize(("options", "origin", "why"), [
    ({"target": "812"}, hzlib.SM, "not with a PR number"), ({"wait": 5}, hzlib.SM, "--wait"), ({"no_queue": True}, hzlib.SM, "--no-queue"),
    ({}, None, "a Core worktree"), ({}, hzlib.PLUGINS, "has one: --no-queue opens the PR")])
def test_hold_is_refused_where_nothing_could_hold(tmp_path, monkeypatch, options, origin, why):
    monkeypatch.setattr(ship_driver, "other_repo", lambda rt, worktree: origin)
    with pytest.raises(Refuse, match=re.escape(why)) as stop:
        drive(tmp_path, monkeypatch, live=True, hold=True, **options)
    assert stop.value.code == 2


def test_hold_reaches_the_pr_step_and_the_plan_of_another_repository(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ship_driver, "other_repo", lambda rt, worktree: hzlib.SM)
    monkeypatch.setattr(ship_driver, "open_elsewhere", lambda *a: seen.append(a[-1]) or ship_driver.ShipResult(worktree="w"))
    drive(tmp_path, monkeypatch, live=True, hold=True)
    drive(tmp_path, monkeypatch, live=True)
    assert seen == [True, False]
    assert ship_driver.route.merge_step(hzlib.SM, False, True) == "--hold: the PR stays open until sm queue add sm N --expected-head SHA"


def test_no_queue_asks_the_pipeline_to_stop_before_the_queue_and_reports_the_open_pr(tmp_path, monkeypatch):
    stop = Report("t", "head.admit", HEAD, "x", "refused", "queue refused: PR #812 is open and not queued (--no-queue)", exit_code=0)
    monkeypatch.setattr(ship_driver, "_pr", lambda store, pl, key: 812)
    fake, result = drive(tmp_path, monkeypatch, fake=FakeEngine(stop), live=True, no_queue=True)
    (_, _, opts), = fake.calls
    assert opts.inputs["no_queue"] == "yes"
    assert (result.status, result.pr, result.exit_code, result.next) == ("open", 812, 0, f"sm ship {worktree(tmp_path)} --live")
    fake, again = drive(tmp_path, monkeypatch, fake=FakeEngine(), live=True)  # the next run without the flag queues
    assert fake.calls[0][2].inputs["no_queue"] == "" and again.status == "finished"


@pytest.mark.parametrize("options", [{"target": "812"}, {"wait": 5}])
def test_no_queue_refuses_a_pr_number_and_a_wait(tmp_path, monkeypatch, options):
    with pytest.raises(Refuse, match="--no-queue opens a PR from a worktree") as no:
        drive(tmp_path, monkeypatch, live=True, no_queue=True, **options)
    assert no.value.code == 2


@pytest.mark.parametrize(("changed", "required", "shown"), [(["tests/conftest.py"], False, True), ([], False, False), (["tests/conftest.py"], True, False)])
def test_a_head_that_changes_protected_paths_ends_with_the_authorization_command(tmp_path, monkeypatch, changed, required, shown):
    monkeypatch.setattr(ship_driver, "_pr", lambda store, pl, key: 812)
    monkeypatch.setattr(ship_driver, "protected_changes", lambda ctx: changed)
    monkeypatch.setattr(ship_driver, "repository_review_required", lambda ctx: required)
    _, result = drive(tmp_path, monkeypatch, live=True)
    text = "\n".join(result.render())
    assert ("GUARD" in text) is shown and result.exit_code == 0
    assert ('sm queue add 812 --expected-head ' in text and '--authorize-guard "REASON"' in text and "tests/conftest.py" in text) is shown


@pytest.mark.parametrize(("flag", "row", "words"), [
    (False, {}, f'sm queue add 812 --expected-head {HEAD} --authorize-guard "REASON"'),
    (True, {}, f'sm queue add 812 --fixes-main --expected-head {HEAD} --authorize-guard "REASON"'),
    (False, {"fixes_main": True}, f'sm queue add 812 --fixes-main --expected-head {HEAD} --authorize-guard "REASON"'),  # shipped as the repair before
    (False, {"fixes_main": True, "guarded_head": "9" * 40}, f'sm queue add 812 --expected-head {HEAD} --authorize-guard "REASON"'),  # the queue decides by main
    (True, {"guard_authorization": {"head": "9" * 40}}, f'sm queue add 812 --fixes-main --expected-head {HEAD} --authorize-guard "REASON"'),
    (True, {"guard_authorization": {"head": HEAD}}, "")])  # authorized already: nothing to type
def test_the_guard_line_names_the_whole_command(tmp_path, monkeypatch, red, flag, row, words):
    from steuermaschine_heinzel.native import queue

    rows = [{"key": "812", "guarded_head": HEAD, **row}] if row else []
    monkeypatch.setattr(queue, "_queue", lambda: SimpleNamespace(load=lambda: {"items": rows}))
    monkeypatch.setattr(ship_driver, "_pr", lambda store, pl, key: 812)
    monkeypatch.setattr(ship_driver, "protected_changes", lambda ctx: ["tests/conftest.py"])
    monkeypatch.setattr(ship_driver, "repository_review_required", lambda ctx: False)
    _, result = drive(tmp_path, monkeypatch, live=True, fixes_main=flag)
    said = [line.strip() for line in result.render()]
    assert [line for line in said if line.startswith("sm queue add")] == ([words] if words else [])
    assert any("sm ship WORKTREE --live --fixes-main --authorize-guard" in line for line in said) is ("--fixes-main" in words)
    assert any(line.startswith("GUARD") for line in said) is bool(words)


def test_a_queue_that_cannot_be_read_does_not_end_a_ship_that_is_done(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import queue

    class Unreadable(Exception):
        pass

    def load():
        raise Unreadable("the queue's state cannot be read")

    monkeypatch.setattr(queue, "_queue", lambda: SimpleNamespace(load=load, StateUnreadable=Unreadable))
    monkeypatch.setattr(ship_driver, "_pr", lambda store, pl, key: 812)
    _, result = drive(tmp_path, monkeypatch, live=True)
    assert result.exit_code == 0 and "protected paths: the queue's state cannot be read" in "\n".join(result.render())


def test_unreadable_changed_paths_are_said_not_hidden(tmp_path, monkeypatch):
    def unreadable(ctx):
        raise Refuse("cannot read the changed paths")

    monkeypatch.setattr(ship_driver, "_pr", lambda store, pl, key: 812)
    monkeypatch.setattr(ship_driver, "protected_changes", unreadable)
    _, result = drive(tmp_path, monkeypatch, live=True)
    assert "not checked whether PR #812 changes protected paths" in "\n".join(result.render())
