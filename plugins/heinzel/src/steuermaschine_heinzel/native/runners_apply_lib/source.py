"""The source of a runner rollout: the runner folder and the hosts file at the management repository's origin/main.

Only committed, reviewed bytes count: the checkout is fetched, origin/main is resolved to one SHA, and every file is
read from that commit's objects (its git blob id proves the bytes). A checkout whose runner folder has uncommitted or
unpushed changes is refused: what an operator edited there would not be what is installed.

The host scripts' own `config.sh` names what the probe needs (launchd label, VM prefix, tart and jq) and holds the
per-host values (its `case "$(hostname -s)"` block) that a host's `host.env` is compared with."""

from __future__ import annotations

import base64
import fnmatch
import gzip
import hashlib
import io
import re
import tarfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse
from steuermaschine.runners import RUNNER_ROLES, HostEntry

RUNNER_DIR = "research/mini-pro-runner"  # in the management checkout
HOSTS_FILE = "config/hosts.toml"
NEEDED = ("LABEL", "VM_PREFIX", "TART", "JQ")  # config.sh keys the probe uses
ASSIGN = re.compile(r"\b([A-Z][A-Z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;]*)")
TOP = re.compile(r"^([A-Z][A-Z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;#]*)", re.MULTILINE)
DEFAULTED = re.compile(r"^\$\{[A-Z0-9_]+:-(.*)\}$")
ARM = re.compile(r"^\s*([^\s()#][^()]*)\)(.*)$")


@dataclass
class Source:
    """origin/main of the management checkout: its SHA, the runner files (relative path -> (mode, bytes)), the hosts."""

    sha: str
    files: dict[str, tuple[int, bytes]]
    hosts: list[HostEntry]
    config: str = ""
    keys: dict[str, str] = field(default_factory=dict)  # NEEDED from config.sh

    def manifest(self) -> dict[str, str]:
        """Relative path -> sha256, as the host's `shasum -a 256` prints it."""
        return {path: hashlib.sha256(data).hexdigest() for path, (_, data) in self.files.items()}

    def archive(self) -> str:
        """The runner files as a gzip tar, base64: it travels inside the write command, no copy tool and no stdin."""
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for path, (mode, data) in sorted(self.files.items()):
                info = tarfile.TarInfo(path)
                info.size, info.mode, info.mtime = len(data), mode, 0
                tar.addfile(info, io.BytesIO(data))
        return base64.b64encode(gzip.compress(raw.getvalue(), mtime=0)).decode()

    def host_values(self, hostname: str) -> dict[str, str]:
        """The values config.sh gives a host: its top-level assignments, then its `case "$(hostname -s)"` arm."""
        return {**top_values(self.config), **arm_values(self.config, hostname)}


def blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    found = DEFAULTED.match(value)
    return found[1] if found else value


def top_values(config: str) -> dict[str, str]:
    """KEY=VALUE lines at the start of a line, outside the case block (`${KEY:-default}` gives the default)."""
    outside = re.sub(r"(?ms)^case .*?^esac\b", "", config)
    return {key: unquote(value) for key, value in TOP.findall(outside)}


def arm_values(config: str, hostname: str) -> dict[str, str]:
    """The assignments of the first arm of `case "$(hostname -s)" in` whose pattern matches `hostname`."""
    block = re.search(r'(?ms)^case "\$\(hostname -s\)" in\n(.*?)^esac\b', config)
    if block is None:
        return {}
    arms: list[tuple[str, list[str]]] = []
    for line in block[1].splitlines():
        code = line.split("#", 1)[0]
        found = ARM.match(code)
        if found and not code.lstrip().startswith(tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ")):
            arms.append((found[1].strip(), [found[2]]))
        elif arms:
            arms[-1][1].append(code)
    for pattern, lines in arms:
        if any(fnmatch.fnmatchcase(hostname, p.strip().strip('"')) for p in pattern.split("|")):
            return {key: unquote(value) for key, value in ASSIGN.findall("\n".join(lines))}
    return {}


def github_slug(url: str) -> str:
    """OWNER/NAME of a GitHub remote URL (https, ssh or scp form), lower case; "" for any other host."""
    found = re.fullmatch(r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([^/\s]+/[^/\s]+?)(?:\.git)?/?", url.strip())
    return found[1].lower() if found else ""


def read(commands: Any, checkout: Path, repo: str) -> Source:
    """Check that the checkout's origin is `repo` (the management repository), fetch, resolve origin/main and read the
    runner folder and the hosts file from that commit. Refuses another origin, a checkout whose runner folder differs
    from origin/main and any read that fails or does not prove its bytes."""
    where = str(checkout)

    def git(*args: str, ok: tuple[int, ...] = (0,)) -> Any:
        res = commands.run(["git", "-C", where, *args], timeout=120)
        if res.rc not in ok:
            reason = ((res.err or res.out).strip().splitlines() or [f"exit {res.rc}"])[-1][:160]
            raise Refuse(f"management checkout: git {' '.join(args[:2])} failed ({reason}); nothing was read or changed", f"git -C {where} status")
        return res

    origin = git("remote", "get-url", "origin").out.strip()
    if not repo or github_slug(origin) != repo.lower():
        raise Refuse(f"management checkout {where}: its origin is {origin or 'unset'}, not the management repository {repo or '(setting runners_source_repo unset)'}; "
                     "nothing was read or changed", "sm self config")
    git("fetch", "-q", "origin", "main")
    sha = git("rev-parse", "--verify", "origin/main^{commit}").out.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Refuse(f"management checkout: origin/main is not one commit ({sha[:60]!r}); nothing was changed", f"git -C {where} fetch origin main")
    if git("status", "--porcelain", "--untracked-files=all", "--", RUNNER_DIR).out.strip():
        raise Refuse(f"management checkout: {RUNNER_DIR} has uncommitted changes; only reviewed origin/main {sha} is installed. "
                     "Ship the change through review, or drop it", f"git -C {where} status -- {RUNNER_DIR}")
    if git("diff", "--quiet", sha, "--", RUNNER_DIR, ok=(0, 1)).rc == 1:
        raise Refuse(f"management checkout: {RUNNER_DIR} differs from origin/main {sha} (a commit not on origin/main); only reviewed "
                     "origin/main is installed", f"git -C {where} log origin/main..HEAD -- {RUNNER_DIR}")
    files: dict[str, tuple[int, bytes]] = {}
    for row in git("ls-tree", "-r", sha, "--", RUNNER_DIR).out.splitlines():
        meta, _, path = row.partition("\t")
        mode, kind, blob = meta.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise Refuse(f"{RUNNER_DIR} at {sha}: {path} is a {kind} of mode {mode}; only plain files are installed")
        data = git("cat-file", "blob", blob).out.encode()
        if blob_id(data) != blob:
            raise Refuse(f"{RUNNER_DIR} at {sha}: {path} was not read byte for byte (git blob {blob}); nothing was changed")
        files[path.removeprefix(RUNNER_DIR + "/")] = (int(mode[-3:], 8), data)
    config = files.get("config.sh", (0, b""))[1].decode()
    keys = top_values(config)
    missing = [key for key in NEEDED if not keys.get(key)]
    if not files or missing:
        raise Refuse(f"{RUNNER_DIR} at {sha}: no config.sh with {', '.join(missing or NEEDED)}; nothing was changed")
    try:
        listed = tomllib.loads(git("show", f"{sha}:{HOSTS_FILE}").out).get("host") or []
        hosts = [HostEntry(**entry) for entry in listed]
    except (ValueError, TypeError) as error:
        raise Refuse(f"{HOSTS_FILE} at {sha} does not parse: {str(error)[:160]}") from None
    runner_hosts = [h for h in hosts if set(h.roles) & set(RUNNER_ROLES)]
    return Source(sha=sha, files=files, hosts=runner_hosts, config=config, keys={key: keys[key] for key in NEEDED})
