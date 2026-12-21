"""Keep the bead tracker of every follower Mac in step with the driver's, without a GitHub login on the follower.

Each Mac holds its own embedded Dolt copy of the tracker (`.beads`). The Dolt remote sync (sync.py) needs a GitHub login
on every Mac; a follower whose token is invalid drifted from the driver (1827 beads against 1523). Every tick the driver:

1. pushes its copy to the Dolt remote (`bd dolt push`);
2. for each follower named in `daemon_tracker_followers` (ssh aliases): lists the follower's beads over ssh, compares
   them with its own, and
   - nothing differs: does nothing;
   - the follower has a bead the driver lacks, or a bead edited later than the driver's: ALARM, nothing is copied (the
     follower holds work the driver would overwrite);
   - otherwise copies the driver's `.beads` directory to the follower (`rsync -a`, without lock files and daemon files);
3. lists the follower again and raises an ALARM when the counts still differ.

It never copies anything to a Mac that is not named, never uses `--delete`, and never runs on a Mac that does not drive.
"""

from __future__ import annotations

import json
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any

LIST = ("list", "--all", "--json", "--limit", "0")
SKIP = ("*.lock", "daemon.*")
REMOTE_PATH = 'PATH="/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin:$PATH"'  # bd is not on a non-interactive ssh PATH


def rows_of(text: str) -> dict[str, str] | None:
    """{bead id: updated_at} from `bd list --json`; None when the text is not that list."""
    try:
        found = json.loads(text)
    except ValueError:
        return None
    found = found if isinstance(found, list) else found.get("issues") if isinstance(found, dict) else None
    if not isinstance(found, list):
        return None
    return {str(r["id"]): str(r.get("updated_at") or "") for r in found if isinstance(r, dict) and r.get("id")}


def later(a: str, b: str) -> bool:
    """A is a later time than B (ISO 8601); an unreadable time is never later."""
    try:
        return datetime.fromisoformat(a.replace("Z", "+00:00")) > datetime.fromisoformat(b.replace("Z", "+00:00"))
    except ValueError:
        return False


def ahead(follower: dict[str, str], driver: dict[str, str]) -> list[str]:
    """What the follower has that the driver lacks: a missing bead, or one edited later."""
    return sorted(i for i, at in follower.items() if i not in driver or later(at, driver[i]))


def remote_dir(root: Path) -> str:
    """The tracker's directory on a follower: the same place below the home directory (`$HOME/...`), else the same path."""
    try:
        return "$HOME/" + root.relative_to(Path.home()).as_posix()
    except ValueError:
        return shlex.quote(str(root))


class Mirror:
    def __init__(self, commands: Any, root: str | Path, env: dict[str, str], followers: list[str]):
        self.commands, self.root, self.env, self.followers = commands, Path(root), env, followers

    def local(self, *args: str, timeout: float = 120) -> tuple[int, str]:
        done = self.commands.run(["bd", *args], cwd=str(self.root), env=self.env, timeout=timeout)
        return int(done.rc), str((done.out or "") + (done.err or "")).strip()

    def listed(self, host: str) -> dict[str, str] | None:
        cmd = f'{REMOTE_PATH}; cd "{remote_dir(self.root)}" && bd {" ".join(LIST)}'
        done = self.commands.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, cmd], timeout=120)
        return rows_of(str(done.out or "")) if done.rc == 0 else None

    def copy(self, host: str) -> tuple[bool, str]:
        argv = ["rsync", "-a", *(f"--exclude={x}" for x in SKIP), "-e", "ssh -o BatchMode=yes -o ConnectTimeout=10",
                f"{self.root}/.beads/", f"{host}:{remote_dir(self.root).replace('$HOME', '~', 1)}/.beads/"]
        done = self.commands.run(argv, timeout=900)
        said = str(done.err or done.out or "").strip().splitlines()
        return done.rc == 0, "" if done.rc == 0 else (said[-1][:160] if said else f"exit {done.rc}")

    def one(self, host: str, mine: dict[str, str]) -> tuple[str, str]:
        """(state, line) for one follower: ok | copied | alarm. The line is empty when nothing happened."""
        theirs = self.listed(host)
        if theirs is None:
            return "alarm", f"ALARM    tracker mirror: {host} did not answer `bd list` over ssh; its tracker was not compared"
        if theirs == mine:
            return "ok", ""
        extra = ahead(theirs, mine)
        if extra:
            shown = ", ".join(extra[:5]) + (f" and {len(extra) - 5} more" if len(extra) > 5 else "")
            return "alarm", (f"ALARM    tracker mirror: {host} holds {len(extra)} bead(s) the driver lacks or has older ({shown}); "
                             f"nothing was copied; compare both trackers by hand, then copy")
        copied, why = self.copy(host)
        if not copied:
            return "alarm", f"ALARM    tracker mirror: the copy to {host} failed: {why}"
        after = self.listed(host)
        if after is None or len(after) != len(mine):
            return "alarm", f"ALARM    tracker mirror: {host} has {'no readable tracker' if after is None else len(after)} beads after the copy, the driver {len(mine)}"
        return "copied", f"tracker mirror: {host} copied from the driver ({len(theirs)} -> {len(after)} beads)"

    def run(self) -> dict[str, tuple[str, str]]:
        """The results by name: `push` and each follower, as (state, line); state is ok, copied or alarm."""
        out: dict[str, tuple[str, str]] = {}
        code, text = self.local("dolt", "push", timeout=300)
        out["push"] = ("ok", "") if code == 0 else ("alarm", f"ALARM    tracker mirror: the driver's `bd dolt push` failed: {(text.splitlines() or [f'exit {code}'])[-1][:160]}")
        code, text = self.local(*LIST)
        mine = rows_of(text) if code == 0 else None
        if mine is None:
            out["driver"] = ("alarm", "ALARM    tracker mirror: the driver's own `bd list` is unreadable; no follower was touched")
            return out
        for host in self.followers:
            out[host] = self.one(host, mine)
        return out
