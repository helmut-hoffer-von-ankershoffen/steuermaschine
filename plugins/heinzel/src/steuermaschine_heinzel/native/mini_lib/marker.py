"""A stale installation-change marker the Mini's own supervised web server holds (`daemon/mutation-pending.json`).

An automatic apply that fails inside the web server leaves the marker behind with that live process as its owner. The
product archives a marker only once its owner provably ended, so while the web server lives every update refuses
("Another installation change requires recovery"). This module only reads: the marker's exact form, its age, the
boot it was written in, the web job's pid from launchd, that pid's command, and whether Core's lifecycle lock is free
right now (every installation change holds it, exclusively, for its whole life). `stale_web_owner` says whether all of
that names the supervised web server as the owner of an old marker whose change no longer runs; anything else
(a held, missing or unreadable lock included) is left to the product.
"""

from __future__ import annotations

import json
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .gui import LAUNCHCTL

MARKER = "daemon/mutation-pending.json"
LIFECYCLE_LOCK = "daemon/lifecycle.lock"
LOCKF = "/usr/bin/lockf"  # flock(2) through a process: native code never calls fcntl itself
EX_TEMPFAIL = 75  # lockf: the file is locked by another process
LIMIT = 4096
TOKEN = re.compile(r"[a-f0-9]{64}")
BOOT = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
PID_LINE = re.compile(r"^\s*pid = (\d+)\s*$", re.MULTILINE)
SUPERVISED = re.compile(r"\bui\s+serve\b.*\s--supervised(?:\s|$)")
READ_SECONDS = 12


@dataclass(frozen=True)
class Owner:
    pid: int
    boot: str | None
    age: float  # seconds since the marker was written


def state_dir(settings: dict[str, Any]) -> Path | None:
    """The product's state folder: the setting mini_state_dir, else the folder above the updater's state file
    (mini_update_state, `<state>/web/auto-update.json`). None: neither is set, nothing is read."""
    if explicit := settings.get("mini_state_dir"):
        return Path(str(explicit)).expanduser()
    if updater := settings.get("mini_update_state"):
        return Path(str(updater)).expanduser().parent.parent
    return None


def present(path: Path) -> bool:
    return path.is_symlink() or path.exists()


def owner(path: Path, now: float) -> Owner | None:
    """The marker's owner when it is the product's exact `{"token", "pid", "boot"}` record in a regular file."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
            return None
        raw = path.read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    # only the exact bytes Core writes (json.dumps(indent=2) and a newline), as Core's own parse_marker
    if not isinstance(data, dict) or set(data) - {"token", "pid", "boot"} or raw != (json.dumps(data, indent=2) + "\n").encode():
        return None
    token, pid, boot = data.get("token"), data.get("pid"), data.get("boot")
    if (not isinstance(token, str) or not TOKEN.fullmatch(token) or type(pid) is not int or pid <= 1
            or (boot is not None and not (isinstance(boot, str) and BOOT.fullmatch(boot)))):
        return None
    return Owner(pid, boot, now - info.st_mtime)


def stale_web_owner(commands: Any, found: Owner, web_target: str, stale_seconds: float, env: dict[str, str], lock: Path) -> str:
    """Why the marker may NOT be cleared by restarting the web job ("" when it may): every fact must hold."""
    if found.age < stale_seconds:
        return f"it is {int(found.age // 60)} min old, younger than {int(stale_seconds // 60)} min: a change may still run"
    if found.boot is not None:
        boot = commands.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], timeout=READ_SECONDS, env=env)
        if boot.rc or boot.out.strip().lower() != found.boot.lower():
            return "it was not written in this boot (the product recovers that itself) or the boot is unreadable"
    job = commands.run([LAUNCHCTL, "print", web_target], timeout=READ_SECONDS, env=env)
    pids = PID_LINE.findall(job.out) if job.rc == 0 else []
    if pids != [str(found.pid)]:
        return f"its owner pid {found.pid} is not the running web job {web_target.rsplit('/', 1)[-1]}"
    ps = commands.run(["/bin/ps", "-p", str(found.pid), "-o", "command="], timeout=READ_SECONDS, env=env)
    if ps.rc or not SUPERVISED.search(ps.out.strip()):
        return f"its owner pid {found.pid} is not a supervised `ui serve`"
    return lock_free(commands, lock, env)


def lock_free(commands: Any, lock: Path, env: dict[str, str]) -> str:
    """"" when nobody holds Core's lifecycle lock right now: one non-blocking try (lockf -t 0, the file kept, never
    created; exclusive, so a shared holder counts too). A held, missing, linked or unreadable lock is the reason."""
    try:
        regular = stat.S_ISREG(lock.lstat().st_mode)
    except OSError:
        regular = False
    if not regular:
        return f"the lifecycle lock {LIFECYCLE_LOCK} is missing or not a regular file, so a running change cannot be ruled out"
    probe = commands.run([LOCKF, "-k", "-n", "-s", "-t", "0", str(lock), "/usr/bin/true"], timeout=READ_SECONDS, env=env)
    if probe.rc == EX_TEMPFAIL:
        return "a change or a daemon tick holds the lifecycle lock right now"
    if probe.rc:
        return f"the lifecycle lock could not be probed (lockf exited {probe.rc}), so a running change cannot be ruled out"
    return ""


def alive(commands: Any, pid: int, env: dict[str, str]) -> bool:
    """True unless ps says the pid is gone (an unreadable answer counts as alive: fail closed)."""
    res = commands.run(["/bin/ps", "-p", str(pid), "-o", "pid="], timeout=READ_SECONDS, env=env)
    return not (res.rc == 1 and not res.out.strip())
