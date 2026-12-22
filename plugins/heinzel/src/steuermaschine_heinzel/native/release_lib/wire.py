"""The wiring of the moved release code: its records, its checkouts, how a process starts, and the commands that used
to be scripts of their own (the run lock, shipping a PR). Nothing here holds release logic and nothing here starts a
script of the old tool set. The queue's wiring module is the base; this one adds what only the release code needs."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from ... import environment  # moved: the process context is a typed model
from ... import state as statedir
from ..queue_lib import wire as _base
from ..queue_lib.wire import PACKAGE, configure, fresh, module_of, moved, note, records_dir, setting  # noqa: F401 - the moved code's wiring
from ..queue_lib.wire import run as _run
from . import moved_map

_base.MAPS.setdefault("release_lib", moved_map)  # the moved code loads a moved tool by its old file name

RELEASE_WORK = "release-work"  # in the state directory: only this account may write there, unlike a fixed name in /tmp
_conf: dict[str, Path] = {}


def configure_release(release_dir: Path | str | None = None, core_checkout: Path | str | None = None) -> None:
    """Set the release checkout (setting `release_dir`) and the read-only core checkout (`release_core_checkout`).
    A native command calls this before it loads a moved module."""
    _conf.clear()
    for key, value in (("release_dir", release_dir), ("core_checkout", core_checkout)):
        if value:
            _conf[key] = Path(value).expanduser()


def default_release_dir() -> Path:
    """Where the release PR is prepared when no setting names a checkout: `heinzel` in a private folder of the state
    directory. The clone itself is made by a person, never here."""
    folder = statedir.path(RELEASE_WORK)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    return folder / "heinzel"


def release_dir() -> str:
    """The checkout the release PR is prepared in. A native command sets it from its settings; a moved function
    called directly keeps the old variable its tests set."""
    if "release_dir" in _conf:
        return str(_conf["release_dir"])
    return str(setting("release_dir") or environment.state_overrides().release_dir or default_release_dir())


def core_checkout() -> str:
    """A checkout of the core repository that is only read (`git show`, `git log`, `git diff`): the setting
    release_core_checkout; empty when unset (no machine path as a default; the commands that need it refuse first)."""
    return str(_conf.get("core_checkout") or "")




def sm() -> list[str]:
    """This program, as a child process starts it: always an absolute path, since the child may run in another
    working directory (`sm.app.main` makes a relative start path absolute before any directory change)."""
    here = Path(os.path.abspath(sys.argv[0]))
    if here.name in ("sm", "steuermaschine") and here.exists():
        return [str(here)]
    return [shutil.which("sm") or "sm"]


def hint_release() -> None:
    """Let the run lock expect the cut. A missing native runtime or unavailable lock never changes the release."""
    from ..lock import lock_of

    try:
        lock_of().hint_exclusive()
    except (RuntimeError, OSError):
        return


def gate() -> list[str]:
    """The run lock in front of a release's heavy local command or push: a full run, exclusive, under the load bars
    (`sm gate run --full --exclusive -- COMMAND...`); it never takes the fast lane."""
    return [*sm(), "gate", "run", "--full", "--exclusive", "--"]


def ship(pr: int | str) -> list[str]:
    """Guard a PR's diff and queue it: `sm head ship PR`."""
    return [*sm(), "head", "ship", str(pr)]


def run(argv, *args, **kwargs):
    return _run(argv, *args, **kwargs)


def draft_intro(repo: str) -> str:
    """The release intro from the user-facing commit subjects of main since the latest release, by the release train's
    own rule; "" when GitHub cannot be read or nothing is releasable (the caller then asks for --intro)."""
    from ..queue_lib import hzlib
    from ..train_lib import train

    try:
        tag = str((hzlib.ghj("api", f"repos/{repo}/releases/latest", default=None) or {}).get("tag_name") or "")
        compared = hzlib.ghj("api", f"repos/{repo}/compare/{tag}...main", default=None) if tag else None
        commits = (compared or {}).get("commits") or []
        subjects = [s for c in commits for s in train.commit_subjects(c["commit"]["message"])]
    except Exception:  # no draft: the caller refuses and names --intro
        return ""
    releasable = [s for s in subjects if not train.NOT_RELEASABLE.match(s)]
    if not releasable or len(commits) < int((compared or {}).get("total_commits") or 0):  # a cut-off list is no basis for the notes
        return ""
    intro = train.intro_from(releasable)
    hzlib.say(f"ok   intro drafted from {len(releasable)} commit subjects since {tag}: {intro}")
    return intro
