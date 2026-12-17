"""Mechanical repairs of beads: the backfill of section 6 and `sm work lint --fix`. Pure: each returns a Patch per bead,
and a Patch is one `bd update`.

The backfill fills only what is absent. Checkers write kind, size, labels, phase and metadata with plain bd while
this runs, so a key that is set, a label group that has a value, a phase that exists is never touched; the caller
re-reads each bead right before writing and plans again on that row.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from . import schema
from .schema import Releases, Vocab

FROM_TYPE = {"bug": "bug", "feature": "feature", "chore": "chore", "decision": "decision", "spike": "spike", "epic": "epic"}
TEXT_VERSION = re.compile(r"(?<![\d.])(0\.9\.\d+)(?![\d.])")
SOURCE = [re.compile(p) for p in (r"https://github\.com/\S+/(?:pull|actions/runs)/\d+", r"(?<![\w#])#\d{2,5}\b", r"\bpull/\d+\b", r"\bADR[ -]?\d{4}\b")]
OWNER_AT = re.compile(r"Owner(?: report| request| decision)? (\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?)")
DUE = re.compile(r"due-(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})")
SIZE_TEXT = re.compile(r"\bsize:\s*(xs|s|m|l|xl)\b", re.I)
REPO_TEXT = re.compile(r"[\[(](core|plugin|plugins|sm|apple|desktop|site|management)[\])]", re.I)
MERGED = re.compile(r"PR #\d+ merged|merged_in: PR #\d+")
MERGED_AT = re.compile(r"merged_in: PR #\d+ sha=\w+ at=(\S+)")
RELEASED = re.compile(r"released_in: v(\d+\.\d+\.\d+)(?![\w.])")  # finals only: an rc releases nothing
OPEN_PR = re.compile(r"PR #(\d+) (open|merged|closed)")


@dataclass
class Patch:
    """One `bd update`: labels to add and remove, metadata keys to set, and native fields."""

    bead: str
    add: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)
    type: str = ""
    status: str = ""
    title: str = ""
    due: str = ""
    inferred: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # what the dry run says about it, not written

    def empty(self) -> bool:
        return not (self.add or self.remove or self.meta or self.type or self.status or self.title or self.due)

    def args(self, row: dict[str, Any]) -> list[str]:
        meta = dict(self.meta)
        if self.inferred:
            had = [x for x in schema.metadata(row).get("inferred", "").split(",") if x]
            meta["inferred"] = ",".join(dict.fromkeys([*had, *self.inferred]))
        out = ["bd", "update", str(row["id"])]
        out += [a for x in dict.fromkeys(self.add) for a in ("--add-label", x)]
        out += [a for x in dict.fromkeys(self.remove) for a in ("--remove-label", x)]
        out += [a for k, val in meta.items() for a in ("--set-metadata", f"{k}={val}")]
        for flag, value in (("--type", self.type), ("--status", self.status), ("--title", self.title), ("--due", self.due)):
            if value:
                out += [flag, value]
        return out

    def fields(self) -> list[str]:
        """The names of what this patch writes, for the dry-run counts."""
        names = [*self.meta, *(f"+{x}" for x in self.add), *(f"-{x}" for x in self.remove)]
        return names + [n for n, value in (("type", self.type), ("status", self.status), ("title", self.title), ("due", self.due)) if value]


class Plan:
    """The labels the row has and the patch so far: every add goes through `give`, so a group that has a value or a
    label that is there already stays as it is."""

    SINGLE = ("kind", "phase", "size", "severity")

    def __init__(self, row: dict[str, Any], v: Vocab):
        self.row, self.v = row, v
        self.labels = schema.labels(row)
        self.meta = schema.metadata(row)
        self.patch = Patch(bead=str(row["id"]))

    def has_group(self, name: str) -> bool:
        return any(self.v.group_of(x) == name for x in self.labels if x not in self.patch.remove) or any(self.v.group_of(x) == name for x in self.patch.add)

    def give(self, label: str) -> bool:
        group = self.v.group_of(label)
        if label in self.labels or label in self.patch.add:
            return True
        if group in self.SINGLE and self.has_group(group):
            return False
        self.patch.add.append(label)
        return True

    def drop(self, label: str) -> None:
        if label in self.labels and label not in self.patch.remove:
            self.patch.remove.append(label)

    def set(self, key: str, value: str, inferred: bool = False) -> None:
        if value and not self.meta.get(key) and key not in self.patch.meta:
            self.patch.meta[key] = value
            if inferred:
                self.patch.inferred.append(key)

    def value(self, key: str) -> str:
        return self.meta.get(key) or self.patch.meta.get(key, "")


def word_map(word: str, v: Vocab) -> dict[str, Any] | None:
    word = word.lower()
    if found := v.raw["prefix"].get(word):
        return dict(found)
    if re.fullmatch(r"heinzel-[a-z0-9-]+", word):
        return {"labels": ["plugin", "connectors"]}
    return None


def title_prefix(title: str, v: Vocab) -> tuple[str, list[dict[str, Any]], str] | None:
    """(the title without the prefix, what each word means, the source it names) when every word of the prefix maps;
    None when there is no prefix or a word does not."""
    head, sep, rest = title.partition(": ")
    if not sep or len(head) > 24 or not rest.strip():
        return None
    words, source = head.strip("[] ").split(), ""
    if m := re.fullmatch(r"(?i)adr (\d{4})", " ".join(words)):
        return rest[:1].upper() + rest[1:], [{"labels": ["architecture"]}], f"ADR-{m[1]}"
    if m := re.fullmatch(r"(?i)arch step (\d+)(?: .*)?", " ".join(words)):
        return rest[:1].upper() + rest[1:], [{"labels": ["architecture"]}], f"arch step {m[1]}"
    maps = [word_map(w, v) for w in words]
    if not words or any(m is None for m in maps):
        return None
    return rest[:1].upper() + rest[1:], [m for m in maps if m is not None], source


def comments_text(comments: list[dict[str, Any]]) -> str:
    """The text of the `Triage` comments, newest first."""
    found = [c for c in comments if str(c.get("text", "")).startswith("Triage")]
    return "\n".join(str(c.get("text", "")) for c in sorted(found, key=lambda c: str(c.get("created_at", "")), reverse=True))


def backfill(row: dict[str, Any], v: Vocab, releases: Releases, comments: list[dict[str, Any]] | None = None, prefix_id: str = "") -> Patch:
    """What section 6 can know about one bead without judgment, restricted to what the bead does not have."""
    p = Plan(row, v)
    title, text = str(row.get("title") or ""), f"{row.get('title') or ''}\n{row.get('description') or ''}"
    notes = str(row.get("notes") or "")
    p.set("schema", str(v.version))
    _renames(p, v)
    prefix = title_prefix(title, v)
    _kind(p, v, prefix)
    labs = p.labels
    p.set("by", "script" if "flaky" in labs else "human" if v.issues_label in labs else "claude", inferred="flaky" not in labs and v.issues_label not in labs)
    via = _via(labs, str(row.get("description") or ""), v)
    p.set("via", via or "work", inferred=via is None)
    p.set("source", _source(text, prefix_id))
    if prefix:
        new_title, maps, source = prefix
        for m in maps:
            for label in m.get("labels", []):
                group = v.group_of(label)
                if group in ("repo", "area") and p.has_group(group) and label not in labs:
                    continue  # a checker chose the repo or area already
                p.give(label)
        if source:
            p.set("source", source)
        p.patch.title = new_title
    _versions(p, row, text, notes, releases)
    if (schema.kind_of(row, v) or _added_kind(p, v)) == "bug" and p.value("via") == "owner" and not p.value("confirmed_in") and p.value("found_in"):
        p.set("confirmed_in", p.value("found_in"), inferred=True)
        p.give("confirmed")
    _from_comments(p, comments_text(comments or []))
    _phase(p, row, notes)
    _moved(p, v, row)
    return p.patch


def _added_kind(p: Plan, v: Vocab) -> str | None:
    return next((x for x in p.patch.add if x in v.kinds), None)


def _renames(p: Plan, v: Vocab) -> None:
    for old, new in v.raw["renames"].items():
        if old not in p.labels or old in v.kinds:
            continue
        if new in v.kinds and p.has_group("kind"):
            continue  # the kind step decides
        p.give(new)
        p.drop(old)


def _kind(p: Plan, v: Vocab, prefix: tuple[str, list[dict[str, Any]], str] | None) -> None:
    if p.has_group("kind"):
        renamed = _added_kind(p, v)  # a rename (research -> spike) gave the kind: its type comes with it
        if renamed and p.row.get("issue_type") != v.kinds[renamed]["type"]:
            p.patch.type = v.kinds[renamed]["type"]
        return
    renames = v.raw["renames"]
    picked, guessed = None, False
    for label in v.raw["backfill"]["kind_labels"]:
        if label in p.labels:
            picked = renames.get(label, label)
            if picked != label:
                p.drop(label)
            break
    if picked is None and str(p.row.get("issue_type")) in FROM_TYPE:
        picked = FROM_TYPE[str(p.row.get("issue_type"))]
    if picked is None and prefix:
        picked, guessed = next((m["kind"] for m in prefix[1] if m.get("kind")), None), True
    if picked is None:
        return
    p.give(picked)
    if guessed:
        p.patch.inferred.append("kind")
    if p.row.get("issue_type") != v.kinds[picked]["type"]:
        p.patch.type = v.kinds[picked]["type"]


def _via(labs: list[str], description: str, v: Vocab) -> str | None:
    b = v.raw["backfill"]
    if any(x in labs for x in b["owner_labels"]) or description.lstrip().startswith("Owner"):
        return "owner"
    for names, via in ((["heinzel-issues", v.issues_label], str(b["issues_via"])), (["flaky"], "ci"), (b["review_labels"], "review"), (b["sweep_labels"], "sweep")):
        if any(x in labs for x in names):
            return via
    return None


def short_version(short: str) -> str:
    """`059` -> `0.9.59`: the release labels' short form (major 0, minor 9)."""
    return f"0.9.{int(short[1:])}"


def _source(text: str, prefix: str) -> str:
    if m := OWNER_AT.search(text):
        return f"owner {m[1]}"
    rxs = [*SOURCE, *([re.compile(rf"\b{re.escape(prefix)}[a-z0-9]{{3,12}}\b")] if prefix else [])]
    hits = [(m.start(), m[0]) for rx in rxs for m in rx.finditer(text)]
    return min(hits)[1] if hits else ""


def _versions(p: Plan, row: dict[str, Any], text: str, notes: str, releases: Releases) -> None:
    labs = p.labels
    if not p.value("found_in"):
        named = TEXT_VERSION.findall(text) + [x for x in labs if re.fullmatch(r"\d+\.\d+\.\d+", x)]
        if named:
            p.set("found_in", min(named, key=schema.vkey))
        elif found := releases.at(schema.stamp(row.get("created_at"))):
            p.set("found_in", found, inferred=True)
    for label in labs:
        if re.fullmatch(r"0\d{2}", label):
            target = short_version(label)
        elif m := re.fullmatch(r"(?:release|rel)-(\d+\.\d+\.\d+)", label):
            target = m[1]
        else:
            continue
        if not releases.published(target):
            p.set("target", target)
    in_label = next((x for x in labs if re.fullmatch(r"in-\d{3}", x)), "")
    if released := RELEASED.findall(notes):
        p.set("fixed_in", max(released, key=schema.vkey))
    elif in_label:
        p.set("fixed_in", short_version(in_label[3:]))
    elif MERGED.search(notes):
        at = MERGED_AT.findall(notes)
        p.set("fixed_in", releases.after(schema.stamp(at[-1]) if at else schema.stamp(row.get("updated_at"))) or "", inferred=True)


def _from_comments(p: Plan, text: str) -> None:
    if not text:
        return
    if not p.has_group("size") and (m := SIZE_TEXT.search(text)):
        p.give(f"size:{m[1].lower()}")
    if not p.has_group("repo") and (m := REPO_TEXT.search(text)):
        p.give({"plugins": "plugin"}.get(m[1].lower(), m[1].lower()))
    for word, tag in (("NEEDS-SCREENSHOT", "needs-screenshot"), ("NEEDS-DEVICE", "needs-device")):
        if word in text:
            p.give(tag)


def _phase(p: Plan, row: dict[str, Any], notes: str) -> None:
    if any(x.startswith("phase:") for x in p.labels) or row.get("status") == "closed":
        return
    states = OPEN_PR.findall(notes)
    last = {n: s for n, s in states}
    if MERGED.search(notes) or "merged" in last.values() or any(re.fullmatch(r"in-\d{3}", x) for x in p.labels):
        p.give("phase:shipped")
    elif "open" in last.values():
        p.give("phase:review")
    elif row.get("status") == "in_progress" and row.get("assignee"):
        p.give("phase:building")
    else:
        p.give("phase:idea")


def _moved(p: Plan, v: Vocab, row: dict[str, Any]) -> None:
    b = v.raw["backfill"]
    for label in p.labels:
        if label in b["defer_labels"]:
            if row.get("status") == "open":
                p.patch.status = "deferred"
            p.drop(label)
        elif m := DUE.fullmatch(label):
            if not row.get("due_at") and not p.patch.due:
                p.patch.due = f"{m[1]}-{m[2]}-{m[3]} {m[4]}:{m[5]}"
            p.drop(label)
        elif label in b["moved_labels"] or any(re.fullmatch(x, label) for x in b["moved_patterns"]):
            p.drop(label)


# -- lint --fix

def fix(row: dict[str, Any], v: Vocab) -> Patch:
    """What `sm work lint --fix` repairs: label renames, type from kind, status from phase, `due-*` to due_at, the
    `confirmed` tag from confirmed_in. Nothing that needs judgment."""
    p = Plan(row, v)
    _renames(p, v)
    kind = schema.kind_of(row, v)
    if kind and row.get("issue_type") != v.kinds[kind]["type"]:
        p.patch.type = v.kinds[kind]["type"]
    phase = schema.phase_of(row)
    if phase in v.phases and row.get("status") not in (v.phases[phase], *schema.PARKED, "closed") and not (row.get("status") == "blocked" and v.phases[phase] == "open"):
        p.patch.status = v.phases[phase]
    for label in p.labels:
        if m := DUE.fullmatch(label):
            if not row.get("due_at") and not p.patch.due:
                p.patch.due = f"{m[1]}-{m[2]}-{m[3]} {m[4]}:{m[5]}"
            p.drop(label)
    if p.meta.get("confirmed_in") and kind == "bug":
        p.give("confirmed")
    return p.patch
