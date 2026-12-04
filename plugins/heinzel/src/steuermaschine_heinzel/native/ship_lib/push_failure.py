"""What a failed push said: the failing hook and test lines of its output, short enough for one refusal line."""

from __future__ import annotations

import re

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TELLING = re.compile(r"\.{3,}Failed$|^- hook id: |^FAILED \S|^E {2,}\S|^\S+?:\d+(?::\d+)?: (?:error\b|[A-Z]+\d+\b)|^(?:error|ERROR|refused|REFUSED)\b|^make.*: \*\*\*")
GENERIC = "error: failed to push some refs"  # git's own last word: it names no cause
LINES, WIDTH, TAIL = 8, 160, 5


def digest(output: str) -> str:
    """The telling lines of OUTPUT joined by ' | ', else its last lines; '' when it printed nothing."""
    lines = [line for line in (ANSI.sub("", raw).strip() for raw in output.splitlines()) if line]
    found = [line for line in dict.fromkeys(lines) if TELLING.search(line) and not line.startswith(GENERIC)]
    shown = [line[:WIDTH] for line in (found[:LINES] if found else lines[-TAIL:])]
    more = f" | +{len(found) - LINES} more lines" if len(found) > LINES else ""
    return " | ".join(shown) + more
