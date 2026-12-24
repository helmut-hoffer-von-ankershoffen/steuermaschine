"""queue_lib.made_merge: a merge worked out by git here and written through GitHub's REST calls, with its author named.

GitHub is a real Git repository that takes blobs, trees, commits and a branch as the REST calls do."""

import base64
import json
import subprocess
from pathlib import Path

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, made_merge, own_diff

pytestmark = pytest.mark.usefixtures("real_merge")
NOREPLY = "1+someone@users.noreply.github.com"
LINES = "".join(f"line {n}\n" for n in range(30))


class Repo:
    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.git("init", "--quiet", "-b", "main")

    def git(self, *args, stdin=None, **env):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
                               "-C", str(self.path), *args], capture_output=True, input=stdin, check=True, env={"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(self.path), **env})
        return done.stdout.decode().strip()

    def commit(self, subject, **files):
        for name, content in files.items():
            file = self.path / name.replace("__", "/")
            if content is None:
                file.unlink()
                continue
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")
        self.git("commit", "--quiet", "--allow-empty", "-m", subject)
        return self.git("rev-parse", "HEAD")


class GitHub:
    """The REST calls of `made_merge.merge` on REPO; WRONG gives another answer to a call that holds this word."""

    def __init__(self, repo):
        self.repo, self.wrong, self.sent = repo, {}, []

    def __call__(self, *args):
        assert args[0] == "api"
        write = args[1] == "-X"
        method, route = (args[2], args[3]) if write else ("GET", args[1])
        self.sent.append((method, route))
        for word, answer in self.wrong.items():
            if word in route and write:
                return answer
        kind = route.removeprefix("repos/o/r/git/")
        if method == "GET":
            return 0, self.repo.git("rev-parse", kind.removeprefix("ref/")) + "\n"
        if "--input" in args:
            body = json.loads(Path(args[args.index("--input") + 1]).read_text())
            return 0, json.dumps({"sha": self.blob(body) if kind == "blobs" else self.tree(body)})
        fields = [args[n + 1].split("=", 1) for n, word in enumerate(args) if word in ("-f", "-F")]
        one = dict(fields)
        if kind == "commits":
            parents = [word for key, value in fields if key == "parents[]" for word in ("-p", value)]
            who = {f"GIT_{side}_{part}": one[f"author[{part.lower()}]"] for side in ("AUTHOR", "COMMITTER") for part in ("NAME", "EMAIL")}
            return 0, self.repo.git("commit-tree", one["tree"], *parents, "-m", one["message"], **who) + "\n"
        ref, new = kind.replace("refs/", "refs/", 1), one["sha"]
        old = self.repo.git("rev-parse", ref)
        if subprocess.run(["git", "-C", str(self.repo.path), "merge-base", "--is-ancestor", old, new], check=False).returncode:
            return 1, json.dumps({"message": "Update is not a fast forward", "status": "422"})
        self.repo.git("update-ref", ref, new)
        return 0, "{}"

    def blob(self, body):
        assert body["encoding"] == "base64"
        return self.repo.git("hash-object", "-w", "--stdin", stdin=base64.b64decode(body["content"]))

    def tree(self, body):
        index = {"GIT_INDEX_FILE": str(self.repo.path / "rest.index")}
        self.repo.git("read-tree", body["base_tree"], **index)
        for entry in body["tree"]:
            if entry["sha"]:
                self.repo.git("cat-file", "-e", entry["sha"])  # GitHub takes no name of a file it does not have
            self.repo.git("update-index", "--index-info", stdin=f"{entry['mode'] if entry['sha'] else 0} {entry['sha'] or '0' * 40}\t{entry['path']}\n".encode(), **index)
        return self.repo.git("write-tree", **index)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """main and two branches from its first commit; `clone` stands for the clone of this Mac."""
    github = Repo(tmp_path / "github")
    base = github.commit("base", app=LINES, other="x\n", old="gone soon\n", dir__a="a\n")
    github.git("checkout", "--quiet", "-b", "pr")
    pr = github.commit("the PR", app=LINES.replace("line 25\n", "line 25\nthe PR's\r\n\xff\n"), old=None, new="new\n", dir__b="b\n")
    github.git("checkout", "--quiet", "-b", "clash", base)
    clash = github.commit("a clash", app=LINES.replace("line 25\n", "line 25 too\n"))
    github.git("checkout", "--quiet", "main")
    main = github.commit("main moves", app=LINES.replace("line 2\n", "line 2\nmain's\n"), dir__a="a2\n")
    clone = Repo(tmp_path / "clone")

    def with_clone(repo, shas, read, failed):
        assert repo == "o/r"
        clone.git("fetch", "--quiet", str(github.path), *shas)
        return read(clone.path, main)

    monkeypatch.setattr(own_diff, "with_clone", with_clone)
    github.git("branch", "batch", "main")
    github.pr, github.main, github.clash, github.clone = pr, main, clash, clone
    return github


def test_the_merge_is_gits_own_and_its_author_is_the_one_given(world):
    code, _, commit = made_merge.merge(GitHub(world), "o/r", "batch", world.pr, "Merge #7: it's =done", NOREPLY)
    assert code == 0 and world.git("rev-parse", "refs/heads/batch") == commit
    assert world.git("log", "-1", "--format=%P|%an|%ae|%ce|%s", commit) == f"{world.main} {world.pr}|{hzlib.OWNER}|{NOREPLY}|{NOREPLY}|Merge #7: it's =done"
    world.git("checkout", "--quiet", "-b", "by-hand", "main")
    world.git("merge", "--quiet", "--no-ff", "-m", "m", world.pr)
    assert world.git("rev-parse", f"{commit}^{{tree}}") == world.git("rev-parse", "HEAD^{tree}")
    assert "old" not in world.git("ls-tree", "--name-only", commit).split()


def test_nothing_is_left_in_the_clone(world):
    world.clone.git("fetch", "--quiet", str(world.path), world.main, world.pr)
    before = world.clone.git("count-objects", "-v")
    assert made_merge.worked_out(world.clone.path, world.main, world.pr).files
    assert world.clone.git("count-objects", "-v") == before


def test_only_files_that_neither_side_has_are_sent(world):
    github = GitHub(world)
    made_merge.merge(github, "o/r", "batch", world.pr, "m", NOREPLY)
    assert [route.rpartition("/")[2] for method, route in github.sent if method == "POST"] == ["blobs", "trees", "commits"]


def test_a_branch_can_be_merged_by_its_name(world):
    code, _, commit = made_merge.merge(GitHub(world), "o/r", "pr", "main", "chore: merge origin/main", NOREPLY)
    assert code == 0 and world.git("log", "-1", "--format=%P", commit) == f"{world.pr} {world.main}"


def test_a_second_member_is_merged_onto_the_first(world):
    github = GitHub(world)
    world.git("branch", "third", world.git("rev-parse", "main~1"))
    world.git("checkout", "--quiet", "third")
    third = world.commit("third", other="y\n")
    first = made_merge.merge(github, "o/r", "batch", world.pr, "m", NOREPLY)[2]
    second = made_merge.merge(github, "o/r", "batch", third, "m", NOREPLY)[2]
    assert world.git("log", "-1", "--format=%P", second) == f"{first} {third}"
    assert made_merge.merge(github, "o/r", "batch", third, "m", NOREPLY) == (0, made_merge.NOTHING_NEW, "")


def test_a_conflict_writes_nothing_and_names_the_file(world):
    github = GitHub(world)
    made_merge.merge(github, "o/r", "batch", world.pr, "m", NOREPLY)
    github.sent.clear()
    assert made_merge.merge(github, "o/r", "batch", world.clash, "m", NOREPLY) == (1, "merge conflict in app", "")
    assert not [call for call in github.sent if call[0] != "GET"]


REFUSED = (1, json.dumps({"message": "Server Error", "status": "502"}))


@pytest.mark.parametrize(("where", "answer", "said"), [
    ("blobs", REFUSED, "Server Error"), ("trees", REFUSED, "Server Error"), ("commits", REFUSED, "Server Error"), ("refs/heads", REFUSED, "Server Error"),
    ("blobs", (0, '{"sha": "' + "e" * 40 + '"}'), "another file"), ("trees", (0, '{"sha": "' + "e" * 40 + '"}'), "not git's"),
    ("trees", (0, "no json"), "not git's"), ("trees", (0, '{"sha": 5}'), "not git's"), ("commits", (0, "\n"), "no commit"),
])
def test_what_github_does_not_do_moves_no_branch(world, where, answer, said):
    github = GitHub(world)
    github.wrong[where] = answer
    code, out, commit = made_merge.merge(github, "o/r", "batch", world.pr, "m", NOREPLY)
    assert code and said in out and not commit and world.git("rev-parse", "refs/heads/batch") == world.main


def test_a_branch_that_moved_meanwhile_keeps_what_it_got(world, monkeypatch):
    github = GitHub(world)
    real = made_merge._post

    def post(gh, route, body):
        if route.endswith("trees"):
            world.git("update-ref", "refs/heads/batch", world.git("commit-tree", "main^{tree}", "-p", "main", "-m", "somebody else's"))
        return real(gh, route, body)

    monkeypatch.setattr(made_merge, "_post", post)
    code, out, commit = made_merge.merge(github, "o/r", "batch", world.pr, "m", NOREPLY)
    assert code and "not a fast forward" in out and not commit
    assert world.git("log", "-1", "--format=%s", "refs/heads/batch") == "somebody else's"


def test_a_branch_that_cannot_be_read_is_named_and_nothing_is_done():
    assert made_merge.merge(lambda *_: (1, ""), "o/r", "batch", "a" * 40, "m", NOREPLY) == (1, "the commit of batch cannot be read; nothing was merged", "")
    answers = iter([(0, "b" * 40), (0, "no sha")])
    assert made_merge.merge(lambda *_: next(answers), "o/r", "batch", "main", "m", NOREPLY)[1].startswith("the commit of main cannot be read")


def test_commits_that_are_not_here_are_said(world):
    assert made_merge.worked_out(world.clone.path, "a" * 40, "b" * 40) == made_merge.UNREAD
    assert made_merge.worked_out(world.path.parent / "nowhere", world.main, world.pr) == made_merge.UNREAD


def test_many_files_changed_by_both_are_left_to_a_person(world, monkeypatch):
    monkeypatch.setattr(made_merge, "FILES", 0)
    assert "merge them by hand" in made_merge.merge(GitHub(world), "o/r", "batch", world.pr, "m", NOREPLY)[1]


def test_a_mode_a_link_and_a_path_with_strange_letters_arrive(world):
    world.git("checkout", "--quiet", "-b", "modes", "main~1")
    (world.path / "other").chmod(0o755)
    (world.path / "link").symlink_to("app")
    modes = world.commit("modes", **{"zwölf \"x\"\t1": "12\n"})
    commit = made_merge.merge(GitHub(world), "o/r", "batch", modes, "m", NOREPLY)[2]
    listed = world.git("-c", "core.quotePath=false", "ls-tree", "-z", commit)
    assert "100755 blob" in listed and "120000 blob" in listed and 'zwölf "x"\t1' in listed
