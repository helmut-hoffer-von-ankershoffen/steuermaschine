"""queue_lib.full_pr_reader: the bounded command runner, verified_full_pr and main on a fake protected source
(a tar of tiny `scripts` modules) with every git and gh call answered by a scripted `command`."""

import io
import json
import os
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import full_pr_reader as rd

SHA = "a" * 40
BASE = "b" * 40
READER = "c" * 40

MODULES = {"scripts/focused_plan.py": "", "scripts/focused_gate.py": "", "scripts/__init__.py": ""}


def archive(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as bundle:
        for name, text in files.items():
            raw = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            bundle.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def test_command_returns_bounded_output_and_refuses_failures(monkeypatch):
    assert rd.command([sys.executable, "-c", "print('hi')"]) == b"hi\n"
    with pytest.raises(ValueError, match="failed or exceeded"):
        rd.command([sys.executable, "-c", "import sys; sys.exit(3)"])
    with pytest.raises(ValueError, match="failed or exceeded"):
        rd.command([sys.executable, "-c", "print('x' * 100)"], limit=10)


def test_api_and_read_call_gh(monkeypatch):
    seen = []
    monkeypatch.setattr(rd, "command", lambda args, **kw: seen.append((args, kw)) or b'{"a": 1}')
    assert rd.api("git/ref") == {"a": 1} and rd.read("contents/x") == b'{"a": 1}'
    assert seen[0][0] == ["gh", "api", f"repos/{rd.REPOSITORY}/git/ref"] and seen[1][1] == {"limit": 5 * 1024 * 1024}


class Fp:
    def require(self, ok, message):
        if not ok:
            raise ValueError(message)

    def valid_sha(self, value):
        return isinstance(value, str) and len(value) == 40


def run_main(monkeypatch, tmp_path, req, scripted=None):
    """main() with stdin, git/gh and the source archive faked; returns what main printed."""
    raw = json.dumps(req).encode()
    monkeypatch.setattr(rd.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    env = dict(os.environ)
    monkeypatch.setattr(rd.os, "environ", env)
    monkeypatch.setattr(rd.sys, "path", list(sys.path))
    for name in ("scripts.focused_plan", "scripts.focused_gate", "scripts"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    seen = []

    def command(args, **kw):
        seen.append(args)
        if args[:2] == ["git", "rev-parse"] and args[2] == "--local-env-vars":
            return b"GIT_DIR\nGIT_INDEX_FILE\n"
        if args[:2] == ["git", "rev-parse"]:
            return (scripted or READER).encode() + b"\n"
        if args[:2] == ["git", "clone"]:
            Path(args[-1]).mkdir()
        if args[:2] == ["git", "archive"]:
            return archive(MODULES)
        return b""

    monkeypatch.setattr(rd, "command", command)
    monkeypatch.chdir(tmp_path)
    env["GIT_DIR"] = "x"
    rd.main()
    return seen, env


def test_main_refuses_a_different_main_and_bad_requests(monkeypatch, tmp_path):
    req = {"reader_head": READER, "core_repo": str(tmp_path)}
    with pytest.raises(ValueError, match="differs from requested source"):
        run_main(monkeypatch, tmp_path, req, scripted="d" * 40)
    for bad in (5, "short", "Z" * 40):
        with pytest.raises(ValueError, match="invalid authenticated source SHA"):
            run_main(monkeypatch, tmp_path, {**req, "reader_head": bad})
    monkeypatch.setattr(rd.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"x" * (rd.MAX_INPUT + 1))))
    with pytest.raises(ValueError, match="exceeds bound"):
        rd.main()


TREE = "d" * 40


class FullGate:
    WORKFLOW = ".github/workflows/ci.yml"

    class Gate:
        def __init__(self, repo, pr, head):
            self.repo, self.pr, self.head = repo, pr, head

    def __init__(self):
        self.verdict = "Whole-project coverage measured by full PR CI"
        self.merge_tree = TREE
        self.current = READER

    def git(self, *args):
        assert args == ("show", f"{READER}:{self.WORKFLOW}")
        return b"trusted workflow"

    def full_pr_jobs(self):
        pass

    def verify(self, gate, run, manifest, read):
        assert (gate.repo, gate.pr, gate.head, run, manifest) == (rd.REPOSITORY, "42", SHA, 7, "{}")
        assert gate.github("identity") == {"checked": True}
        assert read("artifact") == b"receipt"
        return self.verdict

    def pull_identity(self, gate, head):
        assert head == SHA
        return {}, "merge-sha", self.current


def full_request():
    return {"head": SHA, "reader_head": READER, "tree": TREE, "pr": 42, "run": 7, "attempt": 1}


def full_reader(monkeypatch, tmp_path, request=None, gate=None, fp=None, judged=1):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rd, "api", lambda path: {"run_attempt": judged} if path == "actions/runs/7" else {"checked": True})
    monkeypatch.setattr(rd, "read", lambda path: b"receipt")
    fp = fp or Fp()
    fp.object_id = lambda name: TREE if name == "merge-sha^{tree}" else None
    return rd.verified_full_pr(request or full_request(), fp, gate or FullGate())


def test_full_reader_authenticates_workflow_and_exact_proof(monkeypatch, tmp_path):
    assert full_reader(monkeypatch, tmp_path) == {"type": "full-pr/v1", "head": SHA, "base": READER, "tree": TREE, "run": 7, "attempt": 1}
    assert (tmp_path / FullGate.WORKFLOW).read_bytes() == b"trusted workflow"


def test_the_proof_names_the_attempt_that_was_judged(monkeypatch, tmp_path):
    second = {**full_request(), "attempt": 2}
    assert full_reader(monkeypatch, tmp_path, second, judged=2)["attempt"] == 2
    for judged in (1, 3, None, True):
        with pytest.raises(ValueError, match="repeated while it was judged"):
            full_reader(monkeypatch, tmp_path, second, judged=judged)


@pytest.mark.parametrize("failure", ["unsupported", "sha", "verdict", "base", "tree"])
def test_full_reader_refuses_unverified_source_or_identity(monkeypatch, tmp_path, failure):
    gate = FullGate()
    req = full_request()
    if failure == "unsupported":
        gate.full_pr_jobs = None
    elif failure == "sha":
        req["tree"] = "bad"
    elif failure == "verdict":
        gate.verdict = "focused evidence only"
    elif failure == "base":
        gate.current = "e" * 40
    else:
        req["tree"] = "e" * 40
    with pytest.raises(ValueError):
        full_reader(monkeypatch, tmp_path, req, gate)


def test_main_runs_the_reader_beside_cores_own_modules_without_the_callers_git(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(rd, "verified_full_pr", lambda request, fp, fg: {"head": request["head"], "modules": [fp.__name__, fg.__name__]})
    seen, env = run_main(monkeypatch, tmp_path, {"reader_head": READER, "core_repo": str(tmp_path), "head": SHA})
    assert json.loads(capsys.readouterr().out) == {"head": SHA, "modules": ["scripts.focused_plan", "scripts.focused_gate"]}
    assert "GIT_DIR" not in env and env["GIT_CONFIG_NOSYSTEM"] == "1"
    clone = next(a for a in seen if a[:2] == ["git", "clone"])
    assert clone[:-1] == ["git", "clone", "--shared", "--no-checkout", "--", str(tmp_path)]
