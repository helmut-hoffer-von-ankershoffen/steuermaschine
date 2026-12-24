"""Keep the bead tracker of every follower Mac in step with the driver's, without a GitHub login on the follower.

Each Mac holds its own embedded Dolt copy of the tracker (`.beads`). The Dolt remote sync (sync.py) needs a GitHub login
on every Mac; a follower whose token is invalid drifted from the driver (1827 beads against 1523). Every tick the driver, after
its own sync (`TrackerSync.tick`, the only place that pushes):

1. for each follower named in `daemon_tracker_followers` (ssh aliases): lists the follower's beads over ssh, compares
   them with its own, and
   - nothing differs: does nothing;
   - the follower has a bead the driver lacks, or a bead edited later than the driver's: nothing is copied (the follower
     holds work the driver would overwrite). It is an ALARM once such an edit is older than GRACE_SECONDS: until then it is on
     its way, with the follower's next push and the driver's next pull;
   - the follower holds writes that the driver has not got (`unsent`: commits, or changes not committed yet; a comment or a label
     does not show in the list): nothing is copied, and the line says that they wait. An ALARM once the oldest is older than
     GRACE_SECONDS, or when the follower does not say;
   - otherwise copies the driver's `.beads` directory to the follower (`rsync -a`, without lock files and daemon files), with
     the driver's head noted in it: what came with the copy is not a write of the follower (`sm work sync --unsent`);
2. lists the follower again and raises an ALARM when the counts still differ.

It never copies anything to a Mac that is not named, never uses `--delete`, and never runs on a Mac that does not drive.
"""

from __future__ import annotations

import contextlib
import json
import shlex
from datetime import datetime
from pathlib import Path

from . import sync

LIST = ("list", "--all", "--json", "--limit", "0")
SKIP = ("*.lock", "daemon.*")
GRACE_SECONDS = 1800.0
LOOK_BACK = 200  # commits of the follower: when the driver has the newest, it has all of them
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


def recent(at: str, now: float) -> bool:
    """AT is less than GRACE_SECONDS ago; an unreadable time is not."""
    try:
        return now - datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() < GRACE_SECONDS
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
    def __init__(self, tracker: sync.TrackerSync, followers: list[str], now: float):
        self.tracker, self.followers, self.now = tracker, followers, now
        self.commands, self.root, self.env = tracker.commands, Path(tracker.root), tracker.env

    def local(self, *args: str, timeout: float = 120) -> tuple[int, str]:
        done = self.commands.run(["bd", *args], cwd=str(self.root), env=self.env, timeout=timeout)
        return int(done.rc), str((done.out or "") + (done.err or "")).strip()

    def listed(self, host: str) -> dict[str, str] | None:
        cmd = f'{REMOTE_PATH}; cd "{remote_dir(self.root)}" && bd {" ".join(LIST)}'
        done = self.commands.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, cmd], timeout=120)
        return rows_of(str(done.out or "")) if done.rc == 0 else None

    def unsent(self, host: str) -> tuple[str, str] | None:
        """(state, line) when the copy would overwrite a write of the follower: a commit the driver has not got, pushed or not, or a
        change without a commit. None when all the follower has is in the driver's tracker. No answer is no permission."""
        db, theirs = self.tracker.database(), None
        if db is not None:
            query = f"(select commit_hash as h, cast(date as char) as at from dolt_log('main') limit {LOOK_BACK}) union all select table_name, '' from dolt_status"
            done = self.commands.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
                                      f'{REMOTE_PATH}; cd "{remote_dir(db)}" && dolt sql -r json -q {shlex.quote(query)}'], timeout=120)
            theirs = sync.sql_rows(str(done.out or "").strip()) if done.rc == 0 else None
        if not theirs:  # a tracker has at least its first commit: an empty answer is none
            return "alarm", f"ALARM    tracker mirror: {host} did not say what it has written; nothing was copied"
        written = {str(row.get("h")): str(row.get("at") or "") for row in theirs}
        commits = ", ".join(f"'{h}'" for h in written if sync.HASH.fullmatch(h))
        here = self.tracker.rows(f"select commit_hash as h from dolt_log('main') where commit_hash in ({commits})") if commits else []
        missing = set(written) - {str(row.get("h")) for row in here or []}
        if not missing:
            return None
        oldest = min(written[h] for h in missing)[:19]
        if recent(f"{oldest}Z", self.now):
            return "waiting", f"tracker mirror: {host} holds writes that are not on the driver yet; they are on their way, nothing was copied over them"
        return "alarm", (f"ALARM    tracker mirror: {host} holds writes {f'since {oldest} UTC ' if oldest else ''}that the driver has not got; nothing was copied over them; "
                         f"on {host}: sm work sync --now")

    def mark(self) -> None:
        """Note the driver's head in its database, before the copy takes it along (sync.MIRRORED). Without it the follower takes
        the driver's unpushed commits for its own and pushes them: no write is lost, so a failure is not one of the copy."""
        db = self.tracker.database()
        found = self.tracker.rows("select hashof('main') as h") if db is not None else None
        head = str(found[0].get("h")) if found else ""
        if db is not None and sync.HASH.fullmatch(head):
            with contextlib.suppress(OSError):
                (db / ".dolt" / sync.MIRRORED).write_text(head + "\n", encoding="utf-8")

    def copy(self, host: str) -> tuple[bool, str]:
        self.mark()
        argv = ["rsync", "-a", *(f"--exclude={x}" for x in SKIP), "-e", "ssh -o BatchMode=yes -o ConnectTimeout=10",
                f"{self.root}/.beads/", f"{host}:{remote_dir(self.root).replace('$HOME', '~', 1)}/.beads/"]
        done = self.commands.run(argv, timeout=900)
        said = str(done.err or done.out or "").strip().splitlines()
        return done.rc == 0, "" if done.rc == 0 else (said[-1][:160] if said else f"exit {done.rc}")

    def one(self, host: str, mine: dict[str, str]) -> tuple[str, str]:
        """(state, line) for one follower: ok | copied | waiting | alarm. The line is empty when nothing happened."""
        theirs = self.listed(host)
        if theirs is None:
            return "alarm", f"ALARM    tracker mirror: {host} did not answer `bd list` over ssh; its tracker was not compared"
        if theirs == mine:
            return "ok", ""
        extra = ahead(theirs, mine)
        if extra and all(recent(theirs[bead], self.now) for bead in extra):
            return "waiting", ""
        if extra:
            shown = ", ".join(extra[:5]) + (f" and {len(extra) - 5} more" if len(extra) > 5 else "")
            return "alarm", (f"ALARM    tracker mirror: {host} holds {len(extra)} bead(s) the driver lacks or has older ({shown}); "
                             f"nothing was copied; compare both trackers by hand, then copy")
        if waits := self.unsent(host):
            return waits
        copied, why = self.copy(host)
        if not copied:
            return "alarm", f"ALARM    tracker mirror: the copy to {host} failed: {why}"
        after = self.listed(host)
        if after is None or len(after) != len(mine):
            return "alarm", f"ALARM    tracker mirror: {host} has {'no readable tracker' if after is None else len(after)} beads after the copy, the driver {len(mine)}"
        return "copied", f"tracker mirror: {host} copied from the driver ({len(theirs)} -> {len(after)} beads)"

    def run(self) -> dict[str, tuple[str, str]]:
        """The results by name: each follower, or `driver` when its own list is unreadable, as (state, line)."""
        out: dict[str, tuple[str, str]] = {}
        code, text = self.local(*LIST)
        mine = rows_of(text) if code == 0 else None
        if mine is None:
            out["driver"] = ("alarm", "ALARM    tracker mirror: the driver's own `bd list` is unreadable; no follower was touched")
            return out
        for host in self.followers:
            out[host] = self.one(host, mine)
        return out
