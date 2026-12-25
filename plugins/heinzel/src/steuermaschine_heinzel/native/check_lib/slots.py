"""The machine-wide slot pool of the local checks: how many `sm check` runs share one machine.

The old queue let one check run at a time and made the others wait twenty minutes, then fail with 75. Fifteen builders
that finish at once either stalled for hours or, run without a lock, pushed the load past 500. The pool replaces it:

  check slots      max(4, min(cores // 2, memory GB // 5)) files `<dir>/sm-check.slot.N` (`check_slots`: 9 on 18 cores and
                   48 GB, never under 4), each an exclusive `flock` (kernel-held: a crashed run frees it)
  start bar        no check starts at a load over max(30, 2 * cores) (`start_max_load`)
  wait             a run waits in this process for its turn, first come first served, at most `WAIT_SECONDS` (540)
  Core checks      one at a time (`AT_ONCE`, waiting up to `LINE_SECONDS`): on 22 Dec 2026 three checks of three worktrees
                   pushed each other's tests over their limits of 4 and 5 s, and none of them passed for 25 minutes

The wait covers a full pool and a load over the bar. Turns are tickets in `<dir>/sm-check.queue`, each held by a `flock`
(a crashed waiter's ticket is dropped). A run that is still without a slot then is never READY: `pool` yields a `Grant`
whose `deferred` holds the reason, and `sm check` ends with exit 75 (the same command again later). While a command of
the run queues in the run lock the run gives its slot back (`Lease.release`) and takes a free one when it starts
(`Lease.retake`); the queue time counts against the same wait. Of the selected
tests what does not fit five minutes is left to CI, and that receipt names it. There is no simulator slot: sm check starts none.
A granted run lowers its own priority with `nice` (10): the checks of builders never starve the live services of the machine,
and every child process inherits it. macOS `taskpolicy -b` is not used: it confines a run to the efficiency cores, so
Core's timed guards (120 s sessions, 5 s tests) then fail on time with nothing broken (measured again for ckj3b: a
one-file Core head ran out of the 90 s budget 3 times of 3, exit 75, against 38-61 s READY without it).
On a host that runs runner VMs (`tart` in a known place or on PATH, or the gh-vm-runner folder) every command the check
starts but pytest (ruff, pyright, uv sync, the web app's builds and tests, git, ...) runs under `taskpolicy -c utility`
(`Clamped`, installed once by `sm check` on its process runner): a lower scheduler bucket (pri 20; the VMs run at 31), first on
the efficiency cores. `nice` alone changes nothing there: equal loops at nice 0 and 10 got the same time (23 Dec 2026).
pytest runs without it, because Core's rule on CPU time must not depend on the core a test lands on: on an efficiency core a
test needs half as much CPU time again, and 3 of 79 good tests were over the limit. In exchange `-n auto` gets at most VM_WORKERS
workers while a VM works (`vms_work`). Measured with 12 loops for the VMs: each gets 92 % of a core alone, 79 % beside 4 free
workers, 60 % beside 8 free ones, and got 75 % beside 8 clamped ones.
The clamp is not strict priority: under saturation a default-priority process got about 3.5 times the CPU of a clamped one
(review of sm PR 216), so what is clamped runs about 3 times slower on a busy host. The local budget then says so
("slow under the clamp") and exits 75 as for any loaded machine, never a failure of the tree. A command that cannot start
(missing or not executable) is started as is, so its 127/126 stays a usage error (`runlock.failure_class`).
Setting `check_low_priority`: auto, on or off; `sm check` prints one line with the state. Not clamped: `sm check
--push-hook` (Core's hard 120 s / 300 s limits, no exit-75 budget) and the plugins check (no budget).
"""

from __future__ import annotations

import contextlib
import fcntl
import itertools
import os
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from steuermaschine.config import child_environment, environment

from ..lock_lib.machine import Machine, check_slots, machine
from .budget import NoSlot

MIN_START_MAX_LOAD = 30.0
WAIT_SECONDS = 540.0
AT_ONCE = 1  # checks of Core worktrees, each with several test sessions
LINE_SECONDS = 1800.0  # and how long one of them waits for the others
POLL_SECONDS = 1.0


def start_max_load(host: Machine) -> float:
    """No check starts above this 1-minute load: two per core, never under 30."""
    return max(MIN_START_MAX_LOAD, 2.0 * host.cores)


@dataclass
class Lease:
    """The slot of one granted run and what is left of its wait."""

    directory: Path
    kind: str
    slots: int
    wait: float
    fd: int | None = None
    waited: float = 0.0
    gave_up: bool = False  # a command of the run was not admitted within what was left of the wait
    queued_for: Callable[[float], None] = lambda seconds: None

    def left(self) -> float:
        return max(0.0, self.wait - self.waited)

    def queued(self, seconds: float) -> None:
        """Time a command of this run spent in the run lock's queue."""
        self.waited += seconds
        self.queued_for(seconds)

    def release(self) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None

    def refuse(self, reason: str) -> None:
        """A command was not admitted within what was left of the wait: the run ends here."""
        self.gave_up = True
        raise NoSlot(f"the run lock admitted no command within the wait of {self.wait:g} s: {reason}")

    def retake(self) -> None:
        """A free slot again, when there is one. None free: the command runs anyway, its run-lock slot already bounds it,
        and waiting here while holding that slot could deadlock."""
        if self.fd is None and (got := _try(self.directory, self.kind, self.slots)) is not None:
            self.fd = got[1]


@dataclass(frozen=True)
class Grant:
    """The outcome of asking the pool: a slot number, or the reason the run is deferred to CI."""

    kind: str
    slot: int | None = None
    deferred: str = ""
    lease: Lease | None = None

    @property
    def granted(self) -> bool:
        return self.slot is not None


def lower_priority(commands: Any) -> None:
    """Background priority for this process and, by inheritance, everything it starts. Best effort: a failure changes nothing."""
    if environment().pytest_current_test:  # a test never demotes the pytest process itself (as the process runner refuses a push under pytest)
        return
    with contextlib.suppress(OSError):
        os.nice(10)


TART_PLACES = ("/opt/homebrew/bin/tart", "/usr/local/bin/tart", "~/Library/Application Support/gh-vm-runner")
SLOW = "slow under the clamp: taskpolicy -c utility gives busy runner VMs the CPU first (check_low_priority)"


def runs_vms(which: Callable[[str], str | None], exists: Callable[[str], bool]) -> bool:
    """Does this host run runner VMs? `tart` on PATH or in its fixed places, or the runner folder: a check started over
    ssh or launchd has no login PATH, and must not lose the clamp silently."""
    return bool(which("tart")) or any(exists(place) for place in TART_PLACES)


def clamp(mode: str = "auto", which: Callable[[str], str | None] | None = None, exists: Callable[[str], bool] | None = None) -> list[str]:
    """The prefix that starts a check's command below the runner VMs, or none. auto: only where VMs run (`runs_vms`):
    never on a hosted runner, in a VM guest or off macOS. Fails open: without taskpolicy the command runs as is."""
    if which is None:
        if environment().pytest_current_test:  # a test's fake runner never sees the real host's tools
            return []
        which = shutil.which
    exists = exists or (lambda place: Path(place).expanduser().exists())
    if mode == "off" or (mode != "on" and not runs_vms(which, exists)):
        return []
    found = which("taskpolicy")
    return [found, "-c", "utility"] if found else []


def state(prefix: list[str], mode: str) -> str:
    """The one line `sm check` prints about its priority."""
    if prefix:
        return f"sm check: its commands start under taskpolicy -c utility, below the runner VMs, pytest -n auto with at most {VM_WORKERS} workers while they work (check_low_priority={mode})"
    return f"sm check: its commands start at normal priority (check_low_priority={mode}{': no runner VMs or no taskpolicy here' if mode != 'off' else ''})"


def startable(argv: list[str], cwd: str | None = None, env: dict[str, Any] | None = None) -> bool:
    """Would the command start? Only then is it clamped: taskpolicy answers a missing or non-executable command with 66,
    which the run lock would count as a failure of the tree instead of 127/126 (a usage error)."""
    if not argv:
        return False
    name = str(argv[0])
    if "/" in name:
        path = Path(name) if Path(name).is_absolute() else Path(cwd or ".") / name
        return path.is_file() and os.access(path, os.X_OK)
    return shutil.which(name, path=(env if env is not None else child_environment()).get("PATH")) is not None


VM_WORKERS = 4  # pytest workers beside a runner VM that works
WORKERS = "PYTEST_XDIST_AUTO_NUM_WORKERS"
VM_PROCESS, VM_BUSY = "com.apple.Virtualization.VirtualMachine", 50.0  # percent of a core: an idle guest needs a few


def is_pytest(argv: list[str]) -> bool:
    return any(str(word).rsplit("/", 1)[-1] in ("pytest", "py.test") for word in argv)


def vms_work(commands: Any) -> bool:
    """Whether a runner VM on this machine does more than wait. When nobody can tell, it does."""
    done = commands.run(["ps", "-Ao", "pcpu=,comm="], timeout=20)
    if done.rc:
        return True
    rows = [line.split(None, 1) for line in done.out.splitlines() if VM_PROCESS in line]
    return any(float(share.replace(",", ".")) >= VM_BUSY for share, _ in rows)


class Clamped:
    """A process runner that starts every startable command but pytest behind `prefix` (`clamp`), and pytest with fewer workers
    while a VM works; everything else is the wrapped runner's. taskpolicy execs the command in its own process: its exit code, signals and kills reach it unchanged.
    Note: anything that reads argv[0] below this wrapper (a read memo, the test-only push refusal) sees taskpolicy."""

    def __init__(self, commands: Any, prefix: list[str]) -> None:
        self.commands, self.prefix = commands, list(prefix)

    @classmethod
    def of(cls, commands: Any, prefix: list[str]) -> Any:
        return cls(commands, prefix) if prefix and not isinstance(commands, cls) else commands

    def __getattr__(self, name: str) -> Any:
        return getattr(self.commands, name)

    def _argv(self, argv: list[str], cwd: str | None, env: dict[str, Any] | None) -> list[str]:
        return [*self.prefix, *argv] if not is_pytest(argv) and startable(argv, cwd, env) else list(argv)

    def _env(self, argv: list[str], env: dict[str, Any] | None) -> dict[str, Any] | None:
        if not is_pytest(argv) or not vms_work(self.commands):
            return env
        kept = child_environment() if env is None else env
        most = str(kept.get(WORKERS) or "")
        return {**kept, WORKERS: str(min(VM_WORKERS, int(most)) if most.isdigit() else VM_WORKERS)}

    def run(self, argv: list[str], cwd: str | None = None, timeout: float | None = None, env: dict[str, Any] | None = None) -> Any:
        return self.commands.run(self._argv(argv, cwd, env), cwd=cwd, timeout=timeout, env=self._env(argv, env))

    def run_bytes(self, argv: list[str], cwd: str, timeout: float, env: dict[str, str], *, input: bytes | None = None) -> Any:
        return self.commands.run_bytes(self._argv(argv, cwd, env), cwd, timeout, env, input=input)

    def passthrough(self, argv: list[str], cwd: str | None = None, env: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        return self.commands.passthrough(self._argv(argv, cwd, env), cwd=cwd, env=self._env(argv, env), timeout=timeout)


def over(load: float, limit: float) -> str:
    """Why the load forbids a start now, or an empty string: a check does not start over the bar."""
    return f"the 1-minute load {load:.0f} is over {limit:g}" if load > limit else ""


def _try(directory: Path, kind: str, slots: int) -> tuple[int, int] | None:
    for n in range(slots):
        fd = os.open(directory / f"sm-{kind}.slot.{n}", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        return n, fd
    return None


TICKETS = itertools.count()


def _locked_file(path: Path) -> int | None:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def line_dir(directory: Path, kind: str) -> Path:
    """The folder of the tickets. Before #181 `sm-<kind>.queue` was a lock FILE (and before #62 a live one), so it may still
    be one. A file nobody holds is replaced by the folder; a file somebody holds, or one that cannot be opened or removed, is
    left alone and the line is kept in `sm-<kind>.line` instead: never a crash, never another process's lock taken away."""
    path = directory / f"sm-{kind}.queue"
    if not path.is_dir() and (path.exists() or path.is_symlink()):
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            return directory / f"sm-{kind}.line"
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path.unlink()  # still locked by us: no old run holds it
        except OSError:  # BlockingIOError (held) is one
            return directory / f"sm-{kind}.line"
        finally:
            os.close(fd)
    return path


@contextmanager
def _ticket(queue: Path) -> Iterator[Path]:
    """This run's place in the line: a file named by arrival, locked while it waits."""
    try:
        queue.mkdir(parents=True, exist_ok=True)
    except OSError:  # a file took its place between the check and here: the line is kept beside it
        queue = queue.with_suffix(".line")
        queue.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns():020d}-{os.getpid()}-{next(TICKETS):06d}"
    hidden, path = queue / f".{name}", queue / name
    fd = _locked_file(hidden)
    hidden.rename(path)  # visible only once it is locked, so nobody takes it for a dead one
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)
        if fd is not None:
            os.close(fd)


def _first(ticket: Path) -> bool:
    """Whether no live run waits since before this one; the tickets of dead processes are dropped."""
    for other in sorted(p for p in ticket.parent.iterdir() if not p.name.startswith(".")):
        if other.name >= ticket.name:
            break
        fd = _locked_file(other)
        if fd is None:
            return False
        other.unlink(missing_ok=True)
        os.close(fd)
    return True


@contextmanager
def pool(
    directory: Path,
    kind: str = "check",
    say: Callable[[str], None] = lambda text: None,
    wait: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    load: Callable[[], float] = lambda: os.getloadavg()[0],
    demote: Callable[[], None] | None = None,
    host: Machine | None = None,
    at_once: int | None = None,
) -> Iterator[Grant]:
    """Wait for a slot of `kind` in the order of arrival; hold it for the body. A wait that ends without one yields a
    deferred Grant, never an error. `at_once`: fewer slots than the machine would give."""
    directory.mkdir(parents=True, exist_ok=True)
    host = host or machine()
    slots, limit = min(check_slots(host), at_once or check_slots(host)), start_max_load(host)
    started, told = clock(), False
    lease = Lease(directory, kind, slots, wait)
    with _ticket(line_dir(directory, kind)) as ticket:
        while True:
            why = over(load(), limit)
            if not why and _first(ticket) and (got := _try(directory, kind, slots)) is not None:
                lease.fd, lease.waited = got[1], clock() - started
                grant = Grant(kind, slot=got[0], lease=lease)
                break
            if clock() - started >= wait:
                reason = (f"{why}: a {kind} run starts only at or under {limit:g} (waited {wait:g} s)" if why
                          else f"no {kind} slot of {slots} was free within {wait:g} s")
                grant = Grant(kind, deferred=reason)
                break
            if not told:
                say(f"sm check: {why or (f'all {slots} {kind} slots of this machine are busy' if slots > 1 else f'another {kind} runs')}; waiting in line up to {wait:g} s")
                told = True
            sleep(poll)
    try:
        if grant.granted and demote is not None:
            demote()
        yield grant
    finally:
        lease.release()
