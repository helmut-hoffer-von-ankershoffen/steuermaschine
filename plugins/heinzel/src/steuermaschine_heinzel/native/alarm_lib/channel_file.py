"""The signed channel file of Core (its docs/CHANNEL_FILE.md): one ALERT when it is missing or older than STALE_HOURS.

Core's channel-file.yml writes it once a day and it is valid for 7 days. An hz that knows its key asks nowhere else for
Beta and Dev, so without a valid file those Macs stop updating. A failed run raises `release-workflow:channel-file.yml`
(queue_lib/release_watch.py) at once; this rule also sees runs that never started, as when GitHub disables a schedule.
Nothing is watched until the repository variable CHANNEL_FILE is `on`. The signature is not checked here: hz does."""

from __future__ import annotations

import base64
import json
from typing import Any

from . import rules

KEY = "channel-file"
STALE_HOURS = 48
AHEAD_MINUTES = 10
"""hz refuses a file dated further ahead than this."""
FIX = "gh workflow run channel-file.yml --ref main, then read that run"


def dates(document: str) -> tuple[float, float]:
    """(issued, expires) of the file; ValueError when it is not one."""
    try:
        payload = json.loads(base64.b64decode(json.loads(document)["payload"], validate=True))
        found = rules.stamp(payload["issued_at"]), rules.stamp(payload["expires_at"])
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError("no channel file") from error
    if found[0] is None or found[1] is None:
        raise ValueError("no channel file")
    return found[0], found[1]


def age_alarm(document: str | None, now: float) -> dict[str, str] | None:
    """Facts in, alarm out. DOCUMENT is the file online, None when there is none."""
    if document is None:
        return rules.alarm("ALERT", KEY, f"CHANNEL FILE is not online: Beta and Dev Macs find no update; {FIX}")
    try:
        issued, expires = dates(document)
    except ValueError:
        return rules.alarm("ALERT", KEY, f"CHANNEL FILE online is unreadable: Beta and Dev Macs find no update; {FIX}")
    if issued > now + AHEAD_MINUTES * 60:
        return rules.alarm("ALERT", KEY, "CHANNEL FILE online is dated in the future: hz refuses it, so Beta and Dev Macs find no update; find out who signed it")
    if now - issued <= STALE_HOURS * 3600:
        return None
    left = (expires - now) / 3600
    until = f"in {left:.0f} h Beta and Dev Macs stop updating" if left > 0 else "it expired: Beta and Dev Macs no longer update"
    return rules.alarm("ALERT", KEY, f"CHANNEL FILE is {(now - issued) / 3600:.0f} h old (a new one is due every day); {until}; {FIX}")


def check(gh: Any, repo: str, now: float) -> list[dict[str, str] | None]:
    """One reading. Raises RuntimeError when GitHub cannot be read: the caller then names the blind check."""
    switch, why = gh.try_json(["api", f"repos/{repo}/actions/variables/CHANNEL_FILE"], timeout=60)
    if why:
        if "HTTP 404" in str(why):
            return []  # never switched on
        raise RuntimeError(str(why))
    if not isinstance(switch, dict) or switch.get("value") != "on":
        return []
    release, why = gh.try_json(["api", f"repos/{repo}/releases/tags/channels"], timeout=60)
    if why and "HTTP 404" not in str(why):
        raise RuntimeError(str(why))
    assets = release.get("assets") if isinstance(release, dict) else None
    if not any(isinstance(a, dict) and a.get("name") == "channels.json" for a in assets or []):
        return [age_alarm(None, now)]
    done = gh.run(["release", "download", "channels", "-R", repo, "-p", "channels.json", "-O", "-"], timeout=60)
    if done.rc != 0:
        raise RuntimeError(str(done.err or "channels.json cannot be downloaded"))
    return [age_alarm(done.out, now)]
