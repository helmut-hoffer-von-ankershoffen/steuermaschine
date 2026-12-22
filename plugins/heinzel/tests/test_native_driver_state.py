"""`sm daemon export-state` / `import-state`: the driver's state moves through the orphan branch driver-state (real git, local remote)."""

import json
import subprocess
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.plugin import plugin


class Git:
    """Runs git for real (the remote is a bare repository in tmp_path)."""

    def run(self, argv, timeout=None, **_):
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return Result(done.returncode, done.stdout, done.stderr)


def sh(*argv, cwd):
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    sh("git", "init", "--quiet", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    seed = tmp_path / "seed"
    sh("git", "clone", "--quiet", str(origin), str(seed), cwd=tmp_path)
    (seed / "research" / "log").mkdir(parents=True)
    (seed / "research" / "log" / "2026-12-01.md").write_text("tracked\n")
    sh("git", "add", "-A", cwd=seed)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "seed", cwd=seed)
    sh("git", "push", "--quiet", "origin", "main", cwd=seed)
    return origin


def mac(tmp_path, monkeypatch, remote, name):
    """One Mac: its own clone of the management repository and its own state home."""
    base = tmp_path / name
    clone = base / "hm"
    sh("git", "clone", "--quiet", str(remote), str(clone), cwd=tmp_path)
    sh("git", "config", "user.name", "t", cwd=clone)
    sh("git", "config", "user.email", "t@example.com", cwd=clone)
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"queue_records_dir": str(clone)}}, Path("."))
    rt = Runtime(Project(name="heinzel", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                 _providers=fake_providers(commands=Git()))
    return rt, base / "state", clone


def run(rt, state, monkeypatch, *args):
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(state))
    out = invoke(rt, ["--format", "json", "daemon", *args])
    assert out.exit_code == 0, out
    return json.loads(out.stdout)


def test_the_state_moves_from_one_mac_to_the_next_and_back(tmp_path, monkeypatch, remote):
    mini, mini_state, mini_hm = mac(tmp_path, monkeypatch, remote, "mini")
    pro, pro_state, pro_hm = mac(tmp_path, monkeypatch, remote, "pro")
    home = mini_state / "heinzel"
    (home / "release" / "v1.2.3").mkdir(parents=True)
    (home / "queue.json").write_text('{"items": [1]}')
    (home / "overrides.jsonl").write_text('{"why": "x"}\n')
    (home / "release" / "v1.2.3" / "receipt.json").write_text("{}")
    (home / "release" / "v1.2.3" / "run.lock").write_text("")
    (home / "queue.log").write_text("history stays here\n")
    (mini_hm / "research" / "log" / "2026-12-10.md").write_text("a note of the day\n")

    first = run(mini, mini_state, monkeypatch, "export-state", "--by", "mini")
    assert first["pushed"] and sorted(first["changed"]) == ["notes/2026-12-10.md", "overrides.jsonl", "queue.json", "release/v1.2.3/receipt.json"]
    assert run(mini, mini_state, monkeypatch, "export-state")["lines"] == ["export-state: nothing changed"]

    got = run(pro, pro_state, monkeypatch, "import-state")
    there = pro_state / "heinzel"
    assert (there / "queue.json").read_text() == '{"items": [1]}' and (there / "release" / "v1.2.3" / "receipt.json").is_file()
    assert not (there / "queue.log").exists() and not (there / "release" / "v1.2.3" / "run.lock").exists()
    assert (pro_hm / "research" / "log" / "2026-12-10.md").read_text() == "a note of the day\n" and got["changed"]

    (there / "queue.json").write_text('{"items": [1, 2]}')
    (there / "overrides.jsonl").unlink()
    back = run(pro, pro_state, monkeypatch, "export-state", "--by", "pro")
    assert back["changed"] == ["queue.json"] and back["removed"] == ["overrides.jsonl"]

    run(mini, mini_state, monkeypatch, "import-state")
    assert (home / "queue.json").read_text() == '{"items": [1, 2]}' and not (home / "overrides.jsonl").exists()
    assert (home / "queue.log").read_text() == "history stays here\n"  # local history is never touched


def test_a_second_writer_is_refused_and_does_not_push(tmp_path, monkeypatch, remote):
    mini, mini_state, _ = mac(tmp_path, monkeypatch, remote, "mini")
    pro, pro_state, _ = mac(tmp_path, monkeypatch, remote, "pro")
    (mini_state / "heinzel").mkdir(parents=True)
    (mini_state / "heinzel" / "queue.json").write_text("1")
    run(mini, mini_state, monkeypatch, "export-state")
    run(pro, pro_state, monkeypatch, "import-state")
    (pro_state / "heinzel" / "queue.json").write_text("2")
    run(pro, pro_state, monkeypatch, "export-state")  # the Pro took over and wrote

    (mini_state / "heinzel" / "queue.json").write_text("3")  # the old driver did not stop
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(mini_state))
    out = invoke(mini, ["daemon", "export-state"])
    assert out.exit_code == 1
    run(pro, pro_state, monkeypatch, "import-state")
    assert (pro_state / "heinzel" / "queue.json").read_text() == "2"


def test_a_lost_connection_is_named_and_not_taken_for_another_writer(tmp_path, monkeypatch, remote):
    rt, state, _ = mac(tmp_path, monkeypatch, remote, "mini")
    (state / "heinzel").mkdir(parents=True)
    (state / "heinzel" / "queue.json").write_text("{}")
    pushes = []

    class Dropping(Git):
        def run(self, argv, timeout=None, **_):
            if "push" in argv:
                pushes.append(argv)
                return Result(128, "", "Connection to github.com closed by remote host.\n")
            return super().run(argv, timeout)

    rt._providers.commands = Dropping()
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(state))
    out = invoke(rt, ["daemon", "export-state"])
    assert out.exit_code == 1 and "connection to GitHub lost" in out.stderr and "another Mac" not in out.stderr and len(pushes) == 2, out
