"""The wiring of the moved release train: this program as a child process, the run lock, notes, the owner
notification, a command line of the batch view. Nothing here holds train logic and nothing here starts a script of
the old tool set."""

from __future__ import annotations

from typing import Any

from ..queue_lib import wire as _base
from ..queue_lib.wire import note, records_dir, run  # noqa: F401 - the moved code's wiring
from ..release_lib.wire import sm
from . import moved_map

_base.MAPS.setdefault("train_lib", moved_map)  # a test asks for the moved train by its old file name

def gate() -> list[str]:
    """The run lock in front of the train's own heavy command (the version probe in the release checkout): a release
    goes ahead of builders and past a hold, as options of `sm gate run` (the lock reads no environment)."""
    return [*sm(), "gate", "run", "--priority", "2", "--hold-exempt", "--"]


def train_run(version: str) -> list[str]:
    """The detached runner of one release: `sm daemon train --run X.Y.Z`."""
    return [*sm(), "daemon", "train", "--run", version]


def notify_owner(text: str) -> bool:
    """Tell the owner through the notifier provider. False outside a native command or when the provider fails."""
    from steuermaschine.native import runtime

    try:
        runtime().providers.notifier.notify("info", "release-train", text)
    except Exception:  # noqa: BLE001
        return False  # a missing or failing notifier is noted, it never stops the train
    return True


def setting(name: str) -> Any:
    """A value of the plugin's settings for the moved train (see queue_lib.wire.setting)."""
    return _base.setting(name)
