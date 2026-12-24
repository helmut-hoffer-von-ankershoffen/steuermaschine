"""What a failed push said: the failing hook's own error lines and the failing test lines, short enough for one refusal line."""

from __future__ import annotations

import re

from steuermaschine.fetching import LOST

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TELLING = re.compile(r"\.{3,}Failed$|^- hook id: |\bis stale\b|^FAILED \S|^E {2,}\S|^\S+?:\d+(?::\d+)?: (?:error\b|[A-Z]+\d+\b)|^(?:error|ERROR|refused|REFUSED)\b|^make.*: \*\*\*")
GENERIC = "error: failed to push some refs"  # git's own last word: it names no cause
HOOK = re.compile(r"\.{3,}(?:\([^)]*\))?(?:Passed|Failed|Skipped)$")  # the line pre-commit prints per hook
NOTE = re.compile(r"^- (?:hook id|exit code|duration|files were modified)\b")
LINES, WIDTH, TAIL, OWN = 8, 240, 5, 5


def hook_lines(lines: list[str]) -> list[str]:
    """For each failed hook without one telling line: the last OWN lines it printed itself, the cause in whatever words."""
    own: list[str] = []
    block: list[str] | None = None
    for line in [*lines, "end...Passed"]:
        if HOOK.search(line) or line.startswith(("error: failed to push", "make")):
            if block and not any(TELLING.search(said) for said in block):
                own += block[-OWN:]
            block = [] if line.endswith("Failed") else None
        elif block is not None and not NOTE.match(line):
            block.append(line)
    return own


def digest(output: str) -> str:
    """The failed hooks' own lines and the telling lines of OUTPUT, in their order, joined by ' | ', else its last lines;
    '' when it printed nothing. Such a hook's own lines are the last to be left out."""
    lines = [line for line in (ANSI.sub("", raw).strip() for raw in output.splitlines()) if line]
    own = list(dict.fromkeys(hook_lines(lines)))
    found = [line for line in dict.fromkeys(lines) if (line in own or TELLING.search(line) or LOST.match(line)) and not line.startswith(GENERIC)]
    first = set([*own, *(line for line in found if line not in own)][:LINES])
    shown = [line[:WIDTH] for line in ([line for line in found if line in first] if found else lines[-TAIL:])]
    more = f" | +{len(found) - LINES} more lines" if len(found) > LINES else ""
    return " | ".join(shown) + more
