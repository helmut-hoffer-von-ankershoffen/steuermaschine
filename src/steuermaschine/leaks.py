"""The last look for credentials before commits leave this machine.

The commit hook scans what is staged, and only where it is installed; the CI scans after the push, when a public repository
has shown it already. So `pushing.push` asks here first, for every push of every repository: gitleaks, with the repository's own
configuration, over exactly the commits the remote does not have. Merges are read as git's own `remerge` view: what somebody
wrote while resolving a conflict is in no other commit, and a plain run of gitleaks never sees it.

A finding stops the push, and so does a scan that did not happen. The value is never shown: gitleaks redacts it, and only the
commit, the file, the line and the rule are said.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

SECONDS = 300
FOUND = 9  # gitleaks' exit code when it found something: its own default, 1, is also what an error ends with
SHOWN = 5
OVERRIDES = ("GITLEAKS_CONFIG", "GITLEAKS_CONFIG_TOML")  # another configuration than the repository's


def command(sha: str, remote: str) -> list[str]:
    commits = f"--diff-merges=remerge {sha} --not --remotes={remote}"
    return ["gitleaks", "git", "--redact", "--no-banner", "--log-level", "error", "--exit-code", str(FOUND), "--report-format", "json", "--report-path", "-",
            f"--log-opts={commits}", "."]


def refusal(run: Callable[..., Any], where: Path | str, sha: str, remote: str, env: Mapping[str, str]) -> str:
    """Why SHA must not be pushed from WHERE to REMOTE; '' after a scan that found nothing."""
    try:
        done = run(command(sha, remote), cwd=str(where), timeout=SECONDS, env={key: value for key, value in env.items() if key not in OVERRIDES})
    except FileNotFoundError:
        return missing()
    if done.rc == 127:
        return missing()
    try:
        found = json.loads(done.out) if done.rc in (0, FOUND) else None
    except ValueError:
        found = None
    if not isinstance(found, list) or (done.rc == FOUND) != bool(found):  # what it says is not repeated: it is no report
        return f"the commits could not be scanned for credentials (gitleaks ended with {done.rc}); nothing was pushed. By hand, in {where}: gitleaks git --redact"
    if not found:
        return ""
    lines = [f"{str(row.get('Commit'))[:10]} {str(row.get('File')).removeprefix('b/')}:{row.get('StartLine')} ({row.get('RuleID')})" for row in found if isinstance(row, dict)]
    more = f" and {len(lines) - SHOWN} more" if len(lines) > SHOWN else ""
    return (f"{len(found)} credential(s) in the commits to push: {', '.join(lines[:SHOWN])}{more}; nothing was pushed. Take it out of the commits themselves "
            "(a later commit that removes it still publishes it), and renew it when it is real. A false alarm: a line gitleaks:allow, or an entry in the "
            "repository's gitleaks configuration")


def missing() -> str:
    return "gitleaks is not installed, so nobody can say that the commits hold no credential; nothing was pushed: brew install gitleaks"
