"""How the candidate table classifies a PR's checks, and the registry of KNOWN failures it names beads from."""

import os
import re
import sys
from datetime import datetime, timezone
from ..queue_lib import core_facts
# The registry of KNOWN failures has one copy; the candidate table re-exports it.
from ..queue_lib.known_failures import BEAD_ID, KNOWN_DAYS, _date, known_bead, known_entries, load_known, overdue  # noqa: F401

REAL_BAD = ("FAILURE", "ACTION_REQUIRED", "TIMED_OUT")


def is_focused(name):
    """A check run of core's focused-job.yml (hz-ci-one dispatch): diagnostic, never blocking."""
    return (name or "").lower().startswith("focused ")


def classify_pr(roll):
    """ready | pending | deferred (mass-cancel plus the aggregate red: placeholder, not a code failure) | failing.
    hz-ci-one's dispatched `Focused ...` check runs attach to the head too; they are diagnostics and never count."""
    roll = [c for c in roll or [] if not is_focused(c.get("name"))]
    if not roll:
        return "pending", []
    if any(c.get("status") not in ("COMPLETED", None) and c.get("conclusion") in (None, "") for c in roll):
        return "pending", []
    bad = [c["name"] for c in roll if c.get("conclusion") in REAL_BAD + ("CANCELLED",)]
    if not bad:
        return "ready", []
    cancelled = [c for c in roll if c.get("conclusion") == "CANCELLED"]
    real = sorted({c["name"] for c in roll if c.get("conclusion") in REAL_BAD and c["name"] not in (core_facts.aggregate(), *core_facts.api_checks())})
    if cancelled and not real:
        return "deferred", []
    return "failing", real or sorted(set(bad))
