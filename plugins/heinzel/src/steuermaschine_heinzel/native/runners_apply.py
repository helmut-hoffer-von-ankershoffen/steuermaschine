"""sm self runners apply: roll the reviewed VM runner scripts (management origin/main) to each runner host, drained.

The only supported way to change a Mac's runner configuration (no hand-run copy over ssh). A dry run by default; the
writes over ssh happen here and nowhere else in sm. The logic is in `runners_apply_lib`."""

from __future__ import annotations

import socket
from pathlib import Path

import typer

from steuermaschine.engine import Refuse
from steuermaschine.github.client import Gh
from steuermaschine.helpdoc import H
from steuermaschine.native import Group, native, runtime

from .runners_apply_lib import rollout, source
from .runners_apply_lib.rollout import RunnersApply

RUNNERS = Group("runners", H(
    "runners: the VM runner hosts' own scripts and settings, rolled from the reviewed management repository.",
    "Use when a reviewed change of the runner scripts or of a host's values (VM size, memory gate) must reach the Macs.",
    "nothing by itself; `runners apply --apply` installs and restarts the runner supervisor.",
    "sm self runners apply", "sm self runners apply --apply"))


@native("runners apply", writes=True, writes_if="apply", replaces=("distribute.sh",), help=H(
    "Roll the reviewed runner scripts (management origin/main) to each VM host: a dry-run diff, or --apply.",
    "Use when a reviewed change of the runner scripts or config.sh (VM size, memory gate, labels) must reach the Macs.",
    "nothing without --apply (it reads each host over ssh). --apply, per host, one at a time: stages the files in "
    "gh-vm-runner/bin.new, drains the runner supervisor (running jobs finish, none is cancelled), switches bin (the old one "
    "stays as bin.prev), moves a host.env that only repeats git aside, waits for the supervisor's restart and writes a "
    "receipt. It never touches the live service, its data or its jobs.",
    "sm self runners apply --host mini", "sm self runners apply --apply   (after reading the dry run)",
    "Source: research/mini-pro-runner and config/hosts.toml at origin/main of the management checkout (setting\n"
    "queue_records_dir), the exact SHA shown; a checkout whose runner folder differs from origin/main is refused.\n"
    "--apply refuses (nothing changed) a host whose host.env differs from config.sh's values for it, whose supervisor is\n"
    "not running, or while another host drains; waits (exit 75) while Core's main CI or a release run is in flight, and\n"
    "while a host still drains after --wait. An offline host is skipped and said (named with --host: refused). A failed\n"
    "proof, or a supervisor that does not come back, rolls the host back to bin.prev."))
def runners_apply(host: list[str] | None = typer.Option(None, "--host", metavar="NAME", help="Only this runner host of the hosts file; repeat for more. Default: every one."),
                  apply: bool = typer.Option(False, "--apply", help="Install, drain and restart, one host at a time. Without it: the dry run."),
                  wait: int = typer.Option(900, "--wait", metavar="SECONDS", min=0, help="How long to wait for one host's drain and restart before exit 75 (run again).")
                  ) -> RunnersApply:
    rt = runtime()
    s = rt.settings
    records = s.get("queue_records_dir")
    if not records:
        raise Refuse("the setting queue_records_dir (the management checkout) is not set; nothing was read", "sm self config")
    p = rt.providers
    src = source.read(p.commands, Path(str(records)).expanduser())
    gh = Gh(p.commands, repo=str(s.get("repo") or ""), timeout=20.0, clock=p.clock)
    if not apply:
        return rollout.run(p.commands, p.clock, p.store, gh, rt.say, src, host, socket.gethostname(), False, wait)
    with p.store.lock("runners.apply"):
        return rollout.run(p.commands, p.clock, p.store, gh, rt.say, src, host, socket.gethostname(), True, wait)
