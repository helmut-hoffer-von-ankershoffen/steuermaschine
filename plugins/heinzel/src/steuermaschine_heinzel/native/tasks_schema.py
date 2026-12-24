"""`sm work schema|lint|backfill|set|triage|confirm|verify`: the bead schema (docs/bead-schema.md) on the tracker. The
rules are tasks_lib/schema.py, the repairs tasks_lib/repair.py, the writes tasks_lib/fields.py."""

from __future__ import annotations

from pathlib import Path

import typer

from steuermaschine import USAGE
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .tasks_lib import fields, schema, sync

ID = typer.Argument(..., metavar="ID", help="The bead id, full or the short suffix.")
BY = typer.Option("", "--by", metavar="KIND", help="human, claude, codex, heinzel, script (default: detected).")
AS = typer.Option("", "--as", metavar="NAME", help="The writing agent's name (default: SM_AGENT).")


class SchemaShown(Model):
    version: int
    groups: dict[str, list[str]]
    kinds: dict[str, str]
    exported: str = ""

    def render(self) -> list[str]:
        if self.exported:
            return [f"wrote schema {self.version} to {self.exported}"]
        return [f"bead schema {self.version}", "  kind      " + ", ".join(f"{k} ({t})" for k, t in self.kinds.items()),
                *(f"  {name:<9} {', '.join(values)}" for name, values in self.groups.items())]


@native("work schema", writes=False, help=H(
    "The issue vocabulary: kinds, label groups, metadata keys and values; --export writes the schema file for other readers.",
    "Use before filing or correcting a bead, and to give the hz Issues plugin the same vocabulary.",
    "nothing; with --export PATH one file (bead-schema.toml) at PATH.",
    "sm work schema --export plugins/heinzel-issues/bead-schema.toml",
    "sm work add TITLE -k KIND ..."))
def beads_schema(export: str = typer.Option("", "--export", metavar="PATH", help="Write the schema file there.")) -> SchemaShown:
    v = schema.load()
    groups = {name: v.group(name) for name in ("size", "severity", "repo", "area", "trait", "waiting", "phase")}
    groups |= {"by": v.meta("by"), "via": v.meta("via"), "how": v.how, "keys": v.meta("keys"),
               "worktree": [f"optional <host>:<absolute path>, kept in phase {' and '.join(v.worktree_phases)}"]}
    shown = SchemaShown(version=v.version, groups=groups, kinds={k: str(x["type"]) for k, x in v.kinds.items()})
    if export:
        path = Path(export).expanduser()
        if path.is_dir():
            path = path / "bead-schema.toml"
        path.write_text(schema.schema_text(), encoding="utf-8")
        shown.exported = str(path)
    return shown


@native("work lint", writes=True, help=H(
    "Check issues against the schema: one line per finding, `ID RULE message -> fix`; exit 1 on any error.",
    "Use at every tick (--summary), after filing or triaging a bead (ID), and as the CI gate (--since the cut-over).",
    "nothing; with --fix one bd update per bead for the repairs that need no judgment (renames, type from kind,\n"
    "status from phase, due labels to due_at, the confirmed tag).",
    "sm work lint --summary",
    "the fix command of each finding",
    "Reads one `bd list --json` and the core's release tags. --summary prints the counts per rule and the ten worst\n"
    "beads, and nothing when the counts did not change since the last --summary. --since DATE checks only beads\n"
    "created on or after DATE. --errors drops the warnings. Rules: " + ", ".join(schema.RULES) + "."))
@sync.synced_write_if("fix")
def beads_lint(ids: list[str] | None = typer.Argument(None, metavar="[ID...]", help="Only these beads."),
               rule: str = typer.Option("", "--rule", metavar="NAME[,NAME]", help="Only these rules."),
               since: str = typer.Option("", "--since", metavar="DATE", help="Only beads created on or after DATE (YYYY-MM-DD)."),
               summary: bool = typer.Option(False, "--summary", help="Counts per rule; silent when unchanged."),
               errors: bool = typer.Option(False, "--errors", help="Errors only."),
               fix: bool = typer.Option(False, "--fix", help="Repair what needs no judgment, then check.")) -> fields.LintReport:
    rules = [x.strip() for x in rule.split(",") if x.strip()]
    return fields.lint(fields.Schema(runtime()), list(ids or []), rules, since, summary, fix, warnings=not errors)


@native("work backfill", writes=True, help=H(
    "Fill the schema fields a script can know on the beads that are not closed; a dry run unless --apply.",
    "Use at the cut-over, once (docs/bead-schema.md section 6), then `sm work lint --fix`.",
    "nothing; with --apply first `bd backup sync`, then one bd update per bead that changes. It fills only what is absent:\n"
    "a set key, a label group with a value or a phase is never changed. The plan is made without the tracker's lock; each\n"
    "bead that changes is read again right before it is written.",
    "sm work backfill",
    "sm work backfill --apply; then sm work lint --summary",
    "Prints how many beads would change and the count per field (+label, -label, key, inferred:key). Guessed values are\n"
    "named in the metadata key `inferred`. Description and priority are never changed."))
def beads_backfill(ids: list[str] | None = typer.Argument(None, metavar="[ID...]", help="Only these beads."),
                   apply: bool = typer.Option(False, "--apply", help="Write.")) -> fields.Backfill:
    return fields.backfill(fields.Schema(runtime()), apply, list(ids or []))


@native("work set", writes=True, help=H(
    "Change labels, metadata and native fields of a bead through the schema's rules.",
    "Use for every correction of a bead; a move back, a waiting tag or a priority far from the severity needs WHY.",
    "one bd update; with WHY one `Triage` comment.",
    'sm work set ab12 -- +ui -web +size:s target=0.9.60   |   sm work set ab12 phase=idea "two readings possible"',
    "sm work lint ID",
    "+TAG adds, -TAG removes (put `--` before the changes when one starts with -), key=value sets (key= removes a\n"
    "metadata key). Keys: priority, title, due, assignee, "
    "phase and the metadata keys (worktree=HOST:/PATH; a phase outside building and review clears it).\n"
    "A kind, size or severity replaces the old one. phase=ready: only the coordinator\n"
    "(--as coordinator or SM_AGENT=coordinator), and only when the ready rule passes; building, review and shipped\n"
    "are written by claim and pr; clarified by triage. Anyone may move a bead back."))
@sync.synced_write
def beads_set(bead: str = ID, items: list[str] = typer.Argument(..., metavar="+TAG|-TAG|KEY=VALUE|WHY...", help="The changes, and the reason last."),
              by: str = BY, as_agent: str = AS) -> fields.Changed:
    return fields.set_fields(fields.Schema(runtime(), by, as_agent), bead, items)


@native("work triage", writes=True, help=H(
    "Record a checker's verdict on a bead: the `Triage` comment and the fields, in one step.",
    "Use at the end of every check of a bead (docs/bead-schema.md section 5); never on a bead you filed.",
    "one bd update and one comment; valid: phase clarified; ask: needs-owner and due_at; fixed in, duplicate of,\n"
    "not a bug, obsolete, too vague: CLOSES the bead.",
    'sm work triage ab12 valid --evidence "core@1a2b3c4 web/src/Pane.tsx:88" --remains "nothing" -- +size:s +ui -web',
    "sm work lint ID (prints nothing when it is complete)",
    "VERDICT: valid | fixed in V | duplicate of ID | not a bug | obsolete | too vague | ask: QUESTION (options ranked).\n"
    "The set arguments are those of `sm work set`; the names they set leave `inferred`. End --remains with\n"
    "`propose ready` when nothing is missing: the coordinator sets it."))
@sync.synced_write
def beads_triage(bead: str = ID, verdict: str = typer.Argument(..., metavar="VERDICT", help="The verdict words."),
                 items: list[str] | None = typer.Argument(None, metavar="[+TAG|-TAG|KEY=VALUE...]", help="Fields to set with it."),
                 evidence: str = typer.Option(..., "--evidence", metavar="E", help="What a reader can open: repo@sha path:line, URL, run, test."),
                 remains: str = typer.Option("nothing", "--remains", metavar="R", help="What is still open."),
                 by: str = BY, as_agent: str = AS) -> fields.Changed:
    return fields.triage(fields.Schema(runtime(), by, as_agent), bead, verdict, evidence, remains, list(items or []))


@native("work confirm", writes=True, help=H(
    "Record that a bug was made to happen (tag confirmed, confirmed_in), or that a real try failed (--not).",
    "Use after you reproduced a bug, or tried and could not; reading the code is not a confirmation.",
    "one bd update and one `Triage` comment; --not also adds needs-owner with a due date.",
    "sm work confirm ab12 repro \"followed the steps on 0.9.58+37\" --in 0.9.58",
    "sm work triage ID valid ...",
    "HOW, strongest first: test, repro, ci (flaky: two failures on unrelated changes), owner, screenshot, log.\n"
    "--in defaults to the newest release. --not TRIED [--ask QUESTION]: the question goes to the owner."))
@sync.synced_write
def beads_confirm(bead: str = ID, how: str = typer.Argument("", metavar="HOW", help="test, repro, ci, owner, screenshot, log."),
                  ref: str = typer.Argument("", metavar="REF", help="Test id, run URL, screenshot path, path:line."),
                  version: str = typer.Option("", "--in", metavar="V", help="The version it happened in."),
                  tried: str = typer.Option("", "--not", metavar="TRIED", help="Not reproduced: what was tried."),
                  ask: str = typer.Option("", "--ask", metavar="QUESTION", help="With --not: the one question for the owner."),
                  by: str = BY, as_agent: str = AS) -> fields.Changed:
    if not tried and not (how and ref):
        raise Refuse("give HOW and REF, or --not TRIED", "sm work confirm ID repro REF", code=USAGE)
    return fields.confirm(fields.Schema(runtime(), by, as_agent), bead, how, ref, version, tried, ask)


@native("work verify", writes=True, help=H(
    "Record that a fix or feature works in a released build and CLOSE the bead; --still: it does not, back to ready.",
    "Use after a release, on the released build, repeating the steps or the test that confirmed it.",
    "one bd update and one `Triage` comment; without --still also CLOSES the bead.",
    "sm work verify ab12 repro \"steps on 0.9.59+40, logo whole\" --in 0.9.59",
    "sm work lint ID",
    "HOW as for confirm. --in defaults to the newest release and may not be before fixed_in. --still sets\n"
    "confirmed_in to that version, clears fixed_in and moves the bead back to phase ready."))
@sync.synced_write
def beads_verify(bead: str = ID, how: str = typer.Argument("", metavar="HOW", help="test, repro, ci, owner, screenshot, log."),
                 ref: str = typer.Argument("", metavar="REF", help="What a reader can open."),
                 version: str = typer.Option("", "--in", metavar="V", help="The released version it was checked on."),
                 still: bool = typer.Option(False, "--still", help="Still there: back to ready."),
                 by: str = BY, as_agent: str = AS) -> fields.Changed:
    if not still and not (how and ref):
        raise Refuse("give HOW and REF (or --still)", "sm work verify ID repro REF --in VERSION", code=USAGE)
    return fields.verify(fields.Schema(runtime(), by, as_agent), bead, how, ref, version, still)


@native("work stats", writes=False, help=H(
    "Bead counts: open and closed (today, this week), open beads by priority, phase, kind, severity, size, repo, area, tags, target; lint errors.",
    "Use when the owner asks how the work list stands, or before planning a release (--release).",
    "nothing (read-only: one bd list).",
    "sm work stats --release 0.9.59",
    "sm work lint --summary   (the failing beads)",
    "--by FIELD shows one breakdown (" + ", ".join(fields.BREAKDOWNS) + "); area shows the top 10; worktree counts the beads\n"
    "in building and review per host and lists each with its assignee and worktree. Its JSON includes the latest\n"
    "100 dated assignments, one per bead, including completed work. --release X counts only\n"
    "beads with target=X. --json prints the counts as one JSON object."))
def beads_stats(by: str = typer.Option("", "--by", metavar="FIELD", help="Only this breakdown."),
                release: str = typer.Option("", "--release", metavar="X", help="Only beads with target=X."),
                as_json: bool = typer.Option(False, "--json", help="One JSON object.")) -> fields.Stats:
    return fields.stats(fields.Schema(runtime()), by, release, as_json)
