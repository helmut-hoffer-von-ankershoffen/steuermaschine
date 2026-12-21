"""A fleet Mac that answers on the LAN but not over its Tailscale alias: one ALERT naming the Mac and the way back.

The hosts file (`config/hosts.toml`) lists the Macs and their ssh aliases. Each alias is tried with a quiet ssh; when
it fails, the LAN alias `NAME.local` (host key pinned in ~/.ssh/config) is tried. Only a Mac that is up on the LAN is
an ALERT (Tailscale stopped, for example after a reboot); one that answers on neither is a WARN (asleep or off)."""

from __future__ import annotations

import socket
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import rules

CONNECT = 6
TAILSCALE_UP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale up --accept-routes"


def hosts(path: Path | None) -> list[dict[str, str]]:
    """The listed Macs (name, ssh alias, hostname); an absent or unreadable file lists none."""
    if path is None:
        return []
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        return []
    return [{k: str(h.get(k) or "") for k in ("name", "ssh", "hostname")} for h in data.get("host") or [] if isinstance(h, dict) and h.get("name") and h.get("ssh")]


def ssh_ok(commands: Any, destination: str) -> tuple[bool, str]:
    res = commands.run(["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT}", destination, "true"], timeout=CONNECT + 10)
    lines = str(res.err or res.out).strip().splitlines()
    return res.rc == 0, (lines[-1][:100] if lines else f"exit {res.rc}")


def reach_alarm(entry: dict[str, str], tailnet: tuple[bool, str], lan: tuple[bool, str] | None) -> dict[str, str] | None:
    """Facts in, alarm out. `lan` is None when the alias worked and the LAN was not tried."""
    name, ssh = entry["name"], entry["ssh"]
    if tailnet[0]:
        return None
    key = f"fleet-reach:{name}"
    if lan and lan[0]:
        return rules.alarm("ALERT", key, f"FLEET {name} dropped off Tailscale (ssh {ssh}: {tailnet[1]}) but answers on the LAN: "
                                         f"ssh {name}.local '{TAILSCALE_UP}'")
    return rules.alarm("WARN", key, f"FLEET {name} answers on neither ssh {ssh} ({tailnet[1]}) nor ssh {name}.local ({lan[1] if lan else 'not tried'}): asleep, off or away from this LAN")


def alarms(commands: Any, path: Path | None, here: str | None = None) -> list[dict[str, str] | None]:
    """One reading of every listed Mac but this one, in parallel."""
    short = (here or socket.gethostname()).split(".")[0].lower()
    others = [h for h in hosts(path) if h["hostname"].lower() != short]
    if not others:
        return []

    def one(entry: dict[str, str]) -> dict[str, str] | None:
        tail = ssh_ok(commands, entry["ssh"])
        return reach_alarm(entry, tail, None if tail[0] else ssh_ok(commands, f"{entry['name']}.local"))

    with ThreadPoolExecutor(max_workers=len(others)) as pool:
        return list(pool.map(one, others))
