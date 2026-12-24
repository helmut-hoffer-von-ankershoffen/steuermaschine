"""`sm work tasks ...`: the beads with this project's conventions. The logic is tasks_lib/beads.py."""

from __future__ import annotations

from pathlib import Path

import typer

from steuermaschine import USAGE
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.native import Group, native, runtime

from .tasks_lib import beads, fields, finish, schema, sync

TASKS = Group("beads tasks", H(
    "beads tasks: create, note, claim, schedule, close and list beads with this project's conventions.",
    "Use for every owner message that is an ask (add --ask), and whenever a bead's state, owner or pull request changes.",
    "add, note, claim, due-set, pr and done write to the issue tracker; due, ls and show only read.",
    'sm work add "Logo is cut off on phones" --ask -a logo-builder --due 10:30',
    "sm work brief TOPIC BRANCH --bead ID"))
def split(text: str) -> list[str]:
    return [x.strip() for x in text.split(",") if x.strip()]


ID = typer.Argument(..., metavar="ID", help="The bead id, full or the short suffix.")


@native("beads tasks add", writes=True, replaces=("hz-tasks",), help=H(
    "Create a complete issue (docs/bead-schema.md): kind, priority, size, repo, area, description, origin and version are required.",
    "Use for every actionable owner message and every new piece of work; an open bead with the same title is refused.",
    "creates one bead (bd create with type, priority, labels, metadata, actor); --owner also adds one ask row to the\n"
    "tracking document and, for a bug, the confirmation comment.",
    'sm work add "Logo is cut off on phones" -k bug -p 1 --size s --repo core --area ui,web -d "owner words" --sev major \\\n'
    '    --repro "Open hz on a phone" --expected "The whole logo" --actual "The right half" --owner',
    "sm work show ID; a checker triages it (sm work triage)",
    "Prints the new bead's short id, then by, via, found_in. Every missing or invalid field is listed at once (exit 2).\n"
    "by is detected (CLAUDECODE: claude; a terminal: human); Codex agents pass --by codex. The agent name: --as or SM_AGENT.\n"
    "--owner: via=owner, source=owner <now> (a bug counts as confirmed). --from ID: via=work, source=ID, discovered-from.\n"
    "--found-in defaults to the newest core release; `--found-in main` names origin/main. The phase is always idea.\n"
    "--due takes HH:MM (today) or `YYYY-MM-DD HH:MM` (local)."))
@sync.synced_write
def beads_tasks_add(title: str = typer.Argument(..., metavar="TITLE", help="One sentence, 12-110 characters, no prefix."),
                    kind: str = typer.Option("", "-k", "--kind", "--type", metavar="KIND", help="bug, feature, documentation, test, refactor, chore, decision, spike, epic."),
                    priority: str = typer.Option("", "-p", "--priority", metavar="N", help="0 (now) to 3 (sometime); no default."),
                    size: str = typer.Option("", "--size", metavar="S", help="xs, s, m, l, xl (epics only)."),
                    repo: str = typer.Option("", "--repo", metavar="R[,R]", help="core, plugin, sm, apple, desktop, site, management."),
                    area: str = typer.Option("", "--area", metavar="A[,A]", help="Where in the product (sm work schema)."),
                    description: str = typer.Option("", "-d", "--description", metavar="TEXT", help="The reporter's words."),
                    body_file: str = typer.Option("", "--body-file", metavar="F", help="The description from a file (- for stdin)."),
                    sev: str = typer.Option("", "--sev", metavar="S", help="Bugs: critical, major, minor, trivial."),
                    repro: list[str] | None = typer.Option(None, "--repro", metavar="STEP", help="Bugs: one step (repeat)."),
                    expected: str = typer.Option("", "--expected", metavar="TEXT", help="Bugs: what should happen."),
                    actual: str = typer.Option("", "--actual", metavar="TEXT", help="Bugs: what happens."),
                    options: str = typer.Option("", "--options", metavar="TEXT", help="Decisions: ranked alternatives, recommendation first."),
                    goal: str = typer.Option("", "--goal", metavar="TEXT", help="Spikes: the question."),
                    due: str = typer.Option("", "--due", metavar="WHEN", help="HH:MM today, or YYYY-MM-DD HH:MM."),
                    tag: str = typer.Option("", "--tag", metavar="T[,T]", help="Traits and waiting tags."),
                    accept: list[str] | None = typer.Option(None, "--accept", metavar="TEXT", help="One acceptance criterion (repeat)."),
                    found_in: str = typer.Option("", "--found-in", metavar="V", help="The version it refers to; `main` for origin/main."),
                    target: str = typer.Option("", "--target", metavar="V", help="The release it is planned for."),
                    via: str = typer.Option("", "--via", metavar="CHANNEL", help="The channel it came in through (sm work schema: via)."),
                    source: str = typer.Option("", "--source", metavar="REF", help="Where a reader opens the origin."),
                    from_bead: str = typer.Option("", "--from", metavar="ID", help="Found while working on this bead."),
                    parent: str = typer.Option("", "--parent", metavar="ID", help="The epic."),
                    blocked_by: str = typer.Option("", "--blocked-by", metavar="ID", help="A bead that must close first."),
                    agent: str = typer.Option("", "-a", "--assignee", metavar="AGENT", help="Who works on it."),
                    by: str = typer.Option("", "--by", metavar="KIND", help="human, claude, codex, heinzel, script (default: detected)."),
                    as_agent: str = typer.Option("", "--as", metavar="NAME", help="The writing agent's name (default: SM_AGENT)."),
                    owner: bool = typer.Option(False, "--owner", "--ask", help="An owner message: via=owner, and the ask row in the tracking document."),
                    new: bool = typer.Option(False, "--new", help="Create even though an open bead has the same title."),
                    dry_run: bool = typer.Option(False, "--dry-run", help="Print the bd command; create nothing.")) -> fields.Added:
    bead = schema.NewBead(title=title.strip(), kind=kind, priority=priority, size=size, repo=split(repo), area=split(area), tags=split(tag), description=description,
                          severity=sev, repro=list(repro or []), expected=expected, actual=actual, options=options, goal=goal, due=due, accept=list(accept or []),
                          by=by, via=via, source=source, found_in=found_in, target=target)
    return fields.add(fields.Schema(runtime(), by, as_agent), bead, assignee=agent, parent=parent, blocked_by=blocked_by, from_bead=from_bead, owner=owner,
                      force_new=new, dry_run=dry_run, body_file=body_file)


@native("beads tasks note", writes=True, replaces=("hz-tasks",), help=H(
    "Append a dated note to a bead; history is never replaced.",
    "Use when something about the bead changed: a finding, a repeat of the ask, a decision.",
    "appends one note to the bead (bd update --append-notes).",
    'sm work note ligy "root cause: the helper retried without an end-state check"',
    "sm work show ID"))
@sync.synced_write
def beads_tasks_note(bead: str = ID, text: str = typer.Argument(..., metavar="TEXT", help="The note, one line.")) -> beads.TaskDone:
    return beads.Tracker(runtime()).note(bead, text)


@native("beads tasks claim", writes=True, replaces=("hz-tasks",), help=H(
    "Give a bead to an agent: status in progress, assignee, optionally a deadline.",
    "Use when an agent starts on a bead.",
    "sets phase building, status and assignee of the bead; with --worktree its metadata worktree (<host>:<path>); with --due its\n"
    "due_at (bd update; old due-* labels are removed).",
    "sm work tasks claim ligy details-builder --worktree ~/Code/heinzel-details --due 10:30",
    "sm work agents add BEAD PR AGENT_ID MODEL"))
@sync.synced_write
def beads_tasks_claim(bead: str = ID, agent: str = typer.Argument(..., metavar="AGENT", help="The agent that works on it."),
                      due: str | None = typer.Option(None, "--due", metavar="WHEN", help="HH:MM today, or YYYY-MM-DD HH:MM."),
                      worktree: str = typer.Option("", "--worktree", metavar="PATH", help="The builder's worktree on this machine.")) -> beads.TaskDone:
    return beads.Tracker(runtime()).claim(bead, agent, due, worktree)


@native("beads tasks due-set", writes=True, replaces=("hz-tasks",), help=H(
    "Set or replace the deadline of a bead.",
    "Use when a deadline is agreed or moves.",
    "sets the bead's due_at and removes old due-* labels (bd update, bd label).",
    "sm work tasks due-set ligy 10:30",
    "sm work tasks due"))
@sync.synced_write
def beads_tasks_due_set(bead: str = ID, when: str = typer.Argument(..., metavar="WHEN", help="HH:MM today, or YYYY-MM-DD HH:MM.")) -> beads.TaskDone:
    return beads.Tracker(runtime()).due_set(bead, when)


@native("beads tasks pr", writes=True, replaces=("hz-tasks",), help=H(
    "Note a pull request on its bead.",
    "Use when a pull request is opened, merged or closed for a bead.",
    "appends one note `PR #N STATE` to the bead (bd update --append-notes); open: phase review; merged: phase shipped\n"
    "and fixed_in (the target when it is not out yet, else the next release), and the worktree cleared.",
    "sm work tasks pr ligy 796 merged",
    "sm work stamp ID --merged PR   (after the merge)"))
@sync.synced_write
def beads_tasks_pr(bead: str = ID, number: str = typer.Argument(..., metavar="PR", help="The pull request number."),
                   state: str = typer.Argument("open", metavar="[STATE]", help="open, merged or closed.")) -> beads.TaskDone:
    return beads.Tracker(runtime()).pr(bead, number, state)


@native("beads tasks done", writes=True, replaces=("hz-tasks",), help=H(
    "Close a bead with its evidence.",
    "Use after the bead's behaviour was verified live, never before; `sm work sweep` shows the evidence.",
    "removes the phase label and the worktree, and CLOSES the bead with the reason (bd update, bd close --force).",
    'sm work done ligy "live in 0.9.40: details open on first tap (screenshot in the bead)"',
    "sm work sweep --prs N",
    "The id must name exactly one bead: the tracker matches partial ids, so it is resolved with bd show first and\n"
    "a partial one (abc for abcd) is refused with exit 2 before anything is closed."))
@sync.synced_write
def beads_tasks_done(bead: str = ID, evidence: str = typer.Argument(..., metavar="EVIDENCE", help="What was verified, and where.")) -> beads.TaskDone:
    if not evidence.strip():
        raise Refuse("give the evidence", 'sm work done ID "what was verified"', code=USAGE)
    return beads.Tracker(runtime()).done(bead, evidence)


@native("beads done-batch", writes=True, help=H(
    "Preview or close several verified beads in one tracker sync.",
    "Use after checking each fix or confirming a report is obsolete. Give a JSON list of bead and evidence pairs.",
    "reads the export of the tracker by default. With --apply, checks every ID first, then closes each with its own reason.",
    "sm work done-batch verified.json",
    "sm work done-batch verified.json --apply",
    'Example file: [{"bead":"abc","evidence":"Live on 0.9.58, verified in the phone gallery."}]\n'
    "Only open or in-progress beads qualify. A failure during writes stops the batch. Inspect the failed bead, then\n"
    "retry with the same file. Matching closures finish pending cleanup, and different closure reasons are refused."))
@sync.synced_write_if("apply")
def beads_done_batch(path: Path = typer.Argument(..., metavar="FILE", help="JSON evidence file."),
                     apply: bool = typer.Option(False, "--apply", help="Close the verified beads.")) -> finish.Batch:
    return finish.finish(beads.Tracker(runtime()), path, apply=apply)


@native("beads tasks due", writes=False, replaces=("hz-tasks",), help=H(
    "Beads in progress that are due soon or overdue.",
    "Use at every tick and before the hourly update.",
    "nothing (read-only).",
    "sm work tasks due 120",
    "message the owner of each OVERDUE bead, or move its deadline with `sm work tasks due-set`."))
@sync.synced_read
def beads_tasks_due(minutes: int = typer.Argument(60, metavar="[MINUTES]", help="Due within this many minutes.")) -> beads.TaskList:
    return beads.Tracker(runtime()).due(minutes)


@native("beads tasks ls", writes=False, replaces=("hz-tasks",), help=H(
    "A compact list of beads: id, priority, assignee, deadline, title.",
    "Use when you need the beads of one state at a glance.",
    "nothing (read-only).",
    "sm work list ready",
    "sm work show ID",
    "The text view shows the first 60. --format json carries every row, each also with kind, status, phase, repo[],\n"
    "area[], created, updated, description and notes[] ({at, text}; a closed bead's reason is its last note)."))
@sync.synced_read
def beads_tasks_ls(status: str = typer.Argument("in_progress", metavar="[STATUS]", help="A tracker status, or ready, or all.")) -> beads.TaskList:
    return beads.Tracker(runtime()).ls(status)


@native("beads tasks show", writes=False, replaces=("hz-tasks",), help=H(
    "One bead in full (capped at 1800 characters), with its worktree (<host>:<path>) when one is set.",
    "Use before working on, noting or closing a bead.",
    "nothing (read-only: the export of the tracker, else bd show).",
    "sm work show ligy",
    "sm work note ID TEXT"))
@sync.synced_read
def beads_tasks_show(bead: str = ID) -> beads.TaskShown:
    return beads.Tracker(runtime()).show(bead)


@native("beads sync", writes=True, help=H(
    "Sync this Mac's copy of the tracker with its Dolt remote: pull, and push what changed when that is due.",
    "Use when `sm status` shows a tracker sync ALARM, or with --now before you go on at another Mac. The service's tick does the same on its own.",
    "pulls the remote into this Mac's tracker copy; with a push, sets the kv row sm.sync.<mac> first (bd dolt pull, bd kv set,\n"
    "bd dolt push). A conflict stops with the command that shows it; nothing is resolved on its own.",
    "sm work sync --now",
    "sm status",
    "Writes (add, note, done, set, ...) change this Mac's copy and return; the tick pulls every coord_tracker_sync_read_minutes\n"
    "and pushes at most every coord_tracker_push_minutes. A push holds the tracker, so --now makes every other command wait."))
def beads_sync(now: bool = typer.Option(False, "--now", help="Push now, without waiting until the last push is ten minutes old.")) -> sync.Synced:
    return sync.TrackerSync.of(runtime()).sync(now)
