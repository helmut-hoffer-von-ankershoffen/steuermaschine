#!/usr/bin/env python3
"""The pin of Core's focused-job workflow and runner (the review gate of `sm ci one dispatch`).

`sm ci one dispatch` starts a run only when the workflow blob and the runner digest at the target commit
equal the constants EXACT_WORKFLOW_BLOB and EXACT_RUNNER_SHA256 in dispatch_lib/focused.py. After reviewing a change to either file in Core,
use this tool to refresh the constants to Core's main.

  bin/focused_pin.py --check   compare the pin with Core's main: exit 1 on drift, 0 when equal or when GitHub is unreadable
  bin/focused_pin.py --write   set the constants to Core's main (review the Core diff first; commit the result)
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

CORE = "helmut-hoffer-von-ankershoffen/heinzel"
TARGET = Path(__file__).resolve().parent.parent / "plugins/heinzel/src/steuermaschine_heinzel/native/dispatch_lib/focused.py"
WORKFLOW = ".github/workflows/focused-job.yml"
RUNNER = "scripts/focused_job.py"
BLOB = re.compile(r'^EXACT_WORKFLOW_BLOB = "([0-9a-f]{40})"$', re.M)
DIGEST = re.compile(r'^EXACT_RUNNER_SHA256 = "([0-9a-f]{64})"$', re.M)
REFRESH = "bin/focused_pin.py --write"


def gh(path: str):
    try:
        done = subprocess.run(["gh", "api", f"repos/{CORE}/{path}"], capture_output=True, text=True, timeout=60, check=False)  # noqa: S603, S607
        return json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def core_main() -> tuple[str, str] | None:
    """(workflow blob, runner sha256) at Core's main tip, None when GitHub cannot be read."""
    tip = gh("commits/main")
    if not isinstance(tip, dict) or not isinstance(tip.get("sha"), str):
        return None
    flow, runner = gh(f"contents/{WORKFLOW}?ref={tip['sha']}"), gh(f"contents/{RUNNER}?ref={tip['sha']}")
    if not isinstance(flow, dict) or not isinstance(runner, dict) or not isinstance(runner.get("content"), str):
        return None
    blob = flow.get("sha")
    if not isinstance(blob, str) or not re.fullmatch(r"[0-9a-f]{40}", blob):
        return None
    try:
        raw = base64.b64decode("".join(runner["content"].split()), validate=True)
    except ValueError:
        return None
    return blob, hashlib.sha256(raw).hexdigest()


def pinned(text: str) -> tuple[str, str]:
    blob, digest = BLOB.search(text), DIGEST.search(text)
    if not blob or not digest:
        raise SystemExit(f"focused_pin: cannot find the pin constants in {TARGET}")
    return blob.group(1), digest.group(1)


def main(argv: list[str]) -> int:
    if argv not in (["--check"], ["--write"]):
        print(__doc__)
        return 2
    text = TARGET.read_text()
    live = core_main()
    if live is None:
        print("focused_pin: Core's main is unreadable (no gh or no network); the pin was not compared")
        return 0 if argv == ["--check"] else 1
    if live == pinned(text):
        print("focused_pin: the pin equals Core's main")
        return 0
    if argv == ["--check"]:
        print(f"focused_pin: STALE. Core's main has {WORKFLOW} blob {live[0]} and {RUNNER} sha256 {live[1][:12]}; sm pins "
              f"{pinned(text)[0]} and {pinned(text)[1][:12]}. Review the Core change to those two files, then run: {REFRESH}")
        return 1
    text = BLOB.sub(f'EXACT_WORKFLOW_BLOB = "{live[0]}"', text)
    TARGET.write_text(DIGEST.sub(f'EXACT_RUNNER_SHA256 = "{live[1]}"', text))
    print(f"focused_pin: pin set to workflow blob {live[0]}, runner sha256 {live[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
