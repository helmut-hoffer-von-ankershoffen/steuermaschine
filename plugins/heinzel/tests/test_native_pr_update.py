"""`sm pr update N` (L3, 0.9.59): origin/main merged locally with a clean subject and pushed through the hooks, never
GitHub's update-branch, whose merge commit tripped the private-term deny-list on sm #109 and #110."""

import pytest
from test_native_queue_commands import gh, nothing_real, rt  # noqa: F401 - fixtures

from steuermaschine.protocols import Result
from steuermaschine.testing import invoke

SM = "helmut-hoffer-von-ankershoffen/steuermaschine"
HEAD = "a" * 40
MERGE = "b" * 40
WT = "/work/sm-109"
OPEN = {"state": "OPEN", "headRefName": "fix/x", "headRefOid": HEAD, "isCrossRepository": False}


@pytest.fixture
def git(gh):  # noqa: F811
    gh.on("pr view 109", OPEN)
    gh.on("rev-parse --abbrev-ref HEAD", "fix/x\n").on("status --porcelain", "").on("fetch --quiet origin main fix/x", "")
    gh.on("rev-parse HEAD", HEAD + "\n", MERGE + "\n")
    gh.on("merge-base --is-ancestor origin/main HEAD", Result(1, "", ""))
    gh.on("merge --no-ff -m chore: merge origin/main origin/main", "")
    gh.on("push origin HEAD:refs/heads/fix/x", "")
    return gh


def test_it_merges_origin_main_with_the_clean_subject_and_pushes_through_the_run_lock(rt, git):  # noqa: F811
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0, out
    calls = [" ".join(c) for c in git.calls]
    assert f"git -C {WT} merge --no-ff -m chore: merge origin/main origin/main" in calls
    push = next(c for c in git.calls if "push" in c)
    assert push[-5:] == ["-C", WT, "push", "origin", "HEAD:refs/heads/fix/x"] and "gate" in push and "run" in push
    assert not any(w in push for w in ("--force", "-f", "--no-verify", "--force-with-lease"))
    assert not any("update-branch" in c for c in calls) and any(f"-R {SM}" in c for c in calls)
    assert "chore: merge origin/main" in out.stdout and "pushed" in out.stdout


def test_no_push_stops_after_the_local_commit(rt, git):  # noqa: F811
    out = invoke(rt, ["pr", "update", "109", "--repo", SM, "--worktree", WT, "--no-push"])
    assert out.exit_code == 0 and not any("push" in c for c in git.calls) and "not pushed" in out.stdout


def test_a_branch_that_contains_main_is_left_alone(rt, git):  # noqa: F811
    git.on("merge-base --is-ancestor origin/main HEAD", "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 0 and "nothing to do" in out.stdout
    assert not any("merge" in c and "--no-ff" in c for c in git.calls) and not any("push" in c for c in git.calls)


def test_a_conflict_aborts_the_merge_names_the_files_and_pushes_nothing(rt, git):  # noqa: F811
    git.on("merge --no-ff -m chore: merge origin/main origin/main", Result(1, "", "CONFLICT"))
    git.on("diff --name-only --diff-filter=U", "src/a.py\n").on("merge --abort", "")
    out = invoke(rt, ["pr", "update", "109", "--repo", "sm", "--worktree", WT])
    assert out.exit_code == 1 and "src/a.py" in out.stderr and "nothing was pushed" in out.stderr
    assert any(c[-2:] == ["merge", "--abort"] for c in git.calls) and not any("push" in c for c in git.calls)


@pytest.mark.parametrize(("needle", "answer", "message"), [
    ("rev-parse --abbrev-ref HEAD", "main\n", "not the PR's branch"),
    ("status --porcelain", " M x.py\n", "uncommitted changes"),
    ("pr view 109", {**OPEN, "state": "MERGED"}, "is merged"),
    ("pr view 109", {**OPEN, "isCrossRepository": True}, "fork"),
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


def test_an_unknown_repository_word_is_a_usage_error(rt):  # noqa: F811
    assert invoke(rt, ["pr", "update", "109", "--repo", "nope"]).exit_code == 2
