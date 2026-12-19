"""The digest of a PR's own change, read from Git itself (bead u4fit, review of sm #234): an operator guard
authorization is bound to it. A merge of main that only touches other files or other lines keeps it; a new commit, a
conflict resolution that changes the PR's lines, a mode change (also one slipped into the merge), a rename and a binary
change drop it. Real Git repositories in tmp_path; nothing is fetched."""

import subprocess

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, own_diff
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

CORE = hzlib.CORE


class Repo:
    """A real Git repository: main, and a PR branch made from main's first commit."""

    def __init__(self, path):
        self.path = path
        self.git("init", "--quiet", "-b", "main")
        (path / "app.py").write_text("".join(f"line {i}\n" for i in range(30)))
        (path / "other.py").write_text("x = 1\n")
        (path / "logo.bin").write_bytes(bytes(range(256)))
        self.base = self.commit("base")

    def git(self, *args):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                               "-C", str(self.path), *args], capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def commit(self, subject):
        self.git("add", "-A")
        self.git("commit", "--quiet", "--allow-empty", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def edit(self, name, old, new):
        path = self.path / name
        path.write_text(path.read_text().replace(old, new))

    def digest(self, main, head):
        return own_diff.digest_in(self.path, main, head)


@pytest.fixture
def repo(tmp_path):
    made = Repo(tmp_path)
    made.git("checkout", "--quiet", "-b", "pr")
    made.edit("app.py", "line 20\n", "line 20\nthe PR's line\n")
    made.pr = made.commit("the PR's change")
    return made


def main_moves(repo, change):
    """Main gets CHANGE; the PR branch merges main (the queue's update); (main tip, merged head)."""
    repo.git("checkout", "--quiet", "main")
    change()
    main = repo.commit("main moves")
    repo.git("checkout", "--quiet", "pr")
    repo.git("merge", "--quiet", "--no-ff", "-m", "chore: merge origin/main", "main")
    return main, repo.git("rev-parse", "HEAD")


def test_a_merge_of_main_that_touches_other_files_keeps_the_digest(repo):
    before = repo.digest(repo.base, repo.pr)
    main, merged = main_moves(repo, lambda: repo.edit("other.py", "x = 1", "x = 2"))
    assert before and repo.digest(main, merged) == before


def test_a_merge_of_main_that_moves_the_prs_lines_keeps_the_digest(repo):
    before = repo.digest(repo.base, repo.pr)
    main, merged = main_moves(repo, lambda: repo.edit("app.py", "line 2\n", "line 2\nmain's line\n"))  # same file, far above
    assert repo.digest(main, merged) == before


def test_a_new_commit_drops_it(repo):
    before = repo.digest(repo.base, repo.pr)
    repo.edit("app.py", "the PR's line", "the PR's other line")
    assert repo.digest(repo.base, repo.commit("more")) != before


def test_a_conflict_resolution_that_changes_the_prs_lines_drops_it(repo):
    before = repo.digest(repo.base, repo.pr)
    repo.git("checkout", "--quiet", "main")
    repo.edit("app.py", "line 20\n", "line 20\nmain's line\n")
    main = repo.commit("main conflicts")
    repo.git("checkout", "--quiet", "pr")
    assert subprocess.run(["git", "-C", str(repo.path), "merge", "--quiet", "main"], capture_output=True).returncode
    (repo.path / "app.py").write_text((repo.path / "app.py").read_text().split("<<<<<<<")[0]
                                      + "line 20\nmain's line\nthe PR's line, resolved\n" + "".join(f"line {i}\n" for i in range(21, 30)))
    merged = repo.commit("chore: merge origin/main")
    assert repo.digest(main, merged) != before


def test_a_mode_only_change_drops_it(repo):
    before = repo.digest(repo.base, repo.pr)
    repo.git("update-index", "--chmod=+x", "app.py")
    repo.git("commit", "--quiet", "-m", "chmod")
    assert repo.digest(repo.base, repo.git("rev-parse", "HEAD")) != before


def test_a_mode_change_slipped_in_by_the_merge_drops_it(repo):
    before = repo.digest(repo.base, repo.pr)
    main, merged = main_moves(repo, lambda: repo.edit("other.py", "x = 1", "x = 2"))
    repo.git("update-index", "--chmod=+x", "app.py")
    repo.git("commit", "--quiet", "--amend", "--no-edit")  # an "evil" merge: the chmod hides in the merge commit
    assert repo.digest(main, repo.git("rev-parse", "HEAD")) != before == repo.digest(main, merged)


def test_a_rename_drops_it(repo):
    before = repo.digest(repo.base, repo.pr)
    repo.git("mv", "app.py", "app2.py")
    assert repo.digest(repo.base, repo.commit("rename")) != before


def test_a_binary_change_drops_it(repo):
    before = repo.digest(repo.base, repo.pr)
    (repo.path / "logo.bin").write_bytes(bytes(range(255, -1, -1)))
    one = repo.digest(repo.base, repo.commit("binary"))
    (repo.path / "logo.bin").write_bytes(bytes(range(128)) * 2)
    two = repo.digest(repo.base, repo.commit("binary again"))
    assert len({before, one, two, ""}) == 4


def test_an_unreadable_change_has_no_digest(repo, tmp_path):
    assert repo.digest(repo.base, "f" * 40) == "" and repo.digest("", repo.pr) == ""
    assert repo.digest(repo.pr, repo.pr) == ""  # no change of its own


def test_authorization_and_carry_read_the_same_way(monkeypatch, repo):
    """`own_diff.digest` (both callers) fetches the exact commits into the clone and reads the digest there."""
    fetched = []
    monkeypatch.setattr(own_diff, "main_tip", lambda r: repo.base)
    monkeypatch.setattr(own_diff.edge, "setting", lambda name: str(repo.path) if name == "core_repo_dir" else None)
    import steuermaschine_heinzel.native.queue_lib.diff_guard as diff_guard

    monkeypatch.setattr(diff_guard, "fetch_commits", lambda clone, shas: fetched.append((clone, shas)))
    assert qd.own_diff_digest(CORE, repo.pr) == repo.digest(repo.base, repo.pr) != ""
    assert fetched == [(repo.path, [repo.base, repo.pr])]
    monkeypatch.setattr(own_diff, "main_tip", lambda r: "")
    assert qd.own_diff_digest(CORE, repo.pr) == ""
