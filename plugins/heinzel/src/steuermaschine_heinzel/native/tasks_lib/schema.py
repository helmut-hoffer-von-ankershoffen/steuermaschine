"""The bead schema (docs/bead-schema.md): the vocabulary in `bead-schema.toml` and the rules every writer and the linter
share. Pure: nothing here calls the tracker; callers pass the bd rows (`bd list --json`), the core's release tags and
the clock.

A row is the bd JSON of one bead. Labels, metadata, dependencies and `comment_count` are read as bd 1.3.4 writes them;
metadata may arrive as a dict or as a JSON string. Versions are `0.9.58`, `0.9.58+37` or `main@<sha7>`.
"""

from __future__ import annotations

import importlib.resources
import json
import re
import tomllib
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from steuermaschine.models import Model

VERSION = re.compile(r"\d+\.\d+\.\d+(?:\+\d+)?")
MAIN = re.compile(r"main@[0-9a-f]{7,40}")
PREFIX = re.compile(r"^\[?[A-Za-z0-9 ./+-]{1,24}\]?:\s")
HEADING = re.compile(r"^##\s+(.+?)\s*$", re.M)
RULES = ("schema", "title", "labels", "kind", "priority", "phase", "origin", "versions", "description", "bug", "ready", "checked",
         "unclear", "epic", "stale", "worktree")
WHERE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*:/\S.*")  # metadata `worktree`: `<short host>:<absolute path>`
LATER = ("ready", "building", "review", "shipped")  # the phases from `ready` on (rule 10)
CHECKED = ("clarified", *LATER)  # the phases from `clarified` on (rule 11)
PARKED = ("deferred", "pinned")  # statuses that keep any phase: put on ice, or a standing bead that is never closed
DAY = 86400.0
FROM_HZ, NEXT = "from-hz", "next"  # labels of the owner's board in hz: sent from there, and "this one next"
MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})")  # a time with its zone


def schema_text() -> str:
    return importlib.resources.files(__package__).joinpath("bead-schema.toml").read_text(encoding="utf-8")


@dataclass(frozen=True)
class Vocab:
    """The vocabulary of one `bead-schema.toml`."""

    raw: dict[str, Any]
    issues_label: str = "heinzel-issues"

    @property
    def version(self) -> int:
        return int(self.raw["schema"])

    @property
    def kinds(self) -> dict[str, dict[str, Any]]:
        return dict(self.raw["kinds"])

    def group(self, name: str) -> list[str]:
        return list(self.raw["labels"][name])

    def limit(self, name: str) -> int:
        return int(self.raw["limits"][name])

    def meta(self, name: str) -> list[str]:
        return list(self.raw["metadata"][name])

    @property
    def phases(self) -> dict[str, str]:
        return dict(self.raw["phases"])

    @property
    def how(self) -> list[str]:
        return list(self.raw["confirm"]["how"])

    def group_of(self, label: str) -> str | None:
        """The group a label belongs to, `kind` for a kind tag; None outside the vocabulary."""
        if label in self.kinds:
            return "kind"
        for name in ("size", "severity", "repo", "area", "trait", "waiting", "phase"):
            if label in self.raw["labels"][name]:
                return name
        if label in (*self.raw["labels"]["extra"], self.issues_label) or any(re.fullmatch(p, label) for p in self.raw["labels"]["patterns"]):
            return "extra"
        return None

    @property
    def worktree_phases(self) -> tuple[str, ...]:
        """The phases a bead keeps its metadata `worktree` in; every other phase (and a close) clears it."""
        return tuple(self.raw["metadata"].get("worktree_phases") or ("building", "review"))

    def suggest(self, severity: str) -> int | None:
        value = self.raw["suggest"].get(severity)
        return None if value is None else int(value)


def load(issues_label: str = "heinzel-issues") -> Vocab:
    return Vocab(tomllib.loads(schema_text()), issues_label)


# -- reading a bd row

def labels(row: dict[str, Any]) -> list[str]:
    return [str(x) for x in row.get("labels") or []]


def metadata(row: dict[str, Any]) -> dict[str, str]:
    raw = row.get("metadata")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def stamp(value: Any) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def from_hz(row: dict[str, Any]) -> bool:
    return FROM_HZ in labels(row)


def urgency(row: dict[str, Any]) -> int:
    return row["priority"] if isinstance(row.get("priority"), int) else 9


def work_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ROWS as given, but what the owner wants next goes before everything of its priority, his oldest wish first."""
    out = [row for row in rows if NEXT not in labels(row)]
    for row in sorted((row for row in rows if NEXT in labels(row)), key=lambda row: stamp(metadata(row).get("next_at")) or float("inf"), reverse=True):
        out.insert(next((at for at, other in enumerate(out) if urgency(other) >= urgency(row)), len(out)), row)
    return out


def gaps(row: dict[str, Any], v: Vocab) -> list[str]:
    """What the coordinator still fills in on a bead from the board: the owner writes a sentence, not our fields."""
    if not from_hz(row) or row.get("status") == "closed":
        return []
    have, kind = {v.group_of(x) for x in labels(row)}, kind_of(row, v)
    return [name for name in ("kind", "phase", "size", "repo", "area") if name not in have] + (["severity"] if kind == "bug" and "severity" not in have else []) \
        + [f"## {h}" for h in missing_headings(str(row.get("description") or ""), kind, v)]


def gap_line(rows: list[dict[str, Any]], v: Vocab, prefix: str) -> Finding | None:
    """One warning for all beads of the board that lack a field, never a finding per bead."""
    found = [(str(row.get("id", "")).removeprefix(prefix), missing) for row in rows if (missing := gaps(row, v))]
    if not found:
        return None
    shown = "; ".join(f"{bead} {', '.join(missing)}" for bead, missing in found[:5]) + (f"; and {len(found) - 5} more" if len(found) > 5 else "")
    return Finding(bead=FROM_HZ, rule="labels", message=f"{len(found)} from the owner's board lack a field: {shown}", fix="sm work set ID +size:VALUE +AREA", level="warn")


def kind_of(row: dict[str, Any], v: Vocab) -> str | None:
    found = [x for x in labels(row) if x in v.kinds]
    return found[0] if len(found) == 1 else None


def sort_of(row: dict[str, Any], v: Vocab) -> str:
    """The kind of ROW for a list or a count: its label; without one a wish is a feature, else what the tracker calls it."""
    return kind_of(row, v) or ("feature" if "wish" in labels(row) else str(row.get("issue_type") or ""))


def bug_line(rows: list[dict[str, Any]], v: Vocab, prefix: str) -> str:
    """How many bugs are open, and which of them are P0 and P1: `BUGS     47 open; P0 none; P1 abc, def`."""
    bugs = [row for row in rows if row.get("status") not in ("closed", "pinned") and sort_of(row, v) == "bug"]

    def named(priority: int) -> str:
        ids = [str(row.get("id", "")).removeprefix(prefix) for row in bugs if row.get("priority") == priority]
        return f"P{priority} " + ((", ".join(ids[:8]) + (f" and {len(ids) - 8} more" if len(ids) > 8 else "")) or "none")

    return f"BUGS     {len(bugs) or 'none'} open" + (f"; {named(0)}; {named(1)}; sm work list bugs" if bugs else "")


def phase_of(row: dict[str, Any]) -> str | None:
    found = [x.removeprefix("phase:") for x in labels(row) if x.startswith("phase:")]
    return found[0] if len(found) == 1 else None


def normal_title(title: str) -> str:
    """The title for duplicate search: lowercase, prefix stripped, punctuation and repeated spaces removed."""
    text = PREFIX.sub("", title.strip()).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def headings(text: str) -> set[str]:
    return {h.strip().lower() for h in HEADING.findall(text or "")}


def missing_headings(description: str, kind: str | None, v: Vocab) -> list[str]:
    if kind is None:
        return []
    have = headings(description)
    return [h for h in v.kinds[kind]["headings"] if h.lower() not in have]


# -- versions

def vkey(version: str) -> tuple[int, ...]:
    base, _, build = version.partition("+")
    return (*(int(p) for p in base.split(".")), int(build or 0))


def well_formed(version: str) -> bool:
    return bool(VERSION.fullmatch(version) or MAIN.fullmatch(version))


@dataclass(frozen=True)
class Releases:
    """The core's release tags (`vX.Y.Z`), oldest first, with their tag times."""

    tags: tuple[tuple[str, float], ...] = ()

    @property
    def names(self) -> set[str]:
        return {t for t, _ in self.tags}

    def published(self, version: str) -> bool:
        return version.partition("+")[0] in self.names

    def newest(self) -> str | None:
        return max(self.names, key=vkey) if self.tags else None

    def at(self, when: float | None) -> str | None:
        """The newest release tagged at or before WHEN; before the first tag the oldest one."""
        if not self.tags:
            return None
        before = [t for t, at in self.tags if when is None or at <= when]
        return max(before, key=vkey) if before else min(self.names, key=vkey)

    def after(self, when: float | None) -> str | None:
        """The first release tagged after WHEN, else the next patch after the newest."""
        later = [t for t, at in self.tags if when is not None and at > when]
        if later:
            return min(later, key=vkey)
        newest = self.newest()
        if newest is None:
            return None
        major, minor, patch = newest.split(".")
        return f"{major}.{minor}.{int(patch) + 1}"

    def time_of(self, version: str) -> float | None:
        return dict(self.tags).get(version.partition("+")[0])

    @classmethod
    def parse(cls, text: str, candidates: Collection[str] = ()) -> Releases:
        """`git tag --list 'v*' --format='%(refname:short) %(creatordate:unix)'` output, without the tags CANDIDATES."""
        found = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] not in candidates and parts[0].startswith("v") and VERSION.fullmatch(parts[0][1:]) and parts[1].isdigit():
                found.append((parts[0][1:], float(parts[1])))
        return cls(tuple(sorted(found, key=lambda t: t[1])))


# -- lint

class Finding(Model):
    bead: str
    rule: str
    message: str
    fix: str = ""
    level: str = "error"  # error or warn

    def line(self) -> str:
        return f"{self.bead} {self.rule}{' (warn)' if self.level == 'warn' else ''} {self.message}" + (f" -> {self.fix}" if self.fix else "")


@dataclass
class Context:
    """What lint needs besides the row: the clock, the releases, every other row (blockers, children, duplicates),
    the cut-over time (beads before it are not asked for `source` and the 7-day idea clock starts there)."""

    now: float
    releases: Releases = field(default_factory=Releases)
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    cutover: float = 0.0
    prefix: str = ""
    worktree_cutover: float = 0.0  # a bead in building created before it may lack `worktree` (a warning)

    def children(self, bead: str) -> list[str]:
        out = []
        for i, row in self.rows.items():
            if row.get("parent") == bead or any(d.get("type") == "parent-child" and d.get("depends_on_id") == bead for d in row.get("dependencies") or []):
                out.append(i)
        return out

    def open_blockers(self, row: dict[str, Any]) -> list[str]:
        return [str(d.get("depends_on_id")) for d in row.get("dependencies") or []
                if d.get("type") == "blocks" and d.get("depends_on_id") in self.rows and self.rows[str(d.get("depends_on_id"))].get("status") != "closed"]


def lint(row: dict[str, Any], v: Vocab, ctx: Context) -> list[Finding]:
    """Every finding of one bead (section 3)."""
    bead = str(row.get("id", "")).removeprefix(ctx.prefix)
    out: list[Finding] = []

    def say(rule: str, message: str, fix: str = "", level: str = "error") -> None:
        out.append(Finding(bead=bead, rule=rule, message=message, fix=fix, level=level))

    m, labs, kind, phase = metadata(row), labels(row), kind_of(row, v), phase_of(row)
    closed = row.get("status") == "closed"
    set_fix, board = f"sm work set {bead}", from_hz(row)
    _schema(m, v, say, set_fix)
    _title(str(row.get("title") or ""), v, say, set_fix)
    _labels(labs, closed, v, say, set_fix, board)
    if kind and row.get("issue_type") != v.kinds[kind]["type"]:
        say("kind", f"bd type is {row.get('issue_type')}, kind {kind} implies {v.kinds[kind]['type']}", f"sm work lint {bead} --fix")
    if not isinstance(row.get("priority"), int) or not 0 <= int(row["priority"]) <= 3:
        say("priority", f"priority {row.get('priority')} is not 0-3", f"{set_fix} priority=N")
    if phase and not closed:
        _phase(row, m, phase, v, say, set_fix)
    _origin(row, m, v, ctx, say, set_fix)
    _versions(m, closed, ctx, say, set_fix)
    description = str(row.get("description") or "")
    if not description.strip():
        say("description", "no description", f"bd update {bead} --body-file F")
    elif not board and (gone := missing_headings(description, kind, v)):
        say("description", f"headings missing: {', '.join('## ' + h for h in gone)}", f"bd update {bead} --body-file F")
    _bug(labs, m, kind, v, say, set_fix, board)
    if phase in LATER:
        _ready(row, m, labs, kind, phase, v, ctx, say)
    _checked(row, labs, kind, phase, v, say, set_fix)
    _epic(row, labs, kind, ctx, say)
    if not board:  # what the owner sent from hz waits for him or for us, it is never stale
        _unclear(row, labs, phase, v, ctx, say)
        _stale(row, m, labs, phase, v, ctx, say)
    _worktree(row, m, phase, closed, v, ctx, say, set_fix)
    return out


def _schema(m: dict[str, str], v: Vocab, say: Any, set_fix: str) -> None:
    have = m.get("schema", "")
    if not have.isdigit():
        say("schema", "no metadata `schema`", f"sm work backfill --apply   (or {set_fix} schema={v.version})")
    elif int(have) < v.version:
        say("schema", f"schema {have} is older than the vocabulary's {v.version}", "sm work backfill --apply")


def _title(title: str, v: Vocab, say: Any, set_fix: str) -> None:
    if "\n" in title or not v.limit("title_min") <= len(title) <= v.limit("title_max"):
        say("title", f"title has {len(title)} characters (one line of {v.limit('title_min')}-{v.limit('title_max')})", f'{set_fix} title="..."')
    if PREFIX.match(title):
        say("title", f"title starts with a prefix: {title.split(':', 1)[0]!r}", f"sm work backfill   (or {set_fix} title=...)")


def _labels(labs: list[str], closed: bool, v: Vocab, say: Any, set_fix: str, board: bool) -> None:
    unknown = [x for x in labs if v.group_of(x) is None]
    if unknown:
        say("labels", f"not in the vocabulary: {', '.join(unknown)}", "sm work lint --fix   (renames), else " + set_fix + " " + " ".join("-" + x for x in unknown))
    counts = {name: [x for x in labs if v.group_of(x) == name] for name in ("kind", "phase", "size", "severity", "repo", "area")}
    for name, rule in v.raw["counts"].items():
        n = len(counts[name])
        if name == "phase" and closed:
            if n:
                say("labels", "a closed bead keeps a phase label", f"{set_fix} -{counts[name][0]}")
            continue
        if name == "severity" or (board and not n):
            continue  # rule 9; what a bead of the board lacks is one line for all of them (gap_line)
        if rule == "1" and n != 1:
            fix = f"{set_fix} +{name}:VALUE" if name == "size" else f"{set_fix} phase=VALUE" if name == "phase" else f"{set_fix} +{name.upper()}"
            say("labels", f"{n} {name} labels, exactly one needed" + (f" ({', '.join(counts[name])})" if n else ""), fix)
        elif rule == "1+" and n == 0:
            say("labels", f"no {name} label, one or more needed", f"{set_fix} +{name.upper()}")


def _phase(row: dict[str, Any], m: dict[str, str], phase: str, v: Vocab, say: Any, set_fix: str) -> None:
    if phase not in v.phases:
        return
    status, want = row.get("status"), v.phases[phase]
    if status not in (want, *PARKED) and not (status == "blocked" and want == "open"):
        say("phase", f"status {status}, phase {phase} implies {want}", f"sm work lint {row.get('id', '')!s} --fix")
    if phase == "building" and not row.get("assignee"):
        say("phase", "phase building without an assignee", "sm work brief ...")
    if phase == "review" and not re.search(r"PR #\d+ open", str(row.get("notes") or "")):
        say("phase", "phase review without a `PR #N open` note", "sm work pr ID N open")
    if phase == "shipped" and not m.get("fixed_in"):
        say("phase", "phase shipped without fixed_in", f"{set_fix} fixed_in=VERSION")


def _origin(row: dict[str, Any], m: dict[str, str], v: Vocab, ctx: Context, say: Any, set_fix: str) -> None:
    for key in ("by", "via"):
        if m.get(key, "") not in v.meta(key):
            say("origin", f"{key} {m.get(key) or 'missing'} (one of {', '.join(v.meta(key))})", f"{set_fix} {key}=VALUE")
    if (stamp(row.get("created_at")) or 0) <= ctx.cutover:
        return
    if not m.get("source") and m.get("via") not in v.meta("source_optional_via"):
        say("origin", "no source (where a reader opens the origin)", f"{set_fix} source=REF")
    if m.get("by") and not str(row.get("created_by") or "").startswith(m["by"] + "/"):
        say("origin", f"created_by {row.get('created_by')!r} does not start with {m['by']}/", "sm work add sets it through bd --actor")


def _versions(m: dict[str, str], closed: bool, ctx: Context, say: Any, set_fix: str) -> None:
    if not m.get("found_in"):
        say("versions", "no found_in", f"{set_fix} found_in=VERSION")
    for key in ("found_in", "confirmed_in", "target", "fixed_in", "verified_in"):
        value = m.get(key)
        if not value:
            continue
        if not well_formed(value):
            say("versions", f"{key}={value} is not a version (0.9.58, 0.9.58+37, main@sha7)", f"{set_fix} {key}=VERSION")
            continue
        if key in ("found_in", "confirmed_in", "verified_in") and VERSION.fullmatch(value) and ctx.releases.tags and not ctx.releases.published(value):
            say("versions", f"{key}={value} is no published release", f"{set_fix} {key}=VERSION")
        if key == "target" and not closed and not m.get("fixed_in") and ctx.releases.published(value):
            say("versions", f"target {value} is already published", f"{set_fix} target=NEXT")
    fixed, verified = m.get("fixed_in", ""), m.get("verified_in", "")
    if VERSION.fullmatch(fixed) and VERSION.fullmatch(verified) and vkey(verified) < vkey(fixed):
        say("versions", f"verified_in {verified} is before fixed_in {fixed}", f"{set_fix} verified_in=VERSION")


def _bug(labs: list[str], m: dict[str, str], kind: str | None, v: Vocab, say: Any, set_fix: str, board: bool) -> None:
    sev = [x for x in labs if v.group_of(x) == "severity"]
    if kind == "bug" and len(sev) != 1 and not (board and not sev):
        say("bug", f"{len(sev)} severity labels on a bug, exactly one needed", f"{set_fix} +sev:critical|major|minor|trivial")
    if kind != "bug":
        if sev:
            say("bug", f"severity {', '.join(sev)} on a {kind or 'bead without kind'}", f"{set_fix} -{sev[0]}")
        for trait in v.raw["bug_only"]["traits"]:
            if trait in labs:
                say("bug", f"{trait} is for bugs only", f"{set_fix} -{trait}")
    if ("confirmed" in labs) != bool(m.get("confirmed_in")):
        say("bug", "the tag confirmed and confirmed_in disagree", "sm work confirm ID HOW REF" if "confirmed" not in labs else f"sm work lint {set_fix.split()[-1]} --fix")


def _ready(row: dict[str, Any], m: dict[str, str], labs: list[str], kind: str | None, phase: str | None, v: Vocab, ctx: Context,
           say: Any) -> None:
    """Rule 10. Acceptance criteria and open blockers hold from `ready` on; the entry criteria of `ready` (confirmed,
    no waiting tag, target) only at `ready`: later phases legitimately wait for a post-release check, a bug fixed
    from a review finding may never be confirmed, and once `fixed_in` is set it is the version fact."""
    bead = str(row.get("id", "")).removeprefix(ctx.prefix)
    if kind and v.kinds[kind]["acceptance"] and not str(row.get("acceptance_criteria") or "").strip():
        say("ready", "no acceptance criteria", f"bd update {bead} --acceptance TEXT")
    if blockers := ctx.open_blockers(row):
        say("ready", f"open blocker {', '.join(b.removeprefix(ctx.prefix) for b in blockers)}", "sm work show ID")
    if phase != "ready":
        return
    if kind == "bug" and "confirmed" not in labs and "sev:critical" not in labs:
        say("ready", "an unconfirmed bug", f"sm work confirm {bead} HOW REF")
    if waiting := [x for x in labs if v.group_of(x) == "waiting"]:
        say("ready", f"waiting tag {', '.join(waiting)}", f"sm work set {bead} -{waiting[0]} WHY")
    if kind in ("bug", "feature") and int(row.get("priority") or 9) <= 1 and not m.get("target") and not m.get("fixed_in"):
        say("ready", "a P0/P1 without target", f"sm work set {bead} target=VERSION")


def _checked(row: dict[str, Any], labs: list[str], kind: str | None, phase: str | None, v: Vocab, say: Any, set_fix: str) -> None:
    if phase in CHECKED and int(row.get("comment_count") or 0) < 1:
        say("checked", f"phase {phase} without a Triage comment", f"sm work triage {set_fix.split()[-1]} VERDICT --evidence E")
    if "needs-owner" in labs and not row.get("due_at"):
        say("checked", "needs-owner without due_at", f"{set_fix} due=WHEN")
    if kind and v.kinds[kind].get("due") and not row.get("due_at"):
        say("checked", f"a {kind} without due_at", f"{set_fix} due=WHEN")


def _unclear(row: dict[str, Any], labs: list[str], phase: str | None, v: Vocab, ctx: Context, say: Any) -> None:
    start = max(stamp(row.get("created_at")) or 0, ctx.cutover)
    if phase == "idea" and "needs-owner" not in labs and ctx.now - start > v.limit("idea_days") * DAY:
        say("unclear", f"an idea for more than {v.limit('idea_days')} days", "sm work triage ID valid|ask:...|too vague --evidence E")
    due = stamp(row.get("due_at"))
    if "needs-owner" in labs and due is not None and due < ctx.now:
        say("unclear", "needs-owner past its due_at", "sm work triage ID too vague --evidence E   (or ask again)")


def _epic(row: dict[str, Any], labs: list[str], kind: str | None, ctx: Context, say: Any) -> None:
    kids = ctx.children(str(row.get("id")))
    if "size:xl" in labs and kind != "epic":
        say("epic", "size:xl on a bead that is not an epic: split it", "sm work add ... --parent ID")
    if kind == "epic" and not kids and row.get("status") != "closed":
        say("epic", "an epic without open children", "sm work add ... --parent ID")
    if kind not in ("epic", None) and kids:
        say("epic", f"a {kind} with children ({len(kids)})", "sm work set ID +epic -KIND")


def _stale(row: dict[str, Any], m: dict[str, str], labs: list[str], phase: str | None, v: Vocab, ctx: Context, say: Any) -> None:
    updated = stamp(row.get("updated_at")) or ctx.now
    if [x for x in labs if v.group_of(x) == "waiting"] and ctx.now - updated > v.limit("waiting_days") * DAY:
        say("stale", f"waiting and untouched for more than {v.limit('waiting_days')} days", "sm work show ID", "warn")
    if phase == "review" and ctx.now - updated > v.limit("review_days") * DAY:
        say("stale", f"in review for more than {v.limit('review_days')} days", "sm why PR", "warn")
    live = ctx.releases.time_of(m.get("fixed_in", ""))
    if phase == "shipped" and live is not None and ctx.now - live > v.limit("shipped_days") * DAY:
        say("stale", f"shipped, and {m['fixed_in']} is live for more than {v.limit('shipped_days')} days", "sm work verify ID HOW REF", "warn")
    if m.get("inferred"):
        say("stale", f"inferred: {m['inferred']}", "sm work triage ID valid --evidence E", "warn")
    sev = [x for x in labs if v.group_of(x) == "severity"]
    hint = v.suggest(sev[0]) if len(sev) == 1 else None
    if hint is not None and isinstance(row.get("priority"), int) and abs(int(row["priority"]) - hint) >= 2:
        say("stale", f"P{row['priority']} for {sev[0]} (suggested P{hint})", "answer it in the Triage comment", "warn")


def _worktree(row: dict[str, Any], m: dict[str, str], phase: str | None, closed: bool, v: Vocab, ctx: Context, say: Any, set_fix: str) -> None:
    """Rule 15: a bead in building names its worktree (`<host>:<path>`); only building and review keep one."""
    where = m.get("worktree", "")
    if where and not WHERE.fullmatch(where):
        say("worktree", f"worktree={where} is not <host>:<absolute path>", f"{set_fix} worktree=HOST:/PATH")
    keeps = phase in v.worktree_phases and not closed
    if where and not keeps:
        say("worktree", f"worktree {where} on a bead {'closed' if closed else 'in phase ' + (phase or 'none')}: it is stale", f"{set_fix} worktree=", "warn")
    if phase == "building" and not closed and not where:
        old = (stamp(row.get("created_at")) or 0) <= ctx.worktree_cutover
        say("worktree", "phase building without a worktree" + (" (filed before the worktree rule)" if old else ""),
            f"{set_fix} worktree=HOST:/PATH   (sm work brief and sm ship write it)", "warn" if old else "error")


# -- creation

@dataclass
class NewBead:
    """The fields of `sm work add`, before the bead exists."""

    title: str
    kind: str = ""
    priority: str = ""
    size: str = ""
    repo: list[str] = field(default_factory=list)
    area: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    description: str = ""
    severity: str = ""
    repro: list[str] = field(default_factory=list)
    expected: str = ""
    actual: str = ""
    options: str = ""
    goal: str = ""
    due: str = ""
    accept: list[str] = field(default_factory=list)
    by: str = ""
    agent: str = ""
    via: str = ""
    source: str = ""
    found_in: str = ""
    target: str = ""


def problems(new: NewBead, v: Vocab) -> list[str]:
    """Every missing or invalid field at once (2.7, the C column), worded for the refusal."""
    out = []
    if PREFIX.match(new.title) or "\n" in new.title or not v.limit("title_min") <= len(new.title) <= v.limit("title_max"):
        out.append(f"TITLE: one line of {v.limit('title_min')}-{v.limit('title_max')} characters, no prefix like `ui:`")
    if new.kind not in v.kinds:
        out.append(f"-k KIND: one of {', '.join(v.kinds)}")
    if new.priority not in ("0", "1", "2", "3"):
        hint = v.suggest(f"sev:{new.severity}") if new.kind == "bug" else None
        out.append("-p 0-3" + (f" (sev:{new.severity} suggests {hint})" if hint is not None else ""))
    if f"size:{new.size}" not in v.group("size"):
        out.append("--size xs|s|m|l|xl")
    elif new.size == "xl" and new.kind != "epic":
        out.append("--size xl is for epics only: split the work")
    for name, values in (("repo", new.repo), ("area", new.area)):
        bad = [x for x in values if x not in v.group(name)]
        if not values or bad:
            out.append(f"--{name} {name.upper()}[,...]: one or more of {', '.join(v.group(name))}" + (f" (unknown: {', '.join(bad)})" if bad else ""))
    if bad := [t for t in new.tags if v.group_of(t) not in ("trait", "waiting") or t == "confirmed"]:
        out.append(f"--tag: traits or waiting tags only (unknown or not allowed: {', '.join(bad)})")
    if new.kind != "bug" and (bug_tags := [t for t in new.tags if t in v.raw["bug_only"]["traits"]]):
        out.append(f"--tag {', '.join(bug_tags)}: bugs only")
    if not new.description.strip():
        out.append("-d TEXT or --body-file F: the reporter's words")
    if new.kind == "bug":
        if f"sev:{new.severity}" not in v.group("severity"):
            out.append("--sev critical|major|minor|trivial")
        missing = [flag for flag, value in (("--repro STEP", new.repro), ("--expected TEXT", new.expected), ("--actual TEXT", new.actual)) if not value]
        if missing and missing_headings(new.description, "bug", v):
            out.append(f"{' '.join(missing)} (or the headings in --body-file)")
    elif new.severity:
        out.append("--sev is for bugs only")
    if new.kind == "decision" and not new.options and missing_headings(new.description, "decision", v):
        out.append("--options TEXT (ranked, recommendation first)")
    if new.kind == "spike" and not new.goal and missing_headings(new.description, "spike", v):
        out.append("--goal TEXT")
    if new.kind in v.kinds and v.kinds[new.kind].get("due") and not new.due:
        out.append(f"--due WHEN (a {new.kind} needs a date)")
    if new.by not in v.meta("by"):
        out.append(f"--by KIND: one of {', '.join(v.meta('by'))} (not detected)")
    if new.via not in v.meta("via"):
        out.append(f"--via CHANNEL: one of {', '.join(v.meta('via'))} (or --owner, --from ID)")
    if not new.source and new.via not in v.meta("source_optional_via"):
        out.append("--source REF: URL, bead id, path:line, ADR id or `owner YYYY-MM-DD HH:MM`")
    if not well_formed(new.found_in):
        out.append("--found-in VERSION (no release known: give it, or `main`)")
    if new.target and not well_formed(new.target):
        out.append("--target VERSION")
    return out


def description_of(new: NewBead) -> str:
    """The description with the kind's headings written from the flags; text that has them already stays as it is."""
    parts = [new.description.strip()]
    if new.kind == "bug" and new.repro:
        parts += ["## Steps to Reproduce", "\n".join(f"{n}. {s}" for n, s in enumerate(new.repro, 1)), "## Expected", new.expected, "## Actual", new.actual]
    if new.kind == "decision" and new.options:
        parts += ["## Alternatives Considered", new.options]
    if new.kind == "spike" and new.goal:
        parts += ["## Goal", new.goal]
    return "\n\n".join(p for p in parts if p)


def labels_of(new: NewBead) -> list[str]:
    return [new.kind, "phase:idea", f"size:{new.size}", *([f"sev:{new.severity}"] if new.kind == "bug" else []), *new.repo, *new.area, *new.tags]


def metadata_of(new: NewBead, v: Vocab) -> dict[str, str]:
    out = {"schema": str(v.version), "by": new.by, "via": new.via, "found_in": new.found_in}
    for key, value in (("source", new.source), ("target", new.target)):
        if value:
            out[key] = value
    return out
