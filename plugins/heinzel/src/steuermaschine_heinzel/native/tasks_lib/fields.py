"""The schema's writers and readers on the tracker: `sm work add|set|triage|confirm|verify|lint|backfill|schema`, and
the phase moves of claim, pr and done. The rules are schema.py's; the repairs repair.py's; this module only reads the
tracker, plans, refuses and writes.

Who is writing: `by` is detected (CLAUDECODE set: claude; a terminal: human) or given with --by (the Codex host's
marker is not known, so Codex agents pass `--by codex`); the agent name comes from --as or SM_AGENT, `owner` for a
human, else `unknown`. bd records `<by>/<agent>` as the bead's created_by and as every write's actor. Only the agent
named `coordinator` may set `phase=ready`.
"""

from __future__ import annotations

import json
import re
import socket
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from steuermaschine import USAGE
from steuermaschine.engine import Refuse
from steuermaschine.models import Model

from ..flow_lib import record as flow_record
from ..flow_lib import seen
from . import handoffs, repair, schema
from .beads import Tracker, dlabel

SUMMARY = "bead-lint-summary"
ORDER = ("idea", "clarified", "ready", "building", "review", "shipped")


@dataclass(frozen=True)
class Who:
    by: str
    agent: str

    @property
    def actor(self) -> str:
        return f"{self.by}/{self.agent}" if self.by else ""


def in_scope(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The beads `sm work lint` and `sm work stats` judge: not closed. Pinned, deferred and blocked beads count."""
    return [r for r in rows if r.get("status") != "closed"]


def who(by: str = "", agent: str = "", env: dict[str, str] | None = None, tty: bool | None = None) -> Who:
    if env is None:
        from ...environment import Host

        host = Host()
        env = {k: v for k, v in (("CLAUDECODE", host.claudecode), ("SM_AGENT", host.sm_agent)) if v}
    tty = sys.stdin.isatty() if tty is None else tty
    if not by:
        by = "claude" if env.get("CLAUDECODE") else "human" if tty else ""
    agent = agent or env.get("SM_AGENT", "") or ("owner" if by == "human" else "unknown")
    return Who(by, agent)


def iso(when: str, now: float) -> str:
    """HH:MM today, `YYYY-MM-DD` (end of that day) or `YYYY-MM-DD HH:MM` (local) as the UTC ISO time bd stores exactly (its own parser shifts plain
    dates and times; checked on bd 1.3.4)."""
    label = dlabel(when, now) or ""
    try:
        at = time.mktime(time.strptime(label[4:], "%Y%m%d-%H%M"))
    except ValueError:
        raise Refuse(f"not a time: {when!r} (HH:MM, YYYY-MM-DD or YYYY-MM-DD HH:MM, local)", 'sm work set ID due="2026-12-01 17:00"', code=USAGE) from None
    return time.strftime("%Y-%m-%dT%H:%M:00Z", time.gmtime(at))


def where(path: str | Path, host: str | None = None) -> str:
    """The metadata `worktree` of a worktree on this machine: `<short hostname>:<absolute path>`."""
    name = (host if host is not None else socket.gethostname()).split(".")[0] or "localhost"
    return f"{name}:{Path(path).expanduser().resolve()}"


def unset_worktree(row: dict[str, Any], v: schema.Vocab, to: str | None = None) -> list[str]:
    """The bd arguments that clear a set `worktree` when the bead goes to phase TO (None: it closes) outside the
    phases that keep it; nothing otherwise."""
    if not schema.metadata(row).get("worktree") or (to is not None and to in v.worktree_phases):
        return []
    return ["--unset-metadata", "worktree"]


def due_iso(patch: repair.Patch) -> repair.Patch:
    """The repairs carry a due label's local time; bd gets it as UTC ISO."""
    if patch.due:
        patch.due = iso(patch.due, 0)
    return patch


class Schema:
    """The tracker, the vocabulary, the releases and who writes."""

    def __init__(self, rt: Any, by: str = "", agent: str = "", env: dict[str, str] | None = None, tty: bool | None = None):
        self.t = Tracker(rt)
        self.rt, self.v = rt, schema.load(str((rt.settings or {}).get("issues_label") or "heinzel-issues"))
        self.who = who(by, agent, env, tty)
        self._releases: schema.Releases | None = None

    # -- reads
    def releases(self) -> schema.Releases:
        if self._releases is None:
            core = (self.rt.settings or {}).get("core_repo_dir")
            text = ""
            if core:
                done = self.t.commands.run(["git", "-C", str(Path(str(core)).expanduser()), "tag", "--list", "v*", "--format=%(refname:short) %(creatordate:unix)"],
                                           cwd=self.t.root, env=self.t.env, timeout=60)
                text = done.out if done.rc == 0 else ""
            self._releases = schema.Releases.parse(text, self._candidates(str(Path(str(core)).expanduser())) if text else frozenset())
        return self._releases

    def _candidates(self, core: str) -> frozenset[str]:
        """Plain numbers that are candidates: a bug met on Beta was not met on the newest release."""
        from ..release_lib import stage

        return stage.off_stable(self.t.commands, core, str((self.rt.settings or {}).get("repo") or ""), self.t.env)

    def main_sha(self) -> str:
        core = (self.rt.settings or {}).get("core_repo_dir")
        if not core:
            return ""
        done = self.t.commands.run(["git", "-C", str(Path(str(core)).expanduser()), "rev-parse", "--short=7", "origin/main"], cwd=self.t.root, env=self.t.env, timeout=60)
        return done.out.strip() if done.rc == 0 else ""

    def found_in(self, given: str) -> str:
        if given == "main":
            sha = self.main_sha()
            return f"main@{sha}" if sha else ""
        return given or self.releases().newest() or ""

    def everything(self) -> list[dict[str, Any]]:
        """Every bead, closed and pinned ones included."""
        return self.t.everything()

    def rows(self) -> list[dict[str, Any]]:
        """The beads lint and stats judge: every bead that is not closed, pinned ones included (one scope for both)."""
        return in_scope(self.everything())

    def fresh(self, bead: str) -> dict[str, Any]:
        full = self.t.exact(bead)
        found = json.loads(self.t.run("bd", "show", full, "--json"))
        return dict((found if isinstance(found, list) else [found])[0])

    def context(self, rows: list[dict[str, Any]]) -> schema.Context:
        cut = schema.stamp(self.v.raw["limits"].get("cutover")) or 0.0
        tree_cut = schema.stamp(self.v.raw["limits"].get("worktree_cutover")) or 0.0
        return schema.Context(now=self.t.clock.now(), releases=self.releases(), rows={str(r.get("id")): r for r in rows}, cutover=cut, prefix=self.t.prefix,
                              worktree_cutover=tree_cut)

    # -- writes
    def bd(self, *args: str) -> str:
        return self.t.last("bd", *args, *(["--actor", self.who.actor] if self.who.actor else []))

    def comment(self, full: str, verdict: str, evidence: str, remains: str = "nothing") -> str:
        day = time.strftime("%Y-%m-%d", time.localtime(self.t.clock.now()))
        text = f"Triage {day}: {verdict.rstrip('.')}. {evidence.rstrip('.')}. Remains: {remains.rstrip('.') or 'nothing'}."
        self.bd("comments", "add", full, text)
        return text

    def update(self, full: str, row: dict[str, Any], patch: repair.Patch, unset: list[str] | None = None) -> str:
        args = patch.args(row)[2:]
        args += [a for k in unset or [] for a in ("--unset-metadata", k)]
        return self.bd("update", full, *args) if args[1:] or args else "nothing to change"


def suffix(full: str, prefix: str) -> str:
    return full.removeprefix(prefix)


# -- add

class Added(Model):
    bead: str
    by: str
    via: str
    found_in: str
    dry_run: bool = False
    command: list[str] = []
    comment: str = ""
    ask_row: str = ""
    note: str = ""  # what --owner could not do beside the bead (the bead itself exists)

    def render(self) -> list[str]:
        if self.dry_run:
            return [json.dumps(self.command)]
        return [self.bead, f"  by {self.by}, via {self.via}, found in {self.found_in}, phase idea", *([f"  note: {self.note}"] if self.note else [])]


def add(s: Schema, new: schema.NewBead, *, assignee: str = "", parent: str = "", blocked_by: str = "", from_bead: str = "", owner: bool = False,
        force_new: bool = False, dry_run: bool = False, body_file: str = "") -> Added:
    t, v = s.t, s.v
    if body_file:
        new.description = Path(body_file).read_text(encoding="utf-8") if body_file != "-" else sys.stdin.read()
    new.by, new.agent = new.by or s.who.by, new.agent or s.who.agent
    now = t.clock.now()
    if owner:
        new.via = new.via or "owner"
        new.source = new.source or "owner " + time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    if from_bead:
        new.via = new.via or "work"
        new.source = new.source or t.bid(from_bead)
    named, new.found_in = new.found_in, s.found_in(new.found_in)
    wrong = schema.problems(new, v)
    if wrong:
        raise Refuse("the bead is incomplete, nothing was created:\n  " + "\n  ".join(wrong), template(new), code=USAGE)
    rows = s.rows()
    same = [r for r in rows if r.get("status") != "closed" and schema.normal_title(str(r.get("title") or "")) == schema.normal_title(new.title)]
    if same and not force_new:
        raise Refuse("an open bead has the same title: " + "; ".join(f"{suffix(str(r['id']), t.prefix)} {r.get('title')}" for r in same[:5]),
                     "sm work show ID   (or add --new if it is really another one)", code=USAGE)
    labels = schema.labels_of(new)
    meta = schema.metadata_of(new, v)
    if named:
        meta["named_in"] = new.found_in
    elif new.via in v.meta("person_via"):
        meta["inferred"] = "found_in"  # nobody asked that person on which version
    confirm = new.kind == "bug" and new.via == "owner"
    if confirm:
        labels.append("confirmed")
        meta["confirmed_in"] = new.found_in
    deps = [*([f"discovered-from:{t.bid(from_bead)}"] if from_bead else []), *([f"blocked-by:{t.bid(blocked_by)}"] if blocked_by else [])]
    args = ["create", "--title", new.title, "--type", v.kinds[new.kind]["type"], "--priority", new.priority, "--labels", ",".join(dict.fromkeys(labels)),
            "--metadata", json.dumps(meta, sort_keys=True), "--description", schema.description_of(new), "--silent"]
    if new.accept:
        args += ["--acceptance", "\n".join(a if a.startswith("- ") else f"- {a}" for a in new.accept)]
    if new.due:
        args += ["--due", iso(new.due, now)]
    if deps:
        args += ["--deps", ",".join(deps)]
    if parent:
        args += ["--parent", t.bid(parent), "--no-inherit-labels"]  # bd would add the epic's kind and size to the child's own
    if assignee:
        args += ["--assignee", assignee]
    if dry_run:
        return Added(bead="", by=new.by, via=new.via, found_in=new.found_in, dry_run=True, command=["bd", *args, "--actor", s.who.actor])
    created = s.bd(*args)
    if not (created.startswith(t.prefix) and re.fullmatch(r"[a-z0-9]{3,12}(?:\.[0-9]+)*", created[len(t.prefix):])):
        raise Refuse(f"the tracker printed no bead id (last line: {created!r}); look for the bead before adding it again", "sm work list all")
    flow_record.write("asked", now, bead=created, by=new.via, kind=new.kind)
    said = s.comment(created, f"confirmed in {new.found_in} by owner", new.source, "steps another agent can follow") if confirm else ""
    row = note = ""
    if owner:
        from ..asks_lib import asks

        try:
            row = asks.add(f"{new.title} ({t.stamp()})", s.rt).row
        except LookupError as exc:  # the bead exists and is the ask (via=owner): its id is printed, never lost in a refusal
            note = (f"no ask row was added: the tracking document has no asks table (no line starts with '{exc.args[0]}'); "
                    "the bead with via=owner is the record of the ask")
    return Added(bead=suffix(created, t.prefix), by=new.by, via=new.via, found_in=new.found_in, comment=said, ask_row=row, note=note)


def template(new: schema.NewBead) -> str:
    kind = new.kind or "KIND"
    bug = ' --sev minor --repro "STEP" --expected "TEXT" --actual "TEXT"' if kind == "bug" else ""
    extra = ' --options "TEXT" --due WHEN' if kind == "decision" else ' --goal "TEXT" --due WHEN' if kind == "spike" else ""
    origin = "" if new.via and new.source else " --via CHANNEL --source REF   (or --owner, --from ID)"
    return (f'sm work add "{new.title or "TITLE"}" -k {kind} -p {new.priority or "N"} --size {new.size or "S"} --repo {",".join(new.repo) or "REPO"} '
            f'--area {",".join(new.area) or "AREA"} -d "{new.description[:40] or "TEXT"}"{bug}{extra}{origin}')


# -- set

class Changed(Model):
    bead: str
    action: str
    changes: list[str] = []
    comment: str = ""
    output: str = ""

    def render(self) -> list[str]:
        return [f"{self.bead} {self.action}: {', '.join(self.changes) or 'nothing to change'}", *([f"  {self.comment}"] if self.comment else [])]


@dataclass
class Edits:
    add: list[str]
    remove: list[str]
    keys: dict[str, str]
    why: str


def parse(items: list[str]) -> Edits:
    add, remove, keys, why = [], [], {}, []
    for item in items:
        if item.startswith("+") and len(item) > 1:
            add.append(item[1:])
        elif item.startswith("-") and len(item) > 1 and " " not in item:
            remove.append(item[1:])
        elif re.fullmatch(r"[a-z_]+=.*", item, re.S):
            k, _, val = item.partition("=")
            keys[k] = val
        else:
            why.append(item)
    return Edits(add, remove, keys, " ".join(why).strip())


NATIVE = ("priority", "title", "due", "assignee", "phase")


def plan_set(s: Schema, row: dict[str, Any], e: Edits, *, allow_late: bool = False) -> tuple[repair.Patch, list[str], list[str], str]:
    """(the patch, metadata keys to unset, the change list, the comment verdict) of a `set`; refuses what the rules
    forbid. ALLOW_LATE: a command that does the thing (claim, pr) may write building, review or shipped."""
    v, t = s.v, s.t
    full, labs, meta = str(row["id"]), schema.labels(row), schema.metadata(row)
    patch, unset, changes, verdicts = repair.Patch(bead=full), [], [], []
    bad = [x for x in e.add if v.group_of(x) is None or x.startswith("phase:") or x == "confirmed"]
    if bad:
        raise Refuse(f"not a label you can set: {', '.join(bad)} (phase=..., `sm work confirm` for confirmed)", "sm work schema", code=USAGE)
    unknown = [k for k in e.keys if k not in (*NATIVE, *v.meta("keys"))]
    if unknown:
        raise Refuse(f"unknown key {', '.join(unknown)}: {', '.join((*NATIVE, *v.meta('keys')))}", "sm work schema", code=USAGE)
    for label in e.add:
        group = v.group_of(label)
        if group in ("kind", "size", "severity"):
            patch.remove += [x for x in labs if v.group_of(x) == group and x != label]
            if group == "kind" and row.get("issue_type") != v.kinds[label]["type"]:
                patch.type = v.kinds[label]["type"]
        if label not in labs:
            patch.add.append(label)
            changes.append(f"+{label}")
        if group == "waiting":
            verdicts.append(label)
    for label in e.remove:
        if label in labs:
            patch.remove.append(label)
            changes.append(f"-{label}")
    for key, value in e.keys.items():
        if key in v.meta("versions") and value and not schema.well_formed(value):
            raise Refuse(f"{key}={value} is not a version (0.9.58, 0.9.58+37, main@sha7)", "sm work schema", code=USAGE)
        if key in ("by", "via") and value not in v.meta(key):
            raise Refuse(f"{key} is one of {', '.join(v.meta(key))}", "sm work schema", code=USAGE)
        if key == "next_at" and value and not schema.MOMENT.fullmatch(value):
            raise Refuse(f"next_at={value} is not a time with its zone (2026-12-24T15:40:00Z)", "sm work schema", code=USAGE)
        if key == "worktree" and value and not schema.WHERE.fullmatch(value):
            raise Refuse(f"worktree={value} is not <host>:<absolute path>", f"sm work set ID worktree={where('.')}", code=USAGE)
        if key == "priority":
            if value not in ("0", "1", "2", "3"):
                raise Refuse("priority is 0-3", "sm work set ID priority=2", code=USAGE)
            sev = [x for x in [*labs, *patch.add] if v.group_of(x) == "severity" and x not in patch.remove]
            hint = v.suggest(sev[-1]) if sev else None
            if hint is not None and abs(int(value) - hint) >= 2:
                verdicts.append(f"P{value} for {sev[-1]}")
        elif key == "phase":
            _phase(s, row, value, patch, verdicts, allow_late)
        elif key == "due":
            patch.due = iso(value, t.clock.now()) if value else ""
        elif key == "title":
            if schema.PREFIX.match(value) or "\n" in value or not v.limit("title_min") <= len(value) <= v.limit("title_max"):
                raise Refuse(f"title: one line of {v.limit('title_min')}-{v.limit('title_max')} characters, no prefix", "sm work schema", code=USAGE)
            patch.title = value
        elif key == "assignee":
            pass  # the caller passes --assignee
        elif value:
            patch.meta[key] = value
        else:
            unset.append(key)
        changes.append(f"{key}={value}")
    if schema.NEXT in patch.add and not (patch.meta.get("next_at") or meta.get("next_at")):
        patch.meta["next_at"] = datetime.fromtimestamp(t.clock.now(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if schema.NEXT in patch.remove and meta.get("next_at") and "next_at" not in e.keys:
        unset.append("next_at")
    if patch.meta.get("found_in"):
        patch.meta["named_in"] = patch.meta["found_in"]
    if "worktree" in patch.meta:
        patch.meta.update(handoffs.record(meta, patch.meta["worktree"], t.clock.now()))
    if "phase" in e.keys and "worktree" not in e.keys and unset_worktree(row, v, e.keys["phase"]):
        unset.append("worktree")  # the bead leaves building and review: its worktree is history
        changes.append("worktree=")
    inferred = [x for x in meta.get("inferred", "").split(",") if x]
    confirmed = {k for k in e.keys} | {v.group_of(x) or "" for x in e.add}
    if inferred and confirmed & set(inferred):
        rest = [x for x in inferred if x not in confirmed]
        if rest:
            patch.meta["inferred"] = ",".join(rest)
        else:
            unset.append("inferred")
    return patch, unset, changes, "; ".join(verdicts)


def _phase(s: Schema, row: dict[str, Any], to: str, patch: repair.Patch, verdicts: list[str], allow_late: bool) -> None:
    v = s.v
    if to not in v.phases:
        raise Refuse(f"phase is one of {', '.join(v.phases)}", "sm work schema", code=USAGE)
    now = schema.phase_of(row) or ""
    back = bool(now) and now in ORDER and ORDER.index(to) < ORDER.index(now)
    if to in ("building", "review", "shipped") and not allow_late and not back:
        raise Refuse(f"phase {to} is written by the command that does it (brief or claim, pr, pr merged)", "sm work claim | sm work pr", code=USAGE)
    if to == "clarified" and not back and not allow_late:
        raise Refuse("phase clarified comes with a Triage verdict", "sm work triage ID valid --evidence E", code=USAGE)
    if to == "ready":
        if s.who.agent != "coordinator":
            raise Refuse("only the coordinator sets phase=ready (checkers end the Triage comment with `propose ready`)", "SM_AGENT=coordinator sm work set ID phase=ready", code=USAGE)
        would = {**row, "labels": [*[x for x in schema.labels(row) if not x.startswith("phase:") and x not in patch.remove], *patch.add, "phase:ready"]}
        found = [f for f in schema.lint(would, v, s.context(s.rows())) if f.rule == "ready" and f.level == "error"]
        if found:
            raise Refuse("not ready: " + "; ".join(f.message for f in found), found[0].fix, code=USAGE)
    patch.remove += [x for x in schema.labels(row) if x.startswith("phase:") and x != f"phase:{to}"]
    if f"phase:{to}" not in schema.labels(row):
        patch.add.append(f"phase:{to}")
    if row.get("status") not in (v.phases[to], "deferred"):
        patch.status = v.phases[to]
    if now != to:
        verdicts.append(f"phase {now or 'none'} -> {to}")
    if back:
        patch.notes.append("back")


def set_fields(s: Schema, bead: str, items: list[str]) -> Changed:
    row = s.fresh(bead)
    full = str(row["id"])
    e = parse(items)
    patch, unset, changes, verdict = plan_set(s, row, e)
    needs_why = "back" in patch.notes or any(s.v.group_of(x) == "waiting" for x in patch.add) or verdict.startswith("P") or "; P" in verdict
    if needs_why and not e.why:
        raise Refuse(f"{verdict or 'this change'} needs WHY: it becomes the Triage comment", f'sm work set {bead} {" ".join(items)} "why"', code=USAGE)
    args = patch.args(row)[3:] + [a for k in unset for a in ("--unset-metadata", k)] + (["--assignee", e.keys["assignee"]] if "assignee" in e.keys else [])
    if "priority" in e.keys:
        args += ["--priority", e.keys["priority"]]
    out = s.bd("update", full, *args) if args else "nothing to change"
    phase = next((x.partition(":")[2] for x in patch.add if x.startswith("phase:")), "")
    note_phase(s, full, phase)
    said = s.comment(full, verdict or "set " + ", ".join(changes), e.why) if e.why else ""
    return Changed(bead=suffix(full, s.t.prefix), action="set", changes=changes, comment=said, output=out)


# -- triage, confirm, verify

def triage(s: Schema, bead: str, verdict: str, evidence: str, remains: str, items: list[str]) -> Changed:
    v = s.v
    if not evidence.strip():
        raise Refuse("give the evidence a reader can open (repo@sha path:line, URL, run id, test name)", f'sm work triage {bead} {verdict} --evidence "..."', code=USAGE)
    word = next((w for w in v.raw["triage"]["verdicts"] if verdict == w or verdict.startswith(w + " ") or (w == "ask:" and verdict.startswith("ask:"))), None)
    if word is None:
        raise Refuse(f"verdict is one of: {', '.join(v.raw['triage']['verdicts'])}", f'sm work triage {bead} valid --evidence "..."', code=USAGE)
    row = s.fresh(bead)
    full = str(row["id"])
    if s.who.actor and str(row.get("created_by") or "") == s.who.actor and s.who.agent != "unknown":
        raise Refuse("a checker never triages a bead it filed", "let another agent triage it", code=USAGE)
    e = parse(items)
    if word == "valid" and (schema.phase_of(row) or "idea") == "idea":
        e.keys["phase"] = "clarified"
    if word == "ask:":
        e.add.append("needs-owner")
        if not row.get("due_at") and "due" not in e.keys:
            e.keys["due"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(s.t.clock.now() + v.limit("owner_due_days") * schema.DAY))
    patch, unset, changes, _ = plan_set(s, row, e, allow_late=True)
    args = patch.args(row)[3:] + [a for k in unset for a in ("--unset-metadata", k)]
    out = s.bd("update", full, *args) if args else ""
    said = s.comment(full, verdict, evidence, remains)
    if word in v.raw["triage"]["closing"]:
        reason = verdict if word == "fixed in" else f"Not fixed: {verdict}"
        drop = [x for x in schema.labels(row) if x.startswith("phase:")]
        if drop or unset_worktree(row, v):
            s.bd("update", full, *[a for x in drop for a in ("--remove-label", x)], *unset_worktree(row, v))
        out = s.t.close(full, f"{reason}. {evidence}", s.who.actor)
    return Changed(bead=suffix(full, s.t.prefix), action=f"triage {word.rstrip(':')}", changes=changes, comment=said, output=out)


def confirm(s: Schema, bead: str, how: str, ref: str, version: str = "", tried: str = "", question: str = "") -> Changed:
    v = s.v
    row = s.fresh(bead)
    full = str(row["id"])
    if schema.kind_of(row, v) != "bug":
        raise Refuse("only a bug is confirmed", "sm work set ID +bug", code=USAGE)
    version = s.found_in(version)
    if not schema.well_formed(version):
        raise Refuse("no release known: give --in VERSION", f"sm work confirm {bead} HOW REF --in 0.9.58", code=USAGE)
    if tried:
        due = iso(time.strftime("%Y-%m-%d %H:%M", time.localtime(s.t.clock.now() + v.limit("owner_due_days") * schema.DAY)), 0)
        s.bd("update", full, "--add-label", "needs-owner", *(["--due", due] if not row.get("due_at") else []))
        said = s.comment(full, f"not reproduced in {version}", tried, f"ask: {question or 'which build and which steps show it?'}")
        return Changed(bead=suffix(full, s.t.prefix), action="not reproduced", changes=["+needs-owner"], comment=said)
    if how not in v.how:
        raise Refuse(f"HOW is one of {', '.join(v.how)} (strongest first); reading the code does not count", f"sm work confirm {bead} repro REF", code=USAGE)
    if not ref.strip():
        raise Refuse("give REF: test id, run URL, screenshot path, path:line", f"sm work confirm {bead} {how} REF", code=USAGE)
    if how == "ci" and "flaky" in schema.labels(row) and len(runs := run_refs(ref)) < 2:
        raise Refuse(f"a flaky bug is confirmed by ci with two or more failing runs; REF names {len(runs)} distinct run(s)",
                     f'sm work confirm {bead} ci "RUN_URL_1 RUN_URL_2"', code=USAGE)
    out = s.bd("update", full, "--add-label", "confirmed", "--set-metadata", f"confirmed_in={version}")
    said = s.comment(full, f"confirmed in {version} by {how}", ref)
    return Changed(bead=suffix(full, s.t.prefix), action="confirm", changes=["+confirmed", f"confirmed_in={version}"], comment=said, output=out)


RUN = re.compile(r"/runs/(\d+)|(?<![\w/.-])(\d{6,})(?![\w/.-])")


def run_refs(ref: str) -> set[str]:
    """The distinct CI run ids in REF: run URLs (`.../actions/runs/N`) or bare run ids of six or more digits."""
    return {a or b for a, b in RUN.findall(ref)}


def verify(s: Schema, bead: str, how: str, ref: str, version: str = "", still: bool = False) -> Changed:
    v = s.v
    row = s.fresh(bead)
    full, meta = str(row["id"]), schema.metadata(row)
    version = s.found_in(version)
    if not schema.VERSION.fullmatch(version):
        raise Refuse("give --in VERSION: the released version it was checked on", f"sm work verify {bead} {how} REF --in 0.9.59", code=USAGE)
    phases = [x for x in schema.labels(row) if x.startswith("phase:")]
    if still:
        args = [*[a for x in phases if x != "phase:ready" for a in ("--remove-label", x)], "--add-label", "phase:ready", "--status", "open",
                "--set-metadata", f"confirmed_in={version}", *(["--unset-metadata", "fixed_in"] if meta.get("fixed_in") else []), *unset_worktree(row, v, "ready")]
        if schema.kind_of(row, v) == "bug":
            args += ["--add-label", "confirmed"]
        out = s.bd("update", full, *args)
        said = s.comment(full, f"still there in {version}", ref or how)
        return Changed(bead=suffix(full, s.t.prefix), action="still there", changes=["phase=ready", f"confirmed_in={version}", "-fixed_in"], comment=said, output=out)
    if how not in v.how:
        raise Refuse(f"HOW is one of {', '.join(v.how)}", f"sm work verify {bead} test REF --in {version}", code=USAGE)
    fixed = meta.get("fixed_in", "")
    if schema.VERSION.fullmatch(fixed) and schema.vkey(version) < schema.vkey(fixed):
        raise Refuse(f"verified_in {version} is before fixed_in {fixed}", f"sm work verify {bead} {how} REF --in {fixed}", code=USAGE)
    if s.releases().tags and not s.releases().published(version):
        raise Refuse(f"{version} is no published release: verify on the released build", "sm release", code=USAGE)
    s.bd("update", full, "--set-metadata", f"verified_in={version}", *[a for x in phases for a in ("--remove-label", x)], *unset_worktree(row, v))
    said = s.comment(full, f"verified in {version} by {how}", ref)
    out = s.t.close(full, f"verified in {version} by {how}: {ref}", s.who.actor)
    return Changed(bead=suffix(full, s.t.prefix), action="verify", changes=[f"verified_in={version}", "closed"], comment=said, output=out)


# -- phase moves of the commands that do the thing

def _assignment(s: Schema, row: dict[str, Any], value: str, key: str = "") -> list[str]:
    meta = schema.metadata(row)
    changes = {"worktree": value} if meta.get("worktree") != value else {}
    changes.update(handoffs.record(meta, value, s.t.clock.now(), key))
    return [arg for name, val in changes.items() for arg in ("--set-metadata", f"{name}={val}")]


def move(s: Schema, bead: str, to: str, extra: list[str] | None = None, worktree: str = "") -> str:
    """Write phase TO and its status together (claim, pr, merge); extra bd update arguments ride along. WORKTREE (a
    path on this machine) sets the metadata `worktree`; a phase outside building and review clears it."""
    row = s.fresh(bead)
    full = str(row["id"])
    drop = [x for x in schema.labels(row) if x.startswith("phase:") and x != f"phase:{to}"]
    tree = _assignment(s, row, where(worktree)) if worktree else unset_worktree(row, s.v, to)
    args = [*[a for x in drop for a in ("--remove-label", x)], *(["--add-label", f"phase:{to}"] if f"phase:{to}" not in schema.labels(row) else []),
            *(["--status", s.v.phases[to]] if row.get("status") not in (s.v.phases[to], "deferred") else []), *(extra or []), *tree]
    out = s.bd("update", full, *args) if args else ""
    note_phase(s, full, to, worktree)
    return out


def note_phase(s: Schema, full: str, phase: str, worktree: str = "") -> None:
    """The phases that are a station of the flow go into its record, with the folder and branch the work is in."""
    if phase in ("building", "review"):
        folder, branch = seen.worktree(str(Path(worktree).expanduser())) if worktree else ("", "")
        flow_record.write(phase, s.t.clock.now(), bead=full, folder=folder, branch=branch, by=s.who.agent)


def mark_worktree(s: Schema, bead: str, worktree: str, key: str = "") -> str:
    """`sm ship WORKTREE`: name the worktree on the bead it ships, when the bead is in building or review (any other
    phase would make it stale at once). Returns what was done, for the ship output."""
    row = s.fresh(bead)
    full, phase, value = str(row["id"]), schema.phase_of(row) or "", where(worktree)
    if phase not in s.v.worktree_phases:
        return f"worktree not recorded on {suffix(full, s.t.prefix)}: phase {phase or 'none'}"
    if not (args := _assignment(s, row, value, key)):
        return f"worktree {value} on {suffix(full, s.t.prefix)}"
    s.bd("update", full, *args)
    return f"worktree {value} recorded on {suffix(full, s.t.prefix)}"


def next_release(s: Schema, row: dict[str, Any]) -> str:
    target = schema.metadata(row).get("target", "")
    if schema.VERSION.fullmatch(target) and not s.releases().published(target):
        return target
    return s.releases().after(s.t.clock.now()) or ""


# -- lint

class LintReport(Model):
    findings: list[schema.Finding] = []
    beads: int = 0
    counts: dict[str, int] = {}
    worst: list[str] = []
    summary: bool = False
    unchanged: bool = False
    fixed: list[str] = []
    created: dict[str, str] = Field(default={}, exclude=True)  # bead -> when: an alarm names the oldest

    @property
    def exit_code(self) -> int:
        return 1 if any(f.level == "error" for f in self.findings) else 0

    def render(self) -> list[str]:
        if self.summary:
            if self.unchanged:
                return []
            return [f"{self.beads} beads, {sum(self.counts.values())} findings", *(f"  {n:>4} {rule}" for rule, n in sorted(self.counts.items(), key=lambda x: -x[1])),
                    *(["worst: " + ", ".join(self.worst)] if self.worst else [])]
        return [*(f"fixed {x}" for x in self.fixed), *(f.line() for f in self.findings)]


def repairs(s: Schema, row: dict[str, Any]) -> list[tuple[list[str], str]]:
    """What `lint --fix` writes on one bead: the arguments of each bd call, and what it changes in words."""
    out = []
    patch = due_iso(repair.fix(row, s.v))
    if not patch.empty():
        out.append((patch.args(row)[1:], " ".join(patch.fields())))
    meta, releases = schema.metadata(row), s.releases()  # an open bead that missed its release aims at the next one, the fix the finding names
    target = meta.get("target", "")
    if row.get("status") != "closed" and target and not meta.get("fixed_in") and releases.published(target) and (later := releases.after(None)):
        out.append((["update", str(row["id"]), "--set-metadata", f"target={later}"], f"target={later}"))
    return out


def lint(s: Schema, ids: list[str], rules: list[str], since: str = "", summary: bool = False, fix: bool = False, warnings: bool = True) -> LintReport:
    bad = [r for r in rules if r not in schema.RULES]
    if bad:
        raise Refuse(f"unknown rule {', '.join(bad)}: {', '.join(schema.RULES)}", "sm work lint --rule ready", code=USAGE)
    rows = s.rows()
    wanted = {s.t.bid(i) for i in ids}
    after = schema.stamp(since if "T" in since else f"{since}T00:00:00+00:00") if since else None
    if since and after is None:
        raise Refuse(f"--since {since!r} is not a date (YYYY-MM-DD)", "sm work lint --since 2026-11-30", code=USAGE)
    chosen = [r for r in rows if (not wanted or r.get("id") in wanted) and (after is None or (schema.stamp(r.get("created_at")) or 0) >= after)]
    fixed = []
    if fix and (todo := [str(row["id"]) for row in chosen if repairs(s, row)]):
        with s.t.writing():
            for full in todo:  # each bead as it is now, under the lock: what was listed may have changed since
                for args, what in repairs(s, s.t.exact_record(full)):
                    s.bd(*args)
                    fixed.append(f"{suffix(full, s.t.prefix)} {what}")
        rows = s.rows()
        chosen = [r for r in rows if any(r.get("id") == c.get("id") for c in chosen)]
    ctx = s.context(rows)
    found = [f for row in chosen for f in schema.lint(row, s.v, ctx) if (not rules or f.rule in rules) and (warnings or f.level == "error")]
    if warnings and (not rules or "labels" in rules) and (line := schema.gap_line(chosen, s.v, s.t.prefix)):
        found.append(line)
    counts: dict[str, int] = {}
    per: dict[str, int] = {}
    for f in found:
        counts[f.rule] = counts.get(f.rule, 0) + 1
        per[f.bead] = per.get(f.bead, 0) + (f.level == "error")
    report = LintReport(findings=found, beads=len(chosen), counts=counts, worst=[b for b, _ in sorted(per.items(), key=lambda x: -x[1])[:10]], summary=summary, fixed=fixed,
                        created={str(row.get("id", "")).removeprefix(s.t.prefix): str(row.get("created_at") or "") for row in chosen})
    if summary:
        store = s.rt.providers.store
        seen = store.load(SUMMARY, "counts") or {}
        report.unchanged = seen.get("counts") == counts and seen.get("beads") == len(chosen) and not fixed
        store.save(SUMMARY, "counts", {"counts": counts, "beads": len(chosen), "at": s.t.clock.now()})
    return report


# -- backfill

class Backfill(Model):
    applied: bool = False
    beads: int = 0
    changed: int = 0
    counts: dict[str, int] = {}
    samples: list[str] = []

    def render(self) -> list[str]:
        head = f"{'wrote' if self.applied else 'would write'} {self.changed} of {self.beads} beads" + ("" if self.applied else " (dry run; --apply writes)")
        return [head, *(f"  {n:>4} {name}" for name, n in sorted(self.counts.items(), key=lambda x: (-x[1], x[0]))), *self.samples]


def exported(s: Schema) -> dict[str, list[dict[str, Any]]]:
    """The comments of every bead (`bd list` carries only their count): the export has them, `bd export` else."""
    return s.t.read(lambda found: {str(row["id"]): list(row.get("comments") or []) for row in found.beads}, lambda: _exported(s))


def _exported(s: Schema) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for line in s.t.run("bd", "export").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            out[str(row["id"])] = list(row.get("comments") or [])
    return out


def counted(patch: repair.Patch) -> list[str]:
    names = [*patch.meta, *(f"+{x}" for x in patch.add)]
    names += ["-" + ("due-*" if x.startswith("due-") else x) for x in patch.remove]
    names += [n for n, value in (("type", patch.type), ("status", patch.status), ("title", patch.title), ("due_at", patch.due)) if value]
    return names + [f"inferred:{x}" for x in patch.inferred]


def backfill(s: Schema, apply: bool = False, ids: list[str] | None = None) -> Backfill:
    """What a script can know, on the beads that lack it. The plan needs no lock; only the beads it names are read again and
    written, under the tracker's lock."""
    rows = [r for r in s.rows() if r.get("status") != "closed" and (not ids or r.get("id") in {s.t.bid(i) for i in ids})]
    comments, releases = exported(s), s.releases()

    def patch_of(row: dict[str, Any]) -> repair.Patch:
        return due_iso(repair.backfill(row, s.v, releases, comments.get(str(row["id"])), s.t.prefix))

    found = [(str(row["id"]), patch) for row in rows if not (patch := patch_of(row)).empty()]
    if apply and found:
        planned, found = found, []
        with s.t.writing():
            back_up(s)
            for full, _ in planned:
                row = s.t.exact_record(full)  # checkers write with plain bd meanwhile: the bead as it is now
                if not (patch := patch_of(row)).empty():
                    s.bd(*patch.args(row)[1:])
                    found.append((full, patch))
    counts: dict[str, int] = {}
    for _, patch in found:
        for name in counted(patch):
            counts[name] = counts.get(name, 0) + 1
    samples = [f"  e.g. {suffix(full, s.t.prefix)}: {' '.join(counted(patch))[:160]}" for full, patch in found[:5]]
    return Backfill(applied=apply, beads=len(rows), changed=len(found), counts=counts, samples=samples)


def back_up(s: Schema) -> None:
    """`bd backup sync` before many beads are written. A tracker without a backup folder refuses with the command that sets one."""
    try:
        s.t.run("bd", "backup", "sync")
    except Refuse as refusal:
        if "backup destination" not in str(refusal):
            raise
        raise Refuse("the tracker has no backup folder yet, and this writes many beads: nothing was written", "bd backup init FOLDER   (in the tracker's directory)") from None


# -- stats

BREAKDOWNS = ("priority", "phase", "kind", "severity", "size", "repo", "area", "tags", "target", "worktree")
TAGS = ("needs-owner", "needs-screenshot", "needs-device", "confirmed", "flaky")


class Building(Model):
    """One bead in building or review and where it is worked on."""

    bead: str
    phase: str
    assignee: str = ""
    worktree: str = ""

    def line(self) -> str:
        return f"  {self.bead:<6} {self.phase:<8} {(self.assignee or '-')[:20]:<20} {self.worktree or '-'}"


class Stats(Model):
    open: int = 0
    closed: int = 0
    closed_today: int = 0
    closed_week: int = 0
    release: str = ""
    lint_errors: int = 0
    failing: int = 0
    by: dict[str, dict[str, int]] = {}
    assignments: list[handoffs.Assignment] = []
    building: list[Building] = []  # with --by worktree: the beads in building and review, with their worktree
    only: str = ""
    as_json: bool = False

    def render(self) -> list[str]:
        if self.as_json:
            return [json.dumps(self.model_dump(exclude={"as_json"}), sort_keys=True)]
        head = [f"beads{' for ' + self.release if self.release else ''}: {self.open} open, {self.closed} closed ({self.closed_today} today, {self.closed_week} this week)",
                f"lint: {self.lint_errors} errors on {self.failing} of {self.open} open beads"] if not self.only else []
        rows = []
        for name, counts in self.by.items():
            cells = "  ".join(f"{k} {n}" for k, n in counts.items()) or "-"
            rows.append(f"{name:<9} {cells}")
        return [*head, *rows, *(b.line() for b in self.building)]


def stats(s: Schema, by: str = "", release: str = "", as_json: bool = False) -> Stats:
    """Counts of the beads from one `bd list --all` read: open and closed, and the open ones by field."""
    if by and by not in BREAKDOWNS:
        raise Refuse(f"--by is one of {', '.join(BREAKDOWNS)}", "sm work stats --by phase", code=USAGE)
    v, now = s.v, s.t.clock.now()
    rows = s.everything()
    if release:
        rows = [r for r in rows if schema.metadata(r).get("target") == release]
    opened = in_scope(rows)
    closed = [r for r in rows if r.get("status") == "closed"]
    day = time.localtime(now)
    midnight = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, 0, 0, 0, 0, 0, -1))
    at = [schema.stamp(r.get("closed_at")) or 0 for r in closed]

    def count(values: list[str], top: int = 0) -> dict[str, int]:
        tally: dict[str, int] = {}
        for value in values:
            tally[value] = tally.get(value, 0) + 1
        ordered = sorted(tally.items(), key=lambda x: (-x[1], x[0]))
        return dict(ordered[:top] if top else ordered)

    working = [r for r in opened if schema.phase_of(r) in v.worktree_phases]

    def group(name: str) -> list[str]:
        return [x for r in opened for x in schema.labels(r) if v.group_of(x) == name]

    breakdown = {
        "priority": count([f"P{r.get('priority')}" for r in opened]),
        "phase": count([schema.phase_of(r) or "none" for r in opened]),
        "kind": count([schema.kind_of(r, v) or "none" for r in opened]),
        "severity": count([next((x for x in schema.labels(r) if v.group_of(x) == "severity"), "none") for r in opened if schema.kind_of(r, v) == "bug"]),
        "size": count([next((x for x in schema.labels(r) if v.group_of(x) == "size"), "none") for r in opened]),
        "repo": count(group("repo")),
        "area": count(group("area"), 10),
        "tags": {t: n for t in TAGS if (n := sum(1 for r in opened if t in schema.labels(r)))},
        "target": count([schema.metadata(r).get("target") or "unscheduled" for r in opened]),
        "worktree": count([(schema.metadata(r).get("worktree") or "none").split(":")[0] for r in working]),  # per host
    }
    ctx = s.context(opened)
    errors = [f for r in opened for f in schema.lint(r, v, ctx) if f.level == "error"]
    return Stats(open=len(opened), closed=len(closed), closed_today=sum(1 for t in at if t >= midnight), closed_week=sum(1 for t in at if t >= now - 7 * schema.DAY),
                 release=release, lint_errors=len(errors), failing=len({f.bead for f in errors}), by={by: breakdown[by]} if by else breakdown, only=by, as_json=as_json,
                 assignments=handoffs.recent(rows, s.t.prefix, now) if by == "worktree" else [],
                 building=[Building(bead=suffix(str(r.get("id")), s.t.prefix), phase=schema.phase_of(r) or "", assignee=str(r.get("assignee") or ""),
                                    worktree=schema.metadata(r).get("worktree", "")) for r in working] if by == "worktree" else [])
