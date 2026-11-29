"""Write units: what a write path's code covers (imports followed into core), every writer running without a
per-command review (one verdict per promoted commit replaced it), `sm self reviews` naming the write paths a diff
reaches, read-only derived from `writes=`, and the engine's review stops, running steps and superseded runs."""

import importlib
import json
import sys
from pathlib import Path

import pytest

from steuermaschine import API_VERSION, OK, USAGE
from steuermaschine import native as native_mod
from steuermaschine.app import Runtime, core_units, write_units
from steuermaschine.config import Project, Settings
from steuermaschine.engine import Engine, Options, Pipeline, ReviewStop, Step, Subject
from steuermaschine.helpdoc import H, disagrees
from steuermaschine.hookspecs import hookimpl
from steuermaschine.native import collect, unit
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A plugin package `unitpkg`: area.py imports area_lib, area_lib imports other_lib, and both import core."""
    root = tmp_path / "unitpkg"
    for d in ("area_lib", "other_lib"):
        (root / d).mkdir(parents=True)
    (root / "__init__.py").write_text("")
    (root / "area_lib" / "__init__.py").write_text("from ..other_lib import deep  # noqa\n")
    (root / "other_lib" / "__init__.py").write_text("")
    (root / "other_lib" / "deep.py").write_text("from steuermaschine.hashing import sha256_text  # noqa\nVALUE = 1\n")
    (root / "area.py").write_text(
        "import typer\nfrom steuermaschine.helpdoc import H\nfrom steuermaschine.models import Model\nfrom steuermaschine.native import native\n"
        "from . import area_lib  # noqa\n\n\nclass Done(Model):\n    did: str\n\n\n"
        "@native('unit write', writes=True, help=H('Write.', 'Use when testing.', 'writes a thing.', 'sm unit write', 'sm go'))\n"
        "def unit_write() -> Done:\n    return Done(did='written')\n\n\n"
        "@native('unit lock', writes=True, help=H('Lock.', 'Use when testing.', 'takes a slot.', 'sm unit lock', 'sm go'))\n"
        "def unit_lock() -> Done:\n    return Done(did='locked')\n\n\n"
        "@native('gate run', writes=True, help=H('Run.', 'Use when testing.', 'takes a slot.', 'sm gate run', 'sm go'))\n"
        "def gate_run() -> Done:\n    return Done(did='ran')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [m for m in sys.modules if m.startswith("unitpkg")]:
        del sys.modules[name]
    module = importlib.import_module("unitpkg.area")

    class Plugin:
        name = "unitpkg"

        @hookimpl
        def sm_api_version(self):
            return API_VERSION

        @hookimpl
        def sm_native(self):
            return collect(module)

    return root, module, Plugin()


def test_the_reach_follows_imports_across_lib_packages_and_into_core(package):
    from steuermaschine.reviewgraph import reach

    _, module, _ = package
    cmd = module.unit_write.__sm_native__
    assert [p.name for p in cmd.code_files()] == ["area.py", "__init__.py"]  # the unit: the module and its own library
    (found,) = reach([cmd])
    assert found.own == ("unitpkg/area.py", "unitpkg/area_lib/__init__.py")
    assert {"unitpkg/other_lib/deep.py", "unitpkg/other_lib/__init__.py"} <= set(found.imported)  # two imports away; the library whole
    assert {"steuermaschine/hashing.py", "steuermaschine/native.py", "steuermaschine/helpdoc.py"} <= set(found.imported)


def git_fake(changed: str, rc: int = 0) -> FakeCommands:
    """git in /repo: BASE resolves to b*40, HEAD to h*40, and the diff names `changed`."""
    commands = FakeCommands()
    commands.on(["git", "-C", "/repo", "rev-parse"], lambda argv: Result(rc, ("h" if argv[-1] == "HEAD^{commit}" else "b") * 40 + "\n", "bad revision" if rc else ""))
    commands.on(["git", "-C", "/repo", "diff"], Result(0, changed, ""))
    return commands


def runtime_of(plugin, commands: FakeCommands | None = None) -> Runtime:
    return Runtime(Project(name="p", plugin="unitpkg", root=Path("."), plugins=["unitpkg"]), stack_of(plugin), Settings({}),
                   _providers=fake_providers(commands=commands or FakeCommands()))


def test_every_writer_runs_without_a_review_file_and_only_the_cores_run_lock_path_is_exempt(package):
    _, _, plugin = package
    rt = runtime_of(plugin)
    assert invoke(rt, ["unit", "write"]).stdout == "did: written\n"  # no review file exists in the package
    assert invoke(rt, ["unit", "lock"]).stdout == "did: locked\n"
    assert invoke(rt, ["gate", "run"]).stdout == "did: ran\n"
    tree = {r["path"]: r for r in json.loads(invoke(rt, ["--format", "json", "self", "tree"]).stdout)}
    assert tree["sm unit write"]["read_only"] is False and tree["sm unit lock"]["read_only"] is False and tree["sm go"]["read_only"] is True
    assert frozenset({"gate run"}) == native_mod.EXEMPT_PATHS  # exempt from the writers' lock, unchanged
    lock, gate = (next(c for c in native_mod.registered(rt) if c.path == p) for p in ("unit lock", "gate run"))
    assert native_mod.is_exempt(gate) and not native_mod.is_exempt(lock)  # by path alone: no command declares it
    assert not hasattr(native_mod, "gate_problem")


def test_self_reviews_names_the_write_paths_the_diff_reaches(package):
    _, _, plugin = package
    rt = runtime_of(plugin, git_fake("plugins/x/src/unitpkg/other_lib/deep.py\ndocs/README.md\n"))
    done = invoke(rt, ["--format", "json", "self", "reviews", "--repo", "/repo", "--base", "v1"])
    found = json.loads(done.stdout)
    assert done.exit_code == OK and (found["base"], found["head"]) == ("b" * 40, "h" * 40)
    reached = {r["path"]: r["files"] for r in found["reached"]}
    assert reached["unit write"] == ["plugins/x/src/unitpkg/other_lib/deep.py"]  # two imports away from area.py
    assert found["unreached"] == ["docs/README.md"] and "focus add" not in reached
    text = invoke(rt, ["self", "reviews", "--repo", "/repo", "--base", "v1"]).stdout
    assert "write path(s) reached" in text and "reached  sm unit write" in text and "in no write path (1): docs/README.md" in text


def test_self_reviews_lists_changes_to_the_promote_gate_first(package):
    _, _, plugin = package
    rt = runtime_of(plugin, git_fake("bin/promote\nbin/promote_lib.sh\nbin/promote_verdict.py\nbin/rollback\nbin/sm-dev\n"))
    found = json.loads(invoke(rt, ["--format", "json", "self", "reviews", "--repo", "/repo", "--base", "v1"]).stdout)
    assert found["gate"] == ["bin/promote", "bin/promote_lib.sh", "bin/promote_verdict.py", "bin/rollback"] and found["unreached"] == ["bin/sm-dev"]
    text = invoke(rt, ["self", "reviews", "--repo", "/repo", "--base", "v1"]).stdout.splitlines()
    assert text[1].startswith("GATE CODE (read first") and "bin/promote_verdict.py" in text[1]


def test_self_reviews_says_when_the_diff_reaches_no_write_path(package):
    _, _, plugin = package
    rt = runtime_of(plugin, git_fake("docs/README.md\n"))
    found = json.loads(invoke(rt, ["--format", "json", "self", "reviews", "--repo", "/repo", "--base", "v1"]).stdout)
    assert found["reached"] == [] and found["unreached"] == ["docs/README.md"]
    assert "reaches no write path: CI covers it; the promote still needs one verdict" in invoke(rt, ["self", "reviews", "--repo", "/repo", "--base", "v1"]).stdout


def test_self_reviews_starts_at_the_live_release_and_refuses_without_one(package, tmp_path, monkeypatch):
    _, _, plugin = package
    commands = git_fake("")
    rt = runtime_of(plugin, commands)
    monkeypatch.delenv("STEUERMASCHINE_RELEASE", raising=False)
    done = invoke(rt, ["self", "reviews", "--repo", "/repo"])
    assert done.exit_code == USAGE and "give --base REV" in done.stderr
    (tmp_path / "stable" / "releases" / "0123456789ab").mkdir(parents=True)
    (tmp_path / "stable" / "current").symlink_to("releases/0123456789ab")
    monkeypatch.setenv("STEUERMASCHINE_RELEASE", str(tmp_path / "stable" / "current"))
    assert invoke(rt, ["self", "reviews", "--repo", "/repo"]).exit_code == OK
    assert ["git", "-C", "/repo", "rev-parse", "--verify", "0123456789ab^{commit}"] in commands.calls
    bad = invoke(runtime_of(plugin, git_fake("", rc=128)), ["self", "reviews", "--repo", "/repo", "--base", "nope"])
    assert bad.exit_code == USAGE and "cannot resolve nope and HEAD" in bad.stderr


def test_the_cores_own_writers_run_without_a_review_file_and_are_write_units():
    rt = Runtime(Project(name="p", plugin="none", root=Path(".")), None, {}, {}, fake_providers())
    assert invoke(rt, ["focus", "add", "x"]).exit_code == OK
    assert {u.path for u in core_units()} == {"review verdict", "focus add", "focus done", "alarm ack", "self migrate-state", "ci cancel"}
    from steuermaschine.reviewgraph import reach

    for found in reach(core_units()):  # app.py (or github/cli.py) and the core files it imports, by package path
        assert ("steuermaschine/engine.py" if found.path != "ci cancel" else "steuermaschine/github/cli.py") in found.files, found.path


def test_the_run_lock_policy_a_plugin_hands_in_is_part_of_gate_run():
    from steuermaschine.commands import gate
    from steuermaschine.reviewgraph import reach, reached_by
    from steuermaschine_heinzel.native import lock

    rt = Runtime(Project(name="p", plugin="none", root=Path(".")), None, {}, {}, fake_providers(extra={gate.POLICY: lock.policy}))
    refuse = "steuermaschine_heinzel/native/lock_lib/refuse.py"
    hits = reached_by(reach(write_units(rt)), [f"plugins/heinzel/src/{refuse}", "src/steuermaschine/commands/gate.py"])
    assert hits["gate run"] == ["plugins/heinzel/src/" + refuse, "src/steuermaschine/commands/gate.py"]
    alone = Runtime(Project(name="p", plugin="none", root=Path(".")), None, {}, {}, fake_providers())
    assert "gate run" not in reached_by(reach(write_units(alone)), [f"plugins/heinzel/src/{refuse}"])


def test_the_lint_finds_a_declared_flag_that_disagrees_with_the_changes_line():
    row = {"declared": True, "group": False, "read_only": True, "help": H("x", "Use when testing.", "writes the packet file.", "sm x", "sm go")}
    assert "register it with writes=True" in disagrees(row)
    assert disagrees({**row, "read_only": False, "help": H("x", "Use when testing.", "nothing (read-only).", "sm x", "sm go")})
    assert disagrees({**row, "read_only": False, "help": H("x", "Use when testing.", "nothing without --live; with --live a push.", "sm x", "sm go")}) == ""
    assert disagrees({**row, "declared": False}) == ""


# ----------------------------------------------------------------------------- the engine
def two_stops(p, digests):
    def identify(providers, settings, arg):
        return Subject(key=providers.vcs.head(arg), label="x", fingerprint={"head": providers.vcs.head(arg)}, facts={"worktree": arg})

    steps = [ReviewStop("first", lambda ctx: (digests[0], "Review one.", "/r/one.json"), binds=("head",)),
             Step("local", lambda ctx: "ok", binds=("head",)),
             ReviewStop("second", lambda ctx: (digests[1], "Review two.", "/r/two.json"), binds=("head",))]
    return Pipeline("head", "demo", "Demo.", steps, identify, unit=unit("head demo", two_stops))


def test_each_review_stop_names_file_digest_and_brief_and_a_spent_digest_does_not_answer_the_next(tmp_path):
    p, digests = fake_providers(), ("1" * 64, "2" * 64)
    pl, eng = two_stops(p, digests), Engine("proj", p, out=lambda line: None)
    first = eng.advance(pl, "/wt", Options())
    assert first.review == {"step": "first", "file": "/r/one.json", "sha256": digests[0], "brief": first.review["brief"],
                            "record": f"sm review verdict {digests[0]} --approve --reviewer NAME", "resume": f"sm head demo /wt --approved {digests[0]}"}
    assert any(line.startswith("REVIEW   file   /r/one.json") for line in first.lines())
    assert "File under review: /r/one.json" in p.agents.briefs[first.review["brief"]]
    p.store.put_receipt("verdicts", digests[0], {"verdict": "approve", "reviewer": "reviewer-1"})
    second = eng.advance(pl, "/wt", Options(approved=digests[0]))
    assert second.status == "review" and second.review["step"] == "second" and second.exit_code == OK  # not a refusal


def test_a_step_that_acts_is_recorded_as_running_with_its_pid_before_it_runs():
    import os

    p, seen = fake_providers(), {}

    def identify(providers, settings, arg):
        return Subject(key="k" * 40, label="x", facts={"worktree": arg})

    def slow(ctx):
        seen.update(p.store.load("runs.head.demo", "k" * 40))
        return "done"

    pl = Pipeline("head", "demo", "Demo.", [Step("prepare", slow)], identify)
    Engine("proj", p, out=lambda line: None).advance(pl, "/wt", Options())
    assert seen["status"] == "running" and seen["pid"] == os.getpid() and seen["running"] == "prepare"
    final = p.store.load("runs.head.demo", "k" * 40)
    assert final["status"] == "finished" and "pid" not in final


def test_a_new_subject_for_the_same_worktree_supersedes_the_unfinished_run():
    p = fake_providers()
    pl = two_stops(p, ("1" * 64, "2" * 64))
    eng = Engine("proj", p, out=lambda line: None)
    eng.advance(pl, "/wt", Options())
    old = p.vcs.h
    p.vcs.h = "c" * 40
    eng.advance(pl, "/wt", Options())
    assert p.store.load("runs.head.demo", old)["status"] == "superseded" and p.store.load("runs.head.demo", "c" * 40)["status"] == "review"


def test_superseding_takes_the_older_runs_lock_and_waits_while_it_is_held():
    p = fake_providers()
    pl = two_stops(p, ("1" * 64, "2" * 64))
    eng = Engine("proj", p, out=lambda line: None)
    eng.advance(pl, "/wt", Options())
    old = p.vcs.h
    p.vcs.h = "c" * 40
    p.store.held.add(f"{pl.id}.{old}")  # another process advances the older run right now
    report = eng.advance(pl, "/wt", Options())
    assert report.exit_code == 75 and "the run it supersedes" in report.phase
    assert p.store.load("runs.head.demo", old)["status"] != "superseded" and p.store.load("runs.head.demo", "c" * 40) is None
    p.store.held.discard(f"{pl.id}.{old}")
    eng.advance(pl, "/wt", Options())
    assert p.store.load("runs.head.demo", old)["status"] == "superseded"


def test_superseding_never_waits_on_another_worktrees_run():
    p = fake_providers()
    pl = two_stops(p, ("1" * 64, "2" * 64))
    eng = Engine("proj", p, out=lambda line: None)
    eng.advance(pl, "/other", Options())
    other = p.vcs.h
    p.vcs.h = "d" * 40
    p.store.held.add(f"{pl.id}.{other}")  # a long step of another worktree's run holds its lock
    report = eng.advance(pl, "/wt", Options())
    assert report.exit_code != 75 and p.store.load("runs.head.demo", "d" * 40) is not None


def test_a_waiter_names_the_holder_and_the_lock_stays_busy_while_held(tmp_path):
    import fcntl
    import os
    import subprocess

    from steuermaschine.defaults import FileStore
    from steuermaschine.protocols import Busy

    store = FileStore(tmp_path)
    with store.lock("x"):
        with pytest.raises(Busy) as live:
            FileStore(tmp_path).lock("x").__enter__()
        assert f"pid {os.getpid()}" in live.value.holder and "in " in live.value.holder
    # the recorded pid looks dead, the flock is held: flock is the only truth, no takeover
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    with open(tmp_path / "locks" / "y.lock", "w") as keeper:
        fcntl.flock(keeper, fcntl.LOCK_EX)
        keeper.write(json.dumps({"pid": child.pid, "command": "sm ship .", "since": 0, "cwd": "/wt"}))
        keeper.flush()
        for _ in range(2):
            with pytest.raises(Busy) as held:
                store.lock("y").__enter__()
            assert f"pid {child.pid}" in held.value.holder
    with store.lock("y"):
        pass


def test_a_pipeline_with_a_unit_runs_without_a_review_file_and_is_a_write_unit():
    p = fake_providers()
    pl = two_stops(p, ("1" * 64, "2" * 64))

    class Plugin:
        name = "demo"

        @hookimpl
        def sm_api_version(self):
            return API_VERSION

        @hookimpl
        def sm_pipelines(self, settings):
            return [pl]

    rt = Runtime(Project(name="p", plugin="demo", root=Path("."), plugins=["demo"]), stack_of(Plugin()), Settings({}), _providers=p)
    assert invoke(rt, ["head", "demo", "/wt"]).exit_code == OK  # it stops at its first review stop, a planned stop
    assert "head demo" in {u.path for u in write_units(rt)}


def test_files_are_named_by_package_path_not_install_location(tmp_path):
    # A checkout keeps the plugin under plugins/, an install under venv/.../site-packages: the name of a file must be
    # the same in both, or `sm self reviews` of an installed sm would not match the paths of a diff.
    from steuermaschine.reviewgraph import _name

    for root in ("a-install/site-packages", "z-checkout/src"):
        (tmp_path / root / "pkg").mkdir(parents=True)
        (tmp_path / root / "pkg" / "__init__.py").write_text("")
        (tmp_path / root / "pkg" / "mod.py").write_text("")
    names = {_name(tmp_path / root / "pkg" / "mod.py", {"pkg": tmp_path / root / "pkg"}) for root in ("a-install/site-packages", "z-checkout/src")}
    assert names == {"pkg/mod.py"} and _name(tmp_path / "z-checkout/src/pkg/mod.py", {}) == "pkg/mod.py"  # outside the roots: by `__init__.py`


def test_a_declared_injection_unit_reaches_gate_run_and_unrelated_edits_do_not():
    """zccq: the plugin declares the anchor of what it injects (`sm_provided_units`); the digest of `gate run` then
    covers lock.py and its lib, and a file outside them leaves it alone."""
    from steuermaschine import native as native_mod
    from steuermaschine.app import provided_units, undeclared_injections
    from steuermaschine.commands import gate
    from steuermaschine.reviewgraph import reach, reached_by
    from steuermaschine_heinzel.native import lock

    class Declares:
        def provided_units(self, settings):
            return [native_mod.unit("gate run", lock.policy)]

    rt = Runtime(Project(name="p", plugin="none", root=Path(".")), None, {}, {}, fake_providers(extra={gate.POLICY: lock.policy}))
    rt.plugin = Declares()
    units = provided_units(rt)
    assert [(u.path, u.fn) for u in units] == [("gate run", lock.policy)] and undeclared_injections(rt) == []
    hits = reached_by(reach(units), ["plugins/heinzel/src/steuermaschine_heinzel/native/lock.py", "plugins/heinzel/src/steuermaschine_heinzel/native/go.py"])
    assert hits == {"gate run": ["plugins/heinzel/src/steuermaschine_heinzel/native/lock.py"]}


def test_an_injected_callable_without_a_declared_unit_is_a_lint_finding():
    from steuermaschine.app import provided_units, undeclared_injections
    from steuermaschine.commands import gate
    from steuermaschine_heinzel.native import lock

    rt = Runtime(Project(name="p", plugin="none", root=Path(".")), None, {}, {}, fake_providers(extra={gate.POLICY: lock.policy}))
    assert undeclared_injections(rt) == [f"{gate.POLICY} -> gate run"]
    assert [u.path for u in provided_units(rt)] == ["gate run"]  # still covered (inferred) until it is declared


def test_the_heinzel_plugin_declares_every_injection():
    from steuermaschine.app import undeclared_injections
    from steuermaschine.plugins import stack_of
    from steuermaschine_heinzel.plugin import plugin

    stack = stack_of(plugin)
    settings, _ = stack.validate({}, Path("."))
    rt = Runtime(Project(name="p", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, settings,
                 _providers=stack.providers(settings, fake_providers()))
    assert undeclared_injections(rt) == []
