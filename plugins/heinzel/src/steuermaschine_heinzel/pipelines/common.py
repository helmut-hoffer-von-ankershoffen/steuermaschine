"""How a pipeline runs a native command as a step: its result, or a `Refuse` or a `Wait` with what it printed."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from steuermaschine import USAGE, WAITING
from steuermaschine.engine import Ctx, Refuse, Wait
from steuermaschine.native import call

# Tests replace a native command's function here (path -> callable taking the same keyword arguments).
OVERRIDE: dict[str, Callable[..., Any]] = {}


def command(path: str) -> Any:
    """The registered native command at PATH. Looked up in the registry by name, not imported: the commands a
    pipeline composes are their own write units, so `sm self reviews` names a change to one of them as reaching that
    command, not the pipeline."""
    import importlib

    registry = importlib.import_module(__package__.rsplit(".", 1)[0] + ".native")
    found = next((c for c in registry.commands() if getattr(c, "path", None) == path), None)
    if found is None:
        raise Refuse(f"`sm {path}` is not a command of this build: the pipeline cannot run this step", "sm self tree")
    return found


def run(path: str, **kwargs: Any) -> Any:
    """Run `sm PATH` in process with these options and return its result model, whatever its exit code."""
    cmd = command(path)
    if path not in OVERRIDE:
        return call(cmd, **kwargs)
    return OVERRIDE[path](**kwargs)


def ok(path: str, **kwargs: Any) -> Any:
    """Run `sm PATH`; exit 0 returns the result, 75 is a wait, anything else a refusal with what it printed."""
    result = run(path, **kwargs)
    code = getattr(result, "exit_code", 0) or 0
    if code == 0:
        return result
    text = "; ".join(line for line in (result.render() if hasattr(result, "render") else []) if line.strip())[:600]
    if code == WAITING:
        raise Wait(f"sm {path}: {text or 'waiting'}", text or f"sm {path}")
    raise Refuse(f"sm {path} exit {code}: {text or 'no detail'}", code=code if code != USAGE else USAGE)


def need(ctx: Ctx, name: str, why: str) -> str:
    value = str(ctx.inputs.get(name) or "")
    if not value:
        raise Refuse(f"the input '{name}' is missing: {why}. Give it once with --set {name}=VALUE; it is remembered", code=USAGE)
    return value
