"""The live service on another Mac (the setting `mini_host`): every probe of `sm mini` runs there over ssh.

`sm mini verify` and `sm mini update` run the host's own sm there (`sm mini verify|update --format json`), so the
checks, the output and the receipts that host writes are exactly those of a run on it; this machine renders the same
report. The plain probes (`hz --version`, the updater's state file) run there as the same read-only commands. With
`mini_host` unset a local proof requires the release-test role in the management roster.
"""

from __future__ import annotations

import json
from shlex import join, quote
from typing import Any

from steuermaschine.config import child_environment

from .. import driver

SSH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30")
SEARCH = 'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; '  # ssh starts with a bare PATH
REACH_SECONDS = 20
VERIFY_SECONDS = 300  # the host's whole proof, its doctor included
UPDATE_SECONDS = 1800  # the host's update, restart and wait
ON_HOST = "HZ_SM_MINI_ON_HOST"  # set for the host's sm: it probes its own machine, whatever its settings say (no SM_*
# name: a host sm older than this setting would refuse an unknown one)
TARGET = "HZ_SM_MINI_TARGET"  # the ssh destination selected by the caller
SAID = 300  # how much of the host's refusal is quoted


class HostError(Exception):
    """The host did not answer over ssh, or its sm gave no report."""


def host_of(settings: dict[str, Any] | None) -> str:
    """The live service's host, or "" for this machine (always "" for a run the host's sm makes for another machine)."""
    if child_environment().get(ON_HOST) == "1":
        return ""
    return str((settings or {}).get("mini_host") or "")


def local_refusal(settings: dict[str, Any]) -> str:
    """Require a release-test role or verify that the caller selected this SSH destination."""
    found = driver.read(driver.hosts_file(settings))
    env = child_environment()
    delegated = env.get(TARGET, "") if env.get(ON_HOST) == "1" else ""
    if delegated:
        destination_matches = delegated in {found.ssh, found.this, found.hostname}
        if env.get("SSH_CONNECTION") and destination_matches and (not found.release_test or driver.RELEASE_TEST in found.roles):
            return ""
    elif driver.RELEASE_TEST in found.roles and found.this:
        return ""
    return (f"this machine ({found.hostname}) is not identified as the live service host; "
            f"check the release-test role in {driver.HOSTS_FILE} or set mini_host to the live host's configured SSH destination")


def word(text: str) -> str:
    """One shell word for the host; a leading `~/` stays the host's home."""
    return f'"$HOME"/{quote(text[2:])}' if text.startswith("~/") else quote(text)


def argv(host: str, words: list[str]) -> list[str]:
    """`words` as one command on `host`, with the host's usual tool folders on PATH."""
    return [*SSH, host, SEARCH + " ".join(word(w) for w in words)]


def reach(commands: Any, host: str) -> None:
    res = commands.run([*SSH, host, "true"], timeout=REACH_SECONDS)
    if res.rc != 0:
        said = (res.err or res.out).strip().splitlines()
        raise HostError(said[-1] if said else f"ssh exited {res.rc}")


def proof(commands: Any, settings: dict[str, Any] | None, action: str, minimum: str | None) -> dict[str, Any]:
    """The host's own `sm mini ACTION --format json` report. Raises HostError when ssh fails or no report comes back."""
    s = settings or {}
    host = host_of(s)
    sm = str(s.get("mini_host_sm") or "sm")
    words = ["env", f"{TARGET}={host}", f"{ON_HOST}=1", sm, "mini", action, "--format", "json", *(["--minimum", minimum] if minimum else [])]
    res = commands.run(argv(host, words), timeout=UPDATE_SECONDS if action == "update" else VERIFY_SECONDS)
    if res.rc == 255:
        said = (res.err or res.out).strip().splitlines()
        raise HostError(said[-1] if said else "ssh exited 255")
    try:
        data = json.loads(res.out)
    except ValueError:
        raise HostError(f"`{join(['sm', 'mini', action])}` on {host} exited {res.rc} without a report") from None
    if not isinstance(data, dict) or "error" in data:
        said = data.get("error") if isinstance(data, dict) else ""
        raise HostError(f"`{join(['sm', 'mini', action])}` on {host} refused: {str(said or 'no report')[:SAID]}")
    return data
