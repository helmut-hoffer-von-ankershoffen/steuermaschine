"""`sm ship WORKTREE --plan`: the route is printed and checked, and no step runs. A scripted machine answers git."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_native_ship_driver import FakeEngine, clean_overrides, worktree  # noqa: F401  (clean_overrides is an autouse fixture)
from test_native_ship_prepare import OWNER, Git
from test_pipeline_head_admit import HEAD, native, runtime

from steuermaschine.engine import Refuse
from steuermaschine.protocols import Result
from steuermaschine_heinzel.native import ship_driver
from steuermaschine_heinzel.native.ship_lib import early, route


class Planned(Git):
    """`Git` plus what the plan reads: the head, the commits over main, the merge read and no open PR."""

    def __init__(self, conflicting=False, ahead="1", **kwargs):
        super().__init__(**kwargs)
        self.head, self.open_pr, self.conflicting, self.ahead = HEAD, [], conflicting, ahead

    def run(self, argv, cwd=None, timeout=None, env=None):
        line = " ".join(str(a) for a in argv)
        if "rev-list --count" in line:
            return Result(0, self.ahead + "\n", "")
        if "merge-tree" in line:
            return Result(1, "0123\nsrc/a.py\n", "") if self.conflicting else Result(0, "0123\n", "")
        if "--git-common-dir" in line:
            return Result(1, "", "not scripted")
        return super().run(argv, cwd, timeout, env)


@pytest.fixture(autouse=True)
def quiet_readers(monkeypatch):
    """The commit preflight and the guard have their own tests; here they find nothing unless a test says so."""
    monkeypatch.setattr(early, "meta_problems", lambda rt, wt: [])
    monkeypatch.setattr(early, "guard_findings", lambda rt, wt: [])


def plan(tmp_path, git, no_queue=False, **given):
    rt = runtime(tmp_path, gh=git)
    with native(rt):
        return route.plan(rt, worktree(tmp_path), given, configured="o/core", no_queue=no_queue)


def text(lines):
    return "\n".join(lines)


@pytest.mark.parametrize(("repo", "merge", "release"), [
    ("heinzel-plugins", "merge queue: merges on green checks", "whose version the merge raises"),
    ("steuermaschine", "no queue entry", "releases sm"),
    ("heinzel-management", "no queue entry", "none: the merged records"),
    ("heinzel-acme", "merge queue", "none by sm"),
])
def test_the_plan_names_merge_tier_and_release_of_each_repository(tmp_path, repo, merge, release):
    git = Planned(repo=repo)
    out = text(plan(tmp_path, git))
    assert f"{OWNER}/{repo}" in out and merge in out and release in out and "repository's own push checks" in out
    assert not git.ran(" push ") and not git.ran(" merge -m") and not git.ran("pr create")


def test_no_queue_and_a_branch_behind_main_are_said(tmp_path):
    git = Planned(repo="steuermaschine", behind=True)
    out = text(plan(tmp_path, git, no_queue=True))
    assert "behind: origin/main is merged in first" in out and "nothing is queued" in out and not git.merged


@pytest.mark.parametrize(("kwargs", "why"), [
    ({"dirty": " M a.py"}, "uncommitted changes"),
    ({"branch": "main"}, "not a work branch"),
    ({"behind": True, "conflicting": True}, "conflicts in: src/a.py"),
    ({"ahead": "0"}, "no commit over origin/main"),
    ({"log": [("wip", "")]}, "no title"),
])
def test_a_bad_route_is_refused(tmp_path, kwargs, why):
    with pytest.raises(Refuse, match=why):
        plan(tmp_path, Planned(repo="steuermaschine", **kwargs))


def test_a_commit_the_push_step_refuses_stops_the_plan_and_guard_findings_are_listed(tmp_path, monkeypatch):
    monkeypatch.setattr(early, "guard_findings", lambda rt, wt: ["GUARD    a.py:1 weakened"])
    out = text(plan(tmp_path, Planned(repo="steuermaschine")))
    assert "diff guard: FLAG" in out and "GUARD    a.py:1" in out
    assert "passed by the given review" in text(plan(tmp_path, Planned(repo="steuermaschine"), reviewed="review: R"))
    monkeypatch.setattr(early, "meta_problems", lambda rt, wt: ["subject too long"])
    with pytest.raises(Refuse, match="subject too long"):
        plan(tmp_path, Planned(repo="steuermaschine"))


@pytest.mark.parametrize(("changed", "required", "line"), [
    ([], False, "no protected path changed"),
    ([".github/workflows/ci.yml"], True, "STOP for a second agent's verdict on: .github/workflows/ci.yml"),
    ([".github/workflows/ci.yml"], False, "needs an operator authorization (--authorize-guard REASON)"),
])
def test_the_core_plan_names_the_protected_stop(tmp_path, monkeypatch, changed, required, line):
    monkeypatch.setattr(route, "protected_changes", lambda ctx: changed)
    monkeypatch.setattr(route, "repository_review_required", lambda ctx: required)
    monkeypatch.setattr(route.hzlib, "CORE", "o/core")
    out = text(plan(tmp_path, Planned()))
    assert line in out and "one Core PR at a time" in out and "sm release drive X.Y.Z" in out and "sm check: the focused checks" in out


def test_ship_plan_runs_no_step_and_names_the_live_command(tmp_path, monkeypatch):
    engine = FakeEngine()
    monkeypatch.setattr(ship_driver, "engine", lambda: engine)
    monkeypatch.setattr(ship_driver, "identify", lambda *a: SimpleNamespace(key=HEAD))
    monkeypatch.setattr(route, "plan", lambda rt, wt, given, **kw: [f"PLAN     {wt}", str(sorted(given))])
    rt = runtime(tmp_path, gh=Planned())
    with native(rt):
        result = ship_driver.ship(worktree(tmp_path), live=False, approved="", author="", set_=["bead=abc"], wait=None, no_queue=True, plan_only=True)
    assert not engine.calls and result.status == "plan" and result.exit_code == 0
    assert result.lines[-1] == f"NEXT     sm ship {worktree(tmp_path)} --live --no-queue" and "['bead']" in result.lines


@pytest.mark.parametrize(("target", "live", "wait"), [("812", False, None), (None, True, None), (None, False, 5)])
def test_plan_is_refused_with_live_wait_or_a_pr_number(tmp_path, target, live, wait):
    rt = runtime(tmp_path)
    with native(rt), pytest.raises(Refuse, match="--plan reads one worktree"):
        ship_driver.ship(target or worktree(tmp_path), live=live, approved="", author="", set_=None, wait=wait, no_queue=False, plan_only=True)
