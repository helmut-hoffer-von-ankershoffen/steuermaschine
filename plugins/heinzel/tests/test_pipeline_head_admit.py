"""`sm head admit` step by step: check, the blocking review of protected paths, PR and queue, called with an engine context.

The composed native commands are replaced through `pipelines.common.OVERRIDE` (each has its own tests)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.defaults import Subprocess
from steuermaschine.engine import DIGEST_KIND, Ctx, Refuse, Subject, Wait
from steuermaschine.github.testing import FakeGh
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.testing import fake_providers
from steuermaschine.testing.fakes import FakeVcs
from steuermaschine_heinzel.native import protected
from steuermaschine_heinzel.native.queue import QueueEntry, QueueList
from steuermaschine_heinzel.native.queue_lib import main_plan, queue_daemon
from steuermaschine_heinzel.native.ship import HeadResult
from steuermaschine_heinzel.pipelines import common, head_admit
from steuermaschine_heinzel.plugin import plugin

HEAD = "e9c943810ea75cfad155a431a2f168b2a9559828"
OTHER = "f00d943810ea75cfad155a431a2f168b2a955982"
MAIN = "1947731c" + "0" * 32
BRANCH = "fix/update-all"
PR_VIEW = {"number": 812, "state": "OPEN", "headRefName": BRANCH, "headRefOid": HEAD, "baseRefName": "main", "isCrossRepository": False,
           "headRepositoryOwner": {"login": "o"}, "headRepository": {"name": "core"}}


class BrokenRemote(FakeVcs):
    def remote_head(self, worktree: str, branch: str) -> str | None:
        raise RuntimeError("git ls-remote: could not resolve host")


@pytest.fixture(autouse=True)
def clean_overrides() -> Iterator[None]:
    common.OVERRIDE.clear()
    yield
    common.OVERRIDE.clear()


def runtime(tmp_path: Path, gh: FakeGh | None = None, vcs: FakeVcs | None = None) -> Runtime:
    stack = stack_of(plugin)
    raw = {"heinzel": {"legacy_state_dir": str(tmp_path / "state"), "core_repo_dir": str(tmp_path / "core"), "repo": "o/core"}}
    settings, _ = stack.validate(raw, tmp_path)
    if vcs is None:
        vcs = FakeVcs(head=HEAD, branch=BRANCH, base=MAIN)
        vcs.remote["main"] = MAIN
    project = Project(name="t", plugin="heinzel", root=tmp_path, plugins=["heinzel"], allow_unreviewed=True)
    return Runtime(project, stack, settings, _providers=fake_providers(commands=gh or FakeGh(), vcs=vcs))


def context(rt: Runtime, wt: Path, inputs: dict[str, Any] | None = None, data: dict[str, Any] | None = None) -> Ctx:
    subject = Subject(key=HEAD, label=f"{BRANCH} {HEAD[:9]}", fingerprint={"head": HEAD},
                      facts={"worktree": str(wt), "branch": BRANCH, "head": HEAD, "base": MAIN, "main": MAIN})
    return Ctx(providers=rt.providers, settings={"repo": "o/core"}, subject=subject, inputs=dict(inputs or {}), data=dict(data or {}),
               live=True, author="test", say=lambda _text: None)


def native(rt: Runtime) -> using:
    return using(NativeRuntime(rt.providers, rt.settings, rt.project))




# ----------------------------------------------------------------------------- PR
def test_the_pr_probe_requires_exact_open_identity_and_recorded_guard(tmp_path):
    gh = FakeGh().on("pr view 812", PR_VIEW | {"baseRefName": "release"}, PR_VIEW)
    rt = runtime(tmp_path, gh)
    ctx = context(rt, tmp_path / "wt")
    assert head_admit.pr_probe(ctx) is None and not gh.calls
    head_admit.pr_owned.save_pending(rt.providers.store, "o/core", BRANCH, HEAD, {"number": 812, "guard": "needs_review"})
    assert head_admit.pr_probe(ctx) is None and "pr" not in ctx.data
    assert head_admit.pr_probe(ctx) == "PR #812 is open at this head and its guard ran"
    assert ctx.data == {"pr": 812, "guard": "needs_review"}


def test_pending_readback_resumes_the_validation_and_uses_the_confirmed_pr_number(tmp_path):
    gh = FakeGh().on(f"--head {BRANCH}", [{"number": 700, "headRefOid": OTHER}])
    rt = runtime(tmp_path, gh)
    ctx = context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "fix(web): update all"})
    head_admit.pr_owned.save_pending(rt.providers.store, ctx.settings["repo"], BRANCH, HEAD, {"number": 812})
    assert head_admit.pr_probe(ctx) is None and not gh.calls
    common.OVERRIDE["head pr"] = lambda **kw: HeadResult(action="pr", target=kw["bead"], verdict="done", lines=["812"], exit=0)
    with native(rt):
        assert head_admit.pr(ctx) == "PR #812 open and queued"
    assert ctx.data["pr"] == 812 and not gh.calls


@pytest.mark.parametrize("exit_code, kind, text", [(75, Wait, "sm head pr: main CI is red; wait"), (1, Refuse, "sm head pr refused: hook failed; push refused")])
def test_a_head_pr_that_did_not_open_the_pr_waits_or_refuses(tmp_path, exit_code, kind, text):
    rt = runtime(tmp_path)
    lines = ["main CI is red", "wait"] if exit_code == 75 else ["push refused"]
    common.OVERRIDE["head pr"] = lambda **kw: HeadResult(action="pr", target=kw["bead"], verdict="wait" if exit_code == 75 else "failed", lines=lines,
                                                         errors=[] if exit_code == 75 else ["hook failed"], exit=exit_code)
    ctx = context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "fix(web): update all"})
    with native(rt), pytest.raises(kind, match=text):
        head_admit.pr(ctx)
    assert "pr" not in ctx.data


def test_a_head_pr_that_github_never_answered_waits_for_github(tmp_path):
    rt = runtime(tmp_path)
    said = "head pr: cannot fetch origin/main: GitHub did not answer, asked 3 times (timed out after 120s: git); this run pushed nothing"
    common.OVERRIDE["head pr"] = lambda **kw: HeadResult(action="pr", target=kw["bead"], verdict="wait", errors=[said], exit=75)
    with native(rt), pytest.raises(Wait, match="this run pushed nothing") as wait:
        head_admit.pr(context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "fix(web): update all"}))
    assert wait.value.waiting_on == "GitHub"


def test_head_pr_flagged_by_the_diff_guard_is_open_but_not_queued(tmp_path):
    gh = FakeGh().on(f"--head {BRANCH}", [{"number": 812, "headRefOid": HEAD}])
    rt = runtime(tmp_path, gh)
    seen: dict[str, Any] = {}

    def pr(**kw: Any) -> HeadResult:
        seen.update(kw)
        return HeadResult(action="pr", target=kw["bead"], verdict="needs_review", lines=["flagged", "812"], exit=0)

    common.OVERRIDE["head pr"] = pr
    body = tmp_path / "body.md"
    ctx = context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "fix(web): update all", "body_file": str(body)})
    with native(rt):
        assert head_admit.pr(ctx) == "PR #812 open; the diff guard flagged it"
    assert ctx.data["guard"] == "needs_review" and seen["body_file"] == body and seen["reason"] is None and seen["live"] is True


def test_no_queue_opens_the_pr_and_stops_before_the_queue_with_exit_0(tmp_path):
    gh = FakeGh().on("pr view 812", PR_VIEW)
    rt = runtime(tmp_path, gh)
    seen: dict[str, Any] = {}
    common.OVERRIDE["head pr"] = lambda **kw: seen.update(kw) or HeadResult(action="pr", target=kw["bead"], verdict="done", lines=["PASS 812", "812"])
    common.OVERRIDE["queue add"] = lambda **kw: pytest.fail("--no-queue must not queue")
    ctx = context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "fix(web): update all", "no_queue": "yes"})
    with native(rt):
        assert head_admit.pr(ctx) == "PR #812 open, not queued"
        with pytest.raises(Refuse, match="PR #812 is open and not queued") as stop:
            head_admit.queue(ctx)
    assert seen["no_queue"] is True and stop.value.code == 0 and stop.value.next_cmd == f"sm ship {tmp_path / 'wt'} --live"
    common.OVERRIDE["head pr"] = lambda **kw: HeadResult(action="pr", target=kw["bead"], verdict="needs_review", lines=["NEEDS_REVIEW 812", "812"], exit=2)
    with native(rt):
        assert head_admit.pr(ctx) == "PR #812 open, not queued; the diff guard flagged it"


def test_head_pr_needs_bead_and_title(tmp_path):
    rt = runtime(tmp_path)
    with native(rt), pytest.raises(Refuse, match="the input 'title' is missing"):
        head_admit.pr(context(rt, tmp_path / "wt", {"bead": "hz-412"}))


# ----------------------------------------------------------------------------- queue
def test_the_queue_step_needs_a_pr_and_a_review_of_a_flagged_one(tmp_path):
    rt = runtime(tmp_path, FakeGh().on("pr view 812", PR_VIEW))
    added: list[dict[str, Any]] = []
    common.OVERRIDE["queue add"] = lambda **kw: added.append(kw) or HeadResult(action="add", target="812", verdict="done")
    no_pr = context(rt, tmp_path / "wt")
    assert head_admit.queue_probe(no_pr) is None
    with native(rt), pytest.raises(Refuse, match="no PR is known for this head") as no:
        head_admit.queue(no_pr)
    assert no.value.next_cmd == f"sm head admit {tmp_path / 'wt'}"

    flagged = context(rt, tmp_path / "wt", data={"pr": 812, "guard": "needs_review"})
    with native(rt), pytest.raises(Refuse, match="the diff guard flagged PR #812") as no:
        head_admit.queue(flagged)
    assert no.value.next_cmd == "sm head guard 812" and added == []

    reviewed = context(rt, tmp_path / "wt", {"reviewed": "review: /r/REVIEW.md", "bead": "hz-412"}, {"pr": 812, "guard": "needs_review"})
    with native(rt):
        assert head_admit.queue(reviewed) == f"PR #812 queued at {HEAD[:12]}"
    assert added == [{"pr": ["812"], "bead": "hz-412", "reviewed": "review: /r/REVIEW.md", "reviewed_head": HEAD}]


def test_an_operator_authorization_reaches_head_pr_and_the_queue_step_pinned_to_the_head(tmp_path):
    rt = runtime(tmp_path, FakeGh().on("pr view 812", PR_VIEW))
    seen: dict[str, Any] = {}
    added: list[dict[str, Any]] = []
    common.OVERRIDE["head pr"] = lambda **kw: seen.update(kw) or HeadResult(action="pr", target=kw["bead"], verdict="done", lines=["812"])
    common.OVERRIDE["queue add"] = lambda **kw: added.append(kw) or HeadResult(action="add", target="812", verdict="done")
    ctx = context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "fix(web): update all", "authorize_guard": "weakened check triaged"})
    with native(rt):
        head_admit.pr(ctx)
        ctx.data["guard"] = "needs_review"  # a repository that needs a review: the authorization still pins the head
        assert head_admit.queue(ctx) == f"PR #812 queued at {HEAD[:12]}"
    assert seen["authorize_guard"] == "weakened check triaged"
    assert added == [{"pr": ["812"], "bead": "hz-412", "reviewed": None, "reviewed_head": None, "expected_head": HEAD,
                      "authorize_guard": "weakened check triaged"}]
    reviewed = context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "t", "reviewed": "review: R", "authorize_guard": "x"})
    with native(rt):
        head_admit.pr(reviewed)
    assert seen["authorize_guard"] is None  # a review reason wins; the two never travel together


@pytest.mark.parametrize(("inputs", "pins"), [
    ({}, {}),  # the queue takes the pin of a repair only with an authorization, as in `sm pr update`
    ({"authorize_guard": "weakened check triaged"}, {"expected_head": HEAD, "authorize_guard": "weakened check triaged"}),
    ({"reviewed": "review: R"}, {})])
def test_a_repair_is_queued_as_the_one_that_fixes_main(tmp_path, monkeypatch, inputs, pins):
    monkeypatch.setattr(head_admit, "repository_review_required", lambda ctx: False)  # as in Core: any other head is queued with its pin
    rt = runtime(tmp_path, FakeGh().on("pr view 812", PR_VIEW))
    added: list[dict[str, Any]] = []
    common.OVERRIDE["queue add"] = lambda **kw: added.append(kw) or HeadResult(action="add", target="812", verdict="done")
    ctx = context(rt, tmp_path / "wt", {"bead": "hz-412", "fixes_main": "yes", **inputs}, {"pr": 812, "guard": "done"})
    with native(rt):
        assert head_admit.queue(ctx) == f"PR #812 queued at {HEAD[:12]}"
    reviewed = inputs.get("reviewed")
    assert added == [{"pr": ["812"], "bead": "hz-412", "reviewed": reviewed, "reviewed_head": HEAD if reviewed else None, "fixes_main": True, **pins}]
    said = queue_daemon.expected_head_problem(SimpleNamespace(pr=["812"], fixes_main=True), HEAD, "", None, False, authorized="authorize_guard" in pins)
    assert (said == "") == ("expected_head" in pins)  # the queue's own rule, not a copy of it


@pytest.mark.parametrize(("row", "repair", "adopted"), [
    ({}, "", True), ({}, "yes", False), ({"fixes_main": True}, "yes", True), ({"status": "merging"}, "yes", True)])
def test_a_pr_that_is_queued_already_is_queued_again_as_the_repair(tmp_path, row, repair, adopted):
    """Else a second `sm ship --fixes-main` changed nothing in the queue, and the red main held its own repair."""
    rt = runtime(tmp_path, FakeGh().on("pr view 812", PR_VIEW))
    entry = QueueEntry(**{"key": "812", "repo": "o/core", "pr": "812", "status": "queued", "guarded_head": HEAD, **row})
    common.OVERRIDE["queue list"] = lambda **kw: QueueList(entries=[entry])
    ctx = context(rt, tmp_path / "wt", {"fixes_main": repair}, {"pr": 812, "guard": "done"})
    with native(rt):
        assert bool(head_admit.queue_probe(ctx)) is adopted


@pytest.mark.parametrize(("row", "inputs", "adopted"), [
    ({}, {"authorize_guard": "read"}, False),
    ({"authorized_head": HEAD}, {"authorize_guard": "read"}, True),
    ({"authorized_head": "b" * 40}, {"authorize_guard": "read"}, False),  # given for another head
    ({"authorized_head": HEAD}, {"authorize_guard": "read", "fixes_main": "yes"}, False),
    ({"authorized_head": HEAD, "fixes_main": True}, {"authorize_guard": "read", "fixes_main": "yes"}, True),
    ({"authorized_head": HEAD, "fixes_main": True}, {}, True),
    ({"reviewed_head": HEAD}, {"authorize_guard": "read", "reviewed": "review: R"}, True),  # a review wins, the authorization is not queued
    ({"status": "merging"}, {"authorize_guard": "read"}, True)])
def test_a_pr_that_is_queued_already_is_queued_again_with_its_authorization(tmp_path, row, inputs, adopted):
    """Else a second `sm ship --authorize-guard` said nothing and gave the queue nothing, and the PR stood there."""
    rt = runtime(tmp_path, FakeGh().on("pr view 812", PR_VIEW))
    entry = QueueEntry(**{"key": "812", "repo": "o/core", "pr": "812", "status": "queued", "guarded_head": HEAD, **row})
    common.OVERRIDE["queue list"] = lambda **kw: QueueList(entries=[entry])
    with native(rt):
        assert bool(head_admit.queue_probe(context(rt, tmp_path / "wt", inputs, {"pr": 812, "guard": "done"}))) is adopted


def test_the_queue_probe_adopts_a_pr_already_in_the_queue(tmp_path):
    rt = runtime(tmp_path, FakeGh().on("pr view 812", PR_VIEW))
    entry = QueueEntry(key="812", repo="o/core", pr="812", status="merging", guarded_head=HEAD)
    common.OVERRIDE["queue list"] = lambda **kw: QueueList(entries=[entry])
    with native(rt):
        assert head_admit.queue_probe(context(rt, tmp_path / "wt", data={"pr": 812, "guard": "done"})) == "PR #812 is in the queue (merging)"
        flagged = context(rt, tmp_path / "wt", data={"pr": 812, "guard": "needs_review"})
        assert head_admit.queue_probe(flagged) is None
        entry.reviewed_head = HEAD
        assert head_admit.queue_probe(flagged) == "PR #812 is in the queue (merging)"
        assert head_admit.queue_probe(context(rt, tmp_path / "wt", data={"pr": 812})) is None
        assert head_admit.queue_probe(context(rt, tmp_path / "wt", data={"pr": 900, "guard": "done"})) is None


# ----------------------------------------------------------------------------- identify and check
def test_identify_binds_the_head_alone(tmp_path):
    (tmp_path / "wt").mkdir()
    subject = head_admit.identify(fake_providers(vcs=FakeVcs(head=HEAD, branch=BRANCH, base=MAIN)), {}, str(tmp_path / "wt"))
    assert subject.fingerprint == {"head": HEAD}


def test_check_adopts_a_green_receipt_and_refuses_a_red_run(tmp_path):
    rt = runtime(tmp_path)
    ctx = context(rt, tmp_path / "wt")
    assert head_admit.check_probe(ctx) is None
    common.OVERRIDE["check"] = lambda **kw: HeadResult(action="check", target="wt", verdict="failed", lines=["ruff: E501"], exit=1)
    with native(rt), pytest.raises(Refuse, match="NOT READY: the check failed\nruff: E501"):
        head_admit.check(ctx)
    common.OVERRIDE["check"] = lambda **kw: HeadResult(action="check", target="wt", verdict="ok", exit=0)
    with native(rt):
        assert head_admit.check(ctx) == f"READY at {HEAD[:12]}"


def test_the_check_of_a_ship_has_the_extended_budget_from_the_start(tmp_path):
    """The run of 90 s and then the same again with 600 s cost a loaded machine every check twice."""
    rt = runtime(tmp_path)
    ctx = context(rt, tmp_path / "wt")
    asked = []

    def check(**options):
        asked.append(options.get("extended", False))
        return HeadResult(action="check", target="wt", verdict="ok", exit=0)

    common.OVERRIDE["check"] = check
    with native(rt):
        assert head_admit.check(ctx) == f"READY at {HEAD[:12]}"
    assert asked == [True]

    def busy(**options):
        raise Wait("sm check ran nothing: no free slot", "later")

    common.OVERRIDE["check"] = busy
    with native(rt), pytest.raises(Wait, match="ran nothing"):
        head_admit.check(ctx)


def test_the_live_sm_is_not_switched_under_the_check_of_a_ship(tmp_path):
    import fcntl

    from steuermaschine import native as native_mod

    rt, seen = runtime(tmp_path), []
    ctx = context(rt, tmp_path / "wt")
    project, cmd = SimpleNamespace(project=SimpleNamespace(home=tmp_path / "state")), SimpleNamespace(path="ship", writes=True)

    def check(**options):
        with native_mod.writers_paused(), (tmp_path / "state" / native_mod.SWITCH_LATER_LOCK).open("a") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append(True)
        return HeadResult(action="check", target="wt", verdict="ok", exit=0)

    common.OVERRIDE["check"] = check
    with native(rt), native_mod.writers_lock(project, cmd):
        assert head_admit.check(ctx) == f"READY at {HEAD[:12]}" and seen == [True]


@pytest.mark.parametrize(("said", "named"), [("refusing: ... rerun it once: sm check wt --rerun-flaky \"REASON\"", True), ("assert 1 == 2", False)])
def test_the_last_line_of_a_ship_names_the_way_past_a_failure_of_the_load(tmp_path, said, named):
    rt = runtime(tmp_path)
    ctx = context(rt, tmp_path / "wt")
    common.OVERRIDE["check"] = lambda **options: SimpleNamespace(exit_code=1, render=lambda: ["[FAIL] guards: x", "NOT READY", said])
    with native(rt), pytest.raises(Refuse) as stop:
        head_admit.check(ctx)
    assert ("--rerun-flaky" in stop.value.next_cmd) is named and stop.value.next_cmd.startswith("fix all of it in one commit")


def test_ship_prints_what_a_check_deferred_to_ci(tmp_path):
    from types import SimpleNamespace

    rt = runtime(tmp_path)
    ctx = context(rt, tmp_path / "wt")
    common.OVERRIDE["check"] = lambda **kw: SimpleNamespace(exit_code=0, ci_must_run=["41 selected test files"], render=lambda: [])
    with native(rt):
        assert head_admit.check(ctx) == f"READY at {HEAD[:12]}; deferred to CI: 41 selected test files"
    rt.providers.store.put_receipt("checks", HEAD, {"green": True, "deferred": True, "ci_must_run": ["41 selected test files"]})
    assert head_admit.check_probe(ctx) == f"`sm check` is green for {HEAD[:12]}; deferred to CI: 41 selected test files"


# ----------------------------------------------------------------------------- the full local suite
def test_the_suite_step_stops_the_push_and_a_receipt_of_the_same_tree_answers_it(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import suite as native_suite
    from steuermaschine_heinzel.native.check_lib import suite as evidence

    tree = "7" * 40
    gh = FakeGh().on("rev-parse HEAD^{tree}", tree).on("rev-parse HEAD", HEAD).on("status --porcelain", "")
    rt = runtime(tmp_path, gh)
    ctx = context(rt, tmp_path / "wt")
    assert head_admit.suite_probe(ctx) is None

    def failed(**kw):
        assert kw["suite_"] is True
        raise Refuse("NOT READY: 1 test(s) failed in the full suite and again alone:\n  tests/unit/a_test.py::test_a")

    common.OVERRIDE["check"] = failed
    with native(rt), pytest.raises(Refuse, match=r"tests/unit/a_test\.py::test_a"):
        head_admit.suite(ctx)
    common.OVERRIDE["check"] = lambda **kw: native_suite.SuiteCheck(worktree="wt", tree=tree, passed=9)
    with native(rt):
        assert head_admit.suite(ctx).startswith("9 unit and integration tests passed on tree 777777777777")
    common.OVERRIDE["check"] = lambda **kw: pytest.fail("the suite was left to CI")
    with native(rt):
        assert "left to CI: hotfix, users wait" in head_admit.suite(context(rt, tmp_path / "wt", {"suite_ci": "hotfix, users wait"}))
    assert head_admit.suite_probe(ctx) is None and native_suite.left_to_ci(rt.providers.store, HEAD) == "hotfix, users wait"
    monkeypatch.setattr(native_suite, "full_ci_run", lambda rt, wt: (True, "uv.lock: selects the full set"))
    with native(rt):  # the pull request's own run tests everything: nothing runs here, and that is no exception to record
        assert head_admit.suite(ctx) == "the pull request's own full CI run is the proof (uv.lock: selects the full set)"
        assert native_suite.left_to_ci(rt.providers.store, HEAD) == "hotfix, users wait"
    here = lambda **kw: native_suite.SuiteCheck(worktree="wt", tree=tree, passed=9)  # noqa: E731
    common.OVERRIDE["check"] = here
    with native(rt):  # by choice
        assert head_admit.suite(context(rt, tmp_path / "wt", {"suite_local": "yes"})).startswith("9 unit and integration tests passed")
    rt.providers.store.save(evidence.FAILED, evidence.key(tree, native_suite.SuiteSettings().suite_command), {"failures": [{"test": "tests/unit/a_test.py::test_a"}]})
    with native(rt):  # it was red here: never left to CI in silence
        assert head_admit.suite(ctx).startswith("9 unit and integration tests passed")
    rt.providers.store.delete(evidence.FAILED, evidence.key(tree, native_suite.SuiteSettings().suite_command))
    rt.providers.store.put_receipt(evidence.RECEIPT, evidence.key(tree, native_suite.SuiteSettings().suite_command), {"tree": tree, "head": OTHER, "passed": 9})
    assert "9 unit and integration tests passed" in head_admit.suite_probe(ctx) and "(receipt reused)" in head_admit.suite_probe(ctx)


# ----------------------------------------------------------------------------- the blocking review of protected paths
class DiffCommands(FakeGh):
    """Answers the git calls of the protected review: the changed names, the merge-base and pyproject.toml at each side."""

    def __init__(self, names: list[str], base_toml: str | None = None, head_toml: str | None = None, plan_text: str | None = None):
        super().__init__()
        self.names, self.base_toml, self.head_toml, self.plan_text = names, base_toml, head_toml, plan_text

    def run(self, argv, **kw):
        from types import SimpleNamespace

        if argv[0] != "git":
            return super().run(argv, **kw)
        if "--name-only" in argv:
            return SimpleNamespace(rc=0, out="\0".join(self.names) + "\0", err="")
        if "merge-base" in argv:
            return SimpleNamespace(rc=0, out="b" * 40 + "\n", err="")
        if "rev-parse" in argv:
            return SimpleNamespace(rc=0, out=__import__("hashlib").sha1(argv[-1].encode()).hexdigest() + "\n", err="")
        if "show" in argv and argv[-1].endswith("scripts/focused_plan.py"):
            return SimpleNamespace(rc=0 if self.plan_text is not None else 128, out=self.plan_text or "", err="")
        if "show" in argv:
            text = self.head_toml if argv[-1] == "HEAD:pyproject.toml" else self.base_toml
            return SimpleNamespace(rc=0 if text is not None else 128, out=text or "", err="" if text is not None else "no such path")
        return SimpleNamespace(rc=1, out="", err="unexpected")


@pytest.mark.parametrize("origin,required", [("https://github.com/helmut-hoffer-von-ankershoffen/heinzel.git", False),
                                            ("https://another.host/helmut-hoffer-von-ankershoffen/heinzel.git", True),
                                            ("https://github.com/another/heinzel.git", True)])
def test_head_review_requires_registered_repository_and_matching_origin(tmp_path, origin, required):
    ctx = context(runtime(tmp_path, FakeGh().on("remote get-url origin", origin)), tmp_path / "wt")
    ctx.settings["repo"] = "helmut-hoffer-von-ankershoffen/heinzel"
    assert head_admit.repository_review_required(ctx) is required


@pytest.mark.parametrize("path", [".github/workflows/ci.yml", "scripts/release.sh", "scripts/publish_pypi.py", "scripts/acceptance_run.py",
                                  "quarantine.toml", "conftest.py", "tests/conftest.py", ".coveragerc", "Makefile", "uv.lock", ".pre-commit-config.yaml",
                                  "sonar-project.properties", "scripts/merge_gate.py"])
def test_a_protected_path_stops_for_a_digest_of_exactly_these_paths(tmp_path, path):
    rt = runtime(tmp_path, DiffCommands(["src/a.py", path]))
    ctx = context(rt, tmp_path / "wt")
    with native(rt):
        digest, brief, under = head_admit.protected_review(ctx)
    assert len(digest) == 64 and path in brief and Path(under).read_text().count(path) == 1 and "src/a.py" not in Path(under).read_text()
    assert rt.providers.store.load(DIGEST_KIND, digest)["check"]["head"] == HEAD  # an approval needs the head's green check receipt


@pytest.mark.parametrize("destination", [".github/workflows/new.yml", "docs/workflow.yml"])
def test_protected_rename_local_review_matches_hosted_digest(tmp_path, monkeypatch, destination):
    commands = Subprocess()
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    def git(*args: str) -> str:
        result = commands.run(["git", "-C", str(worktree), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args])
        assert result.rc == 0, result.err
        return result.out.strip()

    git("init", "--quiet")
    git("config", "diff.renames", "true")
    source = ".github/workflows/old.yml"
    (worktree / source).parent.mkdir(parents=True)
    (worktree / source).write_text("name: workflow\n")
    git("add", source)
    git("commit", "-qm", "test: add workflow")
    base = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", base)
    (worktree / destination).parent.mkdir(parents=True, exist_ok=True)
    git("mv", source, destination)
    git("commit", "-qm", "test: rename workflow")
    head = git("rev-parse", "HEAD")
    blob = git("rev-parse", f"HEAD:{destination}")
    assert git("diff", "--name-status", "origin/main...HEAD") == f"R100\t{source}\t{destination}"

    monkeypatch.setattr(main_plan, "_snapshot", lambda pr, checked_head, main, bases=(): 1)
    monkeypatch.setattr(main_plan, "_raw", lambda path, ref: (None, True))
    monkeypatch.setattr(main_plan.hzlib, "ghj", lambda *args, **kwargs: [[
        {"filename": destination, "previous_filename": source, "sha": blob, "status": "renamed"},
    ]])
    hosted = main_plan.protected_blobs("123", head, base)
    expected = {source: "removed"}
    if destination.startswith(".github/"):
        expected[destination] = blob
    assert hosted == expected

    rt = runtime(tmp_path)
    rt.providers.commands = commands
    ctx = context(rt, worktree)
    ctx.subject.key = head
    monkeypatch.setattr(head_admit.statedir, "path", lambda name: tmp_path / name)
    with native(rt):
        digest, _, record = head_admit.protected_review(ctx)
    hosted_digest, hosted_record = protected.record(hosted)
    assert digest == hosted_digest and Path(record).read_text() == hosted_record


def test_an_ordinary_head_has_no_stop_and_other_protected_files_change_the_digest(tmp_path):
    rt = runtime(tmp_path, DiffCommands(["src/a.py", "docs/x.md"]))
    with native(rt):
        assert head_admit.protected_review(context(rt, tmp_path / "wt")) == ("", "", "")
    rt = runtime(tmp_path, DiffCommands(["conftest.py"]))
    with native(rt):
        first = head_admit.protected_review(context(rt, tmp_path / "wt"))[0]
    rt = runtime(tmp_path, DiffCommands(["conftest.py", "Makefile"]))
    with native(rt):
        assert head_admit.protected_review(context(rt, tmp_path / "wt"))[0] != first


CORE_TOML = """[project]
name = "x"
dependencies = ["a"]
[tool.coverage.report]
fail_under = 90
[tool.pytest.ini_options]
addopts = "-q"
"""


@pytest.mark.parametrize(("head_toml", "protected"), [
    (CORE_TOML.replace("fail_under = 90", "fail_under = 50"), True),  # the floor lowered: no word "coverage" in the diff
    (CORE_TOML.replace("[tool.coverage.report]", "[tool.coverage.report]\nomit = [\"src/x.py\"]"), True),
    (CORE_TOML.replace('addopts = "-q"', 'addopts = "-q -k not_slow"'), True),
    (CORE_TOML.replace('["a"]', '["a", "b"]'), False),  # a dependency alone is no weakening
    (CORE_TOML.replace('name = "x"', 'name = "y"'), False),
    ("[tool.coverage.report\nfail_under =", True),  # unparsable at HEAD: fail closed
    (None, True),  # deleted at HEAD
])
def test_pyproject_is_protected_when_its_coverage_or_pytest_tables_change_or_cannot_be_read(tmp_path, head_toml, protected):
    rt = runtime(tmp_path, DiffCommands(["pyproject.toml"], CORE_TOML, head_toml))
    assert head_admit.protected_changes(context(rt, tmp_path / "wt")) == (["pyproject.toml"] if protected else [])


def test_an_unparsable_pyproject_at_main_fails_closed_too(tmp_path):
    rt = runtime(tmp_path, DiffCommands(["pyproject.toml"], "not = [toml", CORE_TOML))
    assert head_admit.protected_changes(context(rt, tmp_path / "wt")) == ["pyproject.toml"]


def test_an_unreadable_diff_refuses_never_passes(tmp_path):
    class Broken(FakeGh):
        def run(self, argv, **kw):
            from types import SimpleNamespace

            return SimpleNamespace(rc=128, out="", err="bad revision") if argv[0] == "git" else super().run(argv, **kw)

    rt = runtime(tmp_path, Broken())
    with pytest.raises(Refuse, match="cannot read the changed paths"):
        head_admit.protected_changes(context(rt, tmp_path / "wt"))


def test_the_pipeline_has_no_admission_steps():
    names = [getattr(s, "name", "") for s in head_admit.pipeline().steps]
    assert names == ["check", "suite", "protected review", "pr", "queue"]


CORE_PLAN = 'PROTECTED_FILES = (\n    "scripts/bootstrap-pyyaml.sh",\n    "src/heinzel/bootstrap_pyyaml.py",\n    "uv.lock",\n)\n'


def test_cores_own_protected_files_are_read_from_main_and_an_unparsable_list_refuses(tmp_path):
    rt = runtime(tmp_path, DiffCommands(["src/heinzel/bootstrap_pyyaml.py", "src/a.py"], plan_text=CORE_PLAN))
    assert head_admit.protected_changes(context(rt, tmp_path / "wt")) == ["src/heinzel/bootstrap_pyyaml.py"]
    rt = runtime(tmp_path, DiffCommands(["src/heinzel/bootstrap_pyyaml.py"]))  # Core has no focused_plan.py any more: nothing extra
    assert head_admit.protected_changes(context(rt, tmp_path / "wt")) == []
    rt = runtime(tmp_path, DiffCommands(["src/a.py"], plan_text="PROTECTED_FILES = tuple(compute())\n"))
    with pytest.raises(Refuse, match="PROTECTED_FILES"):
        head_admit.protected_changes(context(rt, tmp_path / "wt"))


def test_the_review_digest_follows_the_content_of_the_protected_files_not_the_head(tmp_path):
    rt = runtime(tmp_path, DiffCommands(["uv.lock"]))
    with native(rt):
        first = head_admit.protected_review(context(rt, tmp_path / "wt"))[0]
        other = context(rt, tmp_path / "wt")
        other.subject.key = OTHER  # the branch was updated: a new head, the same file content
        assert head_admit.protected_review(other)[0] == first


def test_the_pr_step_needs_the_confirmed_pr_number_and_the_queue_step_exact_evidence(tmp_path):
    rt = runtime(tmp_path, FakeGh().on("pr view 812", {**PR_VIEW, "headRefOid": "f" * 40}))
    common.OVERRIDE["head pr"] = lambda **kw: HeadResult(action="pr", target=kw["bead"], verdict="done", lines=["opened"])
    ctx = context(rt, tmp_path / "wt", {"bead": "hz-412", "title": "fix(web): update all"})
    with native(rt), pytest.raises(Refuse, match="did not report the confirmed PR number"):
        head_admit.pr(ctx)
    moved = context(rt, tmp_path / "wt", data={"pr": 812, "guard": "done"})
    with native(rt), pytest.raises(Refuse, match="missing exact identity or diff guard evidence"):
        head_admit.queue(moved)


def test_a_head_of_a_dropped_release_is_never_shipped(tmp_path, monkeypatch):
    from steuermaschine_heinzel import dropped_release

    monkeypatch.setattr(dropped_release, "dropped_heads", lambda _root: {HEAD: dropped_release.DroppedRelease("0.9.40", 7)})
    (tmp_path / "wt").mkdir()
    with pytest.raises(Refuse, match=r"Dropped release v0\.9\.40"):
        head_admit.identify(fake_providers(vcs=FakeVcs(head=HEAD, branch=BRANCH, base=MAIN)), {}, str(tmp_path / "wt"))


def test_a_failed_check_is_refused_with_every_failure_in_full_and_the_failed_checks_named_first():
    """The refusal was cut at 500 characters: eight passes filled it and the one finding was unreadable."""
    guard = "the hook's early guard failed (exit 2): `uv run --quiet --script scripts/steps.py " + "x" * 600 + "`; log /tmp/sm-check-failure.log"
    lines = ["sm check ec8c9412b (fix/job) vs origin/main 2eb6dc5bd", *[f"  [PASS] check{i}: fine and long enough to fill a line of the report" for i in range(8)],
             f"  [FAIL] tests: {guard}", "  [FAIL] ruff: 1 file", "  [PASS] bound: HEAD is still ec8c9412b, the tree is clean", "NOT READY: 2 failure(s)",
             f"  1. tests: {guard}", "     fix: fix the code, never the test", "  2. ruff: 1 file", "     fix: uv run ruff format", "receipt: none"]
    text = head_admit.not_ready(lines)
    assert text.splitlines()[0] == "NOT READY: tests, ruff failed"  # the phase line of `sm ship`
    assert f"  1. tests: {guard}" in text and "fix: fix the code, never the test" in text and "fix: uv run ruff format" in text
    assert "[PASS]" not in text and "/tmp/sm-check-failure.log" in text
