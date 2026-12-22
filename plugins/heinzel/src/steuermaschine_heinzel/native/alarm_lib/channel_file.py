"""The signed channel file of Core (its docs/CHANNEL_FILE.md): one ALERT when it is missing or older than STALE_HOURS.

Core's channel-file.yml writes it once a day and it is valid for 7 days. An hz that knows its key asks nowhere else for
Beta and Dev, so without a valid file those Macs stop updating. A failed run raises `release-workflow:channel-file.yml`
(queue_lib/release_watch.py) at once; this rule also sees runs that never started, as when GitHub disables a schedule.
Once CHANNEL_ADDRESS is `on` too, ADDRESS must serve the same bytes: it alerts (`channel-address`) when it does not answer
with a file (an error, a redirect), has another one than GitHub for longer than SETTLE_MINUTES, or its file is older than STALE_HOURS.
No answer at all, twice in a row, says nothing about the file: that is the blind check `blind:channel-address`, a WARN.
Nothing is watched until the repository variable CHANNEL_FILE is `on`. The signature is not checked here: hz does."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from http.client import HTTPException
from typing import Any

from . import rules

KEY = "channel-file"
STALE_HOURS = 48
AHEAD_MINUTES = 10
"""hz refuses a file dated further ahead than this."""
ADDRESS_KEY, ADDRESS = "channel-address", "https://updates.heinzel.team/channels.json"
SETTLE_MINUTES = 20
"""How long the two copies may differ after a new file: the upload repeats, and a copy is cached for a minute."""
MAX_BYTES = 256 * 1024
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


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None  # without its own DNS entry the name redirects to the website, which is not the file


class NoAnswer(RuntimeError):
    """The network gave no answer (no name, no connection, a timeout, a broken reply): the check is blind."""


def online(url: str = ADDRESS) -> str | None:
    """What the address serves; None when it answers without a file (an error, a redirect). One missing answer is asked again.

    Raises:
        NoAnswer: Twice in a row nothing answered.
    """
    try:
        return _ask(url)
    except NoAnswer:
        return _ask(url)


def _ask(url: str) -> str | None:
    request = urllib.request.Request(url, headers={"User-Agent": "steuermaschine"})
    try:
        with urllib.request.build_opener(_Stay).open(request, timeout=20) as reply:  # the fixed address
            return reply.read(MAX_BYTES).decode()
    except (urllib.error.HTTPError, UnicodeDecodeError):  # it answered, without the file
        return None
    except (OSError, HTTPException) as error:  # URLError and a timeout are OSErrors
        raise NoAnswer(f"{url} gave no answer twice: {error}") from error


def address_alarm(document: str | None, github: str, now: float) -> dict[str, str] | None:
    """Facts in, alarm out. DOCUMENT is what our own address serves, GITHUB the asset."""
    if document is None:
        return rules.alarm("ALERT", ADDRESS_KEY, f"CHANNEL ADDRESS {ADDRESS} serves no file; {FIX}")
    try:
        issued, _ = dates(document)
    except ValueError:
        return rules.alarm("ALERT", ADDRESS_KEY, f"CHANNEL ADDRESS {ADDRESS} serves something else than the file; {FIX}")
    if now - issued > STALE_HOURS * 3600:
        return rules.alarm("ALERT", ADDRESS_KEY, f"CHANNEL ADDRESS serves a file that is {(now - issued) / 3600:.0f} h old; {FIX}")
    if document == github:
        return None
    try:
        newest = dates(github)[0]
    except ValueError:
        return None  # GitHub's own copy is the fault, and `channel-file` says so
    if now - max(newest, issued) <= SETTLE_MINUTES * 60:
        return None
    return rules.alarm("ALERT", ADDRESS_KEY, f"CHANNEL ADDRESS serves another file than GitHub since {(now - max(newest, issued)) / 60:.0f} min; {FIX}")


def switched_on(gh: Any, repo: str, name: str) -> bool:
    """Whether the repository variable NAME is `on`; RuntimeError when GitHub cannot be read."""
    switch, why = gh.try_json(["api", f"repos/{repo}/actions/variables/{name}"], timeout=60)
    if why and "HTTP 404" not in str(why):
        raise RuntimeError(str(why))
    return not why and isinstance(switch, dict) and switch.get("value") == "on"  # 404: never switched on


def check(gh: Any, repo: str, now: float, read: Callable[[], str | None] = online) -> list[dict[str, str] | None]:
    """One reading. Raises RuntimeError when GitHub cannot be read: the caller then names the blind check."""
    if not switched_on(gh, repo, "CHANNEL_FILE"):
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
    found = [age_alarm(done.out, now)]
    if switched_on(gh, repo, "CHANNEL_ADDRESS"):
        try:
            found.append(address_alarm(read(), done.out, now))
        except NoAnswer as error:  # what GitHub's copy says still counts
            found.append(rules.alarm("WARN", f"blind:{ADDRESS_KEY}", f"ALARM CHECK {ADDRESS_KEY} unavailable: {str(error)[:120]}"))
    return found
