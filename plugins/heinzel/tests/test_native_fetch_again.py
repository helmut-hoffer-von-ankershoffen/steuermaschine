"""The queue and the release read from GitHub with `steuermaschine.fetching`: a fetch that hangs once is asked again."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine import fetching
from steuermaschine.protocols import Result
from steuermaschine_heinzel.native import combine
from steuermaschine_heinzel.native.queue_lib import diff_guard
from steuermaschine_heinzel.native.release_lib import ios, rc_branch, runner
from steuermaschine_heinzel.native.ship_lib import prepare

HUNG = Result(124, "", "timed out after 40s: git")
SHA = "a" * 40


class Git:
    """A git whose first reads of GitHub, HANGS of them, get no answer."""

    def __init__(self, hangs=1, **says):
        self.hangs, self.says, self.reads, self.calls = hangs, says, [], []

    def run(self, argv, cwd=None, timeout=None, env=None):
        self.calls.append(argv)
        word = next(w for w in argv[1:] if w in ("fetch", "ls-remote", "rev-parse", "worktree", "merge", "diff", "commit"))
        if word in ("fetch", "ls-remote"):
            self.reads.append((word, timeout))
            if self.hangs:
                self.hangs -= 1
                return HUNG
        said = self.says.get(word.replace("-", "_"), "")
        return said if isinstance(said, Result) else Result(0, said)

    def as_subprocess(self, argv, capture_output, text, check, timeout=None, **_):
        done = self.run(argv, timeout=timeout)
        if done.rc == 124:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, done.rc, done.out, done.err)


@pytest.fixture(autouse=True)
def at_once(monkeypatch):
    monkeypatch.setattr(fetching, "PAUSE", 0)


def test_the_guard_of_a_big_diff(monkeypatch):
    git = Git()
    monkeypatch.setattr(diff_guard.wire, "run", git.as_subprocess)
    diff_guard.fetch_commits(Path("/w"), [SHA])
    assert git.reads == [("fetch", 40)] * 2


def test_the_release_clone(monkeypatch):
    git = Git(hangs=2)
    monkeypatch.setattr(runner.wire, "run", git.as_subprocess)
    assert runner.git_run("/w", "fetch", "-q", "origin", "main").returncode == 0 and git.reads == [("fetch", 40), ("fetch", 40), ("fetch", 300)]
    git.hangs = 9
    done = runner.git_run("/w", "ls-remote", "--heads", "origin", "x")
    assert done.returncode == 124 and done.stderr.startswith("GitHub did not answer, asked 3 times")
    monkeypatch.setattr(runner.wire, "run", lambda argv, **options: subprocess.CompletedProcess(argv, 0, str(options), ""))
    assert "timeout" not in runner.git_run("/w", "rev-parse", "HEAD").stdout  # only a read of GitHub has a limit


def test_the_tag_of_an_ios_build():
    git = Git(ls_remote=f"{SHA}\trefs/tags/v1.2.3^{{}}\n", rev_parse=Result(1))
    with pytest.raises(ios.IosFailed, match="fetching it from origin did not bring it"):
        ios.commit_of(SimpleNamespace(commands=git), Path("/w"), "1.2.3")
    assert git.reads == [("fetch", 40)] * 2
    git = Git(ls_remote=f"{SHA}\trefs/tags/v1.2.3^{{}}\n", rev_parse=f"{SHA}\n")
    assert ios.commit_of(SimpleNamespace(commands=git), Path("/w"), "1.2.3") == SHA and git.reads == [("ls-remote", 40)] * 2


def test_the_checkouts_that_judge_a_stamp(tmp_path):
    git = Git()
    with rc_branch.Checkouts(git, Path("/w"), "v1.2.3rc4", tmp_path):
        assert git.reads == [("fetch", 40)] * 2
    with pytest.raises(rc_branch.Refused, match="git fetch: GitHub did not answer, asked 3 times"), rc_branch.Checkouts(Git(hangs=3), Path("/w"), "v1.2.3rc4", tmp_path):
        pass


def test_main_before_the_checks_of_a_ship():
    """Without it the ship would check a branch on an old main, and only its push would find out."""
    git = Git()
    run = git.run
    git.run = lambda argv, **options: Result(1) if "merge-base" in argv else Result(0) if "status" in argv else run(argv, **options)
    assert prepare.merge_main(git, "/w", "fix/x") == (True, "") and git.reads == [("fetch", 40)] * 2


def test_a_member_of_a_combined_pr():
    git = Git(rev_parse=f"{SHA}\n", diff=Result(1))
    member = combine.moved.Member(number=7, title="fix: x", head="fix/x", sha=SHA)
    assert combine._squash(lambda *args, timeout=300: git.run(["git", "-C", "/w", *args], timeout=timeout), member) == ""
    assert git.reads == [("fetch", 40)] * 2
