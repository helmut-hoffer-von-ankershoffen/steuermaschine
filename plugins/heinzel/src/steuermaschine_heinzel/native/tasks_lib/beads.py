"""A thin layer over the issue tracker (bd) with this project's conventions.

IDs may be the short suffix or full. Deadlines are the native due_at, always passed as UTC ISO time because the
tracker's own parser shifts plain dates and times; old `due-YYYYMMDD-HHMM` labels (local time) are still read and
removed when a deadline is set. Notes are appended with the time and
never replace history.

Every call of the tracker is checked: a non-zero exit is a refusal that carries the tracker's own message, and nothing
that would follow it runs (no ask row for a bead that was not created, no new due label when the old ones could not be
removed). A bead id, given or printed by the tracker, must be the prefix plus a suffix of the project's form
(`[a-z0-9]{3,12}`, optionally `.N` child numbers); anything else is refused before the tracker is called.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from steuermaschine import USAGE
from steuermaschine.engine import Refuse
from steuermaschine.models import Model

from ..coord_lib.base import child_env, setting, tracker_dir
from . import schema, sync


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
        if self.view == "due":
            return [("OVERDUE " if r.overdue else "due     ") + r.line() for r in self.rows]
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


class Tracker:
    def __init__(self, rt: Any):
        s = rt.settings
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

    def _run(self, args: tuple[str, ...], stdout_only: bool) -> str:
        sync.before_bd()  # inside `sm work`: the command's pull (and, for a write, the lock and the push at its end)
        done = self.commands.run(list(args), cwd=self.root, env=self.env, timeout=60)
        text = str(done.out + done.err).strip()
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
        out = self.stdout("bd", "ready", "--json") if ready else self.stdout("bd", "list", *(["--status", status] if status else []), "--json", "--limit", "0")
        try:
            d = json.loads(out)
            return d if isinstance(d, list) else d.get("issues", [])
        except Exception:
            if strict:
                said = (out.splitlines() or ["no output"])[0][:120]
                raise Refuse(f"the tracker's bead list is not JSON ({said}); nothing changed", "sm work show ID") from None
            return []

    def row(self, i: dict[str, Any], now: float | None = None) -> TaskRow:
        t = dts(i)
        vocab = self.vocab()
        labs = schema.labels(i)
        notes = notes_of(str(i.get("notes") or ""))
        if i.get("status") == "closed" and i.get("close_reason"):
            notes.append(TaskNote(at=str(i.get("closed_at") or ""), text=f"Closed: {i['close_reason']}"))
        return TaskRow(bead=str(i["id"]).replace(self.prefix, ""), priority=i.get("priority"), assignee=i.get("assignee") or "",
                       due=time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "", title=str(i.get("title", "")), overdue=None if now is None or not t else t < now,
                       kind=schema.kind_of(i, vocab) or str(i.get("issue_type") or ""), status=str(i.get("status") or ""), phase=schema.phase_of(i) or "",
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

    def due_set(self, bead: str, when: str) -> TaskDone:
        self.setdue(self.exact(bead), when)
        return TaskDone(action="due-set", bead=bead, output="ok")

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

    def close(self, full: str, evidence: str) -> str:
        return self.last("bd", "close", full, "--force", "--reason", evidence)

    def done(self, bead: str, evidence: str) -> TaskDone:
        """Close with the evidence; a closed bead has no phase, so its phase label goes first."""
        row = self.exact_record(bead)
        full = str(row["id"])
        if cleanup := self.placement_cleanup(row):
            self.run("bd", "update", full, *cleanup)
        return TaskDone(action="done", bead=bead, output=self.close(full, evidence))

    # -- reads
    def due(self, minutes: int = 60) -> TaskList:
        now = self.clock.now()
        lim = now + 60 * minutes
        rows = [self.row(i, now) for i in sorted(self.jl("in_progress"), key=lambda i: dts(i) or 9e18) if (dts(i) or 9e18) <= lim]
        return TaskList(rows=rows, view="due")

    def ls(self, status: str = "in_progress") -> TaskList:
        found = self.jl(ready=True) if status == "ready" else self.jl(None if status == "all" else status)
        return TaskList(rows=[self.row(i) for i in found], view=status)

    def show(self, bead: str) -> TaskShown:
        """bd's own view; a bead with a metadata `worktree` gets it as the second line (bd show does not print metadata)."""
        full = self.bid(bead)
        text = self.run("bd", "show", full)
        try:
            found = json.loads(self.run("bd", "show", full, "--json"))
            row = (found if isinstance(found, list) else [found])[0]
            tree = schema.metadata(row).get("worktree", "") if isinstance(row, dict) else ""
        except (ValueError, IndexError, Refuse):
            tree = ""
        if tree:
            first, _, rest = text.partition("\n")
            text = f"{first}\nworktree: {tree}" + (f"\n{rest}" if rest else "")
        return TaskShown(bead=bead, text=text[:1800])
