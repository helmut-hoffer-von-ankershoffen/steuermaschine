"""`sm work adr reserve|list|check` (lb2i): one registry of the Core ADR numbers in flight, in the sm store.

A number is handed out under the store lock: the next above every ADR on Core's main (`docs/adr/NNNN-*` at origin/main
of core_repo_dir) and every reservation. The same head and title get the same number again; nothing scans branches.
`check NUMBER --head BRANCH` is the query an admission asks: exit 1 when the number is reserved for another head.
The interim list research/adr-numbers.md of the management repository becomes a view of `sm work adr list`; the Core
admission check that calls `check` ships with a Core release.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

import typer

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime
from steuermaschine.protocols import Busy

KIND, KEY, LOCK = "heinzel.adr", "reservations", "heinzel.adr.reserve"
ADR_FILE = re.compile(r"^docs/adr/(\d{4})-[^/]+\.md$")
LOCK_WAIT = 30.0  # seconds a reserve waits for another one to finish


class Reservation(Model):
    number: int
    head: str
    title: str
    at: float = 0.0
    new: bool = False  # handed out by this call (False: the head had it already)

    def render(self) -> list[str]:
        return [f"ADR {self.number:04d} {'reserved' if self.new else 'already reserved'} for {self.head}: {self.title}"]


class Reservations(Model):
    reservations: list[Reservation] = []

    def render(self) -> list[str]:
        return [f"{r.number:04d}  {r.head}  {r.title}" for r in self.reservations] or ["no ADR number is reserved"]


class AdrCheck(Model):
    number: int
    head: str
    reserved_for: str = ""
    ok: bool = True

    def render(self) -> list[str]:
        return [f"ADR {self.number:04d}: " + ("free or yours" if self.ok else f"reserved for {self.reserved_for}, not {self.head}")]

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1


def rows(store: Any) -> list[dict[str, Any]]:
    data = store.load(KIND, KEY) or {}
    found = data.get("entries", [])
    return [r for r in found if isinstance(r, dict) and type(r.get("number")) is int and isinstance(r.get("head"), str)]


def reserve(store: Any, on_main: Callable[[], set[int]], head: str, title: str, at: float,
            sleep: Callable[[float], None] = time.sleep) -> Reservation:
    """The number of (head, title): the one it has, else the next free one, recorded under the lock."""
    waited = 0.0
    while True:
        try:
            with store.lock(LOCK):
                entries = rows(store)
                if mine := next((r for r in entries if r["head"] == head and r.get("title") == title), None):
                    return Reservation(number=mine["number"], head=head, title=title, at=float(mine.get("at") or 0.0))
                number = max({0, *on_main(), *(r["number"] for r in entries)}) + 1
                entries.append({"number": number, "head": head, "title": title, "at": at})
                store.save(KIND, KEY, {"entries": entries})
                return Reservation(number=number, head=head, title=title, at=at, new=True)
        except Busy:
            if waited >= LOCK_WAIT:
                raise
            sleep(0.05)
            waited += 0.05


def core_numbers(commands: Any, core: str) -> set[int]:
    """The ADR numbers on Core's main; refuses when they cannot be read (a number must never collide with main)."""
    done = commands.run(["git", "-C", core, "ls-tree", "--name-only", "origin/main", "docs/adr/"], timeout=30)
    if done.rc != 0:
        raise Refuse(f"cannot read docs/adr on origin/main of the Core clone {core}: nothing was reserved", "sm self config   (core_repo_dir)")
    return {int(m.group(1)) for line in done.out.splitlines() if (m := ADR_FILE.match(line.strip()))}


def _core() -> str:
    core = runtime().settings.get("core_repo_dir")
    if not core:
        raise Refuse("core_repo_dir is not set: the ADR numbers on Core's main cannot be read", "sm self config")
    return str(core)


def _head(head: str | None) -> str:
    if head:
        return head
    done = runtime().providers.commands.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
    branch = done.out.strip() if done.rc == 0 else ""
    if not branch or branch == "HEAD":
        raise Refuse("no branch here to reserve for: run it in the head's worktree or give --head BRANCH", "sm work adr reserve --help", code=2)
    return branch


@native("beads adr reserve", writes=True, help=H(
    "Reserve the next free Core ADR number for this head and title; the same head and title get the same number again.",
    "Use when a head needs a new ADR, before writing docs/adr/NNNN-*.md; never pick a number by scanning branches.",
    "records one reservation in the sm store, under its lock; nothing else.",
    "sm work adr reserve \"Resident scheduler\"",
    "sm work adr list",
    "The number is the next above every ADR on Core's main (core_repo_dir, origin/main) and every reservation."))
def adr_reserve(title: str = typer.Argument(..., metavar="TITLE", help="The ADR's title."),
                head: str | None = typer.Option(None, "--head", metavar="BRANCH", help="The head's branch; default: the branch of this worktree.")) -> Reservation:
    rt = runtime()
    core, branch = _core(), _head(head)
    try:
        return reserve(rt.providers.store, lambda: core_numbers(rt.providers.commands, core), branch, title.strip(), rt.providers.clock.now(),
                       sleep=rt.providers.clock.sleep)
    except Busy:
        raise Refuse("another ADR reservation holds the lock", "sm work adr reserve TITLE   (again in a minute)") from None


@native("beads adr list", writes=False, help=H(
    "The reserved Core ADR numbers: number, head, title.",
    "Use when you need the numbers in flight, or to regenerate the management view of them.",
    "nothing (read-only).",
    "sm work adr list",
    "sm work adr reserve TITLE"))
def adr_list() -> Reservations:
    return Reservations(reservations=[Reservation(number=r["number"], head=r["head"], title=str(r.get("title") or ""), at=float(r.get("at") or 0.0))
                                      for r in sorted(rows(runtime().providers.store), key=lambda r: r["number"])])


@native("beads adr check", writes=False, help=H(
    "Whether an ADR number may be used by a head: exit 1 when it is reserved for another head.",
    "Use when a head that adds docs/adr/NNNN-*.md is admitted, before it goes out.",
    "nothing (read-only).",
    "sm work adr check 150 --head feat/scheduler",
    "sm work adr reserve TITLE   (when it is taken)"))
def adr_check(number: int = typer.Argument(..., metavar="NUMBER", help="The ADR number."),
              head: str | None = typer.Option(None, "--head", metavar="BRANCH", help="The head's branch; default: the branch of this worktree.")) -> AdrCheck:
    branch = _head(head)
    owners = {r["head"] for r in rows(runtime().providers.store) if r["number"] == number}
    other = sorted(owners - {branch})
    return AdrCheck(number=number, head=branch, reserved_for=", ".join(other), ok=not other or branch in owners)
