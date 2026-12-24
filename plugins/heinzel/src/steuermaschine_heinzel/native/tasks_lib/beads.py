"""A thin layer over the issue tracker (bd) with this project's conventions.

IDs may be the short suffix or full. Deadlines are the native due_at, always passed as UTC ISO time because the
tracker's own parser shifts plain dates and times; old `due-YYYYMMDD-HHMM` labels (local time) are still read and
removed when a deadline is set. Notes are appended with the time and
never replace history.

A reading command reads the export of the tracker (export.py), so it never waits for the tracker's lock; what a command
writes, it decides on the tracker itself (`exact_record`, and every read inside a write).

Every call of the tracker is checked: a non-zero exit is a refusal that carries the tracker's own message, and nothing
that would follow it runs (no ask row for a bead that was not created, no new due label when the old ones could not be
removed). A bead id, given or printed by the tracker, must be the prefix plus a suffix of the project's form
(`[a-z0-9]{3,12}`, optionally `.N` child numbers); anything else is refused before the tracker is called.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from steuermaschine import USAGE, WAITING
from steuermaschine.engine import Refuse
from steuermaschine.models import Model

from ..coord_lib.base import child_env, setting, tracker_dir
from ..flow_lib import record as flow_record
from . import export, schema, sync


class TaskDone(Model):
    """What one write to the tracker did; `output` is the tracker's last line."""

    action: str
    bead: str
    output: str = ""
    ask_row: str = ""  # with --ask: the row added to the tracking document

    def render(self) -> list[str]:
        return [self.bead if self.action == "add" else self.output or "ok"]


class TaskNote(Model):
    at: str = ""  # the note's own stamp (HH:MM, sometimes with the date), or the close time
    text: str


class TaskRow(Model):
    bead: str
    priority: int | str | None = None
    assignee: str = ""
    due: str = ""  # MM-DD HH:MM local, or empty
    title: str
    overdue: bool | None = None
    kind: str = ""  # bug, feature, ... (the kind label, else the tracker's type)
    status: str = ""  # the tracker's status: open, in_progress, blocked, deferred, closed
    phase: str = ""  # the phase label without `phase:`
    repo: list[str] = []
    area: list[str] = []
    created: str = ""  # ISO time, UTC
    updated: str = ""
    description: str = ""
    notes: list[TaskNote] = []

    def line(self) -> str:
        return f"{self.bead:<5} P{'?' if self.priority is None else self.priority} {(self.assignee or '-')[:16]:<16} {self.due or '-':<11} {self.title[:70]}"


SHOWN_ROWS = 60  # lines of the text view; --format json carries every row


class TaskList(Model):
    rows: list[TaskRow] = []
    view: str = ""

    def render(self) -> list[str]:
        more = len(self.rows) - SHOWN_ROWS
        return [r.line() for r in self.rows[:SHOWN_ROWS]] + ([f"... {more} more (sm --format json work list {self.view} has every row)"] if more > 0 else [])


NOTE_STAMP = re.compile(r"(\d{2}:\d{2}(?: \d{4}-\d{2}-\d{2})?) (.*)")


def notes_of(text: str) -> list[TaskNote]:
    """The tracker's notes field (one appended note per `HH:MM text` line; other lines continue the note before)."""
    out: list[TaskNote] = []
    for line in str(text or "").splitlines():
        if found := NOTE_STAMP.fullmatch(line.strip()):
            out.append(TaskNote(at=found.group(1), text=found.group(2)))
        elif line.strip():
            if out:
                out[-1] = TaskNote(at=out[-1].at, text=f"{out[-1].text}\n{line.strip()}")
            else:
                out.append(TaskNote(text=line.strip()))
    return out


class TaskShown(Model):
    bead: str
    text: str

    def render(self) -> list[str]:
        return self.text.splitlines()


READS = ("list", "show", "ready", "export", "search")
SUFFIX = re.compile(r"[a-z0-9]{3,12}(?:\.[0-9]+)*")


def dlabel(x: str | None, now: float) -> str | None:
    if not x:
        return None
    v = time.strftime("%Y-%m-%d ", time.localtime(now)) + x if (len(x) <= 5 and ":" in x) else x
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        v += " 23:59"  # a bare date: end of that day, local
    return "due-" + v.replace("-", "").replace(" ", "-").replace(":", "")[:13]


def dts(i: dict[str, Any]) -> float | None:
    if i.get("due_at"):
        try:
            return datetime.fromisoformat(str(i["due_at"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    for lab in i.get("labels") or []:
        if lab.startswith("due-") and len(lab) == 17:
            try:
                return time.mktime(time.strptime(lab[4:], "%Y%m%d-%H%M"))
            except Exception:
                pass
    return None


def rows_of(text: str) -> list[dict[str, Any]] | None:
    """The beads in what a `bd ... --json` list printed, a line of words before it left out; None when that is no list."""
    for start in (0, text.find("[")):
        try:
            found = json.loads(text[max(start, 0):])
        except ValueError:
            continue
        rows = found.get("issues") if isinstance(found, dict) else found
        return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None
    return None


STATUSES = ("open", "in_progress", "blocked", "deferred", "closed", "pinned", "hooked")  # the tracker's own words


class Tracker:
    """The tracker of this project."""

    limit = 60.0  # seconds for one call of the tracker
    patience = sync.LOCK_WAIT_SECONDS  # seconds a write to this Mac's copy alone waits for the lock

    def __init__(self, rt: Any):
        s = rt.settings
        self._export: export.Export | None = None
        self.read_seconds = float(setting(s, "coord_tracker_read_seconds"))
        self.rt, self.commands, self.clock = rt, rt.providers.commands, rt.providers.clock
        self.root, self.prefix = str(tracker_dir(s)), str(setting(s, "coord_bead_prefix"))
        # bd finds its database by BEADS_DIR before the working directory: `sm work` then works from any directory.
        self.env = {**child_env(s), "BEADS_DIR": str(Path(self.root) / ".beads")}

    def run(self, *args: str) -> str:
        """The tracker's output (stdout and stderr). A non-zero exit refuses with the tracker's message."""
        return self._run(args, stdout_only=False)

    def stdout(self, *args: str) -> str:
        """The tracker's stdout alone, for answers that are parsed: a warning on stderr never breaks the JSON."""
        return self._run(args, stdout_only=True)

    # -- the export
    def export(self, within: float | None = None) -> export.Export | None:
        """The export this read uses. None: ask the tracker itself, because this command writes, there is no export, or it is
        older than WITHIN seconds."""
        if sync.writing():
            return None
        sync.before_bd()  # a read of `sm work` says when this copy and the remote drift apart
        if self._export is None:
            self._export = self._current()
        found = self._export
        return found if found is None or within is None or self.clock.now() - found.taken_at <= within else None

    def _current(self) -> export.Export | None:
        """The export with everything written so far. When something was written since, this read reads the database: it renews the
        export, with a short limit. When the tracker does not answer, the read uses the old one and says what is missing."""
        found, state = export.load(self.root), export.state(self.root)
        if found is None or (state and found.state == state):
            return found
        syncing = sync.TrackerSync.of(self.rt)
        if state:
            if why := export.take(syncing, after=self.clock.now(), wait=self.read_seconds, limit=self.read_seconds):
                self.say(f"tracker: the last write is missing here: the beads as of {sync.when(found.taken_at, self.clock.now())}; the tracker does not answer now ({why})")
            return export.load(self.root) or found
        if self.clock.now() - found.taken_at > export.LEFT_SECONDS:  # no tick renews it on this Mac
            export.retry(syncing, self.read_seconds)
            found = export.load(self.root)
        if found is not None:
            export.tell_age(found, self.clock.now(), self.say)
        return found

    def say(self, text: str) -> None:
        getattr(self.rt, "say", lambda _text: None)(text)

    def read[T](self, from_export: Callable[[export.Export], T | None], ask: Callable[[], T]) -> T:
        """One read: from the export, where it knows the answer; else from the tracker."""
        found = self.export()
        known = None if found is None else from_export(found)
        return ask() if known is None else known

    @contextmanager
    def writing(self) -> Iterator[None]:
        """Around a write outside `sm work`'s own sync: the lock of this Mac's copy, and a new export after it."""
        sync.before_bd()  # a command that syncs has the lock from here on
        self._export = None  # what is read from now on is read under the lock, and after it from the new export
        with sync.TrackerSync.of(self.rt).write(self.patience):
            yield

    def _run(self, args: tuple[str, ...], stdout_only: bool) -> str:
        sync.before_bd()  # inside `sm work`: a write takes the lock here
        reads = not sync.writing() and args[1] in READS
        limit = min(self.limit, self.read_seconds) if reads else self.limit
        done = self.commands.run(list(args), cwd=self.root, env=self.env, timeout=limit)
        text = str(done.out + done.err).strip()
        if done.rc == 124 and reads:
            raise Refuse(f"the tracker did not answer within {limit:g} s: another program holds it, and {export.FILE} does not have the answer",
                         "sm work list all", code=WAITING)
        if done.rc != 0:
            said = " / ".join(text.splitlines()[-3:]) or "no output"
            raise Refuse(f"the tracker refused ({' '.join(args[:2])}, exit {done.rc}): {said}", "sm work show ID")
        return str(done.out).strip() if stdout_only else text

    def last(self, *args: str) -> str:
        return (self.run(*args).splitlines() or [""])[-1]

    def bid(self, x: str) -> str:
        """The full id of a short or full bead id; refuses anything that is not of the project's form."""
        suffix = x[len(self.prefix):] if x.startswith(self.prefix) else x
        if not SUFFIX.fullmatch(suffix):
            raise Refuse(f"not a bead id: {x!r}", "sm work list all", code=USAGE)
        return self.prefix + suffix

    def stamp(self) -> str:
        return time.strftime("%H:%M", time.localtime(self.clock.now()))

    def jl(self, status: str | None = None, ready: bool = False, strict: bool = False) -> list[dict[str, Any]]:
        return self.read(lambda found: found.startable() if ready else found.select(status), lambda: self._listed(status, ready, strict))

    def everything(self) -> list[dict[str, Any]]:
        """Every bead, closed and pinned ones included."""
        return self.read(lambda found: found.beads, self._everything)

    def _everything(self) -> list[dict[str, Any]]:
        found = rows_of(self.stdout("bd", "list", "--all", "--json", "--limit", "0"))
        if found is None:
            raise Refuse("the tracker's bead list is not JSON", "sm work list all")
        return found

    def _listed(self, status: str | None, ready: bool, strict: bool) -> list[dict[str, Any]]:
        out = self.stdout("bd", "ready", "--json") if ready else self.stdout("bd", "list", *(["--status", status] if status else []), "--json", "--limit", "0")
        found = rows_of(out)
        if found is None and strict:
            said = (out.splitlines() or ["no output"])[0][:120]
            raise Refuse(f"the tracker's bead list is not JSON ({said}); nothing changed", "sm work show ID")
        return schema.work_order(found or []) if ready else found or []

    def row(self, i: dict[str, Any], now: float | None = None) -> TaskRow:
        t = dts(i)
        vocab = self.vocab()
        labs = schema.labels(i)
        notes = notes_of(str(i.get("notes") or ""))
        if i.get("status") == "closed" and i.get("close_reason"):
            notes.append(TaskNote(at=str(i.get("closed_at") or ""), text=f"Closed: {i['close_reason']}"))
        return TaskRow(bead=str(i["id"]).replace(self.prefix, ""), priority=i.get("priority"), assignee=i.get("assignee") or "",
                       due=time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "", title=str(i.get("title", "")), overdue=None if now is None or not t else t < now,
                       kind=schema.sort_of(i, vocab), status=str(i.get("status") or ""), phase=schema.phase_of(i) or "",
                       repo=[x for x in labs if vocab.group_of(x) == "repo"], area=[x for x in labs if vocab.group_of(x) == "area"],
                       created=str(i.get("created_at") or ""), updated=str(i.get("updated_at") or ""), description=str(i.get("description") or ""), notes=notes)

    def vocab(self) -> schema.Vocab:
        if not hasattr(self, "_vocab"):
            self._vocab = schema.load()
        return self._vocab

    def setdue(self, id_: str, x: str) -> None:
        for i in self.jl(None, strict=True):
            if i["id"] == id_:
                for lab in i.get("labels") or []:
                    if lab.startswith("due-"):
                        self.run("bd", "label", "remove", id_, lab)
        if dlabel(x, self.clock.now()):
            from .fields import iso

            self.run("bd", "update", id_, "--due", iso(x, self.clock.now()))  # the native due_at (the schema); old due-* labels went above

    # -- writes
    def note(self, bead: str, text: str) -> TaskDone:
        return TaskDone(action="note", bead=bead, output=self.last("bd", "update", self.exact(bead), "--append-notes", f"{self.stamp()} {text}"))

    def claim(self, bead: str, agent: str, due: str | None = None, worktree: str = "") -> TaskDone:
        from . import fields

        full = self.exact(bead)
        out = fields.move(fields.Schema(self.rt), full, "building", ["--assignee", agent], worktree=worktree)
        if due:
            self.setdue(full, due)
        return TaskDone(action="claim", bead=bead, output=out)

    def pr(self, bead: str, number: str, state: str = "open") -> TaskDone:
        """The `PR #N STATE` note, and the phase: open -> review, merged -> shipped with fixed_in (the target when it is
        not out yet, else the next release)."""
        from . import fields

        full = self.exact(bead)
        out = self.last("bd", "update", full, "--append-notes", f"{self.stamp()} PR #{number} {state}")
        if state in ("open", "merged"):
            s = fields.Schema(self.rt)
            if state == "open":
                fields.move(s, full, "review")
            else:
                version = fields.next_release(s, s.fresh(full))
                fields.move(s, full, "shipped", ["--set-metadata", f"fixed_in={version}"] if version else [])
        return TaskDone(action="pr", bead=bead, output=out)

    def exact(self, bead: str) -> str:
        return str(self.exact_record(bead)["id"])

    def known(self, bead: str) -> dict[str, Any]:
        """The record of `bead` for a command that only reads."""
        full = self.bid(bead)
        return self.read(lambda found: found.bead(full), lambda: self.exact_record(bead))

    def exact_record(self, bead: str) -> dict[str, Any]:
        """The record of `bead` only when the tracker knows exactly that bead: bd matches a partial id (`abc` finds
        `abcd`), so the id bd show resolves must be the one given. Refuses anything else before a write."""
        full = self.bid(bead)
        out = self.stdout("bd", "show", full, "--json")
        try:
            found = json.loads(out)
        except ValueError:
            raise Refuse(f"the tracker's answer for {full} is not JSON: nothing changed", "sm work show ID") from None
        rows = found if isinstance(found, list) else [found]
        ids = [str(r.get("id", "")) for r in rows if isinstance(r, dict)]
        if len(rows) != 1 or ids != [full]:
            raise Refuse(f"{bead!r} is not the exact id of one bead (the tracker resolves {full} to {', '.join(ids) or 'nothing'}): "
                         "nothing changed; give the whole id", "sm work list all", code=USAGE)
        return dict(rows[0])

    @staticmethod
    def placement_cleanup(row: dict[str, Any]) -> list[str]:
        """Arguments that remove a bead's phase and worktree."""
        phases = [str(x) for x in (row.get("labels") or []) if str(x).startswith("phase:")]
        tree = ["--unset-metadata", "worktree"] if schema.metadata(row).get("worktree") else []
        return [a for phase in phases for a in ("--remove-label", phase)] + tree

    def close(self, full: str, evidence: str, actor: str = "") -> str:
        out = self.last("bd", "close", full, "--force", "--reason", evidence, *(["--actor", actor] if actor else []))
        flow_record.write("closed", self.clock.now(), bead=full)
        return out

    def done(self, bead: str, evidence: str) -> TaskDone:
        """Close with the evidence; a closed bead has no phase, so its phase label goes first."""
        row = self.exact_record(bead)
        full = str(row["id"])
        if cleanup := self.placement_cleanup(row):
            self.run("bd", "update", full, *cleanup)
        return TaskDone(action="done", bead=bead, output=self.close(full, evidence))

    # -- reads
    def ls(self, what: str = "in_progress") -> TaskList:
        """The beads WHAT names: a tracker status (several with commas), `ready`, `all` that are open, or a kind (`bugs`). Another
        word is refused before the tracker is asked: it took 14 seconds to say so."""
        v = self.vocab()
        kind = next((name for name in v.kinds if what in (name, f"{name}s")), "")
        if not kind and what not in ("ready", "all") and not set(what.split(",")) <= set(STATUSES):
            words = ["ready", "all", "bugs", "features", *STATUSES, *(name for name in v.kinds if name not in ("bug", "feature"))]
            raise Refuse(f"'{what}' names no beads; these words do: {', '.join(words)}", "sm work list bugs", code=USAGE)
        found = self.jl(ready=True) if what == "ready" else self.jl(None if kind or what == "all" else what)
        return TaskList(rows=[self.row(i) for i in found if not kind or schema.sort_of(i, v) == kind], view=what)

    def show(self, bead: str) -> TaskShown:
        full = self.bid(bead)
        return TaskShown(bead=bead, text="\n".join(described(self.known(full)))[:1800])


def described(row: dict[str, Any]) -> list[str]:
    """One bead as text: what it is, then its words, the newest note last."""
    def section(name: str, text: Any) -> list[str]:
        return ["", name, *(f"  {line}".rstrip() for line in str(text).strip().splitlines())] if str(text or "").strip() else []

    def day(key: str) -> str:
        return str(row.get(key) or "")[:10]

    urgency = "?" if row.get("priority") is None else row["priority"]
    head = f"{row['id']}  {row.get('title') or ''}  [P{urgency} {row.get('status') or '?'}]"
    where = schema.metadata(row).get("worktree", "")
    facts = [str(row.get("issue_type") or ""), f"for {row['assignee']}" if row.get("assignee") else "", f"created {day('created_at')} by {row.get('created_by') or '?'}" if day("created_at") else "",
             f"updated {day('updated_at')}" if day("updated_at") else "", f"due {row['due_at']}" if row.get("due_at") else ""]
    waits = [f"{d.get('type')} {d.get('depends_on_id')}" for d in row.get("dependencies") or [] if isinstance(d, dict)]
    said = [f"{day_of(c)} {c.get('author') or '?'}: {c.get('text') or ''}" for c in row.get("comments") or [] if isinstance(c, dict)]
    return [head, *([f"worktree: {where}"] if where else []), *([", ".join(facts)] if (facts := [x for x in facts if x]) else []),
            *(["labels: " + ", ".join(schema.labels(row))] if schema.labels(row) else []), *([f"links: {', '.join(waits)}"] if waits else []),
            *section("CLOSED", row.get("close_reason")), *section("DESCRIPTION", row.get("description")), *section("ACCEPTANCE", row.get("acceptance_criteria")),
            *section("NOTES", row.get("notes")), *section("COMMENTS", "\n".join(said))]


def day_of(comment: dict[str, Any]) -> str:
    return str(comment.get("created_at") or "")[:16].replace("T", " ")
