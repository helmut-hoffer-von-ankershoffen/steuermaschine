"""What the moved tests import by name: the loader of a moved tool and the tools directory the old tests knew."""

from pathlib import Path

import pytest
from steuermaschine_heinzel.native.queue_lib import wire

TOOLS = Path(wire.__file__).resolve().parent  # what the old tests called the tools directory: where the moved modules are


# The old tools whose tests are kept but which never moved into the plugin: only these skip for an unknown name. Any
# other unknown name is a rename or a typo in the move tables; a skip there once hid about 100 tests (bead yq82).
NOT_MOVED = frozenset({"hz-ask", "hz-brief", "hz-hour", "hz-next", "hz-watch"})


def load(name: str):
    dotted = wire.module_of(name)
    if dotted is None and name.removesuffix(".py") not in NOT_MOVED:
        pytest.fail(f"{name} is not in the move tables (wire.MAPS) and not in NOT_MOVED: a renamed tool must keep its tests running")
    if dotted is None or not wire.whole(name):
        pytest.skip(f"{name} as a whole has not moved into the plugin (yet, or it belongs to another slice)")
    module = wire.fresh(dotted)
    if hasattr(module, "publish_acceptance"):  # no test writes the public acceptance marker; its own tests use real_
        module.real_publish_acceptance = module.publish_acceptance
        module.publish_acceptance = lambda *_: None
    if hasattr(module, "promote_release"):  # no test edits a public GitHub release; its own tests use real_
        module.real_promote_release = module.promote_release
        module.promote_release = lambda *_: None
    if hasattr(module, "precut_release_pr"):  # no test cuts a release branch before the freeze; its own tests use real_
        module.real_precut_release_pr = module.precut_release_pr
        module.precut_release_pr = lambda *_: None
    return module


def through_sm(rel, monkeypatch, home, *words, verb="drive"):
    """`sm release VERB WORDS` with REL as its step runner: (its exit code, the gap notes it wrote)."""
    from steuermaschine.app import Runtime
    from steuermaschine.config import Project
    from steuermaschine.github.testing import FakeGh
    from steuermaschine.plugins import stack_of
    from steuermaschine.testing import fake_providers, invoke
    from steuermaschine_heinzel.native import driver, release, release_drive, release_read
    from steuermaschine_heinzel.plugin import plugin

    notes = []
    monkeypatch.setattr(release, "runner", lambda: rel)
    monkeypatch.setattr(wire, "require_records", lambda: None)
    monkeypatch.setattr(driver, "require", lambda what: None)
    monkeypatch.setattr(release_drive, "release_history", lambda repo, read: [])
    monkeypatch.setattr(release_drive, "guard", lambda *_: None)  # the version is the test's own
    monkeypatch.setattr(release_read, "release_status", lambda line=False: release_read.ReleaseStatus(active=False))
    monkeypatch.setattr(release.journal, "note", notes.append)
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"release_dir": str(home / "release-work"), "rc_path": "main"}}, Path("."))
    project = Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True)
    done = invoke(Runtime(project, stack, settings, _providers=fake_providers(commands=FakeGh())), ["release", verb, *words])
    return done.exit_code, notes


def unmoved(module) -> bytes:
    """The source of a moved module as it was before the move: without the wiring import and with the plain process
    call. Used to show that the reader this package runs is, wire lines aside, the reviewed recorder."""
    lines = [line for line in Path(module.__file__).read_text().splitlines(keepends=True) if not line.startswith("from . import wire")]
    return "".join(lines).replace("wire.run(", "subprocess.run(").encode()
