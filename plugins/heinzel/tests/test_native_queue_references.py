"""The queue merges main into a queued Core PR and regenerates its generated references. Real git against a local
origin with a small generator; only `gh` and the full PR obligation are scripted."""

from __future__ import annotations

import socket
import subprocess
import sys

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, references

DARWIN = sys.platform == "darwin"
macos = pytest.mark.skipif(not DARWIN, reason="sandbox-exec is macOS")

GENERATOR = '''from pathlib import Path
REFERENCE_FILES = ("MODULES.md",)
# --references
Path("docs/MODULES.md").write_text("".join(sorted(p.name + "\\n" for p in Path("modules").iterdir())))
'''


def git(where, *args):
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null"]
    return subprocess.run(["git", "-C", str(where), *who, *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(work, files, message):
    for name, content in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
    git(work, "add", "-A")
    git(work, "commit", "-qm", message)
    return git(work, "rev-parse", "HEAD")


class Queue:
    def __init__(self, items):
        self.items, self.logged = items, []

    def load(self):
        return {"items": self.items}

    def update(self, key, **fields):
        next(i for i in self.items if i["key"] == key).update(fields)

    def log(self, text):
        self.logged.append(text)


class World:
    def __init__(self, tmp_path, monkeypatch, clash=False):
        self.origin, work = tmp_path / "origin.git", tmp_path / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(work)], check=True, capture_output=True)
        git(work, "checkout", "-qb", "main")
        commit(work, {"scripts/generate_docs.py": GENERATOR, "modules/a": "a", "docs/MODULES.md": "a\n"}, "base")
        git(work, "push", "-q", "origin", "main")
        git(work, "checkout", "-qb", "feat/b")
        self.head = commit(work, {"modules/b": "b", "docs/MODULES.md": "a\nb\n", **({"src.py": "pr\n"} if clash else {})}, "b")
        git(work, "push", "-q", "origin", "feat/b")
        git(work, "checkout", "-q", "main")
        self.main = commit(work, {"modules/c": "c", "docs/MODULES.md": "a\nc\n", **({"src.py": "main\n"} if clash else {})}, "c")
        git(work, "push", "-q", "origin", "main")
        self.item = {"key": "7", "repo": hzlib.CORE, "pr": "7", "status": "queued", "guarded_head": self.head, "expected_head": self.head}
        self.queue = Queue([self.item])
        self.view = {"files": [{"path": "docs/MODULES.md"}], "headRefName": "feat/b", "headRefOid": self.head, "isCrossRepository": False,
                     "author": {"login": hzlib.OWNER, "is_bot": False}}
        self.gh_calls, self.disarm = [], 0
        monkeypatch.setattr(references, "URL", str(self.origin))
        monkeypatch.setattr(references, "GENERATE", [sys.executable, references.SCRIPT, "--references"])
        monkeypatch.setattr(references, "PREPARE", [sys.executable, "-c", ""])
        # the test's Python lives in the worktree's venv, under HOME: readable here as uv's own is in the queue
        monkeypatch.setattr(references, "readable", lambda environment: [sys.prefix, sys.base_prefix])
        if not DARWIN:  # the sandbox itself is tested on macOS; elsewhere the generator runs bare
            monkeypatch.setattr(references, "SANDBOX", "/usr/bin/env")
            monkeypatch.setattr(references, "generate", lambda work, scratch, env: references.run(references.GENERATE, work, env=env))
        monkeypatch.setattr(hzlib, "ghj", lambda *a, **k: self.view)
        monkeypatch.setattr(hzlib, "gh", lambda *a: self.gh_calls.append(a) or (self.disarm, ""))
        monkeypatch.setattr(references.full_pr, "required", lambda head: None)

    def show(self, ref):
        return git(self.origin, "show", ref)

    def refresh(self):
        return references.refresh(self.queue, self.item, self.head)


def test_a_reference_conflict_is_merged_regenerated_pushed_and_the_pin_moves(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.view["autoMergeRequest"] = {"enabledAt": "x"}
    assert world.refresh()
    head = git(world.origin, "rev-parse", "feat/b")
    assert world.show("feat/b:docs/MODULES.md") == "a\nb\nc"
    assert git(world.origin, "rev-list", "--parents", "-n", "1", head).split()[1:] == [world.head, world.main]
    assert git(world.origin, "log", "-1", "--format=%s", head) == "chore: merge origin/main"
    assert world.item["guarded_head"] == world.item["expected_head"] == world.item["refreshed_head"] == head
    assert world.item["status"] == "queued" and "--disable-auto" in world.gh_calls[0]


def test_a_conflict_outside_the_references_pushes_nothing(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, clash=True)
    assert not world.refresh()
    assert git(world.origin, "rev-parse", "feat/b") == world.head and world.item["guarded_head"] == world.head
    assert "outside the generated references: src.py" in world.queue.logged[0]


@pytest.mark.parametrize("bound", ["reviewed_head", "guard_authorization", "override", "fix_forward", "mitigation_main"])
def test_a_bound_head_is_never_moved(tmp_path, monkeypatch, bound):
    world = World(tmp_path, monkeypatch)
    world.item[bound] = "x"
    assert not world.refresh() and git(world.origin, "rev-parse", "feat/b") == world.head


def test_nothing_is_cloned_or_pushed_without_need(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.queue.items.append({"key": "8", "status": "queued", "guarded_head": "f" * 40, "refreshed_head": "f" * 40})
    assert not world.refresh()  # one regenerated PR is in flight
    world.queue.items.pop()
    for change in ({"files": [{"path": "src.py"}]}, {"headRefOid": "0" * 40}, {"isCrossRepository": True}):
        kept = dict(world.view)
        world.view.update(change)
        assert not world.refresh()
        world.view = kept
    monkeypatch.setattr(references.full_pr, "required", lambda head: {"full": True})
    assert not world.refresh()
    monkeypatch.setattr(references.full_pr, "required", lambda head: None)
    world.view["autoMergeRequest"], world.disarm = {"enabledAt": "x"}, 1
    assert not world.refresh() and git(world.origin, "rev-parse", "feat/b") == world.head


def test_a_generator_that_fails_pushes_nothing(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    monkeypatch.setattr(references, "GENERATE", [sys.executable, "-c", "raise SystemExit(3)"])
    assert not world.refresh() and "exited 3" in world.queue.logged[0]
    assert git(world.origin, "rev-parse", "feat/b") == world.head


def test_the_reference_files_are_read_from_cores_generator_without_running_it():
    assert references.reference_files('REFERENCE_FILES = ("A.md", "B.md")\nraise SystemExit(1)\n') == {"docs/A.md", "docs/B.md"}
    assert references.reference_files("x = 1\n") == set() and references.reference_files("def (:\n") == set()


@pytest.mark.parametrize("change", [
    {"author": {"login": "app/dependabot", "is_bot": True}}, {"author": {"login": hzlib.OWNER, "is_bot": True}},
    {"author": {"login": "someone", "is_bot": False}}, {"author": None}, {"author": {"login": hzlib.OWNER}},
    {"isCrossRepository": True}, {"isCrossRepository": None},
])
def test_only_the_owners_own_branch_is_ever_run(tmp_path, monkeypatch, change):
    world = World(tmp_path, monkeypatch)
    world.view.update(change)
    monkeypatch.setattr(references, "merge_and_regenerate", lambda *a: pytest.fail("cloned"))
    assert not world.refresh()


@macos
def test_the_sandbox_denies_secrets_network_keychain_and_writes_outside_the_clone(tmp_path):
    home, work, scratch = (tmp_path / name for name in ("home", "work", "scratch"))
    for folder in (*(home / name for name in references.SECRETS), home / "other", work / ".git", scratch):
        folder.mkdir(parents=True)
    for name in (*references.SECRETS, "other"):
        (home / name / "key").write_text("synthetic")
    rules = references.profile(str(home), work, scratch, [str(home / ".config")])  # an allowance never reopens a secret

    def inside(*argv):
        return subprocess.run([references.SANDBOX, "-p", rules, *argv], capture_output=True, text=True, timeout=60).returncode

    for name in (*references.SECRETS, "other"):
        assert inside("/bin/cat", str(home / name / "key")) != 0, name
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        connect = ["/usr/bin/nc", "-z", "127.0.0.1", str(server.getsockname()[1])]
        assert subprocess.run(connect, capture_output=True, timeout=60).returncode == 0 and inside(*connect) != 0
    assert '(global-name "com.apple.SecurityServer")' in rules  # the Keychain is a service, not only files
    for target in (home / "other" / "new", work / ".git" / "config", tmp_path / "escape"):
        assert inside("/usr/bin/touch", str(target)) != 0, target
    assert inside("/bin/mv", str(work), str(scratch / "moved")) != 0
    assert inside("/usr/bin/touch", str(work / "docs")) == 0 and inside("/usr/bin/touch", str(scratch / "tmp")) == 0


@macos
def test_the_generator_cannot_read_a_secret_under_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id").write_text("synthetic")
    world = World(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(references, "GENERATE", [sys.executable, "-c", f"open({str(home / '.ssh' / 'id')!r}).read()"])
    assert not world.refresh() and "PermissionError" in world.queue.logged[0]
    assert git(world.origin, "rev-parse", "feat/b") == world.head


def test_without_a_sandbox_nothing_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "SANDBOX", str(tmp_path / "missing"))
    monkeypatch.setattr(references, "run", lambda *a, **k: pytest.fail("ran"))
    with pytest.raises(references.Failed, match="never runs outside a sandbox"):
        references.generate(tmp_path, tmp_path, {"HOME": str(tmp_path)})


def test_the_generator_gets_no_token(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "synthetic")
    monkeypatch.setattr(references, "GENERATE", [sys.executable, "-c", "import os,sys; sys.exit(5 if 'GH_TOKEN' in os.environ else 6)"])
    assert not world.refresh() and "exited 6" in world.queue.logged[0]
