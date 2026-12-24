"""Native commands: a function with typed parameters that returns a result model, registered with `@native`.

    @native("queue list", help=H(...))                      # reads only: on as soon as it is merged
    def queue_list(all_: bool = typer.Option(False, "--all")) -> QueueList: ...

    @native("queue add", writes=True, help=H(...))          # writes: takes the writers' lock; reviewed once per promote
    def queue_add(pr: int) -> QueueAdded: ...

    @native("daemon queue", writes=True, tick=True, help=H(...))   # one tick; the core adds --loop SECONDS
    def daemon_queue() -> QueueTick: ...

A plugin returns its commands from the hook `sm_native` (use `collect(module, ...)`). The core builds the command at
`path`, sets `runtime()` for the call, renders the returned model (text: `model.render()`, json: one document) and
exits with `model.exit_code`. A function fails by raising `engine.Refuse` or `engine.Wait`; it never exits or prints
errors itself. Progress goes through `runtime().say(text)` to stderr.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import functools
import inspect
import typing
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any, TypeVar

import typer

from . import WAITING
from .engine import Refuse, Wait
from .helpdoc import H
from .protocols import Providers
from .surface import Default, Renamed, Surface, Verb  # the visible surface, declared next to Group

F = TypeVar("F", bound=Callable[..., Any])

@dataclass(frozen=True)
class NativeCommand:
    path: str  # "queue list": the command path without the program name
    fn: Callable[..., Any]
    help: str
    writes: bool = False  # True: writes state other commands depend on, or anything outside this machine
    tick: bool = False  # True: one tick of a loop; the core adds --loop SECONDS
    writes_if: str = ""  # with writes: the option that makes a run write (`write`); a run without it is a read, no lock, no switch wait
    replaces: tuple[str, ...] = ()  # old tool names this command takes over, for the tool map

    @property
    def model(self) -> Any:
        hint = typing.get_type_hints(self.fn).get("return")
        args = typing.get_args(hint)
        return args[0] if args else hint

    @property
    def models(self) -> list[Any]:
        """Every result model the command can print: the return annotation, through `X | Y`, `X | None` and `list[X]`.
        A command that returns None prints `models.Nothing`."""
        from .models import Model

        found, todo = [], [typing.get_type_hints(self.fn).get("return")]
        while todo:
            hint = todo.pop(0)
            if isinstance(hint, type) and issubclass(hint, Model):
                found.append(hint)
            else:
                todo += [a for a in typing.get_args(hint) if a is not type(None)]
        return found

    def code_files(self) -> list[Any]:
        """The code of this command: the module that defines it and, next to it, the package `<module>_lib` with the
        logic it moved in. `reviewgraph.reach` follows the imports from here (`sm self reviews`)."""
        import sys
        from pathlib import Path

        module = sys.modules.get(self.fn.__module__)
        source = Path(getattr(module, "__file__", "") or "")
        if not source.is_file():
            return []
        lib = source.with_name(source.stem + "_lib")
        return [source, *sorted(p for p in lib.rglob("*.py"))] if lib.is_dir() else [source]


CORE = "steuermaschine"


def _roots(module: str) -> dict[str, Path]:
    """Top-level package name -> its directory, for the first-party packages: core and the command's own package."""
    import sys

    out: dict[str, Path] = {}
    for top in {CORE, module.split(".")[0]}:
        source = getattr(sys.modules.get(top), "__file__", None)
        if source:
            out[top] = Path(source).resolve().parent
    return out


def _module_of(path: Path, roots: dict[str, Path]) -> tuple[str, bool]:
    """(dotted module name, is a package) of a file below one of the roots; ("", False) outside them."""
    for top, root in roots.items():
        try:
            rel = path.resolve().relative_to(root.parent)
        except ValueError:
            continue
        parts = list(rel.with_suffix("").parts)
        if parts[0] != top:
            continue
        if parts[-1] == "__init__":
            return ".".join(parts[:-1]), True
        return ".".join(parts), False
    return "", False


def _resolve(dotted: str, roots: dict[str, Path]) -> Path | None:
    root = roots.get(dotted.split(".")[0])
    if root is None:
        return None
    base = root.parent.joinpath(*dotted.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate.resolve()
    return None


def _imports_of(path: Path, roots: dict[str, Path]) -> list[Path]:
    import ast

    name, package = _module_of(path, roots)
    found: list[Path] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found += [hit for alias in node.names if (hit := _resolve(alias.name, roots))]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                here = name.split(".") if package else name.split(".")[:-1]
                if node.level - 1 > len(here) - 1 or not here[0]:
                    continue
                base = ".".join(here[:len(here) - (node.level - 1)] + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            for alias in node.names:
                hit = _resolve(f"{base}.{alias.name}", roots) if alias.name != "*" else None
                hit = hit or _resolve(base, roots)
                if hit:
                    found.append(hit)
    return found


def _package_path(path: Path) -> str:
    """`steuermaschine/engine.py`: the path below the directory that holds the top-level package."""
    path = Path(path).resolve()
    for parent in path.parents:
        if not (parent / "__init__.py").is_file():
            return str(path.relative_to(parent))
    return path.name


@dataclass(frozen=True)
class Group:
    """Help of a command group ("queue"), in contract form. Without one the core writes a plain one."""

    path: str
    help: str


def native(path: str, *, help: str, writes: bool = False, tick: bool = False, replaces: tuple[str, ...] = (), writes_if: str = "") -> Callable[[F], F]:
    def mark(fn: F) -> F:
        setattr(fn, "__sm_native__", NativeCommand(" ".join(path.split()), fn, help, writes, tick, writes_if, tuple(replaces)))  # noqa: B010
        return fn

    return mark


def collect(*modules: Any) -> list[Any]:
    """Every `@native` function and every `Group` and surface object (or list of renames) in the given modules."""
    out = []
    for module in modules:
        for value in vars(module).values():
            if isinstance(value, Group | Surface | Verb | Renamed | Default):
                out.append(value)
            elif isinstance(value, list) and value and all(isinstance(v, Renamed | Verb) for v in value):
                out += value
            elif getattr(value, "__sm_native__", None) is not None and getattr(value, "__module__", None) == module.__name__:
                out.append(value.__sm_native__)
    return out


# ----------------------------------------------------------------------------- the runtime of one call
@dataclass
class NativeRuntime:
    providers: Providers
    settings: Any  # plugins.Settings: a mapping of every loaded plugin's settings
    project: Any
    say: Callable[[str], None] = field(default=lambda text: typer.echo(text, err=True))
    # every native command of the loaded plugin stack; lets a command look up others (a digest of read commands)
    # without importing the plugin's whole registry, which would put every module into its reach (`sm self reviews`)
    commands: Callable[[], list[Any]] = field(default=list)


_CURRENT: contextvars.ContextVar[NativeRuntime] = contextvars.ContextVar("steuermaschine_native_runtime")


def runtime() -> NativeRuntime:
    """What a native function works with: `.providers`, `.settings`, `.project`, `.say(text)`."""
    try:
        return _CURRENT.get()
    except LookupError:
        raise RuntimeError("runtime() is only available inside a native command; in a test use `with using(...)` or `invoke`") from None


class using:
    """`with using(NativeRuntime(providers, settings, project)):` for calling a native function directly in a test."""

    def __init__(self, rt: NativeRuntime):
        self.rt = rt

    def __enter__(self) -> Any:
        self.token = _CURRENT.set(self.rt)
        return self.rt

    def __exit__(self, *exc: Any) -> Any:
        _CURRENT.reset(self.token)
        return False


# ----------------------------------------------------------------------------- write units
def unit(path: str, anchor: Callable[..., Any]) -> NativeCommand:
    """A write path that is not a `@native` function: a core command, a pipeline. `anchor` is any function of the
    module that holds the code (its module and `<module>_lib` are the unit, imports followed by `reviewgraph.reach`)."""
    return NativeCommand(" ".join(path.split()), anchor, "", writes=True)


# The writers that do not take the writers' lock, by command path: the run lock (`gate run`), which every test run goes
# through. The core alone decides this; a plugin cannot exempt a command of its own.
EXEMPT_PATHS: frozenset[str] = frozenset({"gate run"})


def is_exempt(cmd: Any) -> bool:
    """True when the path of `cmd` is on the core's allowlist (`EXEMPT_PATHS`)."""
    return getattr(cmd, "path", "") in EXEMPT_PATHS


def call(cmd: NativeCommand, **kwargs: Any) -> Any:
    """Run a native command from code (a pipeline step) as on the command line. Options not given take the
    command's defaults; the current `runtime()` is used."""
    for name, param in inspect.signature(cmd.fn).parameters.items():
        default = param.default
        if name in kwargs or default is inspect.Parameter.empty:
            continue
        value = default.default if type(default).__module__.startswith("typer") else default
        if value is ...:
            raise TypeError(f"sm {cmd.path}: {name} is required")
        kwargs[name] = value
    return cmd.fn(**kwargs)


# ----------------------------------------------------------------------------- building the commands
def build(commands: list[Any], rt: Any, emit: Callable[..., Any], fail: Callable[..., Any], ctx_settings: dict[str, Any]) -> typer.Typer | None:
    """One Typer app with every native command at its path. `rt` is the app's Runtime (providers built on first use)."""
    natives = [c for c in commands if isinstance(c, NativeCommand)]
    if not natives:
        return None
    helps = {g.path: g.help for g in commands if isinstance(g, Group)}
    app = typer.Typer(add_completion=False, rich_markup_mode=None)

    @app.callback()
    def root() -> None:
        pass

    groups: dict[tuple[Any, ...], typer.Typer] = {(): app}
    # A path that is a command and also has commands below it (`ci merge-gate`, `ci merge-gate rejudge`): the command
    # runs when the group is called without a subcommand.
    prefixes = {tuple(c.path.split()[:n]) for c in natives for n in range(1, len(c.path.split()))}
    own = {tuple(c.path.split()): c.help for c in natives}
    both = set(own) & prefixes  # such a group shows the command's own help

    def group_for(words: tuple[Any, ...]) -> typer.Typer:
        if words not in groups:
            path = " ".join(words)
            first = next(c.path for c in natives if tuple(c.path.split()[:len(words)]) == words)
            text = (own.get(words) if words in both else None) or helps.get(path) or H(f"{words[-1]}: {len([c for c in natives if tuple(c.path.split()[:len(words)]) == words])} command(s).",
                                        "Use when one of the commands below is what you need.", "nothing by itself; see each command.", f"sm {first}", "sm")
            sub = typer.Typer(help=text, short_help=text.replace("\b", "").strip().splitlines()[0], no_args_is_help=words not in both,
                              context_settings=ctx_settings, rich_markup_mode=None, add_completion=False)
            group_for(words[:-1]).add_typer(sub, name=words[-1])
            groups[words] = sub
        return groups[words]

    for cmd in natives:
        words = tuple(cmd.path.split())
        if words in both:
            group_for(words).callback(invoke_without_command=True)(_group_command(_command(cmd, rt, emit, fail)))
            continue
        group_for(words[:-1]).command(words[-1], help=cmd.help, short_help=cmd.help.replace("\b", "").strip().splitlines()[0],
                                      context_settings=ctx_settings)(_command(cmd, rt, emit, fail))
    return app


def _group_command(run: Callable[..., Any]) -> Callable[..., Any]:
    """The callback of a group that is also a command: it runs the command only when no subcommand was named."""

    def callback(ctx: typer.Context, **kwargs: Any) -> None:
        if ctx.invoked_subcommand is None:
            run(**kwargs)

    params = list(inspect.signature(run).parameters.values())
    ctx_param = inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=typer.Context)
    callback.__signature__ = inspect.Signature([ctx_param, *[q.replace(kind=inspect.Parameter.KEYWORD_ONLY) for q in params]])  # type: ignore[attr-defined]
    return callback


WRITERS_LOCK = "writers.lock"  # in the project's state directory
_WRITERS_HELD: contextvars.ContextVar[tuple[Any, ...]] = contextvars.ContextVar("steuermaschine_writers_lock", default=())
"""The open lock files this run holds, outermost first; None in the place of one that `writers_done` gave back."""
_WRITERS_FILE: contextvars.ContextVar[Path | None] = contextvars.ContextVar("steuermaschine_writers_file", default=None)
"""The writers' lock of the write command that runs, also while it gave the lock back; None outside one."""
_WRITERS_RUN: contextvars.ContextVar[tuple[Any, str, Path | None, float] | None] = contextvars.ContextVar("steuermaschine_writers_run", default=None)
"""The providers of this write run, the release that was live when its process started, the log of the state moves, and when it began."""
STATE_LOG = "state-migrations.log"  # in the project's state directory: one line per state file that a switch moved


@contextlib.contextmanager
def writers_lock(rt: Any, cmd: Any, exclusive: bool = False) -> Iterator[None]:
    """Held by every run of a write command (shared) and by `sm self migrate-state` (exclusive): state files never
    move under a writer, and no writer starts while they move. Not held by a reader, by an exempt writer (the run
    lock: its files keep their inode when they move), or without a project."""
    import fcntl

    project = getattr(rt, "project", None)
    if project is None or not (exclusive or (getattr(cmd, "writes", False) and not is_exempt(cmd))):
        yield
        return
    path = Path(project.home) / WRITERS_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        token, file = _WRITERS_HELD.set((*_WRITERS_HELD.get(), handle)), _WRITERS_FILE.set(None if exclusive else path)
        try:
            yield
        finally:
            _WRITERS_FILE.reset(file)
            _WRITERS_HELD.reset(token)


def writers_done() -> bool:
    """End this run's hold on the writers' lock before the command ends; True when it held one. For a write command
    that has written everything it writes into the project's state and from here on only reads (GitHub, for minutes
    under load) or writes elsewhere: a promote and `sm self migrate-state` then no longer wait for those reads. The
    caller's promise, not checked: nothing after this call writes a state file."""
    import fcntl

    held = _WRITERS_HELD.get()
    if not held or held[-1] is None:
        return False
    fcntl.flock(held[-1], fcntl.LOCK_UN)
    _WRITERS_HELD.set((*held[:-1], None))
    return True


@contextlib.contextmanager
def writers_paused() -> Iterator[None]:
    """Give the writers' lock back for a long part of a write command that writes no state (tests that run for minutes, a
    wait for another process), and take it again after it. The live sm may be switched in between; this process keeps its
    own release. The lock is taken only when no switch is announced (only one that moves state is), and `state_moved` says
    afterwards whether there was one. The caller's promise, not checked: nothing inside writes a state file, and no other
    thread of this command does (they share the lock)."""
    import fcntl

    held = [handle for handle in _WRITERS_HELD.get() if handle is not None]
    for handle in held:
        fcntl.flock(handle, fcntl.LOCK_UN)
    token = _WRITERS_HELD.set(())  # a pause inside this one has nothing to give back, and nothing to take
    try:
        yield
    finally:
        _WRITERS_HELD.reset(token)
        _take_back(held)


def writers_beside() -> contextvars.Context:
    """The context for a thread beside a write command that lives on while the command waits (`writers_paused`): it holds
    nothing of the command's lock, so what it writes goes through `writers_turn`."""
    context = contextvars.copy_context()
    context.run(_WRITERS_HELD.set, ())
    return context


@contextlib.contextmanager
def writers_turn() -> Iterator[None]:
    """The writers' lock for one write, for code that runs for minutes without it: in a pause, or in a thread with the
    context of `writers_beside`. It waits while a switch is announced. Nothing to do where the lock is held already, and
    outside a write command."""
    path = _WRITERS_FILE.get()
    if path is None or any(handle is not None for handle in _WRITERS_HELD.get()):
        yield
        return
    with path.open("a") as handle:  # closing it gives the lock back
        _take_back([handle])
        yield


def _take_back(handles: list[Any]) -> None:
    """Take the writers' lock again after a pause. A switch moves the state in two passes and the lock is free between
    them: what is written there is lost. So, as a new writer does, look for its announcement before and after taking the
    lock, and wait without it while there is one (however long: a command that has begun cannot be refused any more)."""
    import fcntl

    run, told = _WRITERS_RUN.get(), False
    while handles:
        while run and (pid := switch_pending(run[0].commands, run[0].clock.now())) is not None:
            if not told:
                typer.echo(f"sm: waits until the switch of the live sm is over (pid {pid})", err=True)
                told = True
            run[0].clock.sleep(1.0)
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_SH)
        if not run or switch_pending(run[0].commands, run[0].clock.now()) is None:
            return
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_UN)


SWITCH_LATER_LOCK = "switch-later.lock"  # beside the writers' lock


@contextlib.contextmanager
def switch_later() -> Iterator[None]:
    """Ask a switch that moves state to wait for this part of a command, although it gave the writers' lock back: what it does
    for minutes would be for the version before. The switch waits SM_SWITCH_LATER seconds at most (bin/promote_lib.sh), then it
    goes on; the kernel frees the lock when this process ends. A command that holds no writers' lock asks for nothing."""
    import fcntl

    held = [handle for handle in _WRITERS_HELD.get() if handle is not None]
    if not held:
        yield
        return
    with Path(held[0].name).with_name(SWITCH_LATER_LOCK).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        yield


def state_moved() -> bool:
    """Whether another release became live since this process started (`_live_at_start`) and moved the state to other names:
    what this process would write now nobody reads. A switch that moved nothing does not count: this process ends in the
    release it began with. Nor does a release that differs from the one this process runs: that is always so on the
    canary, and in a process that an sm of the release before started."""
    run = _WRITERS_RUN.get()
    if run is None or run[2] is None or _release() == run[1]:
        return False
    try:
        return run[2].stat().st_mtime >= run[3] - SWITCH_SECONDS  # it may have moved between the launcher and the first look
    except OSError:
        return False


@contextlib.contextmanager
def writing(rt: Any, cmd: Any) -> Iterator[int | None]:
    """One write run: the writers' lock (shared) for its whole length, and the pid of a pending switch (None: none, or
    `cmd` does not write). The native wrapper and every pipeline run go through here, so a promote or rollback and
    `sm self migrate-state` see a pipeline (`sm release cut`, `sm head admit`) the same as a typed write command.

    A switch announces itself only for the seconds it needs, so a run that meets one waits it out, without the lock: at
    most SWITCH_SECONDS, then it is refused, as it is when another release moved the state meanwhile (pid 0: it was over
    before this run saw it). A switch that moves nothing announces nothing and holds nobody."""
    if not getattr(cmd, "writes", False) or _WRITERS_HELD.get():  # inside a write run the switch waits for that run
        with writers_lock(rt, cmd):
            yield None
        return
    commands, clock, met = rt.providers.commands, rt.providers.clock, 0
    until = clock.now() + SWITCH_SECONDS
    project = getattr(rt, "project", None)
    token = _WRITERS_RUN.set((rt.providers, _live_at_start(), None if project is None else Path(project.home) / STATE_LOG, clock.now()))
    try:
        while True:
            while (pid := switch_pending(commands, clock.now())) is not None and clock.now() < until:
                met = pid
                clock.sleep(1.0)
            with writers_lock(rt, cmd):
                pid = switch_pending(commands, clock.now())  # announced between the look and the lock: wait again
                if pid is None or clock.now() >= until:
                    yield met if pid is None and state_moved() else pid
                    return
    finally:
        _WRITERS_RUN.reset(token)


SWITCH_SECONDS = 45.0  # above the time a switch may hold new writers back (bin/promote_lib.sh, SM_SWITCH_HOLD)


SWITCH_PENDING = (".cache", "sm-promote-switch-pending")  # under the home directory; bin/promote writes its pid there


def switch_pending(commands: Any, now: float) -> int | None:
    """The pid of a promote that is switching the live sm right now (bin/promote writes "PID UTC-TIME" before it waits
    for running steps and removes it after the switch), or None. Stale and ignored: a file whose pid is gone, and one
    whose pid was reused: the process with that pid started after the file was written (`ps -o etime=` through the
    process runner, now minus the elapsed time). When the start cannot be read the file holds (fail closed)."""
    import os
    from pathlib import Path

    try:
        words = Path.home().joinpath(*SWITCH_PENDING).read_text().split()
        pid = int(words[0])
        os.kill(pid, 0)
    except (OSError, ValueError, IndexError):
        return None
    written = _utc_seconds(words[1]) if len(words) > 1 else None
    done = commands.run(["ps", "-o", "etime=", "-p", str(pid)], timeout=10) if written is not None else None
    elapsed = _elapsed_seconds(done.out) if done is not None and done.rc == 0 else None
    if written is not None and elapsed is not None and now - elapsed > written + SWITCH_START_SLACK_SECONDS:
        return None  # the pid now belongs to a process that started after the promote wrote the file
    return pid


SWITCH_START_SLACK_SECONDS = 2.0  # etime and the file's time have whole seconds; the promote starts before it writes


def _utc_seconds(stamp: str) -> float | None:
    """`2026-11-13T16:00:00Z` (the file's time) as epoch seconds; None when it is not that form."""
    from datetime import datetime

    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def _elapsed_seconds(text: str) -> float | None:
    """`ps -o etime=` (`[[DD-]HH:]MM:SS`) as seconds; None when it is not that form."""
    value = text.strip()
    days, _, clock = value.rpartition("-")
    parts = clock.split(":")
    if not value or len(parts) not in (2, 3) or not all(p.isdigit() for p in parts) or (days and not days.isdigit()):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return float(seconds + int(days or 0) * 86400)


def _release() -> str:
    """Which release the stable pointer names right now ($STEUERMASCHINE_RELEASE is the pointer, set by the launcher)."""
    import os

    from .config import environment

    pointer = environment().steuermaschine_release or ""
    return os.path.realpath(pointer) if pointer else ""


def _live_at_start() -> str:
    """Which release was live when the launcher started this process: it takes over half a second from there to the first
    look, and a switch in between must not go unseen. Now, without a launcher that says it."""
    import os

    from .config import environment

    live, started = _release(), environment().steuermaschine_live or ""
    return os.path.realpath(started) if live and started else live


def _running_release() -> str:
    """The release this process runs: the launcher's pin when there is one, else what the pointer names now."""
    import os

    from .config import environment

    pinned = environment().steuermaschine_pinned or ""
    return os.path.realpath(pinned) if pinned else _release()


def registered(rt: Any) -> list[Any]:
    """Every native command of `rt`'s plugin stack (an app `Runtime`); none without a plugin."""
    plugin = getattr(rt, "plugin", None)
    return list(plugin.native(rt.settings)) if plugin else []


def _command(cmd: NativeCommand, rt: Any, emit: Callable[..., Any], fail: Callable[..., Any]) -> Callable[..., Any]:
    def once(args: Any, kwargs: Any) -> int:
        token = _CURRENT.set(NativeRuntime(rt.providers, rt.settings, rt.project, commands=lambda: registered(rt)))
        try:
            result = cmd.fn(*args, **kwargs)
        except Refuse as no:
            fail(no.message, no.code, hint=no.next_cmd)
        except Wait as wait:
            retry = f"waiting on {wait.waiting_on}; run the same command again"
            fail(wait.message, WAITING, hint=wait.next_cmd or retry)
        finally:
            _CURRENT.reset(token)
        emit(result)
        many = result if isinstance(result, list) else [result]
        return max((getattr(r, "exit_code", 0) or 0 for r in many), default=0)

    @functools.wraps(cmd.fn)
    def command(*args: Any, **kwargs: Any) -> Any:
        loop = kwargs.pop("loop", 0.0) if cmd.tick else 0.0
        release = _running_release()  # before the first tick: a switch during it must end the loop too

        def guarded(first: bool) -> int | None:
            """One run under the writers' lock (shared; `sm self migrate-state` takes it exclusively), unless a switch
            is pending: then a loop skips the tick (None) and a single run waits (exit 75)."""
            reading = cmd.writes_if and not kwargs.get(cmd.writes_if)  # this run only reads: a promote's lock and switch do not hold it
            with writing(rt, dataclasses.replace(cmd, writes=False) if reading else cmd) as pending:
                if pending is not None:
                    if first and not loop:
                        fail(f"a promote (pid {pending}) is switching the live sm: `sm {cmd.path}` writes and waits until it is done", WAITING,
                             hint="nothing was run; run the same command again in a minute")
                    return None
                return once(args, kwargs)

        code = guarded(True) or 0  # a loop skips its ticks while the switch is pending
        while loop > 0:  # a daemon: the same tick again, until the process is stopped
            rt.providers.clock.sleep(loop)
            if _release() != release:  # a promote or rollback switched the install under a running loop
                typer.echo(f"sm {cmd.path}: another release is live now; this loop ends so the service manager starts it on the new one", err=True)
                break
            ran = guarded(False)
            code = code if ran is None else ran
        raise typer.Exit(code)

    # Resolve postponed annotations on the original callback. A second wrapper can lose
    # type hints on Python 3.15, and Typer 0.29.5 reads the signature without eval_str.
    # A literal "list[str]" then looks like a single positional argument.
    sig = inspect.signature(cmd.fn, eval_str=True)
    if cmd.tick:
        extra = inspect.Parameter("loop", inspect.Parameter.KEYWORD_ONLY, annotation=float,
                                  default=typer.Option(0.0, "--loop", metavar="SECONDS", help="Repeat the tick every SECONDS until stopped (for a service manager)."))
        sig = sig.replace(parameters=[*sig.parameters.values(), extra])
        command.__annotations__ = {**getattr(cmd.fn, "__annotations__", {}), "loop": float}
    setattr(command, "__signature__", sig)  # noqa: B010
    return command
