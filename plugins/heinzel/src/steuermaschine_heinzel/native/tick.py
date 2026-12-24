"""`sm ci watch` and `sm tick`: wait for one run or PR, and the deadline watch.

The logic is in `tick_lib/` (moved): `checks.py` on `hub.py` (the watch of one run or PR), `watch.py` (the deadline
watch), `legacy.py` (marker files of the scripted era, read-only).
This module is the command layer: typed options, the result models, and the binding of the library to this call's providers
and settings. Everything here reads. A crash report or a change of the tool environment is acknowledged with the
core's `sm alarm ack tick:crash` / `sm alarm ack tick:venv`; the tick only reads those acknowledgements.
"""

from __future__ import annotations

import inspect
from datetime import datetime
from pathlib import Path
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import NativeCommand, native, runtime

from .. import state as statedir  # the plugin's state paths
from .go_lib import legacy as state_files
from .tick_lib import checks, hub, legacy, watch

ACK = "heinzel.tick.ack"  # store kind of the former `--ack-*` options: keys `crash` and `venv`, each {"at": seconds}; read only
CORE_ACKS = ("alarms", "acks")  # the core's acknowledged list (`sm alarm ack KEY`): {key: seconds}
ACK_KEYS = {"crash": "tick:crash", "venv": "tick:venv"}
QUEUE_WAITING = ("queued", "ready", "merging")
ALLOWED_VENV_CHANGES = "heinzel.guards.live_uv"  # store kind of `sm guard uv` (guards.LIVE_UV_KIND): one record per allowed live change, {"at": ISO time}


class TickSettings(BaseModel):
    """Settings of the watch, and the deadline watch, a mixin of the plugin's table."""

    tick_poll_seconds: int = Field(30, description="Seconds between two looks at a run or a PR in `ci watch`.")
    tick_watch_timeout_minutes: int = Field(90, description="How long `ci watch` waits when --timeout is not given.")
    tick_diagnostics_dir: Path | None = Field(None, description="Where the system writes crash reports (.ips, .crash); none: crash reports are not read.")
    tick_tool_venv: Path | None = Field(None, description="The live tool environment of the product; a change must be acknowledged. None: not watched.")
    tick_venv_slack_seconds: int = Field(60, description="A change of the tool environment this close to its acknowledgement is not reported.")
    tick_research_dir: Path | None = Field(None, description="Directory with the watch's noise rules (watch-ignore.toml), agent-ids.md and the review-*.md "
                                                            "files; none: no noise rules, no reviewed or agent lists.")


def setting(name: str) -> Any:
    """A setting of this area; before the mixin is part of the plugin's table, its default."""
    value = (runtime().settings or {}).get(name)
    return TickSettings.model_fields[name].default if value is None else value


def providers() -> Any:
    return runtime().providers


def folder(name: str) -> Path | None:
    value = setting(name)
    return Path(str(value)).expanduser() if value else None


def state_dir() -> Path | None:
    """The directory of the marker files (setting legacy_state_dir; none: the project's state directory)."""
    return statedir.dashboard_dir(runtime().settings or {})


def repository() -> str:
    return str((runtime().settings or {}).get("repo") or hub.CORE)


# ----------------------------------------------------------------------------- ci watch
class Watched(Model):
    """How one run or one pull request's checks ended."""

    kind: str  # run | pr
    repository: str
    number: int
    outcome: str  # run: success or its conclusion; pr: green | red | merged | closed; both: timeout
    code: int  # 0 green, 1 red, 2 not done within the timeout
    failed: list[str] = []  # failing jobs (run) or checks (pr)
    tests: list[str] = []  # failing test names from the log
    text: str = ""

    @property
    def exit_code(self) -> int:
        return self.code

    def render(self) -> list[str]:
        return self.text.splitlines()


@native("ci watch", writes=False, replaces=("hz-watch",), help=H(
    "Block until a CI run or a pull request's checks are done; then only the outcome and the failing job and test names.",
    "Use after a push or a re-run, as ONE background wait with a ceiling instead of a polling chain.",
    "nothing (read-only: it reads GitHub every 30 seconds until the run or the checks are done).",
    "sm ci watch 795 --timeout 40     (a plugins PR: sm ci watch 38 --repo plugins)",
    "red: sm ci why PR (then sm ci faillog PR); green: sm head sonar PR",
    "The target is a PR number (below 10,000,000), a run id (above), a pull-request or run URL, or `plugins 38` for a PR of\n"
    "another repository of the project. A bare number means the repository of the worktree you stand in (its origin), else the core\n"
    "repository. The state shown is GitHub's own (`gh pr view --json state,mergeCommit`). The advisory `review` check is ignored. A merged PR counts as green.\n"
    "Exit codes: 0 green, 1 red or closed, 2 not done after --timeout minutes (nothing is cancelled)."))
def ci_watch(target: list[str] = typer.Argument(..., metavar="RUN|PR|URL", help="A PR number, a run id, a URL, or `plugins 38`."),
             repo: str | None = typer.Option(None, "--repo", "-R", metavar="OWNER/NAME", help="The repository of a bare number, OWNER/NAME or a "
                                             "repository word (plugins, acme, sf, core); default: the core repository."),
             timeout: int | None = typer.Option(None, "--timeout", metavar="MINUTES", min=0, help="Give up after this long with exit 2; default 90.")) -> Watched:
    p = providers()
    core = repository()
    hub.bind(hub.Wire(commands=p.commands, clock=p.clock), core)
    checks.POLL = int(setting("tick_poll_seconds"))
    minutes = int(setting("tick_watch_timeout_minutes")) if timeout is None else timeout
    if repo and "/" not in repo:  # a repository word, as in `plugins 38`
        try:
            repo = hub.split_key([repo, "0"])[0]
        except ValueError:
            raise Refuse(f"--repo {repo}: neither OWNER/NAME nor a repository word (plugins, acme, sf, core)", "sm ci watch --help", code=2) from None
    try:
        checks.parse(list(target), core)  # a target that is no PR, URL or run is refused before anything is read
        kind, where, number, code, text = checks.watch(list(target), repo or hub.checkout_repo() or core, minutes)
    except ValueError as no:  # not a number, a URL or a known repository word
        raise Refuse(str(no), "sm ci watch --help", code=2) from None
    return Watched(kind=kind, repository=where, number=int(number), outcome=text.splitlines()[0].split(": ", 1)[1], code=code,
                   failed=checks.FOUND.get("failed", []), tests=checks.FOUND.get("tests", []), text=text)


# ----------------------------------------------------------------------------- tick: the deadline watch
DIGEST: tuple[str, ...] = ()
"""The paths of the registered READ commands whose text lines are the anomaly digest (empty while that digest is not
native). It is a seam for the digest area: name a command here, never bind code. `sm tick` runs each with its
defaults and filters and summarizes their lines as before; a path that is not a registered read command is refused
before anything runs, so the tick stays read-only (review T2)."""


def registered() -> list[Any]:
    """Every native command of the plugin (a seam for tests)."""
    from . import commands

    return [c for c in commands() if isinstance(c, NativeCommand)]


def digest_lines() -> list[str] | None:
    """The lines of the DIGEST commands; None when no digest command is named."""
    if not DIGEST:
        return None
    found = {c.path: c for c in registered()}
    picked = [found.get(path) for path in DIGEST]
    for path, command in zip(DIGEST, picked, strict=True):
        if command is None or command.writes:
            raise Refuse(f"the digest source `{path}` is not a registered read command", "sm tick --help")
    lines: list[str] = []
    for command in picked:
        assert command is not None
        defaults = {name: getattr(p.default, "default", p.default) for name, p in inspect.signature(command.fn).parameters.items()}
        lines += command.fn(**defaults).render()
    return lines

DIGEST_MISSING = "anomaly digest: not read here (PR lines: sm go and sm status; alarms: sm alarm list --check)"


class Tick(Model):
    """What the deadline watch found beyond `go`: new crash reports, a changed tool environment, and the digest lines
    that are an action for the coordinator."""

    status: str  # ok | action
    crashes: list[str] = []  # crash reports newer than the acknowledgement
    venv_warning: str = ""  # the live tool environment changed and nobody acknowledged it
    actions: list[str] = []  # each one is something to act on now
    notes: list[str] = []  # INFO lines
    unreachable: int = 0  # stale or flagged PRs whose owner is not a live agent
    acknowledged: list[str] = []  # what this call acknowledged: crash, venv
    not_read: list[str] = []  # what the watch could not look at
    raw: bool = False
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines


def acknowledged_at(store: Any, key: str) -> float:
    """The latest acknowledgement of `key` (crash, venv): the core's `sm alarm ack tick:KEY`, or a record the former
    `sm tick --ack-*` option left (read only)."""
    old = float((store.load(ACK, key) or {}).get("at") or 0.0)
    try:
        core = float((store.load(*CORE_ACKS) or {}).get(ACK_KEYS[key]) or 0.0)
    except (TypeError, ValueError):
        core = 0.0
    return max(old, core)


def last_allowed_venv_change(store: Any) -> float:
    """When the tool-environment guard last let a change of the live environment through (its records in the store)."""
    latest = 0.0
    for key in store.keys(ALLOWED_VENV_CHANGES):
        try:
            latest = max(latest, datetime.strptime(str((store.load(ALLOWED_VENV_CHANGES, key) or {}).get("at")), "%Y-%m-%dT%H:%M:%S%z").timestamp())
        except ValueError:
            continue
    return latest


def queued_prs(root: Path | None) -> set[int]:
    """Core PR numbers the merge queue still works on (queued, ready or merging)."""
    if root is None:
        return set()
    items = state_files.queue_state(root)["items"]
    return {int(str(i.get("key"))) for i in items if isinstance(i, dict) and str(i.get("key", "")).isdigit() and i.get("status") in QUEUE_WAITING}


@native("tick", writes=False, replaces=("hz-tick",), help=H(
    "The deadline watch: what a tick must look at beyond `sm next`. New crash reports, a changed tool environment, watch actions.",
    "Use at every watch tick, after bare `sm` and its ALERT lines.",
    "nothing (read-only).",
    "sm tick",
    "act on each ACTION line; a crash: investigate, then sm alarm ack tick:crash",
    "Prints one line per finding: `WARN:` (the live tool environment changed), `ACTION:` (P0 NEW CRASH for a new .ips or\n"
    ".crash report; digest lines the noise rules keep), `INFO:`; or one `OK` line that says what was looked at.\n"
    "Alarms, the phase and the open PRs are not repeated here: bare `sm` shows them, ALERT lines first.\n"
    "This command never cancels or defers CI, never notifies, never writes a note and never acknowledges: it only looks.\n"
    "Acknowledge with the core: `sm alarm ack tick:crash` (crash reports) and `sm alarm ack tick:venv` (tool environment).\n"
    "A deadline watch that needs exit 3 on an unacknowledged ALERT runs `sm alarm list --check`; this command always exits 0.\n"
    "Noise rules: watch-ignore.toml in the setting tick_research_dir. --raw prints the lines before the rules."))
def tick(raw: bool = typer.Option(False, "--raw", help="The lines before the noise rules (reviewed and queued PRs already removed).")) -> Tick:
    rt = runtime()
    p, root, research = providers(), state_dir(), folder("tick_research_dir")
    done: list[str] = []
    digest = digest_lines()
    lines = [line for line in digest or [] if not line.startswith("RULES:")]
    try:
        queued = queued_prs(root) if lines else set()
    except (OSError, ValueError, KeyError, TypeError):
        queued = set()
    out = watch.filter_lines(lines, watch.review_files(research) if research else [], queued, watch.agent_ids(research) if research else "") if lines else []
    diagnostics = folder("tick_diagnostics_dir")
    crashes = watch.scan_crashes(str(diagnostics), max(acknowledged_at(p.store, "crash"), legacy.crash_ack(root) if root else 0.0)) if diagnostics else []
    if crashes:
        out.insert(0, watch.crash_line(crashes))
    missing = ([DIGEST_MISSING] if digest is None else []) + ([] if diagnostics else ["crash reports: the setting tick_diagnostics_dir is not set"]) + \
        ([] if folder("tick_tool_venv") else ["tool environment: the setting tick_tool_venv is not set"])
    if raw:
        return Tick(status="action" if out else "ok", crashes=crashes, acknowledged=done, not_read=missing, raw=True, lines=out or ["quiet"])
    cfg = watch.load_cfg(str(research / "watch-ignore.toml") if research else "")
    actions_file = (rt.settings or {}).get("go_pr_actions_file")
    cfg["owned_prs"] = list(set(cfg["owned_prs"]) | watch.pr_actions_holds(str(Path(str(actions_file)).expanduser()) if actions_file else None))
    starved = watch.starved_age(p.commands, p.clock, repository()) if any("starved" in line for line in out) else None
    acts, info = watch.summarize(out, cfg, starved)
    venv = folder("tick_tool_venv")
    warn = watch.live_uv_warning(str(venv), str(legacy.venv_ack(root)) if root else "", str(legacy.venv_allowed(root)) if root else "",
                                 int(setting("tick_venv_slack_seconds")), max(acknowledged_at(p.store, "venv"), last_allowed_venv_change(p.store))) if venv else None
    found = [a for a in acts if a != "OK"]
    actions = [a for a in found if not a.startswith("INFO:")]
    notes = [a for a in found if a.startswith("INFO:")]
    if info:
        notes.append(f"INFO: {info} stale/flagged PRs have no live agent (not actionable here; sm tick --raw)")
    shown = ([warn] if warn else []) + actions
    if not shown:
        shown = ["OK: no new crash report, tool environment unchanged" + ("" if digest is None else ", no watch action") + " (alarms and the ship path: sm go)"]
    shown += notes + [f"NOT READ: {m}" for m in missing]
    return Tick(status="action" if warn or actions else "ok", crashes=crashes, venv_warning=warn or "", actions=actions, notes=notes, unreachable=info,
                acknowledged=done, not_read=missing, lines=shown)

