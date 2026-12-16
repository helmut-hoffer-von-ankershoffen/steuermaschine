"""One VM host: the read-only probe, and the write steps of a rollout (stage, switch, roll back).

Every command runs as `/bin/sh -c SCRIPT`, here for `localhost` or over `ssh -o BatchMode=yes`. The probe only reads.
The write steps touch nothing but the runner's own folder (`~/Library/Application Support/gh-vm-runner`: `bin`,
`bin.new`, `bin.prev`, `host.env`, `drain`, `applied.json`); they never stop, kill or restart a process. The restart
is the supervisor's own drain: with the file `drain` present every slot finishes its job (an idle VM stops), the
supervisor exits and launchd starts it again, now from the new `bin`. A running bash keeps reading the script it
opened, so moving the folder under it is safe. The old `bin` stays as `bin.prev` for a rollback."""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field
from typing import Any

from steuermaschine.runners import LOCAL

DIR = '"$HOME/Library/Application Support/gh-vm-runner"'
CONNECT = 10
TIMEOUT = 120
OFFLINE = 255  # ssh's own failure


@dataclass
class Probe:
    """What a host has now. `error` set: not reachable or not readable."""

    error: str = ""
    hostname: str = ""
    installed: bool = False  # it has a runner `bin`
    supervisor: str = ""  # up | down
    pid: str = ""
    drain: bool = False
    vms: int | None = None  # runner VMs up (busy or idle); None: unknown
    host_env: str | None = None  # None: no host.env
    files: dict[str, str] = field(default_factory=dict)  # relative path -> sha256

    @property
    def offline(self) -> bool:
        return bool(self.error)


def argv(destination: str, script: str) -> list[str]:
    if destination in LOCAL:
        return ["/bin/sh", "-c", script]
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT}", destination, "/bin/sh -c " + shlex.quote(script)]


def reason(res: Any) -> str:
    lines: list[str] = str(res.err or res.out).strip().splitlines() or [f"exit {res.rc}"]
    return lines[-1][:160]


def probe_script(keys: dict[str, str]) -> str:
    label, prefix, tart, jq = (shlex.quote(keys[k]) for k in ("LABEL", "VM_PREFIX", "TART", "JQ"))
    return "\n".join([
        f"D={DIR}",
        'echo "hostname=$(hostname -s)"',
        '[ -d "$D/bin" ] || { echo installed=no; exit 0; }',
        'cd "$D" || exit 1',
        "echo installed=yes",
        f'l=$(launchctl print "gui/$(id -u)/"{label} 2>/dev/null)',
        'case "$l" in *"state = running"*) echo supervisor=up ;; *) echo supervisor=down ;; esac',
        "echo \"pid=$(printf '%s\\n' \"$l\" | awk '$1 == \"pid\" && $2 == \"=\" {print $3; exit}')\"",
        "if [ -f drain ]; then echo drain=yes; else echo drain=no; fi",
        f"echo \"vms=$({tart} list --format json 2>/dev/null | {jq} --arg p {prefix} "
        "'[.[]|select(.Source==\"local\" and .State==\"running\" and (.Name|startswith($p)))]|length' 2>/dev/null)\"",
        'if [ -f host.env ]; then echo "--- host.env"; cat host.env; echo; fi',
        'echo "--- files"',
        "cd bin && find . -type f | LC_ALL=C sort | while IFS= read -r f; do shasum -a 256 \"$f\"; done",
    ])


def parse(out: str) -> Probe:
    p, section, env, has_env = Probe(), "", [], False
    for line in out.splitlines():
        if line.startswith("--- "):
            section = line[4:].strip()
            has_env = has_env or section == "host.env"
        elif section == "host.env":
            env.append(line)
        elif section == "files":
            digest, _, path = line.partition("  ")
            if path:
                p.files[path.removeprefix("./")] = digest
        elif "=" in line:
            key, _, value = line.partition("=")
            if key == "hostname":
                p.hostname = value.strip()
            elif key == "installed":
                p.installed = value == "yes"
            elif key == "supervisor":
                p.supervisor = value
            elif key == "pid":
                p.pid = value.strip()
            elif key == "drain":
                p.drain = value == "yes"
            elif key == "vms":
                p.vms = int(value) if value.strip().isdigit() else None
    p.host_env = "\n".join(env).strip("\n") if has_env else None
    if not p.hostname:
        p.error = "the host gave no answer"
    return p


def probe(commands: Any, destination: str, keys: dict[str, str]) -> Probe:
    """Read only: hostname, supervisor, drain, runner VMs, host.env and the sha256 of every installed file."""
    res = commands.run(argv(destination, probe_script(keys)), timeout=TIMEOUT)
    if res.rc == OFFLINE or res.rc == 124:
        return Probe(error=f"not reachable over ssh ({reason(res)})")
    if res.rc:
        return Probe(error=f"probe failed ({reason(res)})")
    return parse(res.out)


def env_lines(text: str | None) -> dict[str, str] | None:
    """KEY=VALUE pairs of a host.env; None when a line is something else (it cannot be compared, so it is drift)."""
    out: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        if not sep or not key.isidentifier() or any(c in value for c in "$`;"):
            return None
        out[key] = value.strip().strip("\"'")
    return out


# ----------------------------------------------------------------------------- the write steps (rollout.py only)
def stage_script(archive: str) -> str:
    return "\n".join([
        f"D={DIR}", 'cd "$D" || exit 1', "rm -rf bin.new && mkdir bin.new || exit 1",
        f"printf '%s' {shlex.quote(archive)} | base64 -D | tar -xzf - -C bin.new || {{ rm -rf bin.new; exit 1; }}",
        'echo "--- files"',
        "cd bin.new && find . -type f | LC_ALL=C sort | while IFS= read -r f; do shasum -a 256 \"$f\"; done",
    ])


def switch_script(fold: bool, receipt: dict[str, Any]) -> str:
    """drain first; then bin -> bin.prev and bin.new -> bin (each failure puts the old one back); a folded host.env
    moves aside; the host's receipt. The drain stays in every case: the supervisor restarts on whatever bin is there."""
    return "\n".join([
        f"D={DIR}", 'cd "$D" && [ -d bin.new ] || exit 1', "touch drain || exit 1",
        "rm -rf bin.prev host.env.prev",
        "if [ -f host.env ]; then mv host.env host.env.prev || exit 1; fi" if fold else ":",
        "mv bin bin.prev || { [ -f host.env.prev ] && mv host.env.prev host.env; exit 1; }",
        "mv bin.new bin || { mv bin.prev bin; [ -f host.env.prev ] && mv host.env.prev host.env; exit 1; }",
        f"printf '%s\\n' {shlex.quote(json.dumps(receipt, sort_keys=True))} > applied.json",
    ])


def rollback_script() -> str:
    return "\n".join([
        f"D={DIR}", 'cd "$D" && [ -d bin.prev ] || exit 1', "touch drain",
        "rm -rf bin.failed && mv bin bin.failed && mv bin.prev bin || exit 1",
        "if [ -f host.env.prev ] && [ ! -f host.env ]; then mv host.env.prev host.env; fi",
        "rm -f applied.json",
    ])


def cleanup_script() -> str:
    return f'D={DIR}\ncd "$D" && rm -rf bin.new'


def write(commands: Any, destination: str, script: str) -> tuple[bool, str, str]:
    """(ok, output, reason) of one write step."""
    res = commands.run(argv(destination, script), timeout=TIMEOUT)
    return res.rc == 0, res.out, "" if res.rc == 0 else reason(res)
