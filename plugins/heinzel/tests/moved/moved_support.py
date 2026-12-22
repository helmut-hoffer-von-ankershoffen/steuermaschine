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


def unmoved(module) -> bytes:
    """The source of a moved module as it was before the move: without the wiring import and with the plain process
    call. Used to show that the reader this package runs is, wire lines aside, the reviewed recorder."""
    lines = [line for line in Path(module.__file__).read_text().splitlines(keepends=True) if not line.startswith("from . import wire")]
    return "".join(lines).replace("wire.run(", "subprocess.run(").encode()
