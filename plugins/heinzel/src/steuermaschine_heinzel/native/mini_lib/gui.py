"""Run one product command in this user's GUI login session, from an ssh login without one.

An ssh login on macOS has no GUI (`launchctl managername` says Background): the login keychain cannot be read there, so
git finds no credentials for a private repository ("Interaction with the Security Server is not allowed", then "could
not read Username"). The product's own services run in the GUI session, where the same check passes. So `sm mini
update` runs `hz system update` there the way those services run: as a one-shot launchd job in the user's `gui/UID`
domain (bootstrap a private plist, wait for it to exit, read its exit code and output, boot it out). Nothing else is
loaded or changed; a job that does not end in time is left running and said so, never killed mid-update.
"""

from __future__ import annotations

import os
import plistlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from steuermaschine.protocols import Result

LAUNCHCTL = "/bin/launchctl"  # the system's own, never one found on PATH
LABEL = "dev.steuermaschine.mini-update"
POLL_SECONDS = 5
ASK_SECONDS = 12
KEPT_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME")
EXIT = re.compile(r"^\s*last exit code = (-?\d+)\s*$", re.MULTILINE)


class NoGui(Exception):
    """No GUI login session could run the command (nobody logged in, or launchd refused the job)."""


@dataclass
class Gui:
    commands: Any
    clock: Any
    folder: Path  # private working folder for the plist and the job's output
    uid: int = -1

    @property
    def domain(self) -> str:
        return f"gui/{os.getuid() if self.uid < 0 else self.uid}"

    @property
    def target(self) -> str:
        return f"{self.domain}/{LABEL}"

    def ask(self, *argv: str) -> Result:
        res: Result = self.commands.run([LAUNCHCTL, *argv], timeout=ASK_SECONDS)
        return res

    def plist(self, argv: list[str], env: dict[str, str]) -> Path:
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.folder.chmod(0o700)
        out, err = self.folder / "update.out", self.folder / "update.err"
        for path in (out, err):
            path.unlink(missing_ok=True)
        path = self.folder / f"{LABEL}.plist"
        job = {"Label": LABEL, "ProgramArguments": ["/usr/bin/env", *argv],
               "EnvironmentVariables": {key: env[key] for key in KEPT_ENV if env.get(key)},
               "StandardOutPath": str(out), "StandardErrorPath": str(err),
               "RunAtLoad": True, "KeepAlive": False, "AbandonProcessGroup": True, "ProcessType": "Interactive"}
        path.write_bytes(plistlib.dumps(job))
        path.chmod(0o600)
        return path

    def run(self, argv: list[str], env: dict[str, str], timeout: float) -> Result:
        """ARGV's result as it ran in the GUI session. Raises NoGui when it could not start there; a job still running
        after TIMEOUT, or an earlier one still running, is rc 124 (left running, never stopped)."""
        loaded = self.ask("print", self.target)
        if loaded.rc == 0:
            if "state = running" in loaded.out:
                return Result(124, "", f"an earlier GUI-session job {LABEL} is still running; it was left alone, nothing started")
            self.ask("bootout", self.target)
        plist = self.plist(argv, env)
        boot = self.ask("bootstrap", self.domain, str(plist))
        if boot.rc:
            said = (boot.err or boot.out).strip().splitlines()
            raise NoGui(f"launchctl bootstrap {self.domain} exited {boot.rc}" + (f": {said[-1][:160]}" if said else ""))
        deadline = self.clock.now() + timeout
        while True:
            state = self.ask("print", self.target)
            ended = EXIT.search(state.out) if state.rc == 0 and "state = running" not in state.out else None
            if ended or self.clock.now() >= deadline:
                break
            self.clock.sleep(POLL_SECONDS)
        if ended is None:
            return Result(124, "", f"still running in the GUI session after {timeout:g} s; left running, not stopped")
        self.ask("bootout", self.target)
        code = int(ended.group(1))
        out, err = (self.read(self.folder / name) for name in ("update.out", "update.err"))
        plist.unlink(missing_ok=True)
        return Result(code, out, err)

    @staticmethod
    def read(path: Path) -> str:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            return ""
        path.unlink(missing_ok=True)
        return text
