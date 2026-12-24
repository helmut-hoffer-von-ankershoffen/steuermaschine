"""sm self runners apply: roll the reviewed VM runner scripts (management origin/main) to each runner host, drained.

The only supported way to change a Mac's runner configuration (no hand-run copy over ssh). A dry run by default; the
writes over ssh happen here and nowhere else in sm. The logic is in `runners_apply_lib`."""

from __future__ import annotations

import socket
from pathlib import Path

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse, Wait
from steuermaschine.github.client import Gh
from steuermaschine.helpdoc import H
from steuermaschine.native import Group, native, runtime
from steuermaschine.protocols import Busy

from .queue_lib import hzlib
from .runners_apply_lib import rollout, source
from .runners_apply_lib.rollout import RunnersApply


class RunnersApplySettings(BaseModel):
    runners_source_repo: str = Field(f"{hzlib.OWNER}/heinzel-management", description="`sm self runners apply`: OWNER/NAME the management checkout's "
                                     "origin must be (on GitHub); another origin is refused.")
    runners_keepalive_scripts: list[str] = Field(["air-broker.sh"], description="`sm self runners apply`: runner scripts that a long-running agent "
                                                 "other than the supervisor runs; a change of one is named as not restarted by the verb.")

RUNNERS = Group("self runners", H(
    "runners: the VM runner hosts' own scripts and settings, rolled from the reviewed management repository.",
    "Use when a reviewed change of the runner scripts or of a host's values (VM size, memory gate) must reach the hosts.",
    "nothing by itself; `self runners apply --apply` installs and restarts the runner supervisor.",
    "sm self runners apply", "sm self runners apply --apply"))


@native("self runners apply", writes=True, writes_if="apply", replaces=("distribute.sh",), help=H(
    "Roll the reviewed runner scripts (management origin/main) to each VM host: a dry-run diff, or --apply.",
    "Use when a reviewed change of the runner scripts or config.sh (VM size, memory gate, labels) must reach the hosts.",
    "nothing without --apply (it reads each host over ssh). --apply, per host, one at a time: stages the files in "
    "gh-vm-runner/bin.new, drains the runner supervisor (running jobs finish, none is cancelled), switches bin (the old one "
    "stays as bin.prev), moves a host.env that only repeats git aside, waits for the supervisor's restart and writes a "
    "receipt. It never touches the live service, its data or its jobs.",
    "sm self runners apply --host mini", "the --apply --sha SHA command the dry run prints, after reading it",
    "Source: research/mini-pro-runner and config/hosts.toml at origin/main of the management checkout (setting\n"
    "queue_records_dir, whose origin must be the setting runners_source_repo), the exact SHA shown; a checkout whose runner\n"
    "folder differs from origin/main is refused. The dry run fetches origin main there (its only local write besides sm's\n"
    "usage log) and reads only the named hosts; it prints the --apply command with --sha, and --apply refuses any other\n"
    "SHA. --apply reads every runner host (a drain anywhere holds the others back) and refuses (nothing changed) a host\n"
    "whose host.env differs from config.sh's values for it or whose supervisor is not running; waits (exit 75) while a\n"
    "Core run is active on main, a release branch or tag, or started by hand and no other runner host is at work (Core\n"
    "only: other repositories are not read), while a host still drains after --wait, and while another apply runs. An\n"
    "offline host is skipped and said (named with --host: refused). A failed proof, or a supervisor that does not come back, rolls back this run's switch\n"
    "only (marker `switched`). After a switch timeout without proven rollback, state is unknown: rerun the dry run,\n"
    "then rerun the same --apply --sha only if the plan still matches. Long-running agents other than the supervisor (runners_keepalive_scripts) are named, not\n"
    "restarted."))
def runners_apply(host: list[str] | None = typer.Option(None, "--host", metavar="NAME", help="Only this runner host of the hosts file; repeat for more. Default: every one."),
                  apply: bool = typer.Option(False, "--apply", help="Install, drain and restart, one host at a time. Without it: the dry run."),
                  sha: str = typer.Option("", "--sha", metavar="SHA", help="With --apply: the origin/main commit its dry run showed; any other refuses."),
                  wait: int = typer.Option(900, "--wait", metavar="SECONDS", min=0, help="How long to wait for one host's drain and restart before exit 75 (run again).")
                  ) -> RunnersApply:
    rt = runtime()
    s = rt.settings
    records = s.get("queue_records_dir")
    if not records:
        raise Refuse("the setting queue_records_dir (the management checkout) is not set; nothing was read", "sm self config")
    p = rt.providers
    src = source.read(p.commands, Path(str(records)).expanduser(), str(s.get("runners_source_repo") or ""))
    gh = Gh(p.commands, repo=str(s.get("repo") or ""), timeout=20.0, clock=p.clock)
    keepalive = list(s.get("runners_keepalive_scripts") or [])
    if not apply:
        return rollout.run(p.commands, p.clock, p.store, gh, rt.say, src, host, socket.gethostname(), False, wait, keepalive=keepalive)
    try:
        with p.store.lock("runners.apply"):
            return rollout.run(p.commands, p.clock, p.store, gh, rt.say, src, host, socket.gethostname(), True, wait, sha=sha.strip().lower(),
                               keepalive=keepalive)
    except Busy:
        raise Wait("another `sm self runners apply --apply` runs on this machine; nothing was changed by this one", "the other apply",
                   next_cmd=rollout.apply_command(src.sha, host)) from None
