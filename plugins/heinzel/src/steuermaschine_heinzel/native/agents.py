"""`sm work agents add|list|report`: the agent routing table."""

from __future__ import annotations

from pathlib import Path

import typer

from steuermaschine import USAGE
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.native import Group, native, runtime

from .. import state as statedir
from .agents_lib import reports, table
from .agents_lib.table import AgentsSettings

__all__ = ["AgentsSettings"]


AGENTS = Group("beads agents", H(
    "beads agents: the routing table of running agents (bead, pull request, agent id, model).",
    "Use when an agent is started (add its row) or must be messaged or resumed (find its id).",
    "add appends a routing row. report updates only this project's local worker journal. list only reads.",
    "sm work agents list",
    "sm work refill"))


def _file() -> Path:
    path = table.table_file(runtime().settings)
    if not path.is_file():
        raise Refuse(f"the routing table {path} does not exist", "sm self config   (settings agents_table, coord_tracker_dir)", code=USAGE)
    return path


@native("beads agents add", writes=True, replaces=("hz-agent",), help=H(
    "Add one agent to the routing table: bead, pull request, agent id, model, once per agent id.",
    "Use at the moment an agent is started, so it can be messaged and resumed after a context reset.",
    "adds one row at the end of the routing table file (setting agents_table), under a lock and by an atomic rename;\n"
    "nothing else. Not committed, not pushed.",
    "sm work agents add ligy 796 a9b40bbe597ed25d8 sonnet reviewer",
    "sm work agents list",
    "An agent id that is already a cell of a row is not added again. An unreadable table is refused, not rewritten.\n"
    "PR may be a number (written as `PR #N`), or text such as `core`, `plugins` or `-` when there is no pull request yet."))
def beads_agents_add(bead: str = typer.Argument(..., metavar="BEAD", help="The bead id the agent works on."), pr: str = typer.Argument(..., metavar="PR", help="A number, or core, plugins, -."),
                     agent_id: str = typer.Argument(..., metavar="AGENT_ID", help="The id to message and resume the agent with."),
                     model: str = typer.Argument(..., metavar="MODEL", help="The model the agent runs on."),
                     role: str = typer.Argument("", metavar="[ROLE]", help="builder, reviewer, ...")) -> table.AgentRow:
    path = _file()
    try:
        got = table.add(bead, pr, agent_id, model, role, doc=path, lock=table.lock_file(runtime().settings, path))
    except table.TableProblem as exc:
        raise Refuse(str(exc), "sm work agents list") from None
    return table.AgentRow(row="" if got.startswith("already listed: ") else got, added=not got.startswith("already listed: "), agent=agent_id, file=str(path))


@native("beads agents list", writes=False, replaces=("hz-agent",), help=H(
    "Agent routes and explicit local reports from the last ten minutes.",
    "Use before messaging, resuming or replacing an agent.",
    "nothing (read-only).",
    "sm work agents list",
    "sm work refill   (owners that stopped, ready beads against free slots)"))
def beads_agents_list() -> table.AgentRows:
    rt = runtime()
    try:
        workers = reports.recent(statedir.root() / reports.FILE, rt.providers.clock.now())
    except (OSError, ValueError, RecursionError):
        workers = []  # unreadable reports are never evidence of live agents
    if not workers:
        path = _file()
        return table.AgentRows(rows=table.rows(path), file=str(path))
    try:
        path = table.table_file(rt.settings)
    except Refuse:  # reports do not need a configured tracker
        return table.AgentRows(rows=[], file="", agents=workers)
    return table.AgentRows(rows=table.rows(path) if path.is_file() else [], file=str(path), agents=workers)


@native("beads agents report", writes=True, help=H(
    "Report one worker's current state and activity on this machine.",
    "Use at start, on changes and at least once every ten minutes while working. Send the complete report each time.",
    "replaces this agent's report in the local project journal. Keeps at most 64 agents. No routing table or tracker edits.",
    "sm work agents report --agent /root/builder --state running --activity queue",
    "sm work agents list",
    "Use only the listed public labels. Supply a role or activity. Reports expire after ten minutes."))
def beads_agents_report(
    agent: str = typer.Option(..., "--agent", help="/root or /root/LABEL using a listed role or activity, optionally suffixed -1 to -99."),
    state: str = typer.Option(..., "--state", help="running, waiting, blocked, done or failed."),
    parent: str = typer.Option("", "--parent", help="Parent alias in the same format."),
    role: str = typer.Option("", "--role", help="Role: " + ", ".join(reports.ROLES) + "."),
    activity: str = typer.Option("", "--activity", help="Activity: " + ", ".join(reports.ACTIVITIES) + "."),
    branch: str = typer.Option("", "--branch", help="main or release/vX.Y.Z with optional rcN suffix."),
    repo: str = typer.Option("", "--repo", help="Public repository alias: core, plugins or sm. Required for --pr."),
    pr: int | None = typer.Option(None, "--pr", help="Pull request number."),
) -> reports.Worker:
    if repo and repo not in reports.REPOS:
        raise Refuse("unknown public repository", "sm work agents report --help", code=USAGE)
    try:
        return reports.record(statedir.root() / reports.FILE, runtime().providers.clock.now, agent=agent, state=state, parent=parent,
                              role=role, activity=activity, branch=branch, repo=reports.REPOS.get(repo, ""), pr=pr)
    except (OSError, ValueError, RecursionError):
        raise Refuse("invalid worker report or unreadable local journal", "sm work agents report --help", code=USAGE) from None
