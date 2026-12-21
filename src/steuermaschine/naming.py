"""The naming check: one term per concept on every help surface.

The glossary is data (`docs/naming.toml` in this repository): per concept the canonical term, the banned regexes and
the scope they apply to (`all` = every command's help, `visible` = the root and the visible commands only, because the
words that stay internal may stay in hidden plumbing). Each `[[allow]]` row exempts one term on the commands whose path
matches its glob, with a reason and the audit row (or bead) that removes it. An allow row that matches nothing fails
the check too, so the list only gets shorter: the ratchet.

The scanned text of a command is its help and the help of every argument and option, as `sm X -h` renders them. The
root's text is the `sm -h` page. A `Renamed:` stub is skipped: it names its old name by design.
"""

from __future__ import annotations

import fnmatch
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .helpdoc import hidden_paths, walk


@dataclass(frozen=True)
class Term:
    concept: str
    canonical: str
    banned: tuple[re.Pattern[str], ...]
    scope: str  # "all" or "visible"


@dataclass(frozen=True)
class Allow:
    path: str  # a glob over the command path without the program name ("" is the root, "*" every command)
    term: str  # the concept
    reason: str
    until: str  # the audit row or bead that removes it; "keep" for a permanent exemption


@dataclass(frozen=True)
class Glossary:
    terms: tuple[Term, ...]
    allow: tuple[Allow, ...]


def load(path: Path) -> Glossary:
    """Read and validate a naming file; a bad row raises ValueError with what is wrong."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    terms = []
    for row in data.get("term", []):
        if row.get("scope", "all") not in ("all", "visible") or not row.get("banned"):
            raise ValueError(f"{path}: term {row.get('concept')!r} needs banned regexes and scope all|visible")
        flags = 0 if row.get("case", False) else re.IGNORECASE
        terms.append(Term(row["concept"], row["canonical"], tuple(re.compile(b, flags) for b in row["banned"]), row.get("scope", "all")))
    concepts = {t.concept for t in terms}
    allow = []
    for row in data.get("allow", []):
        if row.get("term") not in concepts or not row.get("reason") or not row.get("until"):
            raise ValueError(f"{path}: allow row {row!r} needs a known term, a reason and an until")
        allow.append(Allow(row["path"], row["term"], row["reason"], row["until"]))
    return Glossary(tuple(terms), tuple(allow))


def texts(root: Any, prog: str) -> list[tuple[str, bool, str]]:
    """(path without the program, hidden, text) for every command of a built tree: its help and its parameters' help."""
    hidden = hidden_paths(root, prog)
    out = []
    for path, command, _ in walk(root, prog):
        text = (command.help or "").replace("\b", "")
        if text.lstrip().startswith("Renamed:"):
            continue
        text = "\n".join([text, *(str(p.help) for p in getattr(command, "params", []) if getattr(p, "help", None))])
        out.append((path.removeprefix(prog).strip(), path in hidden, text))
    return out


def scan(rows: list[tuple[str, bool, str]], glossary: Glossary, prog: str = "sm") -> list[str]:
    """Findings: every banned word on a command no allow row exempts, then every allow row that exempts nothing."""
    found, used = [], set()
    for path, hidden, text in rows:
        for term in glossary.terms:
            if hidden and term.scope == "visible":
                continue
            words = sorted({m.group(0) for pattern in term.banned for m in pattern.finditer(text)})
            if not words:
                continue
            rules = [a for a in glossary.allow if a.term == term.concept and fnmatch.fnmatchcase(path, a.path)]
            used.update(rules)
            if not rules:
                where = f"{prog} {path}".strip()
                found.append(f"{where}: says {', '.join(repr(w) for w in words)}; the glossary term is '{term.canonical}' ({term.concept})")
    found += [f"naming allow row {a.path!r} / {a.term} ({a.until}) matches nothing any more: delete it" for a in glossary.allow if a not in used]
    return found
