"""The operator's recorded override of one named gate (owner 2026-12-08).

One override names one gate, carries a written reason and applies to exact identities (a version, a PR at a head, a
run at an attempt). It is written twice: where the command keeps its state (the release receipt, the queue entry) and,
one JSON line each, into the audit log `overrides.jsonl` of the state directory, which nothing ever rewrites.

No gate of publication integrity is in the table, and none may be added: the binding of tag and tree, signing, the
PyPI hash verification and the acceptance of the published release are never skipped by an override.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ... import state as statedir

RELEASE = "sm release resume"
QUEUE = "sm queue add"

# gate -> (the command that takes it, what it skips)
GATES: dict[str, tuple[str, str]] = {
    "first-attempt": (RELEASE, ("rerun the failed candidate jobs once more although a rerun already happened (a first attempt that failed "
                                "only on infrastructure); the candidate's latest attempt must still be green")),
    "waiver-attempt": (RELEASE, "the owner waiver's rule that the run is at exactly attempt 2: the latest attempt is read as the rerun"),
    "settle-timeout": (RELEASE, "the 60 minutes the release PR's checks get to settle: the driver waits for them up to 6 hours"),
    "merge-freeze": (QUEUE, "the merge freeze, for this one PR at its pinned head (--expected-head); CI and the merge rule still hold"),
    "main-red": (QUEUE, ("the rule that arms a Core PR only while main's latest run is green, for this one PR at its pinned head "
                         "(--expected-head); its own required checks and the merge rule still hold, a ready --fixes-main PR goes "
                         "first, and never a release PR or the publication path; records main's failing run and jobs")),
}
MIN_REASON = 10


def gates_of(command: str) -> list[str]:
    return [gate for gate, (owner, _) in GATES.items() if owner == command]


def help_lines(command: str) -> str:
    """The gates `command` may skip, for its --help."""
    return "\n".join(f"  {gate}: {GATES[gate][1]}." for gate in gates_of(command))


def problem(command: str, gate: str | None, reason: str | None) -> str:
    """Why this override is refused before anything runs, or ''."""
    if gate not in gates_of(command):
        return (f"--override takes one of: {', '.join(gates_of(command))} (publication integrity, that is tag and tree binding, "
                "signing, PyPI hash verification and acceptance, is never skipped)")
    if len((reason or "").strip()) < MIN_REASON:
        return f"--override {gate} needs --reason with at least {MIN_REASON} characters"
    return ""


def log_path() -> Path:
    return statedir.path("overrides.jsonl")


def entry(command: str, gate: str, reason: str, **identities: Any) -> dict[str, Any]:
    return {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "command": command, "gate": gate, "reason": reason.strip(),
            "identities": identities}


def audit(record: dict[str, Any]) -> None:
    """Append one line to the audit log, durably; a log that cannot be written refuses the override (OSError)."""
    append(log_path(), record)


def auto_log_path() -> Path:
    """The audit log of what the queue tick did or would do on its own (a re-bound review, a coordinator wake)."""
    return statedir.path("auto-actions.jsonl")


def auto_audit(action: str, **fields: Any) -> dict[str, Any]:
    """One line in the audit log of the tick's own actions (auto-actions.jsonl, never rewritten); the record written."""
    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "action": action, **fields}
    append(auto_log_path(), record)
    return record


def append(path: Path, record: dict[str, Any]) -> None:
    """Append RECORD as one JSON line to PATH, durably (OSError when it cannot be written)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, (json.dumps(record, sort_keys=True) + "\n").encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
