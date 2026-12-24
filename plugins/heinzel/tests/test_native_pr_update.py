"""`sm pr update N` (L3, 0.9.59): origin/main merged locally with a clean subject and pushed through the hooks, never
GitHub's update-branch, whose merge commit tripped the private-term deny-list on sm #109 and #110."""

import json
from pathlib import Path

import pytest
from test_native_queue_commands import gh, nothing_real, rt  # noqa: F401 - fixtures

from steuermaschine import fetching
from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import pr_update
from steuermaschine_heinzel.native.queue_lib import branch_update

SM = "helmut-hoffer-von-ankershoffen/steuermaschine"
HEAD = "a" * 40
MERGE = "b" * 40
MAIN = "d" * 40
WT = "/work/sm-109"
OPEN = {"state": "OPEN", "headRefName": "fix/x", "headRefOid": HEAD, "isCrossRepository": False}


@pytest.fixture
def git(gh, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pr_update, "check_update", lambda *_: None)
    gh.on("rev-parse --verify FETCH_HEAD^{commit}", MAIN)
    gh.on("remote get-url --all origin", f"git@github.com:{SM}.git")
    gh.on("remote get-url --push --all origin", f"https://github.com/{SM}.git")
    gh.on("/git/ref/heads/main", {"object": {"sha": MAIN}})
    gh.on("pr view 109", OPEN)
    gh.on("rev-parse --abbrev-ref HEAD", "fix/x\n").on("status --porcelain", "").on("fetch --quiet origin main fix/x", "")
    gh.on("rev-parse HEAD", HEAD + "\n", MERGE + "\n")
    gh.on(f"merge-base --is-ancestor {MAIN} HEAD", Result(1, "", ""))
    gh.on(f"merge --no-ff -m chore: merge origin/main {MAIN}", "")
    gh.on(f"push --no-follow-tags origin {MERGE}:refs/heads/fix/x", "")
    return gh


def test_it_merges_origin_main_with_the_clean_subject_and_pushes_through_the_run_lock(rt, git):  # noqa: F811
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0, out
    calls = [" ".join(c) for c in git.calls]
    assert f"git -C {WT} merge --no-ff -m chore: merge origin/main {MAIN}" in calls
    push = next(c for c in git.calls if "push" in c)
    assert push[-6:] == ["-C", WT, "push", "--no-follow-tags", "origin", f"{MERGE}:refs/heads/fix/x"] and "gate" in push and "run" in push
    assert not any(w in push for w in ("--force", "-f", "--no-verify", "--force-with-lease"))
    assert not any("update-branch" in c for c in calls) and any(f"-R {SM}" in c for c in calls)
    assert "chore: merge origin/main" in out.stdout and "pushed" in out.stdout


def test_no_push_stops_after_the_local_commit(rt, git):  # noqa: F811
    out = invoke(rt, ["pr", "update", "109", "--repo", SM, "--worktree", WT, "--no-push"])
    assert out.exit_code == 0 and not any("push" in c for c in git.calls) and "not pushed" in out.stdout


def test_a_branch_that_contains_main_is_left_alone(rt, git):  # noqa: F811
    git.on(f"merge-base --is-ancestor {MAIN} HEAD", "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0 and "nothing to do" in out.stdout
    assert not any("merge" in c and "--no-ff" in c for c in git.calls) and not any("push" in c for c in git.calls)


def test_a_conflict_aborts_the_merge_names_the_files_and_pushes_nothing(rt, git):  # noqa: F811
    git.on(f"merge --no-ff -m chore: merge origin/main {MAIN}", Result(1, "", "CONFLICT"))
    git.on("diff --name-only --diff-filter=U", "src/a.py\n").on("merge --abort", "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "src/a.py" in out.stderr and "nothing was pushed" in out.stderr
    assert any(c[-2:] == ["merge", "--abort"] for c in git.calls) and not any("push" in c for c in git.calls)


@pytest.mark.parametrize(("needle", "answer", "message"), [
    ("rev-parse --abbrev-ref HEAD", "main\n", "not the PR's branch"),
    ("status --porcelain", " M x.py\n", "uncommitted changes"),
    ("pr view 109", {**OPEN, "state": "MERGED"}, "is merged"),
    ("pr view 109", {**OPEN, "isCrossRepository": True}, "fork"),
    ("rev-parse --abbrev-ref HEAD", Result(128, "", "fatal: not a git repository"), "is not a git worktree"),
])
def test_it_refuses_what_it_must_not_touch(rt, git, needle, answer, message):  # noqa: F811
    git.on(needle, answer)
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code in (1, 2) and message in out.stderr, out
    assert not any("push" in c for c in git.calls)


def test_local_commits_the_pr_lacks_are_refused(rt, git):  # noqa: F811
    git.on("rev-parse HEAD", "c" * 40 + "\n").on("merge-base --is-ancestor " + "c" * 40, Result(1, "", ""))
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "has commits the PR head" in out.stderr and not any("push" in c for c in git.calls)


@pytest.mark.parametrize("main_moved", [False, True])
def test_a_run_stopped_before_the_push_is_resumed_and_merges_nothing_twice(rt, git, main_moved):  # noqa: F811
    """0.9.76 (PR 1097, 1090): the command timed out under load after the local merge; the next run refused the local
    commit and the merge had to be pushed by hand."""
    main = "d" * 40
    git.on("rev-parse HEAD", MERGE + "\n").on(f"merge-base --is-ancestor {MERGE} {HEAD}", Result(1, "", ""))
    git.on(f"log --first-parent --format=%P%x09%s {HEAD}..{MERGE}", f"{HEAD} {main}\tchore: merge origin/main\n")
    git.on(f"rev-list --count {HEAD}..{MERGE} ^{MAIN}", "1\n")
    git.on(f"merge-base --is-ancestor {HEAD} {MERGE}", "").on(f"merge-base --is-ancestor {main} {MAIN}", "")
    git.on(f"merge-base --is-ancestor {MAIN} HEAD", Result(1, "", "") if main_moved else "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0, out
    assert any("merge" in c and "--no-ff" in c for c in git.calls) is main_moved  # only a main that moved since is merged again
    assert any(c[-4:] == ["push", "--no-follow-tags", "origin", f"{MERGE}:refs/heads/fix/x"] for c in git.calls) and "pushed" in out.stdout and "resumed" in out.stdout


@pytest.mark.parametrize(("log", "count", "second_on_main"), [
    (f"{HEAD} {'d' * 40}\tfeat: my own work\n", "1\n", True),  # not this command's subject
    (f"{HEAD}\tchore: merge origin/main\n", "1\n", True),  # not a merge
    (f"{HEAD} {'d' * 40}\tchore: merge origin/main\n", "2\n", True),  # a commit of its own came in through the merge
    (f"{HEAD} {'d' * 40}\tchore: merge origin/main\n", "1\n", False),  # merged something that is not on main
])
def test_only_its_own_merge_of_main_is_resumed(rt, git, log, count, second_on_main):  # noqa: F811
    git.on("rev-parse HEAD", MERGE + "\n").on(f"merge-base --is-ancestor {MERGE} {HEAD}", Result(1, "", ""))
    git.on(f"log --first-parent --format=%P%x09%s {HEAD}..{MERGE}", log).on(f"rev-list --count {HEAD}..{MERGE} ^{MAIN}", count)
    git.on(f"merge-base --is-ancestor {'d' * 40} {MAIN}", "" if second_on_main else Result(1, "", ""))
    git.on(f"merge-base --is-ancestor {HEAD} {MERGE}", "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "has commits the PR head" in out.stderr and not any("push" in c for c in git.calls)


def test_an_unknown_repository_word_is_a_usage_error(rt):  # noqa: F811
    assert invoke(rt, ["pr", "update", "109", "--repo", "nope"]).exit_code == 2


CLONE = "/code/steuermaschine"


def test_without_worktree_it_uses_the_worktree_that_has_the_branch(rt, git):  # noqa: F811
    rt.settings.of("heinzel")["brief_code_dir"] = "/code"
    git.on(f"-C {CLONE} worktree list --porcelain", f"worktree {CLONE}\nHEAD {'0' * 40}\nbranch refs/heads/main\n\nworktree /code/sm-x\nHEAD {HEAD}\nbranch refs/heads/fix/x\n")
    out = invoke(rt, ["pr", "update", "109", "--repo", SM])
    assert out.exit_code == 0, out
    assert any(c[:3] == ["git", "-C", "/code/sm-x"] and "merge" in c for c in git.calls)


@pytest.mark.parametrize(("local", "argv"), [
    (Result(1, "", ""), ["worktree", "add", "-b", "fix/x", "/code/steuermaschine-update-109", "origin/fix/x"]),
    (Result(0, "x", ""), ["worktree", "add", "/code/steuermaschine-update-109", "fix/x"]),
])
def test_without_a_worktree_of_the_branch_one_is_added_beside_the_clone(rt, git, local, argv):  # noqa: F811
    rt.settings.of("heinzel")["brief_code_dir"] = "/code"
    git.on(f"-C {CLONE} worktree list --porcelain", f"worktree {CLONE}\nbranch refs/heads/main\n")
    git.on(f"-C {CLONE} fetch --quiet origin fix/x", "").on(f"-C {CLONE} rev-parse --verify --quiet refs/heads/fix/x", local)
    git.on(f"-C {CLONE} worktree add", "")
    assert invoke(rt, ["pr", "update", "109", "--repo", "sm"]).exit_code == 0
    assert ["git", "-C", CLONE, *argv] in git.calls


@pytest.mark.parametrize(("needle", "answer", "message"), [
    (f"-C {CLONE} worktree list --porcelain", Result(1, "", "boom"), "cannot list the worktrees"),
    (f"-C {CLONE} fetch --quiet origin fix/x", Result(1, "", "gone"), "cannot fetch origin/fix/x"),
    (f"-C {CLONE} worktree add", Result(1, "", "exists"), "cannot add a worktree"),
])
def test_worktree_discovery_failures_refuse(rt, git, needle, answer, message):  # noqa: F811
    rt.settings.of("heinzel")["brief_code_dir"] = "/code"
    git.on(f"-C {CLONE} worktree list --porcelain", f"worktree {CLONE}\nbranch refs/heads/main\n")
    git.on(f"-C {CLONE} fetch --quiet origin fix/x", "").on(f"-C {CLONE} rev-parse --verify --quiet refs/heads/fix/x", Result(1, "", ""))
    git.on(f"-C {CLONE} worktree add", "").on(needle, answer)
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm"])
    assert out.exit_code == 1 and message in out.stderr, out


HUNG = Result(124, "", "timed out after 40s: git")


def test_a_fetch_that_hangs_is_asked_again(rt, git, monkeypatch):  # noqa: F811
    monkeypatch.setattr(fetching, "PAUSE", 0)
    git.on("fetch --quiet origin main fix/x", HUNG, HUNG, "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0 and "pushed" in out.stdout and len([c for c in git.calls if "push" in c]) == 1, out


@pytest.mark.parametrize("words", [["--worktree", WT], []], ids=["its worktree", "a new worktree"])
def test_an_update_that_github_never_answered_waits_and_the_queue_knows_that_it_did_not_begin(rt, git, monkeypatch, tmp_path, words):  # noqa: F811
    monkeypatch.setattr(fetching, "PAUSE", 0)
    rt.settings.of("heinzel")["brief_code_dir"] = "/code"
    git.on(f"-C {CLONE} worktree list --porcelain", f"worktree {CLONE}\nbranch refs/heads/main\n").on("fetch --quiet origin", HUNG).on("fetch --quiet origin main fix/x", HUNG)
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", *words])
    assert out.exit_code == 75 and "waiting on GitHub; run the same command again" in out.stderr, out
    assert not [c for c in git.calls if "push" in c or "--no-ff" in c or "add" in c]
    (tmp_path / "log").write_text(out.stderr)
    assert branch_update.not_begun(branch_update.refusal(tmp_path / "log"))
    assert not branch_update.not_begun("the push of bbbbbbbb to origin/fix/x was refused or timed out (exit 124): GitHub did not answer")


def test_the_clone_is_found_under_any_word_of_the_repository(rt, git):  # noqa: F811
    """The live setting names the sm clone `steuermaschine`, not `sm`."""
    rt.settings.of("heinzel")["brief_code_dir"] = "/code"
    rt.settings.of("heinzel")["brief_clones"] = {"core": "heinzel", "steuermaschine": "steuermaschine"}
    git.on(f"-C {CLONE} worktree list --porcelain", "worktree /code/sm-x\nbranch refs/heads/fix/x\n")
    assert invoke(rt, ["pr", "update", "109", "--repo", "sm"]).exit_code == 0


def test_a_repository_without_a_clone_names_the_setting(rt, git):  # noqa: F811
    rt.settings.of("heinzel")["brief_clones"] = {"core": "heinzel"}
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm"])
    assert out.exit_code == 2 and "brief_clones" in out.stderr


@pytest.mark.parametrize(("answer", "message"), [
    (Result(1, "", "gh: Not Found"), "cannot read"),
    ({**OPEN, "headRefOid": "x"}, "cannot be read"),
])
def test_an_unreadable_pr_refuses(rt, git, answer, message):  # noqa: F811
    git.on("pr view 109", answer)
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and message in out.stderr


def test_a_local_branch_behind_the_pr_head_is_fast_forwarded_first(rt, git):  # noqa: F811
    old = "c" * 40
    git.on("rev-parse HEAD", old + "\n", MERGE + "\n").on(f"merge-base --is-ancestor {old} {HEAD}", "").on(f"merge --ff-only --quiet {HEAD}", "")
    assert invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT]).exit_code == 0
    assert ["git", "-C", WT, "merge", "--ff-only", "--quiet", HEAD] in git.calls


def test_a_refused_push_keeps_the_commit_and_says_so(rt, git):  # noqa: F811
    git.on(f"push --no-follow-tags origin {MERGE}:refs/heads/fix/x", Result(1, "", "pre-push: private term"))
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "was refused" in out.stderr and "private term" in out.stderr
    assert "sm pr update 109 again" in out.stderr  # the next run pushes this merge commit


def test_a_merge_a_hook_refuses_without_conflicts_is_aborted(rt, git):  # noqa: F811
    git.on(f"merge --no-ff -m chore: merge origin/main {MAIN}", Result(1, "", "commit-msg: refused"))
    git.on("diff --name-only --diff-filter=U", "").on("merge --abort", "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "a hook refused it?" in out.stderr and "commit-msg: refused" in out.stderr


def test_core_is_the_default_repository(rt, git):  # noqa: F811
    for options in ("--all", "--push --all"):
        git.on(f"remote get-url {options} origin", f"https://github.com/{pr_update.hzlib.CORE}.git")
    git.on("pr view 109", OPEN)
    assert invoke(rt, ["pr", "update", "109", "--worktree", WT]).exit_code == 0
    assert any("-R helmut-hoffer-von-ankershoffen/heinzel" in " ".join(c) and "pr" in c for c in git.calls)


# --- a queued PR is queued again at the pushed head with its flags (owner 2026-12-09) ------------------------------
def queued(rt, **fields):  # noqa: F811
    data = json.loads(rt.state_file.read_text())
    row = {"key": "steuermaschine #109", "repo": SM, "pr": "109", "status": "queued", "detail": "", "after": [], "guarded_head": HEAD,
           "reviewed_head": "", "fixes_main": False, "bead": "", **fields}
    data["items"] = [row]
    rt.state_file.write_text(json.dumps(data))


def rows(rt):  # noqa: F811
    return json.loads(rt.state_file.read_text())["items"]


@pytest.mark.parametrize("made", ["", "a hand-made merge"])
def test_the_queue_entry_moves_to_the_new_head_with_its_flags(rt, git, monkeypatch, made):  # noqa: F811
    queued(rt, bead="abc", guard_authorization={"head": HEAD, "base": "c" * 40, "digest": "d", "reason": "reviewed by hand", "findings": [],
                                                "own_diff": "o"})
    sent = []
    from steuermaschine_heinzel.native import queue as area

    monkeypatch.setattr(area, "_changed", lambda action, argv, prs, after=None: sent.append(argv) or area.QueueChanged(action=action, prs=prs, lines=["queued steuermaschine #109"]))
    module = area._queue
    monkeypatch.setattr(area, "_queue", lambda: _with(module(), guard_findings=lambda r, n: ([], ""), findings_digest=lambda f: "d",
                                                      own_diff_digest=lambda repo, head: "o"))
    asked = []
    monkeypatch.setattr(pr_update.own_diff, "beyond_main", lambda *args: asked.append(args) or made)
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0, out
    assert asked == [(Path(WT), MAIN, HEAD, MERGE)]  # every commit between the two heads, against the main that was merged
    how = ["--by-hand", made] if made else ["--updated-from", HEAD]
    assert sent[-1] == ["add", "--expected-head", MERGE, *how, "--authorize-guard", "reviewed by hand", "--bead", "abc", "sm", "109"]
    assert "queue: queued steuermaschine #109 at bbbbbbbb, kept: --expected-head, --authorize-guard, --bead" in out.stdout


def _with(module, **fields):
    for name, value in fields.items():
        setattr(module, name, value)
    return module


@pytest.mark.parametrize(("entry", "holds", "argv", "why"), [
    ({"fixes_main": True}, True, ["--expected-head", MERGE, "--updated-from", HEAD, "109"], ""),  # the queue takes the marks over itself
    ({"fixes_main": True, "override": {"gate": "main-red", "reason": "unrelated red main"}}, True, ["--expected-head", MERGE, "--updated-from", HEAD, "109"], ""),
    ({"after": ["107"]}, True, ["--expected-head", MERGE, "--updated-from", HEAD, "--after", "107", "109"], ""),
    ({"reviewed_head": HEAD}, True, [], "independent review"),
    ({"mitigation_main": "x"}, True, [], "main-failure lane"),
    ({"guard_authorization": {"reason": "r", "digest": "d"}}, False, [], f"sm queue add 109 --expected-head {MERGE} --authorize-guard"),
    ({"guard_authorization": {"reason": "r", "digest": "d"}, "fixes_main": True}, False, [], f"sm queue add 109 --fixes-main --expected-head {MERGE} --authorize-guard"),
])
def test_what_is_carried_and_what_is_not(entry, holds, argv, why):
    got, said = pr_update.requeue_argv({"after": [], **entry}, "core", 109, MERGE, holds, HEAD)
    assert got == argv and why in said


GIVEN = {"head": HEAD, "base": "c" * 40, "digest": "d", "reason": "reviewed by hand", "findings": [], "own_diff": "o"}


@pytest.mark.parametrize(("during", "sent"), [
    (None, None),  # `sm queue drop`
    ({}, []),  # dropped, and queued again without the authorization
    ({"status": "needs work", "detail": f"head moved from {HEAD[:8]} to {MERGE[:8]}", "guard_authorization": GIVEN}, ["--authorize-guard", "reviewed by hand"]),  # the loop was faster
], ids=["dropped", "taken back", "seen by the loop"])
def test_what_was_taken_back_during_the_push_does_not_come_back(rt, git, monkeypatch, during, sent):  # noqa: F811
    """Review S9: the push can take an hour, and the entry from before it brought a withdrawn authorization back."""
    from steuermaschine_heinzel.native import queue as area

    queued(rt, bead="abc", guard_authorization=GIVEN)
    added = []
    monkeypatch.setattr(area, "_changed", lambda action, argv, prs, after=None: added.append(argv) or area.QueueChanged(action=action, prs=prs, lines=["queued steuermaschine #109"]))
    module = area._queue
    monkeypatch.setattr(area, "_queue", lambda: _with(module(), guard_findings=lambda r, n: ([], ""), findings_digest=lambda f: "d",
                                                      own_diff_digest=lambda repo, head: "o"))
    monkeypatch.setattr(pr_update.own_diff, "beyond_main", lambda *args: "")

    def push(argv):
        if during is None:
            rt.state_file.write_text(json.dumps({**json.loads(rt.state_file.read_text()), "items": []}))
        else:
            queued(rt, **during)
        return ""

    git.on(f"push --no-follow-tags origin {MERGE}:refs/heads/fix/x", push)
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0 and f"pushed {MERGE[:8]}" in out.stdout, out
    if sent is None:
        assert not added and "NOT re-queued: it left the queue during the push" in out.stdout and "to queue it: sm queue add steuermaschine 109\n" in out.stdout
    else:
        assert added == [["add", "--expected-head", MERGE, "--updated-from", HEAD, *sent, "sm", "109"]]


def test_no_requeue_leaves_the_entry_and_an_unqueued_pr_is_not_queued(rt, git, monkeypatch):  # noqa: F811
    from steuermaschine_heinzel.native import queue as area

    monkeypatch.setattr(area, "_changed", lambda *a, **k: pytest.fail("queued"))
    queued(rt)
    assert invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT, "--no-requeue"]).exit_code == 0
    queued(rt, status="needs work", detail="checks x")
    git.on("rev-parse HEAD", HEAD + "\n", MERGE + "\n")
    assert invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT]).exit_code == 0


def test_an_expected_head_that_moved_is_refused_before_any_merge(rt, git):  # noqa: F811
    """Re-review S1: the queue passes its pin; a commit pushed since is never merged over unread."""
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT, "--expected-head", "c" * 40])
    assert out.exit_code == 1 and "not the expected head cccccccc" in out.stderr
    assert not any("merge" in c and "--no-ff" in c for c in git.calls) and not any("push" in c for c in git.calls)
    assert invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT, "--expected-head", HEAD]).exit_code == 0


def test_the_update_shows_hook_stdout_alongside_gits_generic_stderr(rt, git):  # noqa: F811
    git.on(f"push --no-follow-tags origin {MERGE}:refs/heads/fix/x", Result(1, "unit tests...Failed\nFAILED tests/test_unit.py::test_colour\n",
                                                       "sm gate: acquired after 0s\nerror: failed to push some refs"))
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "FAILED tests/test_unit.py::test_colour" in out.stderr


def test_the_pre_push_switch_refusal_stays_a_wait(rt, git):  # noqa: F811
    message = "a promote (pid 23) is switching the live sm: `sm gate run` writes and waits until it is done"
    git.on(f"push --no-follow-tags origin {MERGE}:refs/heads/fix/x", Result(75, "", f"sm: {message}\n  nothing was run; run the same command again in a minute"))
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 75 and f"sm: {message}" in out.stderr


def test_a_hook_that_exited_75_after_admission_remains_a_failed_push(rt, git):  # noqa: F811
    git.on(f"push --no-follow-tags origin {MERGE}:refs/heads/fix/x", Result(75, "check...Failed", "sm gate: acquired after 0s\nsm: a promote is pending"))
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "check...Failed" in out.stderr


@pytest.mark.parametrize(("needle", "answers", "message", "merged"), [
    ("remote get-url --all origin", ["https://private-token@github.com/other/repo.git"], "worktree origin", False),
    ("remote get-url --push --all origin", [f"https://github.com/{SM}.git\nhttps://other.invalid/private-token"], "worktree origin", False),
    ("remote get-url --push --all origin", [f"https://github.com/{SM}.git", "https://other.invalid/private-token"], "worktree origin", True),
    ("rev-parse --verify FETCH_HEAD^{commit}", ["c" * 40], "fetched main", False),
    ("/git/ref/heads/main", [404], "fetched main", False),
])
def test_unverified_origin_or_public_main_is_never_used(rt, git, needle, answers, message, merged):
    git.on(needle, *answers)
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and message in out.stderr
    assert "private-token" not in out.stderr
    assert any("merge" in c and "--no-ff" in c for c in git.calls) is merged
    assert not any("push" in c for c in git.calls)


def test_a_lost_connection_is_named_and_pushed_once_more(rt, git):  # noqa: F811
    git.on("rev-parse HEAD", HEAD + "\n", MERGE + "\n").on("ls-remote --heads origin refs/heads/fix/x", f"{HEAD}\trefs/heads/fix/x\n")
    git.on(f"push --no-follow-tags origin {MERGE}:refs/heads/fix/x", Result(243, "terms...Passed", "Connection to github.com closed by remote host."))
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "connection to GitHub lost during the push" in out.stderr and "sm pr update 109 again" in out.stderr, out
    assert sum("push" in c and "gate" in c for c in git.calls) == 2
