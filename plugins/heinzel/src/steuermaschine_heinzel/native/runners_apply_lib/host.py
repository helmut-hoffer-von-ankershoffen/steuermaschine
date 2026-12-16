"""One VM host: the read-only probe, and the write steps of a rollout (stage, switch, finish, roll back).

Every command runs as `/bin/sh -c SCRIPT`, here for `localhost` or over `ssh -o BatchMode=yes`. The probe only reads.
The write steps touch nothing but the runner's own folder (`~/Library/Application Support/gh-vm-runner`: `bin`,
`bin.new`, `bin.prev`, `host.env`, `host.env.prev`, `drain`, `switched`, `applied.json`); they never stop, kill or
restart a process. The restart is the supervisor's own drain: with the file `drain` present every slot finishes its
job (an idle VM stops), the supervisor exits and launchd starts it again, now from the new `bin`.

A running bash keeps reading the script file it opened, so moving the folder under it loses no job; but the old
supervisor still reads `bin/hooks/job-started.sh` at every VM start, so a VM booting in the instant between the two
moves can miss it and is dropped (its job waits for the next VM). Long-running agents other than the supervisor keep
their old script until their own restart (`not_restarted` in the plan).

The rollback marker: the switch writes the SHA it installs into `switched` right after it moved the old `bin` to
`bin.prev`; a rollback changes nothing unless `switched` holds that SHA, so a `bin.prev` of an earlier rollout never
goes live. The stage removes an old `bin.prev`, `host.env.prev` and `switched` before anything can fail; the finish
step removes `switched` once the restart is proven."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from steuermaschine.runners import LOCAL

DIR = '"$HOME/Library/Application Support/gh-vm-runner"'
CONNECT = 10
TIMEOUT = 120
OFFLINE = 255  # ssh's own failure
NOT_OURS = 3  # the rollback found no switch of this SHA: it changed nothing
DESTINATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SECRET = re.compile(r"TOKEN|SECRET|KEY|PASS", re.IGNORECASE)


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
    switched: str = ""  # the SHA of a switch whose restart is not proven yet
    applied: str = ""  # the SHA applied.json names
    files: dict[str, str] = field(default_factory=dict)  # relative path -> sha256

    @property
    def offline(self) -> bool:
        return bool(self.error)


def valid_destination(destination: str) -> bool:
    """An ssh alias or host name: no option (`-o...`), no user, no path; `localhost` only through the hostname match."""
    return bool(DESTINATION.match(destination)) and destination not in LOCAL


def argv(destination: str, script: str) -> list[str]:
    if destination in LOCAL:
        return ["/bin/sh", "-c", script]
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT}", destination, "/bin/sh -c " + shlex.quote(script)]


def reason(res: Any) -> str:
    lines: list[str] = str(res.err or res.out).strip().splitlines() or [f"exit {res.rc}"]
    return lines[-1][:160]


MANIFEST = "find . -type f | LC_ALL=C sort | while IFS= read -r f; do shasum -a 256 \"$f\"; done"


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
        'echo "switched=$(cat switched 2>/dev/null)"',
        "echo \"applied=$(sed -n 's/.*\"sha\": \"\\([0-9a-f]*\\)\".*/\\1/p' applied.json 2>/dev/null)\"",
        'if [ -f host.env ]; then echo "--- host.env"; cat host.env; echo; fi',
        'echo "--- files"',
        f"cd bin && {MANIFEST}",
    ])


KEYS = {"hostname", "installed", "supervisor", "pid", "drain", "vms", "switched", "applied"}


def parse(out: str) -> Probe:
    p, section, env, has_env, seen = Probe(), "", list[str](), False, dict[str, str]()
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
        elif "=" in line and line.partition("=")[0] in KEYS:
            key, _, value = line.partition("=")
            seen[key] = value.strip()
    p.hostname, p.installed, p.supervisor, p.pid = seen.get("hostname", ""), seen.get("installed") == "yes", seen.get("supervisor", ""), seen.get("pid", "")
    p.drain, p.switched, p.applied = seen.get("drain") == "yes", seen.get("switched", ""), seen.get("applied", "")
    p.vms = int(seen["vms"]) if seen.get("vms", "").isdigit() else None
    p.host_env = "\n".join(env).strip("\n") if has_env else None
    if not p.hostname:
        p.error = "the host gave no answer"
    return p


def probe(commands: Any, destination: str, keys: dict[str, str]) -> Probe:
    """Read only: hostname, supervisor, drain, runner VMs, the rollback marker, the applied SHA, host.env and the
    sha256 of every installed file."""
    res = commands.run(argv(destination, probe_script(keys)), timeout=TIMEOUT)
    if res.rc in (OFFLINE, 124):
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


def shown(key: str, value: str) -> str:
    """A host.env value as printed: masked for a key that names a secret."""
    return "***" if SECRET.search(key) else value


# ----------------------------------------------------------------------------- the write steps (rollout.py only)
def stage_script(archive: str) -> str:
    """Clear what an earlier rollout left (bin.prev, host.env.prev, switched), then unpack into bin.new and list it."""
    return "\n".join([
        f"D={DIR}", 'cd "$D" || exit 1', "rm -rf bin.new bin.prev host.env.prev switched && mkdir bin.new || exit 1",
        f"printf '%s' {shlex.quote(archive)} | base64 --decode | tar -xzf - -C bin.new || {{ rm -rf bin.new; exit 1; }}",
        'echo "--- files"',
        f"cd bin.new && {MANIFEST}",
    ])


def switch_script(sha: str, fold: bool, receipt: dict[str, Any]) -> str:
    """drain first; host.env aside when folded; bin -> bin.prev, the marker, bin.new -> bin (a failure puts the old one
    back and removes the marker); the host's receipt. The drain stays in every case: the supervisor restarts on
    whatever bin is there."""
    assert re.fullmatch(r"[0-9a-f]{40}", sha)
    restore = "{ mv bin.prev bin; [ -f host.env.prev ] && mv host.env.prev host.env; rm -f switched; exit 1; }"
    return "\n".join([
        f"D={DIR}", 'cd "$D" && [ -d bin.new ] && [ ! -e bin.prev ] || exit 1', "touch drain || exit 1",
        "if [ -f host.env ]; then mv host.env host.env.prev || exit 1; fi" if fold else ":",
        "mv bin bin.prev || { [ -f host.env.prev ] && mv host.env.prev host.env; exit 1; }",
        f"printf '%s\\n' {sha} > switched || {restore}",
        f"mv bin.new bin || {restore}",
        f"printf '%s\\n' {shlex.quote(json.dumps(receipt, sort_keys=True))} > applied.json",
    ])


def finish_script(sha: str) -> str:
    """The restart is proven: the marker goes (bin.prev stays as the old copy)."""
    assert re.fullmatch(r"[0-9a-f]{40}", sha)
    return f'D={DIR}\ncd "$D" || exit 1\n[ "$(cat switched 2>/dev/null)" = {sha} ] && rm -f switched\nexit 0'


def rollback_script(sha: str) -> str:
    """Only the switch of `sha` is undone: without that marker it exits NOT_OURS and changes nothing."""
    assert re.fullmatch(r"[0-9a-f]{40}", sha)
    return "\n".join([
        f"D={DIR}", 'cd "$D" || exit 1',
        f'[ "$(cat switched 2>/dev/null)" = {sha} ] && [ -d bin.prev ] || {{ echo "no switch of {sha[:12]} to undo here"; exit {NOT_OURS}; }}',
        "touch drain",
        "rm -rf bin.failed && mv bin bin.failed && mv bin.prev bin || exit 1",
        "if [ -f host.env.prev ] && [ ! -f host.env ]; then mv host.env.prev host.env; fi",
        "rm -f applied.json switched",
    ])


def cleanup_script() -> str:
    return f'D={DIR}\ncd "$D" && rm -rf bin.new'


def write(commands: Any, destination: str, script: str) -> tuple[int, str, str]:
    """(exit code, output, reason) of one write step."""
    res = commands.run(argv(destination, script), timeout=TIMEOUT)
    return res.rc, res.out, "" if res.rc == 0 else reason(res)
