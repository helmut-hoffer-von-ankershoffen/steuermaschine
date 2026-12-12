"""Fail-closed fencing of the writing jobs (the coordinator convention, "Fencing").

Right before a writing action the job fetches the record (`config/hosts.toml` on `origin/main` of the management
checkout) and acts only if the fetch succeeded, `driver` is this Mac and `epoch` equals the one this process first
drove with. Otherwise it refuses, says why and changes nothing: a Mac that is offline cannot act. No lease timers, no
clock comparison, no grace.

A Mac whose checkout has no hosts file, or one that names no driver, is not coordinated: nothing is fenced.

`fenced(what)` puts the check in front of every GitHub write and `git push` that a job starts, whoever starts it
(`providers.commands` is the one process edge); `allowed(what)` is the check for a step that is not such a process.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse
from steuermaschine.models import Model
from steuermaschine.native import runtime
from steuermaschine.protocols import Result

from . import driver

BRANCH = "main"
REF = f"refs/remotes/origin/{BRANCH}"
# gh subcommands that change nothing; `gh api` is judged by its method. Anything else counts as a write.
READS = frozenset({("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "diff"), ("run", "view"), ("run", "list"), ("run", "download"),
                   ("release", "view"), ("release", "list"), ("release", "download"), ("repo", "view"), ("auth", "status"), ("auth", "token"),
                   ("workflow", "view"), ("workflow", "list")})
FETCH_PAUSES = (2.0, 5.0)  # seconds; jobs that fetch the same ref at once can lose git's ref lock
_EPOCHS: dict[str, int] = {}  # records checkout -> the epoch this process first drove with


class Verdict(Model):
    """Whether this Mac may act now, and why not."""

    allowed: bool
    code: str = ""  # not_driver, stale_epoch, unreachable, refused
    message: str = ""
    fix: str = ""
    record: driver.Driver = driver.Driver()


def records() -> Path | None:
    path = driver.hosts_file()
    return path.parent.parent if path else None


def coordinated(local: driver.Driver) -> bool:
    """The checkout's hosts file names a driver, or is there and unreadable: writing jobs are fenced."""
    return bool(local.driver) or local.unreadable


def fetch(checkout: Path, commands: Any = None) -> driver.Driver:
    """The record on origin, fetched now. Raises Refuse when it cannot be fetched or read."""
    edge = commands or runtime().providers.commands
    run = (edge.inner if isinstance(edge, Guard) else edge).run  # the check itself is a read
    argv = ["git", "-C", str(checkout), "fetch", "--quiet", "--no-tags", "origin", f"+refs/heads/{BRANCH}:{REF}"]
    done = run(argv, timeout=60)
    for pause in FETCH_PAUSES:  # tried again before a write is refused; still fail closed
        if not done.rc:
            break
        runtime().providers.clock.sleep(pause)
        done = run(argv, timeout=60)
    if done.rc:
        said = ((done.err or done.out).strip().splitlines() or [f"exit {done.rc}"])[-1][:160]
        raise Refuse(f"the record cannot be fetched from origin ({said})", "sm coordinator status", code=1)
    shown = run(["git", "-C", str(checkout), "show", f"{REF}:{driver.HOSTS_FILE}"], timeout=30)
    if shown.rc:
        raise Refuse(f"origin/{BRANCH} has no readable {driver.HOSTS_FILE}", "sm coordinator status", code=1)
    try:
        return driver.parse(shown.out, str(checkout / driver.HOSTS_FILE))
    except (ValueError, TypeError) as error:
        raise Refuse(f"{driver.HOSTS_FILE} on origin/{BRANCH} is not a record: {error}", "sm coordinator status", code=1) from error


def judge(record: driver.Driver, what: str, started: int | None) -> Verdict:
    """The rule on a fetched record; STARTED is the epoch the process drove with before, or None."""
    me = record.this or record.hostname
    if not record.driver:
        return Verdict(allowed=False, code="refused", message=f"the record on origin names no driver: {what} does not run", record=record,
                       fix=f"sm coordinator move {record.this or 'NAME'} --yes")
    if record.driver != record.this:
        return Verdict(allowed=False, code="not_driver", message=record.refusal(what), fix=f"sm coordinator move {record.this or 'NAME'} --yes", record=record)
    if started is not None and record.epoch != started:
        return Verdict(allowed=False, code="stale_epoch", record=record, fix=f"sm coordinator move {me} --yes (restarts the jobs)",
                       message=f"epoch is {record.epoch}, this process started with {started}: {what} does not run in a process from before a move")
    return Verdict(allowed=True, record=record)


def verdict(what: str) -> Verdict:
    """Fetch and judge now. Not coordinated (no hosts file, no driver named): allowed, nothing fetched."""
    local = driver.current()
    checkout = records()
    if checkout is None or not coordinated(local):
        return Verdict(allowed=True, record=local)
    try:
        record = fetch(checkout)
    except Refuse as error:
        return Verdict(allowed=False, code="unreachable", message=f"{error.message}: {what} does not run without the record", fix="sm coordinator status",
                       record=local)
    found = judge(record, what, _EPOCHS.get(str(checkout)))
    if found.allowed:
        _EPOCHS.setdefault(str(checkout), record.epoch)
    return found


def require(what: str) -> None:
    """Refuse (exit 1) unless this Mac may act now."""
    found = verdict(what)
    if not found.allowed:
        raise Refuse(found.message, found.fix, code=1)


def is_write(argv: list[str]) -> bool:
    """A process that changes something on the forge: a gh write, a git push or the release script (it pushes and opens
    the PR), also behind the run lock (`... gate run ... -- COMMAND`), as a release pushes."""
    if "gate" in argv and "run" in argv and "--" in argv:
        argv = argv[argv.index("--") + 1:]
    program = Path(argv[0]).name if argv else ""
    if program == "release.sh" or (program == "bash" and argv[1:] and Path(argv[1]).name == "release.sh"):
        return True
    if program == "git":
        return "push" in argv[1:]
    if program != "gh":
        return False
    args = tuple(argv[1:])
    if args[:1] == ("api",):
        from .queue_lib.hzlib import gh_api_method

        return gh_api_method(args).upper() != "GET"
    return args[:2] not in READS


class Guard:
    """`providers.commands` of a fenced job: every write asks the record first; a refused one does not run (exit 1)."""

    def __init__(self, inner: Any, what: str):
        self.inner, self.what = inner, what

    def refusal(self, argv: list[str]) -> str:
        """Why ARGV must not run now; empty when it may."""
        if not is_write(argv):
            return ""
        found = verdict(self.what)
        return "" if found.allowed else f"refused: fenced: {found.message}"

    def run(self, argv: list[str], cwd: str | None = None, timeout: float | None = None, env: dict[str, Any] | None = None) -> Result:
        if why := self.refusal(argv):
            runtime().say(why)
            return Result(1, "", why)
        done: Result = self.inner.run(argv, cwd=cwd, timeout=timeout, env=env)
        return done

    def passthrough(self, argv: list[str], cwd: str | None = None, env: dict[str, Any] | None = None, timeout: float | None = None) -> int:
        if why := self.refusal(argv):
            runtime().say(why)
            return 1
        return int(self.inner.passthrough(argv, cwd=cwd, env=env, timeout=timeout))

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class BinaryGuard(Guard):
    """The Guard of a runner that also reads literal bytes (protocols.BinaryCommands); only reads go that way."""

    def run_bytes(self, argv: list[str], cwd: str, timeout: float, env: dict[str, str], **options: Any) -> tuple[int, bytes]:
        if why := self.refusal(argv):
            return 1, why.encode()
        read: tuple[int, bytes] = self.inner.run_bytes(argv, cwd, timeout, env, **options)
        return read


@contextlib.contextmanager
def fenced(what: str) -> Iterator[None]:
    """Every write of the job WHAT asks the record right before it runs. Outside a native command (a direct call) there
    is no runner to fence; inside a fenced job the outer fence stays."""
    try:
        providers = runtime().providers
    except RuntimeError:
        providers = None
    if providers is None or isinstance(providers.commands, Guard):
        yield
        return
    before = providers.commands
    providers.commands = (BinaryGuard if hasattr(before, "run_bytes") else Guard)(before, what)
    try:
        yield
    finally:
        providers.commands = before
