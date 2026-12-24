"""The command line. `main()` finds the project, loads its plugin through entry points, builds one command tree
(core commands, the plugin's pipelines as verbs, the plugin's own Typer app merged at the root) and runs it.

Bare `sm` runs `sm go`. Every command has help in contract form (helpdoc.py) and accepts `--format text|json`,
before or after the command (dispatch.py).
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import typer
from pydantic import BaseModel, RootModel

from . import (
    ALARM,
    API_VERSION,
    INTERNAL,
    OK,
    PROG,
    REFUSED,
    USAGE,
    WAITING,
    dispatch,
    helpdoc,
    listopts,
    localtime,
    models,
    naming,
    plugins,
    reviewgraph,
    statemove,
    statsreport,
    subjects,
    surface,
    toolmap,
    usagelog,
    verdicts,
)
from . import config as config_mod
from . import go as go_mod
from . import native as native_mod
from .defaults import Subprocess, core_providers
from .engine import Engine, Options, Pipeline, Refuse
from .helpdoc import H
from .protocols import Busy, Providers

CTX = {"help_option_names": ["-h", "--help"], "max_content_width": 160}
RESERVED = {"self"}  # a plugin cannot replace these
JSON = typer.Option(False, "--json", hidden=True, help="Old spelling of the root option --format json; kept for one release.")
OUT = {"format": "text"}  # set by the root option --format (or SM_FORMAT, or the settings files)


def json_mode(as_json: bool = False) -> bool:
    return as_json or OUT["format"] == "json"


@dataclass
class Runtime:
    """What commands and plugin apps work with. Providers are built on first use, so --help touches nothing."""

    project: config_mod.Project | None
    plugin: plugins.Stack | None  # the loaded plugins of the project, base first
    settings: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, Any] = field(default_factory=dict)  # plugin setting -> where its value came from
    _providers: Providers | None = None
    problem: str = ""  # why there is no project or plugin, for `go` and `self config`
    config_error: bool = False  # a settings file exists and is wrong (as opposed to: there is none)
    plugin_paths: set[Any] = field(default_factory=set)  # top-level names the plugin's own app contributed

    @property
    def providers(self) -> Providers:
        if self._providers is None:
            if self.project is None:
                fail(self.problem or "no project", USAGE)
            base = core_providers(self.project.home, self.project.base)
            self._providers = self.plugin.providers(self.settings, base) if self.plugin else base
        return self._providers

    def engine(self) -> Engine:
        gates = {g.name: g for g in (self.plugin.gates(self.settings) if self.plugin else [])}
        traps = self.plugin.traps(self.settings) if self.plugin else {}
        assert self.project is not None, "engine() needs a project"
        return Engine(self.project.name, self.providers, self.settings, self.project.lanes, gates, traps, out=lambda line: typer.echo(line, err=True),
                      run_step=self.plugin.run_step if self.plugin else None)

    def pipelines(self) -> list[Pipeline]:
        return self.plugin.pipelines(self.settings) if self.plugin else []


@contextlib.contextmanager
def locked(store: Any, name: str) -> Iterator[None]:
    """A read-modify-write of the store under its lock `name`; held by another process: exit 75 (wait, then again)."""
    try:
        with store.lock(name):
            yield
    except Busy as busy:
        fail(f"another process is changing {name}" + (f": {busy.holder}" if busy.holder else ""), WAITING, hint="run the same command again")


def fail(message: str, code: int = REFUSED, hint: str = "") -> NoReturn:
    """Text: one line on stderr. json: one Error object on stdout. Always a non-zero exit."""
    usagelog.reason(message)
    if json_mode():
        typer.echo(models.Error(error=message, code=code, hint=hint).model_dump_json())
    else:
        typer.echo(f"{PROG}: {message}" + (f"\n  {hint}" if hint else ""), err=True)
    raise typer.Exit(code)


def emit(as_json: bool, data: Any, lines: list[str], model: type[BaseModel]) -> None:
    """Text: the lines. json: exactly one JSON document on stdout, validated by `model` (a list: each row; a RootModel:
    the whole value). Every command prints through this or through `emit_result`, so json output is always typed."""
    if not json_mode(as_json):
        typer.echo(localtime.localize("\n".join(lines)))
        return
    rows = isinstance(data, list) and not issubclass(model, RootModel)
    data = [model.model_validate(d).model_dump() for d in data] if rows else model.model_validate(data).model_dump()
    typer.echo(json.dumps(data, sort_keys=True, default=str))


def group(parent: typer.Typer, name: str, purpose: str, when: str, changes: str, example: str, next_: str, hidden: bool = False) -> typer.Typer:
    sub = typer.Typer(help=H(purpose, when, changes, example, next_), short_help=purpose, no_args_is_help=True, context_settings=CTX,
                      rich_markup_mode=None, add_completion=False)
    parent.add_typer(sub, name=name, hidden=hidden)
    return sub


# ----------------------------------------------------------------------------- building the tree
def build(rt: Runtime) -> typer.Typer:
    app = typer.Typer(help=H(
        f"{PROG} (steuermaschine): steer work from a change to a live release; the artificial helmsman for agents and their owner.",
        f"Use at every tick, cold start and context reset: `{PROG} next` prints the ONE next command; bare `{PROG}` lists the commands.",
        "nothing by itself; each command's help has its own Changes: line. Writes outside this machine need --live.",
        f"{PROG} next",
        "the command on the NEXT line, after reading the TRAP line.",
        f"\b\nProject: {rt.project.name + ' (plugin ' + rt.project.plugin + ')' if rt.project else 'none: ' + rt.problem}\n"
        "Exit codes: 0 done or a planned stop, 1 refused, 2 usage, 3 alarm, 70 tool error, 75 waiting (same command again)."),
        context_settings=CTX, rich_markup_mode=None, add_completion=False, no_args_is_help=False)

    @app.callback()
    def root(format_: str | None = typer.Option(None, "--format", metavar="text|json", envvar="SM_FORMAT",
                                                  help="Output of every command: text (default), or json = exactly one JSON document on stdout, progress on stderr.")) -> None:
        if format_ is not None:
            if format_ not in ("text", "json"):
                typer.echo(f"{PROG}: --format is text or json, not '{format_}'", err=True)
                raise typer.Exit(USAGE)
            OUT["format"] = format_

    # ------------------------------------------------------------------ go
    @app.command("go", context_settings=CTX, short_help="Where is the project, and what is the ONE next command?", help=H(
        "Where is the project, and what is the ONE next command? The front door.",
        "Use at every tick, cold start and context reset, and whenever you are unsure what to type next.",
        "nothing (read-only; it reads run states and asks the plugin's read-only probes).",
        f"{PROG} next          (machines: {PROG} next --json)",
        "the command on the NEXT line, after reading the TRAP line."))
    def go(as_json: bool = JSON) -> None:
        run_go(as_json)

    @app.command("next", context_settings=CTX, short_help="Where is the project, and what is the ONE next command?", help=H(
        "Where is the project, and what is the ONE next command? The front door (the dashboard bare `sm` used to print).",
        "Use at every tick, cold start and context reset, and whenever you are unsure what to type next.",
        "nothing (read-only; it reads run states and asks the plugin's read-only probes).",
        f"{PROG} next            (machines: {PROG} next --json)",
        "the command on the NEXT line, after reading the TRAP line."))
    def next_(as_json: bool = JSON) -> None:
        run_go(as_json)

    def run_go(as_json: bool) -> None:
        if rt.project is None:
            report = models.GoReport(phase=f"no project: {rt.problem}", next=f"{PROG} self config").model_dump()
            emit(as_json, report, go_mod.render(report), models.GoReport)
            raise typer.Exit(USAGE)
        p = rt.providers
        report = go_mod.compute(rt.project, p.store, rt.plugin, p, rt.settings)
        emit(as_json, report, go_mod.render(report), models.GoReport)
        raise typer.Exit(ALARM if any(a["level"] == "alert" and not a["acked"] for a in report["alarms"]) else OK)

    @app.command("home", hidden=True, context_settings=CTX, short_help="The commands, grouped, and which machine this is.", help=H(
        "The commands, grouped, with the role of this machine on top: what bare `sm` prints.",
        "Use when you want to see every command at once; bare `sm` runs it.", "nothing (read-only; it runs no command).",
        f"{PROG} home", f"{PROG} next for the ONE next command"))
    def home(as_json: bool = JSON) -> None:
        banner = rt.plugin.banner(rt.settings) if rt.plugin is not None else []
        rows = [r for r in helpdoc.tree(command_tree(rt), PROG, writes_of(rt)) if not r["hidden"] and r["path"] != PROG]
        lines = [*banner, ""] if banner else []
        for row in rows:
            words = row["path"].split()[1:]
            if len(words) == 1:
                lines.append(f"{row['path']:<26}{row['purpose']}" if not row["group"] else f"\n{row['path']} ...  {row['purpose'].split(': ', 1)[-1]}")
            else:
                lines.append(f"  {row['path']:<24}{row['purpose']}")
        lines += ["", f"{PROG} next: the ONE next command.  {PROG} COMMAND -h: what it does.  {PROG} --command-tree: all of it as JSON."]
        emit(as_json, {"banner": banner, "commands": [{"path": r["path"], "purpose": r["purpose"], "group": r["group"]} for r in rows]}, lines, models.Home)

    # ------------------------------------------------------------------ head, release: pipelines as verbs
    words = {"head": ("head: take one head (a commit on a work branch) through the project's pipeline.", "Use when a builder reports a head ready.", "."),
             "release": ("release: take one version through the project's release pipeline.", "Use when a release is due, running or stuck.", "1.2.3")}
    by_subject: dict[str, list[Pipeline]] = {}
    for pl in (rt.pipelines() if rt.project else []):
        by_subject.setdefault(pl.subject, []).append(pl)
    for subject, (purpose, when, _example_arg) in words.items():
        sub = group(app, subject, purpose, when, "nothing by itself; see each command.", f"{PROG} {subject} status", f"{PROG} next")
        _status_command(rt, sub, subject)
        for pl in by_subject.pop(subject, []):
            _pipeline_command(rt, sub, pl)
    for subject, pls in by_subject.items():  # a plugin may name its own subject
        sub = group(app, subject, f"{subject}: pipelines of plugin {rt.plugin.name if rt.plugin else 'none'}.", "Use when the plugin's help says so.", "see each command.",
                    f"{PROG} {subject} status", f"{PROG} next")
        _status_command(rt, sub, subject)
        for pl in pls:
            _pipeline_command(rt, sub, pl)

    # Review stops and focus belong to engine runs. A project whose plugin has no pipeline yet (everything mounted)
    # keeps them out of the listing, so one word never has two meanings on the screen; they still work.
    quiet = rt.project is not None and not rt.pipelines()
    _tools(rt, app)
    _review(rt, app, quiet)
    _focus(rt, app, quiet)
    _alarm(rt, app)
    from .github import cli as github_cli  # generic `ci` and `pr` on the forge / CI providers
    github_cli.register(rt, app)
    _self(rt, app)
    return app


def _status_command(rt: Runtime, sub: typer.Typer, subject: str) -> None:
    @sub.command("status", context_settings=CTX, short_help=f"Every {subject} with a run: where it stands and its next command.", help=H(
        f"Every {subject} with a run: where it stands and its next command.",
        f"Use when `{PROG} next` names more than one {subject}, or to find a run again.",
        "nothing (read-only; it reads the state files only).",
        f"{PROG} {subject} status --json",
        "the NEXT of the row you care about."))
    def status(as_json: bool = JSON, all_: bool = typer.Option(False, "--all", help="Include finished runs.")) -> None:
        # The run store also holds legacy replan archives without a pipeline field.
        rows = [
            s for s in go_mod.run_states(rt.providers.store)
            if isinstance(pipeline := s.get("pipeline"), str) and pipeline.startswith(subject + ".")
            and (all_ or s.get("status") != "finished")
        ]
        lines = [f"{s.get('status', '?'):9} {s.get('label')}  {s.get('phase')}\n          NEXT {s.get('next') or 'nothing runnable now'}" for s in rows]
        emit(as_json, rows, lines or [f"no {subject} in flight"], models.RunState)


def _pipeline_command(rt: Runtime, sub: typer.Typer, pl: Pipeline) -> None:
    steps = " -> ".join(s.name + (" (STOP)" if type(s).__name__ == "ReviewStop" else "*" if s.external else "") for s in pl.steps)
    writes = "; ".join(f"{s.name}: {s.changes}" for s in pl.steps if s.external) or "nothing outside this machine"
    more = (f"\b\nSteps: {steps}\n(* writes outside this machine: runs only with --live. STOP: a different agent must approve a digest.)\n"
            "Resumable: state is kept per subject, arguments are remembered, a step done by hand is adopted.\n"
            + ("Inputs (--set NAME=VALUE, remembered):\n" + "\n".join(f"  {k}: {v}" for k, v in pl.inputs.items()) if pl.inputs else ""))
    cmd = f"{PROG} {pl.subject} {pl.verb}"

    @sub.command(pl.verb, context_settings=CTX, short_help=pl.purpose, help=H(
        pl.purpose, pl.when or f"Use when a {pl.subject} is ready for this pipeline.",
        f"state on this machine; without --live nothing else. With --live: {writes}",
        f"{cmd} {pl.example_arg}", f"the NEXT line it prints; {PROG} next shows it again", more))
    def run(subject: str = typer.Argument(..., metavar=pl.subject.upper(), help="A worktree for a head; a version for a release."),
            live: bool = typer.Option(False, "--live", help="Also run the steps that write outside this machine."),
            dry_run: bool = typer.Option(False, "--dry-run", help="The default, stated: stop before the first step that writes outside this machine."),
            plan: bool = typer.Option(False, "--plan", help="Print every step and its Changes; run and write nothing."),
            approved: str = typer.Option("", "--approved", metavar="SHA256", help="The digest a different agent approved at the review stop."),
            author: str = typer.Option(config_mod.environment().steuermaschine_agent or "coordinator", "--as", metavar="NAME", help="Who drives this run; the reviewer must be someone else."),
            lane: str = typer.Option("", "--lane", help="Lane of a new run (default: default)."),
            set_: list[str] | None = typer.Option(None, "--set", metavar="NAME=VALUE", help="An input of the pipeline; remembered for later runs."),
            as_json: bool = JSON) -> None:
        if live and dry_run:
            fail("--live and --dry-run exclude each other", USAGE)
        inputs = {}
        for pair in set_ or []:
            name, eq, value = pair.partition("=")
            if not eq or name not in pl.inputs:
                fail(f"--set {pair}: expected NAME=VALUE with NAME one of: {', '.join(pl.inputs) or 'none'}", USAGE)
            inputs[name] = value
        writer = None if plan else pl.unit or native_mod.unit(f"{pl.subject} {pl.verb}", _pipeline_command)
        with native_mod.writing(rt, writer) as pending:  # a run holds the writers' lock and waits out a switch, as a typed write does
            if pending is not None:
                fail(f"a promote (pid {pending}) is switching the live sm: `sm {pl.subject} {pl.verb}` writes and waits until it is done",
                     WAITING, hint="nothing was run; run the same command again in a minute")
            with native_mod.using(native_mod.NativeRuntime(rt.providers, rt.settings, rt.project,
                                                              commands=lambda: native_mod.registered(rt))):  # steps call native commands
                report = rt.engine().advance(pl, subject, Options(live=live, plan=plan, approved=approved, author=author, lane=lane, inputs=inputs))
        emit(as_json, report.as_json(), report.lines(), models.RunReport)
        raise typer.Exit(report.exit_code)


def _tools(rt: Runtime, app: typer.Typer) -> None:
    tools = group(app, "tools", "tools: what became of each old tool; what is native, what is not ported yet.",
                  "Use when you are about to type an old tool name, or to see what is still missing.",
                  "nothing (read-only).", f"{PROG} tools gaps", "the command it names, with --help", hidden=rt.project is not None and rt.plugin is None)

    def rows() -> list[Any]:
        raw = [r if isinstance(r, models.ToolMapRow) else models.ToolMapRow.model_validate(r) for r in (rt.plugin.tool_map() if rt.plugin else [])]
        # Only what plugins brought counts as ported: a core command with the same words (`go`, `alarm list`) is the
        # generic one and does not know what the old tool knew. A row served by the core says so with `core = true`.
        tree = command_tree(rt)
        every = {r["path"][len(PROG) + 1:] for r in helpdoc.tree(tree, PROG)}
        ported = {c.path for c in (rt.plugin.native(rt.settings) if rt.plugin else []) if hasattr(c, "fn")}
        ported |= {f"{pl.subject} {pl.verb}" for pl in rt.pipelines()}  # engine pipelines are plugin commands too
        for extra in (rt.plugin.clis(rt) if rt.plugin else []):
            ported |= {r["path"][len(PROG) + 1:] for r in helpdoc.tree(typer.main.get_command(extra), PROG)}
        paths = (ported & every) | {r.path for r in raw if r.core and r.path in every}
        # A row naming a group (`ci one`) is ported when every path of its `requires` is (toolmap.status).
        return toolmap.resolve(raw, paths)

    @tools.command("map", context_settings=CTX, short_help="The whole table: every old tool, its status and its command.", help=H(
        "The whole table: every old tool, its status (native, missing, internal, retired) and its command.",
        "Use when you want the full picture of the port.", "nothing (read-only).", f"{PROG} tools map --status missing", f"{PROG} tools where NAME"))
    def map_(status: str | None = typer.Option(None, "--status", help="Only native, missing, internal or retired."), as_json: bool = JSON) -> None:
        found = [r for r in rows() if status in (None, r.status)]
        order = ("native", "missing", "internal", "retired")
        found.sort(key=lambda r: (order.index(r.status), r.path, r.tool))
        c = toolmap.counts(found)
        lines = [f"{r.tool:<24} {r.status:<9} {(PROG + ' ' + r.path) if r.path else '-':<28} {r.owner if r.status == 'missing' else r.note}" for r in found]
        emit(as_json, [r.model_dump() for r in found], [*lines, f"{len(found)} tools: " + ", ".join(f"{c[k]} {k}" for k in order)], models.ToolMapRow)

    @tools.command("where", context_settings=CTX, short_help="What became of this old tool?", help=H(
        "What became of this old tool: its command, or that it is not ported yet, internal or retired.",
        "Use when you are about to type an old tool name.", "nothing (read-only).", f"{PROG} tools where OLD-NAME", "the command it prints, with --help"))
    def where(name: str = typer.Argument(..., metavar="NAME", help="The old tool name, with or without its prefix."), as_json: bool = JSON) -> None:
        row = toolmap.where(rows(), name)
        if row is None:
            fail(f"{name}: not in the tool map", REFUSED, hint=f"{PROG} tools map lists all")
        emit(as_json, row.model_dump(), [toolmap.describe(row, PROG)], models.ToolMapRow)
        raise typer.Exit(1 if row.status == "missing" else 0)

    @tools.command("gaps", context_settings=CTX, short_help="Old tools that are not ported yet, with the owner of each; exit 1 while there is one.", help=H(
        "Old tools that are not ported yet, with the owner of each; exit 1 while there is one.",
        "Use when you want to see how far the port is; the last line is the burn-down.", "nothing (read-only).", f"{PROG} tools gaps --wrapped", f"{PROG} tools map --status missing"))
    def gaps(wrapped: bool = typer.Option(False, "--wrapped", help="Print only the number of plugin commands outside the @native contract "
                                                                     "(mounted through sm_commands, where a wrapper of an old script could hide); 0 is the goal."),
             callers: list[Path] = typer.Option([], "--callers", metavar="DIR", help="Also list, per missing tool, every file:line under DIR that "
                                                "still names it (read-only, capped); repeat for more repos."),
             as_json: bool = JSON) -> None:
        found = rows()
        if callers:
            found = toolmap.with_callers(found, [c.expanduser() for c in callers])
        result = models.ToolGaps(missing=[r for r in found if r.status == "missing"], counts=toolmap.counts(found), wrapped=len(mounted_commands(rt)))
        if wrapped and not json_mode(as_json):
            typer.echo(str(result.wrapped))
        else:
            emit(as_json, result.model_dump(), result.render(), models.ToolGaps)
        raise typer.Exit(result.exit_code)


def mounted_commands(rt: Runtime) -> list[str]:
    """The commands plugins mount as plain Typer apps (`sm_commands`), by name: outside the `@native` contract, unreviewed,
    so `sm tools gaps --wrapped` counts them."""
    import typer.main

    def leaves(group: Any, prefix: str) -> list[str]:
        out = [f"{prefix}{name}".strip() for name in getattr(group, "commands", {}) if not hasattr(group.commands[name], "commands")]
        return out + [leaf for name, sub in getattr(group, "commands", {}).items() if hasattr(sub, "commands") for leaf in leaves(sub, f"{prefix}{name} ")]

    found: list[str] = []
    for extra in (rt.plugin.clis(rt) if rt.plugin else []):
        found += leaves(typer.main.get_command(extra), "")
    return found


def emit_result(result: Any) -> None:
    """A native command's return value: text = render(), json = one document."""
    many = result if isinstance(result, list) else None
    result = models.Nothing() if result is None else result
    if json_mode():
        typer.echo(json.dumps([r.model_dump(mode="json") for r in many] if many is not None else result.model_dump(mode="json"), sort_keys=True))
    else:  # a model with no lines prints nothing, not an empty line (`sm guard uv` must leave uv's output byte-exact)
        lines = [line for r in many for line in r.render()] if many is not None else ([] if isinstance(result, models.Nothing) else result.render())
        if lines:
            text = "\n".join(lines)
            typer.echo(text if any(getattr(r, "verbatim", False) for r in (many or [result])) else localtime.localize(text))


@contextlib.contextmanager
def core_write(rt: Runtime, path: str) -> Iterator[None]:
    """One write of a core command (`alarm ack`, `review verdict`): the writers' lock and no start during a promote
    switch, as a native write and a pipeline run (l6hk)."""
    with native_mod.writing(rt, native_mod.unit(path, _pipeline_command)) as pending:
        if pending is not None:
            fail(f"a promote (pid {pending}) is switching the live sm: `{PROG} {path}` writes and waits until it is done", WAITING,
                 hint="nothing was written; run the same command again in a minute")
        yield


def _review(rt: Runtime, app: typer.Typer, hidden: bool = False) -> None:
    review = group(app, "review", "review: independent reviews of exact digests.", "Use when a run stopped at a review.",
                   ("verdict writes one receipt on this machine; paid on/off --live sets a CI repository variable; "
                    "list and paid status are read-only."), f"{PROG} review list", "the run's command with --approved SHA256", hidden)

    @review.command("verdict", context_settings=CTX, short_help="Record your verdict on one digest. For the reviewer, never the author.", help=H(
        "Record your verdict on one digest. For the reviewer, never the author.",
        "Use after you reviewed the exact bytes named in a reviewer brief.",
        "writes one verdict on this machine; it cannot be changed afterwards (with --head: once per reviewer and head, and a reject blocks the digest at every head). "
        "--supersede --reason withdraws your own mistaken reject: one more receipt, the reject stays on record, then record a fresh verdict.",
        f"{PROG} review verdict 3f2a...64 --approve --reviewer reviewer-1 --notes \"digest recomputed; scope matches\"",
        "tell the coordinator; they run the pipeline command with --approved SHA256"))
    def verdict(digest: str = typer.Argument(..., metavar="SHA256", help="The digest named in the reviewer brief."),
                approve: bool = typer.Option(False, "--approve", help="The bytes are right: the run may go on."),
                reject: bool = typer.Option(False, "--reject", help="The bytes are wrong: the run stays stopped."),
                reviewer: str = typer.Option(..., "--reviewer", metavar="NAME", help="Who reviewed: your own STEUERMASCHINE_AGENT identity; must differ from the run's author."),
                model: str = typer.Option("", "--model", help="The reviewer's model, recorded as evidence."),
                notes: str = typer.Option("", "--notes", help="What was checked and what was not."),
                head: str = typer.Option("", "--head", metavar="SHA", help="The commit this verdict is for (the brief names it): only a verdict for exactly the head being admitted "
                                         "counts, a reviewer records once per head, and a rejection blocks the digest at every head until the protected bytes change."),
                scope: str = typer.Option("", "--scope", help="The exact operation named by a verified hosted review registration; requires --head."),
                kind: str = typer.Option("", "--kind", metavar="KIND", help="ci_change: a strong review of a commit whose CI paths changed since the last "
                                         "release (the release gate asks for it; needs --model and --notes naming the paths)."),
                supersede: bool = typer.Option(False, "--supersede", help="Withdraw your own reject of this digest (with --head: at that head); needs --reason. "
                                               "Never an approve, never another reviewer's verdict; once per digest verdict."),
                reason: str = typer.Option("", "--reason", metavar="TEXT", help="With --supersede: why the reject was a mistake (recorded)."),
                as_json: bool = JSON) -> None:
        if supersede:
            _supersede(digest, approve or reject or bool(scope or kind), reviewer, reason, head, as_json)
            return
        if approve == reject:
            fail("give exactly one of --approve and --reject", USAGE)
        if kind not in verdicts.KINDS:
            fail(f"--kind {kind}: expected one of {', '.join(k for k in verdicts.KINDS if k)}", USAGE)
        if kind == verdicts.CI_CHANGE and not (model.strip() and notes.strip()):
            fail("a ci_change verdict is a strong review: give --model and --notes naming the CI paths you read", USAGE)
        store = rt.providers.store
        authors = verdicts.authors_of(store, digest, go_mod.run_states(store))
        agent = (config_mod.environment().steuermaschine_agent or "").strip()
        if scope:
            proof = verdicts.scoped_proof(store, digest, head, scope) if head and not kind else {}
            if not proof:
                fail("no verified evidence for this scope, digest and head", USAGE)
            if agent != reviewer:
                fail("the reviewer must run this scoped verdict with their own STEUERMASCHINE_AGENT identity")
            authors.update(proof["authors"])
        if not agent or agent != reviewer.strip():  # the session's identity is the reviewer, never a name typed for someone else
            fail(f"STEUERMASCHINE_AGENT is {agent or 'unset'}, not --reviewer {reviewer}: run the verdict in the reviewer's own session, "
                 "with STEUERMASCHINE_AGENT set to the reviewer's identity")
        if not authors:
            fail(f"no run is waiting for a review of {digest[:12]} and no command registered it (`prepare` does): check the digest in the brief", USAGE)
        if reviewer in authors:
            fail(f"{reviewer} drives the run that produced these bytes: a different agent must review")
        if approve and not scope and (unchecked := verdicts.missing_check(store, digest)):
            fail(unchecked)
        with core_write(rt, "review verdict"):
            data = {"digest": digest, "verdict": "approve" if approve else "reject", "reviewer": reviewer, "model": model, "notes": notes, "at": rt.providers.clock.now()}
            if scope:
                data["scope"] = scope
            if kind:
                data["kind"] = kind
            if head:
                try:
                    verdicts.record_head_verdict(store, digest, head, data)
                except FileExistsError:
                    fail(f"{reviewer} already recorded a verdict for {digest[:12]} at {head[:12]} and it cannot be changed")
                emit(as_json, data, [f"recorded: {data['verdict']} {digest} at {head[:12]} by {reviewer}"], models.Verdict)
                return
            prior = store.get_receipt("verdicts", digest)
            renew = bool(prior and verdicts.superseded(store, digest, prior))  # pfl5: the one fresh verdict after a withdrawn reject
            try:
                store.put_receipt(verdicts.RENEWED if renew else "verdicts", digest, data)
            except FileExistsError:
                fail(f"a verdict for {digest[:12]} is already recorded and cannot be changed: {verdicts.digest_verdict(store, digest)}")
            later = verdicts.deferred_for_digest(store, digest) if approve else ""
            taken = verdicts.taken_over_for_digest(store, digest) if approve else ""
            emit(as_json, data, [f"recorded: {data['verdict']} {digest} by {reviewer}", *([f"{later} (the check of the bound head was not a full local run)"] if later else []),
                                 *([f"check of the bound head: {taken}"] if taken else [])], models.Verdict)

    def _supersede(digest: str, other_flags: bool, reviewer: str, reason: str, head: str, as_json: bool) -> None:
        if other_flags:
            fail("--supersede stands alone: no --approve, --reject, --scope or --kind (record the fresh verdict afterwards)", USAGE)
        if not reason.strip():
            fail("--supersede needs --reason: why the reject was a mistake", USAGE)
        agent = (config_mod.environment().steuermaschine_agent or "").strip()
        if not agent or agent != reviewer.strip():
            fail(f"STEUERMASCHINE_AGENT is {agent or 'unset'}, not --reviewer {reviewer}: only the reviewer, in their own session, withdraws a reject")
        store = rt.providers.store
        with core_write(rt, "review verdict"):
            try:
                data = verdicts.supersede(store, digest, head, reviewer, reason.strip(), rt.providers.clock.now())
            except Refuse as no:
                fail(no.message, REFUSED, hint=no.next_cmd)
            except FileExistsError:
                fail(f"that verdict for {digest[:12]} is already superseded")
        emit(as_json, data, [f"superseded: reject {digest}" + (f" at {head[:12]}" if head else "") + f" by {reviewer}: {data['reason']}",
                             f"record the fresh verdict: {PROG} review verdict {digest} --approve|--reject --reviewer {reviewer}" + (f" --head {head}" if head else "")],
             models.Superseded)

    @review.command("list", context_settings=CTX, short_help="Runs stopped at a review, and the verdict recorded for each digest.", help=H(
        "Runs stopped at a review, and the verdict recorded for each digest.",
        "Use when you wait for a reviewer, or to find the brief again.",
        "nothing (read-only).", f"{PROG} review list --json", "the run's command with --approved SHA256 once a verdict is there"))
    def list_(as_json: bool = JSON) -> None:
        store = rt.providers.store
        rows = []
        for s in go_mod.run_states(store):
            for name, st in s.get("steps", {}).items():
                if st.get("digest"):
                    first = store.get_receipt("verdicts", st["digest"]) or {}
                    v = verdicts.digest_verdict(store, st["digest"]) or {}
                    withdrawn = verdicts.superseded(store, st["digest"], first) if first else None
                    shown = v.get("verdict", "none") if v or not withdrawn else f"{first.get('verdict')} (superseded: {withdrawn.get('reason', '')})"
                    rows.append({"label": s.get("label"), "step": name, "digest": st["digest"], "brief": st.get("brief", ""), "status": st.get("status"),
                                 "verdict": shown, "reviewer": v.get("reviewer", first.get("reviewer", ""))})
        emit(as_json, rows, [f"{r['label']} {r['step']}: {r['digest']} verdict {r['verdict']} {r['reviewer']}  brief {r['brief']}" for r in rows] or ["no review in flight"], models.ReviewWait)

    @review.command("paid", context_settings=CTX, short_help="Switch the paid model review (the Claude Gate review on CI) on or off, or show it.", help=H(
        "Switch the paid model review (the Claude Gate review on CI) on or off, or show it. Dry by default.",
        "Use when the owner turns the paid review on or off. Off: the Gate review skips cleanly (never red); "
        "on: the model review runs again. Repositories: [github] paid_review_repos (empty: [github] repo); variable: [github] paid_review_variable.",
        "status: nothing (read-only). on/off with --live: sets the repository variable (CLAUDE_REVIEW = true or false) in each repository. Without --live: nothing.",
        f"{PROG} review paid off --live", f"{PROG} review paid status"))
    def paid(mode: str = typer.Argument("status", metavar="status|on|off", help="status: show; on: run the paid review; off: skip it cleanly."),
             live: bool = typer.Option(False, "--live", help="Really write the variable."), as_json: bool = JSON) -> None:
        from .github import cli as github_cli
        from .github import paid_review

        if mode not in paid_review.MODES:
            fail(f"'{mode}' is not status, on or off", USAGE, f"{PROG} review paid status")
        settings = github_cli.table(rt, "github")
        commands = rt.providers.commands if rt.project is not None else None
        if commands is None:
            from .defaults import Subprocess

            commands = Subprocess()
        if mode == "status" or not live:
            result = paid_review.switch(commands, settings, mode, live=False)
        else:
            with native_mod.writing(rt, native_mod.unit("review paid", paid_review.unit_anchor)) as pending:
                if pending is not None:
                    fail(f"a promote (pid {pending}) is switching the live sm: `{PROG} review paid` writes and waits until it is done", WAITING,
                         hint="nothing was written; run the same command again in a minute")
                result = paid_review.switch(commands, settings, mode, live=True)
        emit(as_json, result.model_dump(), result.render(), paid_review.PaidReview)
        if result.exit_code:
            raise typer.Exit(result.exit_code)


def _focus(rt: Runtime, app: typer.Typer, hidden: bool = False) -> None:
    focus = group(app, "focus", "focus: the heads or versions the owner declared the critical path.", "Use when the owner names what ships next.",
                  "add and done edit the focus list on this machine; list is read-only.", f"{PROG} focus list", f"{PROG} next", hidden)

    @focus.command("add", context_settings=CTX, short_help="Put one head or version on the critical path.", help=H(
        "Put one head or version on the critical path: `next` ranks it first.", "Use when the owner sets the destination.",
        "the focus list on this machine.", f"{PROG} focus add ~/work/fix-login --for 1.4.0 --note \"blocks the cut\"", f"{PROG} next"))
    def add(key: str = typer.Argument(..., metavar="KEY", help="A worktree path (stored resolved) or a version."),
            for_: str = typer.Option("", "--for", metavar="VERSION", help="The version this entry ships in."),
            note: str = typer.Option("", "--note", help="Why it is on the critical path."),
            as_json: bool = JSON) -> None:
        store = rt.providers.store
        with locked(store, "focus.list"):
            data = go_mod.focus_list(store)
            data[os.path.realpath(os.path.expanduser(key)) if os.path.exists(os.path.expanduser(key)) else key] = {"for": for_, "note": note}
            store.save("focus", "list", data)
        emit(as_json, data, [f"focus: {', '.join(data)}"], models.FocusList)

    @focus.command("done", context_settings=CTX, short_help="Take one entry off the critical path.", help=H(
        "Take one entry off the critical path.", "Use when it shipped or the owner changed course.", "the focus list on this machine.",
        f"{PROG} focus done ~/work/fix-login", f"{PROG} next"))
    def done(key: str = typer.Argument(..., metavar="KEY", help="The entry as `focus list` shows it, or its worktree path."), as_json: bool = JSON) -> None:
        store = rt.providers.store
        with locked(store, "focus.list"):
            data = go_mod.focus_list(store)
            full = os.path.realpath(os.path.expanduser(key))
            if key not in data and full not in data:
                fail(f"{key} is not in focus: {', '.join(data) or 'the list is empty'}", USAGE)
            data.pop(key, None)
            data.pop(full, None)
            store.save("focus", "list", data)
        emit(as_json, data, [f"focus: {', '.join(data) or 'none'}"], models.FocusList)

    @focus.command("list", context_settings=CTX, short_help="The critical path as declared.", help=H(
        "The critical path as declared.", "Use when you are unsure what the owner asked to ship first.", "nothing (read-only).",
        f"{PROG} focus list --json", f"{PROG} next"))
    def list_(as_json: bool = JSON) -> None:
        data = go_mod.focus_list(rt.providers.store)
        emit(as_json, data, [f"{k}  for {v.get('for') or '-'}  {v.get('note', '')}" for k, v in data.items()] or ["no focus declared"], models.FocusList)


def _alarm(rt: Runtime, app: typer.Typer) -> None:
    alarm = group(app, "alarm", "alarm: stalls and failures that need someone now.", f"Use when `{PROG} next` shows an ALERT, and at every tick.",
                  "ack edits the acknowledged list on this machine; list is read-only.", f"{PROG} alarm list", "the command the alarm names")

    def rows() -> list[dict[str, Any]]:
        p = rt.providers
        return go_mod.alarms(p.store, rt.plugin, p, rt.settings, p.clock.now(), rt.project.stall_minutes if rt.project else 15.0)

    @alarm.command("list", context_settings=CTX, short_help="Every alarm that holds now. Exit 3 when an unacknowledged ALERT holds.", help=H(
        "Every alarm that holds now. Exit 3 when an unacknowledged ALERT holds.", "Use at every tick.",
        "nothing (read-only).", f"{PROG} alarm list --json", f"act on it, then {PROG} alarm ack KEY"))
    def list_(as_json: bool = JSON) -> None:
        found = rows()
        emit(as_json, found, [f"{'ACKED' if a['acked'] else a['level'].upper()} {a['key']}: {a['text']}" + (f" -> {a['next']}" if a["next"] else "") for a in found] or ["OK"], models.Alarm)
        raise typer.Exit(ALARM if any(a["level"] == "alert" and not a["acked"] for a in found) else OK)

    @alarm.command("ack", context_settings=CTX, short_help="Acknowledge one alarm: it stays listed, without exit 3.", help=H(
        "Acknowledge one alarm: it stays listed, without exit 3.", "Use after you started acting on it.",
        "the acknowledged list on this machine.", f"{PROG} alarm ack stall:head.ship:3f2a9c1d0b7e", f"{PROG} next"))
    def ack(key: str = typer.Argument(..., metavar="KEY", help="The alarm key as `alarm list` prints it."), as_json: bool = JSON) -> None:
        if key not in {a["key"] for a in rows()}:
            fail(f"no alarm {key} holds now", USAGE)
        store = rt.providers.store
        with core_write(rt, "alarm ack"), locked(store, "alarms.acks"):
            data = store.load("alarms", "acks") or {}
            data[key] = rt.providers.clock.now()
            store.save("alarms", "acks", data)
        emit(as_json, data, [f"acknowledged: {key}"], models.AlarmAcks)


def _self(rt: Runtime, app: typer.Typer) -> None:
    self_ = group(app, "self", "self: the tool about itself; configuration, plugins, help lint, the command tree.",
                  "Use when a command is missing, the wrong project is selected, or you change the tool or a plugin.",
                  "nothing, except migrate-state, which moves state files to the names of this release.", f"{PROG} self config", f"{PROG} next")

    @self_.command("migrate-state", context_settings=CTX, short_help="Move state files to the names of this release, or back.", help=H(
        "Move the state files an earlier release used to the names of this release, in one pass, or back with --back.",
        "Use when a command refuses because state is not migrated; bin/promote runs it before the switch and bin/rollback runs --back.",
        "state files: each old path moves to its new name and becomes a link to it, and pipeline run states move into their subject journals"
        " (--back: the reverse). --check and --list change nothing.",
        f"{PROG} self migrate-state --check", f"{PROG} next"))
    def migrate_state(back: bool = typer.Option(False, "--back", help="Move every new path back to its old name (for an older release)."),
                      check: bool = typer.Option(False, "--check", help="Only say which paths still hold state at the old name; exit 3 if any."),
                      listing: bool = typer.Option(False, "--list", help="Only list every move with its state."),
                      keep: Path | None = typer.Option(None, "--keep", metavar="FILE", help="With --back: the moves that stay: the JSON object `--list --format json` of the target release prints "
                                                     "(its `moves`), or a JSON list of such rows."),
                      wait: int = typer.Option(600, "--wait", metavar="SECONDS", help="How long to wait for running write commands to finish before refusing."),
                      as_json: bool = JSON) -> None:
        if rt.project is None:
            fail("no project: there is no state to migrate", USAGE)
        moves = rt.plugin.state_moves(rt.settings, rt.project.home) if rt.plugin is not None else []
        if keep is not None and back:
            try:
                listed = json.loads(keep.read_text())
            except (OSError, ValueError) as exc:
                fail(f"--keep {keep}: not a readable JSON file: {exc}", USAGE)
            stay = listed.get("moves") if isinstance(listed, dict) else listed
            if not isinstance(stay, list) or not all(isinstance(row, dict) for row in stay):
                fail(f"--keep {keep}: expected the object `self migrate-state --list --format json` prints, or a list of its moves", USAGE)
            kept = {row.get("old") for row in stay}
            moves = [m for m in moves if str(m.old) not in kept]

        def rows() -> list[models.StateMoveRow]:
            return [models.StateMoveRow(old=str(m.old), new=str(m.new), state=_move_state(m)) for m in moves]

        if check or listing:
            found = models.StateMigration(action="list" if listing else "check", moves=rows())
            emit(as_json, found.model_dump(), found.render(), models.StateMigration)
            if check and any(r.state == "old" for r in found.moves):
                raise typer.Exit(ALARM)
            return
        log = rt.project.home / native_mod.STATE_LOG
        log.parent.mkdir(parents=True, exist_ok=True)

        def note(line: str) -> None:
            with log.open("a") as handle:
                handle.write(f"{rt.providers.clock.now():.0f} {line}\n")

        try:
            with _exclusive_writers(rt, wait):
                done = statemove.back(moves, note) if back else statemove.forward(moves, note)
                runs = subjects.unmigrate_runs(rt.project.home) if back else [*subjects.migrate_runs(rt.project.home), *subjects.migrate_singletons(rt.project.home)]
                for line in runs:  # run state <-> subject journals
                    note(line)
                tidied = rt.plugin.journal_migrate(rt.providers, rt.settings) if rt.plugin and not back else []  # it moves nothing: not in the log
                done = [*done, *runs, *tidied]
        except statemove.MigrationError as exc:
            fail(f"state not migrated: {exc}", INTERNAL, hint="nothing moved; fix the named paths, then run it again")
        result = models.StateMigration(action="back" if back else "forward", moves=rows(), done=done)
        emit(as_json, result.model_dump(), result.render(), models.StateMigration)

    @self_.command("config", context_settings=CTX, short_help="The effective settings and where each value came from.", help=H(
        "The effective settings and where each value came from (command line, environment, project file, user file, default).",
        "Use when commands are missing, a setting seems ignored, or state seems to belong to another project.", "nothing (read-only).",
        f"{PROG} --format json self config", f"{PROG} next"))
    def config(as_json: bool = JSON) -> None:
        pr = rt.project
        core: dict[str, dict[str, Any]] = {} if pr is None else {
            "format": {"value": OUT["format"], "source": pr.source_of("format")},
            "project.name": {"value": pr.name, "source": pr.source_of("project", "name")},
            "project.plugin": {"value": pr.plugin, "source": next((src for src in (pr.source_of("project", "plugins"), pr.source_of("project", "plugin")) if src != "default"), "default")},
            "project.base": {"value": pr.base, "source": pr.source_of("project", "base")},
            "lanes": {"value": pr.lanes, "source": pr.source_of("lanes")},
            "alarms.stall_minutes": {"value": pr.stall_minutes, "source": pr.source_of("alarms", "stall_minutes")}}
        if pr is not None:
            from .github import cli as github_cli

            for table, model in github_cli.TABLES.items():
                values = github_cli.table(rt, table)
                env = config_mod.prefixed(f"SM_{table.upper()}__")
                for key in model.model_fields:
                    source = f"environment SM_{table.upper()}__{key.upper()}" if key in env else pr.source_of(table, key)
                    core[f"{table}.{key}"] = {"value": values[key], "source": source}
        def secret(v: Any) -> Any:
            return "**********" if type(v).__name__.startswith("Secret") else v

        data: dict[str, Any] = {"project": pr.name if pr else None, "plugin": pr.plugin if pr else None, "plugin_loaded": rt.plugin is not None, "problem": rt.problem,
                "root": str(pr.root) if pr else None, "home": str(pr.home) if pr else None, "api": API_VERSION, "installed_plugins": plugins.available(),
                "core": core, "settings": {f"{n}.{k}": {"value": secret(v), "source": rt.sources.get(f"{n}.{k}", "default")}
                                           for n, table in getattr(rt.settings, "tables", {}).items() for k, v in table.items()}
                | {k: {"value": None, "source": source} for k, source in rt.sources.items() if source.startswith(plugins.RETIRED)},
                "environment": config_mod.environment_sources()}
        lines = [f"project: {data['project']}   plugin: {data['plugin']} ({'loaded' if data['plugin_loaded'] else 'NOT loaded: ' + rt.problem})",
                 f"config root: {data['root']}   state: {data['home']}   plugin API: {API_VERSION}   installed plugins: {', '.join(data['installed_plugins']) or 'none'}"]
        lines += [f"  {k} = {v['value']!r}   [{v['source']}]" for k, v in core.items()]
        lines += [f"  {k} = {v['value']!r}   [{v['source']}]" for k, v in data["settings"].items()]
        lines += [f"  ${k} = {v['value']!r}   [{v['source']}]" for k, v in data["environment"].items() if v["value"] is not None]
        emit(as_json, data, lines, models.EffectiveConfig)

    @self_.command("schema", context_settings=CTX, short_help="The JSON Schema of one result model, or the list of models.", help=H(
        "The JSON Schema of one result model, or the list of models.",
        "Use when you write a program, a dashboard or an MCP tool that reads `--format json` output.", "nothing (read-only).",
        f"{PROG} self schema GoReport", f"{PROG} --format json go"))
    def schema(name: str | None = typer.Argument(None, metavar="[MODEL]", help="A model name; without it, the list of models."), as_json: bool = JSON) -> None:
        known = dict(models.MODELS)
        for cmd in natives(rt):  # the result models of native commands
            for model in getattr(cmd, "models", []):
                known[model.__name__] = model
        if name is None:
            emit(as_json, sorted(known), [f"{n}: {(m.__doc__ or '').strip().splitlines()[0] if m.__doc__ else ''}" for n, m in sorted(known.items())], models.ModelNames)
            return
        if name not in known:
            fail(f"no model {name}", USAGE, f"one of: {', '.join(sorted(known))}")
        found = known[name].model_json_schema()
        emit(as_json, found, [json.dumps(found, indent=1, sort_keys=True)], models.JsonSchema)

    @self_.command("stats", context_settings=CTX, short_help="How the tool itself is used: calls, durations, refusals, gate time, top friction.", help=H(
        "How `sm` itself is used: calls, p50/p95 durations, refusals, reruns, flaky commands, gate time, top friction.",
        "Use at the start of each day to find what to improve in the tooling; a repeated refusal of one command is a signal that someone routes by hand.",
        "nothing (read-only; it reads invocations.jsonl in the state directory and the run lock's history file; reports unchanged reruns and likely flaky tests by tree SHA).",
        f"{PROG} self stats --since 7d", "file an issue for each Top friction line"))
    def stats(since: str = typer.Option("1d", "--since", metavar="1d|7d|30d", help="The window to report: the last 1, 7 or 30 days."),
              calls: bool = typer.Option(False, "--calls", help="Calls per command over 30 days (or --since), every command listed; says whether the counts are trusted."),
              as_json: bool = JSON) -> None:
        if since not in statsreport.WINDOWS:
            fail(f"--since is 1d, 7d or 30d, not '{since}'", USAGE)
        if rt.project is None:
            fail("no project: there is no state to read", USAGE)
        home = rt.project.home
        if calls:
            paths = {r["path"].removeprefix(PROG).strip(): r["hidden"] for r in helpdoc.tree(command_tree(rt), PROG) if not r["group"]}
            counted = statsreport.calls(statsreport.read_calls(home / usagelog.CALLS), paths, 30 if since == "1d" else statsreport.WINDOWS[since],
                                        same=surface_names(rt, paths))
            emit(as_json, counted.model_dump(), counted.render(), statsreport.CallsReport)
            return
        from .commands import gate as gate_commands  # the run lock's own history file, wherever the project's policy keeps it (bead cnk5)

        history = gate_commands.history_file(rt)
        report = statsreport.build(statsreport.read_lines(home / usagelog.FILE), statsreport.read_lines(history) if history else [], since)
        emit(as_json, report.model_dump(), report.render(), statsreport.StatsReport)

    @self_.command("gates", context_settings=CTX, short_help="The gates of this project and what each one means.", help=H(
        "The gates of this project: the named conditions a pipeline step needs right before it acts.",
        "Use when a step refused with `gate ... does not hold`.", "nothing (read-only).",
        f"{PROG} self gates", "fix what the gate names, then the pipeline command again"))
    def gates(as_json: bool = JSON) -> None:
        found = rt.plugin.gates(rt.settings) if rt.plugin else []
        emit(as_json, [{"name": g.name, "describe": g.describe} for g in found], [f"{g.name}: {g.describe}" for g in found] or ["this project has no gates"], models.GateRow)

    @self_.command("reviews", context_settings=CTX, short_help="Which write commands the diff since the last promoted commit reaches.", help=H(
        "Which write commands the diff since the last promoted commit reaches: the paths whose code it changes, each with\n"
        "the changed files it covers, and the changed files no write path covers. A promote needs one independent verdict\n"
        "on its exact commit (bin/promote_verdict.py); this list tells the reviewer what to read first: changes to the promote\n"
        "gate itself (bin/promote*, bin/rollback, bin/check) come first, as GATE CODE. A diff that reaches\n"
        "no write path still needs that verdict; CI covers the rest. Run it with the candidate's own sm (bin/sm-dev) when\n"
        "the candidate adds write commands: the reach is computed from the code of the sm that runs.",
        "Use when you review a candidate for bin/promote, and before you ask for that review.", "nothing (read-only; it runs git diff in REPO).",
        f"{PROG} self reviews --repo . --base v1.2.3",
        "read the diff, then record the verdict: bin/promote_verdict.py record --reviewer NAME COMMIT"))
    def reviews(repo: str = typer.Option(".", "--repo", metavar="DIR", help="The checkout of the candidate; its HEAD is the candidate."),
                base: str = typer.Option("", "--base", metavar="REV", help="Where the diff starts (default: the commit the live stable release was built from)."),
                as_json: bool = JSON) -> None:
        start = base or promoted_commit()
        if not start:
            fail("no promoted release is known to this sm (it was not started by a stable launcher): give --base REV", USAGE)
        git = rt.providers.commands
        found = [git.run(["git", "-C", repo, "rev-parse", "--verify", f"{rev}^{{commit}}"], timeout=30) for rev in (start, "HEAD")]
        if any(r.rc != 0 for r in found):
            fail(f"{repo}: cannot resolve {start} and HEAD to commits: {(found[0].err or found[1].err).strip()[:200]}", USAGE)
        old, new = (r.out.strip() for r in found)
        diff = git.run(["git", "-C", repo, "diff", "--name-only", "--no-renames", old, new], timeout=60)
        if diff.rc != 0:
            fail(f"{repo}: git diff {old[:12]} {new[:12]} failed: {diff.err.strip()[:200]}", USAGE)
        changed = sorted({line.strip() for line in diff.out.splitlines() if line.strip()})
        with reviewgraph.parsed_once():  # every unit asks for its imports: one parse per file for all of them
            hits = reviewgraph.reached_by(reviewgraph.reach(write_units(rt)), changed)
        gate_code = [c for c in changed if c.startswith(GATE_CODE)]
        covered = {f for files in hits.values() for f in files} | set(gate_code)
        unreached = [c for c in changed if c not in covered]
        lines = [f"base {old[:12]}  head {new[:12]}: {len(changed)} changed file(s), {len(hits)} write path(s) reached"]
        if gate_code:
            lines.append(f"GATE CODE (read first: it decides what goes live, partly with the candidate's own copy): {', '.join(gate_code)}")
        lines += [f"reached  {PROG} {p}\n         {', '.join(f)}" for p, f in hits.items()]
        if unreached:
            lines.append(f"in no write path ({len(unreached)}): {', '.join(unreached)}")
        if not hits:
            lines.append("the diff reaches no write path: CI covers it; the promote still needs one verdict on the head")
        emit(as_json, {"base": old, "head": new, "changed": changed, "gate": gate_code, "reached": [{"path": p, "files": f} for p, f in hits.items()],
                       "unreached": unreached}, lines, models.ReviewReach)

    @self_.command("plugins", context_settings=CTX, short_help="The loaded plugins in order (base first, later ones are outer layers) and the hooks each implements.", help=H(
        "The loaded plugins in order (base first, later ones are outer layers) and the hooks each implements.",
        "Use when a command, gate or trap is missing or comes from an unexpected layer.", "nothing (read-only).",
        f"{PROG} self plugins", f"{PROG} self hooks"))
    def plugins_(as_json: bool = JSON) -> None:
        rows = rt.plugin.describe() if rt.plugin else []
        lines = [f"{r['order']}. {r['name']} ({r['layer']}; {r['source']})\n   hooks: {', '.join(r['hooks']) or 'none'}"
                 + (f"\n   wraps: {', '.join(r['wrappers'])}" if r["wrappers"] else "") for r in rows]
        installed = sorted(set(plugins.available()) - {r["name"] for r in rows})
        emit(as_json, rows, (lines or [f"no plugin loaded: {rt.problem}"]) + [f"installed, not loaded: {', '.join(installed) or 'none'}"], models.PluginRow)

    @self_.command("hooks", context_settings=CTX, short_help="The hook specifications a plugin can implement, with kind and arguments.", help=H(
        "The hook specifications a plugin can implement, with kind and arguments.",
        "Use when you write or review a plugin.", "nothing (read-only).", f"{PROG} self hooks", f"{PROG} self plugins"))
    def hooks(as_json: bool = JSON) -> None:
        rows = plugins.hook_table()
        emit(as_json, rows, [f"{r['hook']}({', '.join(r['arguments'])})  [{r['kind']}]\n   {r['doc'].splitlines()[0] if r['doc'] else ''}" for r in rows], models.HookRow)

    @self_.command("tree", context_settings=CTX, short_help="The whole command tree as data: path, purpose, read-only or not, options.", help=H(
        "The whole command tree as data: path, purpose, read-only or not, options.",
        "Use for generating agent skills or MCP tools, or to see every command at once.", "nothing (read-only; it runs no command).",
        f"{PROG} self tree --json", f"{PROG} self lint"))
    def tree(all_: bool = typer.Option(False, "--all", help="Also the hidden commands (old names and plumbing that jobs and hooks call)."), as_json: bool = JSON) -> None:
        rows = [r for r in helpdoc.tree(command_tree(rt), PROG, writes_of(rt)) if all_ or not r["hidden"]]
        emit(as_json, rows, [f"{'R' if r['read_only'] else 'W'}{'H' if r['hidden'] else ''} {r['path']}: {r['purpose']}" for r in rows], models.TreeRow)

    @self_.command("doc", context_settings=CTX, short_help="The command reference in Markdown, from the command tree.", help=H(
        "The command reference in Markdown, generated from the command tree: every visible command with its Use, Changes and Example lines.",
        "Use when a skill, a start document or a new agent needs the commands; paste it between the generated markers.",
        "nothing (read-only; it prints, it runs no command).", f"{PROG} self doc > reference.md", f"{PROG} self lint"))
    def doc(as_json: bool = JSON) -> None:
        rows = [r for r in helpdoc.tree(command_tree(rt), PROG, writes_of(rt)) if not r["hidden"]]
        text = helpdoc.markdown(rows, PROG)
        emit(as_json, text, [text], models.Markdown)

    @self_.command("tokens", context_settings=CTX, short_help="Tokens of one agent session, from its transcript file.", help=H(
        "Tokens of one agent session, from its transcript (JSON lines with a usage block per model answer).",
        "Use after a session, to measure what a task or a cold start cost.", "nothing (read-only; it reads the one file).",
        f"{PROG} self tokens ~/.claude/projects/X/SESSION.jsonl", "compare with the budget of the task"))
    def tokens(transcript: Path = typer.Argument(..., metavar="TRANSCRIPT", help="The session transcript, one JSON object per line."), as_json: bool = JSON) -> None:
        try:
            text = transcript.expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            fail(f"cannot read {transcript}: {exc.strerror}", USAGE)
        found = models.Tokens.count(text.splitlines())
        emit(as_json, found.model_dump(), found.render(), models.Tokens)

    @self_.command("doc-lint", context_settings=CTX, short_help="Lint handover documents: size cap, unknown sm commands, skill size.", help=H(
        "Lint handover documents: AGENTS.md over 16 KB, unknown `sm` commands in backticks, a skill over 40 hand-written lines.",
        "Use when you change AGENTS.md, CLAUDE.md, a skill or a doc that names sm commands (a pre-commit hook and CI run it).",
        "nothing (read-only; it reads the files).", f"{PROG} self doc-lint AGENTS.md CLAUDE.md skills/*/SKILL.md", "fix the first line it prints, then run it again",
        "A skill's command list goes between the generated markers (paste `sm self doc` there); it does not count."))
    def doc_lint(files: list[Path] = typer.Argument(..., metavar="PATH...", help="The documents to check."),
                 hidden: bool = typer.Option(False, "--hidden", help="Hidden commands (old names, plumbing) count as known: for runbooks, not for start documents."),
                 as_json: bool = JSON) -> None:
        from . import doclint

        paths = {tuple(r["path"].split()[1:]) for r in helpdoc.tree(command_tree(rt), PROG, writes_of(rt)) if hidden or not r["hidden"]}
        problems: list[str] = []
        for path in files:
            try:
                problems += doclint.lint(path.expanduser(), paths)
            except OSError as exc:
                fail(f"cannot read {path}: {exc.strerror}", USAGE)
        emit(as_json, problems, problems or [f"doc lint: {len(files)} file(s) pass"], models.LintFindings)
        raise typer.Exit(1 if problems else 0)

    @self_.command("lint", context_settings=CTX, short_help="Check every command's help against the help contract.", help=H(
        "Check every command's help against the help contract (purpose, Use when, Changes:, Example:, Next:).",
        "Use when you add or change a command, in core or in a plugin.", "nothing (read-only; it runs no command).",
        f"{PROG} self lint", "fix the first line it prints, then run it again",
        "--naming FILE also checks every command's help against a glossary of banned synonyms (this repository: docs/naming.toml)."))
    def lint(as_json: bool = JSON, naming_file: Path | None = typer.Option(None, "--naming", metavar="FILE",
                                                                             help="A naming glossary (TOML): fail on a banned synonym in any help text.")) -> None:
        rows = helpdoc.tree(command_tree(rt), PROG, writes_of(rt))  # strict: hidden commands too
        problems = [line for row in rows if (line := helpdoc.finding(row))]
        problems += [f"{row['path']}: {found}" for row in rows if (found := helpdoc.disagrees(row))]
        for rule in (rt.plugin.lint_rules() if rt.plugin else []):  # hook sm_help_lint_rules
            problems += [f"{row['path']}: {found}" for row in rows if (found := rule(row))]
        root = command_tree(rt)
        problems += listopts.findings(root, PROG)  # one parser for list options
        problems += [f"provider extra {found}: injected into a core write command without a unit (declare it in sm_provided_units)"
                     for found in (undeclared_injections(rt) if rt.project is not None else [])]
        if surface.of(natives(rt))[0] is not None:  # the `sm -h` contract of a declared surface replaces the root's five lines
            problems += surface.help_findings(root.help or "")
        if naming_file is not None:
            try:
                glossary = naming.load(naming_file.expanduser())
            except (OSError, ValueError) as exc:
                fail(f"cannot read the naming glossary {naming_file}: {exc}", USAGE)
            problems += naming.scan(naming.texts(root, PROG), glossary, PROG)
        emit(as_json, problems, problems or ["help contract: every command passes" + (" (naming too)" if naming_file else "")], models.LintFindings)
        raise typer.Exit(1 if problems else 0)


# ----------------------------------------------------------------------------- the write paths and their units
def _move_state(move: Any) -> str:
    if statemove.pending([move]):
        return "old"
    return "moved" if move.old.is_symlink() else ("new" if move.new.exists() else "none")


@contextlib.contextmanager
def _exclusive_writers(rt: Runtime, wait: int) -> Iterator[None]:
    """The writers' lock, exclusively: no write command runs while state files move. Gives up after `wait` seconds."""
    import fcntl

    path = Path(rt.project.home) / native_mod.WRITERS_LOCK  # type: ignore[union-attr]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        waited = 0.0
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if waited >= wait:
                    raise statemove.MigrationError(f"a write command still runs after {wait}s (it holds {path})") from None
                rt.providers.clock.sleep(1.0)
                waited += 1.0
        yield


def _core_unit() -> None:
    """Anchor of the unit of the core's own local writers in this module (`review verdict`, `focus add|done`,
    `alarm ack`): this file and every core file it imports."""


CORE_WRITERS = ("review verdict", "focus add", "focus done", "alarm ack", "self migrate-state")


def core_units() -> list[Any]:
    from .github import cli as github_cli

    return [*(native_mod.unit(path, _core_unit) for path in CORE_WRITERS), native_mod.unit("ci cancel", github_cli.unit_anchor)]


def natives(rt: Runtime) -> list[Any]:
    """The native commands and group helps of this project: the core's own (`steuermaschine.commands`, the innermost
    layer), then the plugins', base first; a later entry with the same path replaces an earlier one (the order rule)."""
    from . import commands

    by_key = {}
    for item in [*commands.natives(), *(rt.plugin.native(rt.settings) if rt.plugin else [])]:
        by_key[(type(item).__name__, item.path)] = item
    return list(by_key.values())


def write_units(rt: Runtime) -> list[Any]:
    """Every write path of this project with its unit (its code): the core's writers, the plugin's write commands and
    its pipelines. `self reviews` names those a change reaches."""
    writers = [c for c in natives(rt) if getattr(c, "writes", False)]
    pipelines = [pl.unit for pl in (rt.pipelines() if rt.project else []) if pl.unit is not None]
    return [*core_units(), *writers, *pipelines, *provided_units(rt)]


def injected_writes() -> dict[str, str]:
    """`Providers.extra` key -> the core write command whose behaviour the injected callable decides."""
    from .commands import gate

    return {gate.POLICY: "gate run"}


def _injected(rt: Runtime) -> list[tuple[str, str, Any]]:
    extra = (rt.providers.extra or {}) if rt.providers else {}
    return [(key, path, extra[key]) for key, path in injected_writes().items()
            if callable(extra.get(key)) and getattr(extra[key], "__module__", None)]


def _declared(rt: Runtime) -> list[Any]:
    plugin = rt.plugin
    return list(plugin.provided_units(rt.settings)) if plugin is not None and hasattr(plugin, "provided_units") else []


def _covers(unit: Any, path: str, factory: Any) -> bool:
    return bool(unit.path == path and getattr(unit.fn, "__module__", None) == getattr(factory, "__module__", ""))


def provided_units(rt: Runtime) -> list[Any]:
    """The code a plugin hands to a core write command at run time, which no import shows: the units it declares
    (`sm_provided_units`, zccq), and for an injection it did not declare, the injected callable itself (so the run lock's
    policy, `gate.POLICY`, stays part of `gate run` either way; `sm self lint` names the missing declaration)."""
    declared = _declared(rt)
    inferred = [native_mod.unit(path, factory) for _key, path, factory in _injected(rt) if not any(_covers(u, path, factory) for u in declared)]
    return [*declared, *inferred]


def undeclared_injections(rt: Runtime) -> list[str]:
    """`KEY -> PATH` for every callable injected into a core write command without a declared unit."""
    declared = _declared(rt)
    return [f"{key} -> {path}" for key, path, factory in _injected(rt) if not any(_covers(u, path, factory) for u in declared)]


GATE_CODE = ("bin/promote", "bin/rollback", "bin/check")  # the promote gate of this repository: promote, promote_lib.sh, promote_verdict.py


def promoted_commit() -> str:
    """The commit the live stable release was built from: bin/promote names each release directory after the first 12
    characters of its commit, and the launcher passes the pointer to it ($STEUERMASCHINE_RELEASE). "" when unknown."""
    pointer = native_mod._release()
    name = Path(pointer).name if pointer else ""
    return name if len(name) >= 7 and all(c in "0123456789abcdef" for c in name) else ""


def surface_names(rt: Runtime, paths: Iterable[str]) -> dict[str, str]:
    """Another name -> the command it is: the target of a verb -> the verb's path, an old name -> the command its new name
    runs (the longest leading words of the new name that are a command; fixed arguments are not part of it)."""
    _, verbs, renames, _ = surface.of(natives(rt))
    known = set(paths)
    same = {v.target: v.path for v in verbs if v.target != v.path}
    for r in renames:
        words = r.new.split()
        target = next((" ".join(words[:n]) for n in range(len(words), 0, -1) if " ".join(words[:n]) in known), "")
        if target and target != r.old:
            same[r.old] = target
    return same


def _declared_writes(rt: Runtime) -> dict[str, bool]:
    out = {f"{PROG} {c.path}": bool(c.writes) for c in natives(rt) if hasattr(c, "fn")}
    out.update({f"{PROG} {pl.subject} {pl.verb}": True for pl in (rt.pipelines() if rt.project else [])})
    out.update({f"{PROG} {path}": True for path in (*CORE_WRITERS, "ci cancel")})
    return out


def writes_of(rt: Runtime) -> dict[str, bool]:
    """Command path (with the program name) -> whether it writes, for every command that declares it: native
    commands by `writes=`, pipelines and the core's writers always. Other commands are read from their help.
    A renamed old name is a stub and writes nothing; a verb mounted at a new path writes what its target writes."""
    out = _declared_writes(rt)
    _, verbs, renames, _ = surface.of(natives(rt))
    out.update({f"{PROG} {v.path}": out[f"{PROG} {v.target}"] for v in verbs if f"{PROG} {v.target}" in out})
    out.update({f"{PROG} {r.old}": False for r in renames if r.stub})
    out[PROG] = False  # the root runs nothing by itself
    return out


# ----------------------------------------------------------------------------- merging the plugin's app, running
def command_tree(rt: Runtime) -> Any:
    """The Click group that runs: core, then the plugin's app merged at the root. A plugin name replaces a core name
    (the plugin owns that word in its project), except the reserved ones."""
    root = typer.main.get_command(build(rt))
    rt.plugin_paths = set()
    if rt.plugin is not None:
        keep = {tuple(p.split()) for p in rt.plugin.native_paths(rt.settings)}
        for extra in rt.plugin.clis(rt):  # base first: a later layer's name replaces an earlier one's
            built = typer.main.get_command(extra)
            _merge(root, built, (), keep)
            rt.plugin_paths |= set(getattr(built, "commands", {})) - RESERVED
    native_app = native_mod.build(natives(rt), rt, emit_result, fail, CTX)
    if native_app is not None:  # after the Typer apps: a native command replaces whatever has its path; groups merge
        built = typer.main.get_command(native_app)
        _merge_deep(root, built)
        rt.plugin_paths |= {c.path.split()[0] for c in (rt.plugin.native(rt.settings) if rt.plugin else []) if hasattr(c, "fn")} - RESERVED
    project_line = f"Project: {rt.project.name} (plugin {rt.project.plugin})" if rt.project else ""
    surface.apply(root, natives(rt), _declared_writes(rt), fail, typer.echo, PROG, project_line)  # the visible verbs, stubs, the resolver
    listopts.install(root)  # one rule for list options: repeated or A,B
    dispatch.add_format_option(root, choose_format)  # `--format` after the command, for every command of every layer
    return root


def choose_format(value: str) -> None:
    OUT["format"] = value


def execute(rt: Runtime, args: list[str]) -> int:
    """Run one command line on a runtime and return the exit code: what `main` does once the settings are resolved."""
    if (asked := dispatch.scan_format(args)) in dispatch.FORMATS:
        OUT["format"] = asked  # known before parsing, so a usage error is already one JSON document
    return run_logged(rt, command_tree(rt), list(args) or ["home"])


def _catch_the_end() -> dict[signal.Signals, Any]:
    """Turn SIGTERM, and SIGHUP of a terminal that closes, into an exit 143 that unwinds, so that the invocation is still logged and a
    git in a session of its own (`defaults._run_read`) ends too; only where nothing else handles it (the default action, in the main
    thread). Returns the handlers to restore."""
    if threading.current_thread() is not threading.main_thread():
        return {}
    return {sign: signal.signal(sign, usagelog.terminated) for sign in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(sign) is signal.SIG_DFL}


def run_logged(rt: Runtime, root: Any, args: list[str]) -> int:
    """Run the command tree once and append the invocation to the log (usagelog.py; it never fails or blocks)."""
    started, began = time.time(), time.perf_counter()
    code = INTERNAL  # an exception that leaves `dispatch.run` is logged as a tool error and still propagates
    handlers = _catch_the_end()
    try:
        code = dispatch.run(root, args, PROG, json_mode)
        return code
    except KeyboardInterrupt:
        code = 130
        raise
    except SystemExit as stop:
        if stop.code == usagelog.TERMINATED:
            code = usagelog.TERMINATED
        raise
    finally:
        for sign, previous in handlers.items():
            signal.signal(sign, previous)
        usagelog.record(rt.project.home if rt.project else None, None if config_mod.environment().pytest_current_test else Subprocess(), root, args, started, began, code)


def _merge_deep(into: Any, source: Any) -> None:
    for name, command in getattr(source, "commands", {}).items():
        mine = into.commands.get(name)
        if name in RESERVED and mine is not None and not hasattr(command, "commands"):
            continue
        if mine is not None and hasattr(mine, "commands") and hasattr(command, "commands"):
            _merge_deep(mine, command)
        elif name not in RESERVED:
            into.commands[name] = command


def _merge(into: Any, source: Any, path: tuple[Any, ...], keep: set[Any]) -> None:
    for name, command in getattr(source, "commands", {}).items():
        here = (*path, name)
        if (not path and name in RESERVED) or here in keep:
            continue
        mine = into.commands.get(name)
        if mine is not None and hasattr(mine, "commands") and hasattr(command, "commands") and any(k[:len(here)] == here for k in keep):
            _merge(mine, command, here, keep)  # both are groups and the core keeps something below: merge one level down
        else:
            into.commands[name] = command


def runtime(start: str | None = None, cli: dict[str, Any] | None = None) -> Runtime:
    """Resolve the settings and load the plugin. Never raises: a problem is kept and shown by `go` and `self config`."""
    try:
        project = config_mod.load(start, cli, set(plugins.available()))
    except config_mod.ConfigError as exc:
        return Runtime(None, None, problem=str(exc), config_error=True)
    if project is None:
        return Runtime(None, None, problem=f"no {config_mod.FILE} here or above, and no user config {config_mod.user_config()}")
    OUT["format"] = project.format
    if not project.plugins:
        return Runtime(project, None, problem="no plugin selected (project.plugin is 'none')")
    try:
        plugin = plugins.load(project.plugins)
        settings, sources = plugin.validate(project.raw_settings, project.root, project.layers)
    except plugins.PluginError as exc:
        return Runtime(project, None, problem=str(exc))
    return Runtime(project, plugin, settings, sources)


def record_tool_error(code: object, pinned: str | None, now: float | None = None) -> None:
    """A stable release's exit 70 (a tool error) is evidence for the sm follower's canary verdict and tool-stall alarm
    (bin/release_ci.py): one line `EPOCH RELEASE 70` in STABLE/exits.log, STABLE being the install the launcher pinned
    this process to (STABLE/releases/RELEASE). Outside a stable install, or on any OSError, nothing is written."""
    if code != INTERNAL or not pinned:
        return
    rel = Path(pinned)
    if rel.parent.name != "releases":
        return
    with contextlib.suppress(OSError), (rel.parent.parent / "exits.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{int(time.time() if now is None else now)} {rel.name} {INTERNAL}\n")


def absolute_program() -> None:
    """Make `sys.argv[0]` absolute at startup: a command that starts this program again (a push gate, a run lock)
    does so from another working directory, where a relative start path such as `.venv/bin/sm` names nothing."""
    if sys.argv and os.sep in sys.argv[0] and not os.path.isabs(sys.argv[0]):
        sys.argv[0] = os.path.abspath(sys.argv[0])


def main(argv: list[str] | None = None) -> None:
    absolute_program()
    try:
        _main(argv)
    except SystemExit as done:
        with contextlib.suppress(Exception):  # evidence only: the original exit code is never replaced
            record_tool_error(done.code, config_mod.environment().steuermaschine_pinned)
        raise


def _main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    start, cli, i = None, {}, 0
    rest: list[str] = []
    while i < len(args):  # the root options are read here too: the settings must exist before the command tree is built
        a = args[i]
        if a == "--project" and i + 1 < len(args):
            start, i = args[i + 1], i + 2
            continue
        if a.startswith("--format") and not rest:
            cli["format"] = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
        elif not a.startswith("-") and not (rest and rest[-1] == "--format"):
            rest += args[i:]
            break
        rest.append(a)
        i += 1
    args = rest
    OUT["format"] = "text"
    if (asked := dispatch.scan_format(args)) is not None:  # `--format` after the command counts like the root option
        cli["format"] = asked
    if cli.get("format") not in (None, "text", "json"):
        typer.echo(f"{PROG}: --format is text or json, not '{cli['format']}'", err=True)
        sys.exit(USAGE)
    rt = runtime(start, cli)
    words = [a for a in args if not a.startswith("-") and a not in ("text", "json")]
    broken = (rt.project is not None and rt.plugin is None and bool(rt.project.plugins)) or (rt.project is None and rt.config_error)
    if broken and words[:1] != ["self"]:
        # Never fall back to core commands silently: a coordinator would read a foreign `head` or `release` as its own,
        # and a builder would see "no such command". Only `sm self ...` runs, to find the cause.
        what = f"plugin '{rt.project.plugin}' is NOT loaded" if rt.project is not None else "the settings are NOT valid"
        hint = f"nothing was run. Find the cause with `{PROG} self config`; to run the core alone on purpose set STEUERMASCHINE_PLUGIN=none."
        if cli.get("format") == "json":
            typer.echo(models.Error(error=f"{what}: {rt.problem}", code=INTERNAL, hint=hint).model_dump_json())
        else:
            typer.echo(f"{PROG}: {what}: {rt.problem}\n{PROG}: {hint}", err=True)
        sys.exit(INTERNAL)
    if cli.get("format") in dispatch.FORMATS:
        OUT["format"] = cli["format"]
    try:
        root = command_tree(rt)
    except Exception as exc:  # a broken plugin must not take the core commands away
        typer.echo(f"{PROG}: plugin '{rt.plugin.name if rt.plugin else '?'}' failed to build its commands ({type(exc).__name__}: {exc}); core commands only", err=True)
        rt = Runtime(rt.project, None, problem=f"plugin failed: {exc}")
        root = command_tree(rt)
    if "--command-tree" in args:  # the whole tree as JSON, like `hz --command-tree`
        args = ["self", "tree", "--json"]
    if not [a for a in args if not a.startswith("--format") and a not in ("text", "json")]:
        args = [*args, "home"]
    try:
        sys.exit(run_logged(rt, root, args))
    except PermissionError as exc:
        typer.echo(f"{PROG}: {exc}", err=True)
        sys.exit(INTERNAL)


if __name__ == "__main__":
    main()
