"""One driver at a time: `config/hosts.toml` in the management checkout names the Mac whose writing loops run.

The file (`queue_records_dir`/config/hosts.toml) has a top-level `driver = "NAME"`, `epoch = N` (+1 on every
`sm coordinator move`, see fence.py) and one `[[host]]` per Mac with
`name`, `ssh`, `hostname` (`hostname -s` there; a `host` field works too) and `roles`. Read-only commands run on every Mac; the writing loops
(`sm daemon queue`, `sm daemon train`, `sm release drive`) run only where `hostname` matches the driver's entry. On
any other Mac they do nothing and say "driver is NAME". Taking over: edit `driver` in the file, commit and push; every
Mac's `sm daemon tick` pulls the management checkout, so the change reaches all of them within minutes.

The one exception is the release follower (`sm daemon train`): it updates the live service of the Mac it runs on, so it
runs on the Mac whose roles name `release-test`, driver or not. Without such a role it runs on the driver.

Without the file, or without `driver` in it, every Mac may drive (as before the file existed).
"""

from __future__ import annotations

import socket
import tomllib
from pathlib import Path
from typing import Any

from steuermaschine.models import Model
from steuermaschine.native import runtime

HOSTS_FILE = "config/hosts.toml"
RELEASE_TEST = "release-test"  # the role of the Mac that makes accepted releases live on itself


class Host(Model):
    """One Mac of the hosts file."""

    name: str
    ssh: str = ""  # the ssh alias other Macs reach it by; the name when unset
    roles: list[str] = []


class Driver(Model):
    """Who drives, and whether that is this Mac."""

    driver: str = ""  # the driver's name; "" when no file or no `driver` names one
    epoch: int = 0  # +1 on every move; 0 in a record that has none yet
    hosts: list[Host] = []
    unreadable: bool = False  # the file is there but cannot be read: a writing job fails closed
    this: str = ""  # this Mac's name in the file; "" when it is not listed
    hostname: str = ""  # `hostname -s` of this Mac
    file: str = ""  # the hosts file read; "" when there is none
    roles: list[str] = []  # the roles of this Mac's entry
    release_test: list[str] = []  # the names of the Macs with the role release-test

    @property
    def drives(self) -> bool:
        """This Mac may run the writing loops: no driver is named, or it is this Mac."""
        return not self.driver or self.driver == self.this

    @property
    def follows_releases(self) -> bool:
        """This Mac runs the release follower: it has the role release-test; without such a Mac, it drives."""
        return RELEASE_TEST in self.roles if self.release_test else self.drives

    def follower_refusal(self) -> str:
        if not self.release_test:
            return self.refusal("the release follower")
        me = self.this or f"this Mac ({self.hostname})"
        return f"the release follower runs on {', '.join(self.release_test)} (role {RELEASE_TEST} in {self.file}); not on {me}"

    def refusal(self, what: str) -> str:
        me = self.this or f"this Mac ({self.hostname})"
        return (f"driver is {self.driver}; {me} is not: {what} runs only on the driver. To take over: sm coordinator move {self.this or 'NAME'} --yes "
                f"(the record is {self.file} on origin)")


def _settings() -> dict[str, Any]:
    values = runtime().settings
    values = values.of("heinzel") if hasattr(values, "of") else values
    return values if isinstance(values, dict) else dict(values)


def hosts_file(settings: dict[str, Any] | None = None) -> Path | None:
    try:
        records = (settings if settings is not None else _settings()).get("queue_records_dir")
    except RuntimeError:  # outside a command (a direct call): no file, every Mac may drive
        return None
    return Path(str(records)).expanduser() / HOSTS_FILE if records else None


def parse(text: str, file: str, hostname: str | None = None) -> Driver:
    """The record in TEXT and this Mac's entry by its short hostname. Raises ValueError when TEXT is not a record."""
    short = (hostname or socket.gethostname()).split(".")[0]
    data = tomllib.loads(text)
    hosts = [h for h in data.get("host") or [] if isinstance(h, dict)]
    mine = next((h for h in hosts if short.lower() in (str(h.get("hostname") or "").lower(), str(h.get("host") or "").lower())), {})
    return Driver(driver=str(data.get("driver") or ""), epoch=int(data.get("epoch") or 0), this=str(mine.get("name") or ""), hostname=short, file=file,
                  roles=[str(r) for r in mine.get("roles") or []],
                  hosts=[Host(name=str(h.get("name") or ""), ssh=str(h.get("ssh") or ""), roles=[str(r) for r in h.get("roles") or []]) for h in hosts],
                  release_test=[str(h.get("name") or "") for h in hosts if RELEASE_TEST in (h.get("roles") or [])])


def read(path: Path | None, hostname: str | None = None) -> Driver:
    """The driver of the hosts file at PATH. An unreadable file names no driver (`unreadable` says a file is there)."""
    short = (hostname or socket.gethostname()).split(".")[0]
    if path is None:
        return Driver(hostname=short)
    try:
        return parse(path.read_text(), str(path), short)
    except FileNotFoundError:
        return Driver(hostname=short)
    except (OSError, ValueError, TypeError):
        return Driver(hostname=short, unreadable=True)


def current() -> Driver:
    return read(hosts_file())


class ThisHost(Model):
    """The role of this Mac, for `sm`, `sm status` and the heinzel-sm plugin."""

    name: str = ""  # its name in the hosts file; the short hostname when it is not listed
    listed: bool = False
    roles: list[str] = []
    is_driver: bool = False
    driver: str = ""

    def line(self) -> str:
        if not self.listed:
            return f"THIS MAC  {self.name}: not in {HOSTS_FILE} (read-only)"
        role = ", ".join(self.roles) or "no role"
        return f"THIS MAC  {self.name}: {role}; " + ("this Mac is the driver" if self.is_driver else f"driver is {self.driver}" if self.driver else "no driver named")


def banner(settings: Any) -> str:
    """The THIS MAC line for a settings table (no runtime needed); empty when there is no hosts file."""
    found = this_host(read(hosts_file(settings)))
    return found.line() if found else ""


def this_host(found: Driver | None = None) -> ThisHost | None:
    """None when there is no hosts file at all (nothing to say)."""
    found = found or current()
    if not found.file or not Path(found.file).exists():
        return None
    if not found.this:
        return ThisHost(name=found.hostname, driver=found.driver)
    return ThisHost(name=found.this, listed=True, roles=found.roles, is_driver=bool(found.driver) and found.driver == found.this, driver=found.driver)
