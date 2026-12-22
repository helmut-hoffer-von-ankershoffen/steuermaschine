"""The history of performance samples: one JSON line per sample in `performance.jsonl` of the state directory, bounded by
age. A line that cannot be read is skipped; the file is rewritten only when its oldest sample is a day past the limit."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import channels

FILE = "performance.jsonl"
DAY = 86400


def at(sample: dict[str, Any]) -> float:
    """The sample's time as seconds; 0 when it names none."""
    try:
        return datetime.fromisoformat(str(sample.get("time"))).timestamp()
    except ValueError:
        return 0.0


def read(path: Path, since: float = 0) -> list[dict[str, Any]]:
    """The samples from `since` on, oldest first."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            sample = json.loads(line)
        except ValueError:
            continue
        if isinstance(sample, dict) and sample.get("host") and at(sample) >= max(since, 1):
            out.append(sample | {"channel": channels.current(str(sample.get("channel") or ""))})
    return sorted(out, key=at)


def newest(samples: list[dict[str, Any]], host: str) -> dict[str, Any] | None:
    return next((s for s in reversed(samples) if s["host"] == host), None)


def append(path: Path, samples: list[dict[str, Any]], now: float, keep_days: int) -> None:
    """Add the samples; drop what is older than `keep_days` (at most once a day, by an atomic replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(s, separators=(",", ":")) + "\n" for s in samples)
    kept = read(path)
    if kept and at(kept[0]) < now - (keep_days + 1) * DAY:
        fresh = "".join(json.dumps(s, separators=(",", ":")) + "\n" for s in kept if at(s) >= now - keep_days * DAY)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(fresh + text, encoding="utf-8")
        os.replace(temporary, path)
        return
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
