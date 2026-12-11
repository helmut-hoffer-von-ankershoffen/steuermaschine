#!/usr/bin/env python3
"""Release workflow, PyPI job: decide whether a failed upload step may run again (69jp7).

The PyPI upload signs its attestations with Sigstore (Fulcio certificate, Rekor log entry). When either answers HTTP 5xx the
upload fails through no fault of the release. This script runs after such a failure: it probes Fulcio and Rekor, and
  - exits 3 when neither answers 5xx (another cause: no retry, the original failure stands),
  - otherwise waits with exponential backoff until both answer 200, at most BUDGET seconds, then exits 0 (retry the upload),
  - exits 4 when the outage outlasts the budget.
It never changes what is uploaded: the retry is the same pinned action with attestations on, and skip-existing keeps a
file that already arrived from being sent twice. Each decision is written to the job summary, so every retry is recorded.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable

ENDPOINTS = {"Rekor": "https://rekor.sigstore.dev/api/v1/log", "Fulcio": "https://fulcio.sigstore.dev/api/v2/configuration"}
BUDGET = 600  # seconds, the bound named in 69jp7
FIRST_DELAY, MAX_DELAY = 15, 120
NOT_OUTAGE, OUTLASTED = 3, 4


def status(url: str) -> int | None:
    """The HTTP status of URL, None when nothing answered (a network fault is not a 5xx)."""
    try:
        with urllib.request.urlopen(url, timeout=20) as answer:
            return int(answer.status)
    except urllib.error.HTTPError as error:
        return int(error.code)
    except OSError, ValueError:
        return None


def outage(probe: Callable[[str], int | None]) -> dict[str, int]:
    """The services that answer 5xx now, with the status."""
    seen = {name: probe(url) for name, url in ENDPOINTS.items()}
    return {name: code for name, code in seen.items() if code is not None and 500 <= code < 600}


def healthy(probe: Callable[[str], int | None]) -> bool:
    return all(probe(url) == 200 for url in ENDPOINTS.values())


def record(line: str, summary: str | None) -> None:
    print(line, flush=True)
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"- {line}\n")


def wait(
    label: str,
    probe: Callable[[str], int | None] = status,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    summary: str | None = None,
    budget: float = BUDGET,
) -> int:
    down = outage(probe)
    if not down:
        record(f"{label}: Fulcio and Rekor answer no 5xx; the upload failed for another reason, no retry", summary)
        return NOT_OUTAGE
    record(f"{label}: Sigstore outage ({', '.join(f'{n} HTTP {c}' for n, c in down.items())}); waiting up to {int(budget)} s", summary)
    start, delay = clock(), FIRST_DELAY
    while clock() - start + delay <= budget:
        sleep(delay)
        if healthy(probe):
            record(f"{label}: Fulcio and Rekor answer again after {int(clock() - start)} s; the upload runs again with attestations", summary)
            return 0
        delay = min(delay * 2, MAX_DELAY)
    record(f"{label}: the Sigstore outage outlasted {int(budget)} s; the upload stays failed", summary)
    return OUTLASTED


def main(argv: list[str]) -> int:
    return wait(argv[1] if len(argv) > 1 else "pypi upload", summary=os.environ.get("GITHUB_STEP_SUMMARY"))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
