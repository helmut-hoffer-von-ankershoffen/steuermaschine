"""Validation on another Mac (the setting `validate_host`): the exact tree of a worktree goes there, the same command
runs there, and its output streams back here.

The tree is provable: the worktree as it is (HEAD, plus every uncommitted and untracked file that is not ignored) is
written as one tree object through a private index, and a commit of it on top of HEAD when it differs from HEAD's tree.
That commit and the base go to the host as a git pack (no push, so no hook of this repository runs). There the folder of
this worktree checks out HEAD, replays the snapshot as uncommitted changes, and computes the tree again the same way; a
different tree stops the run before any check. The host keeps one bare repository per repository name and one folder
per worktree name, under `~/sm-validate/`, with its dependencies installed by the setup command (`make install`) when a
lock or build file changed. One run per folder at a time (a lock directory). Nothing on the host is touched outside
that folder, and no credential goes there.

The caller decides what runs (`sm check` itself, or Core's pre-push script) and falls back to this machine, saying so,
when the host is unreachable.
"""

from __future__ import annotations

import base64
import hashlib
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from shlex import join, quote
from typing import Any

from steuermaschine.config import child_environment

ROOT = "sm-validate"  # the host's folder, under its home
SEARCH = "/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"  # ssh starts with a bare PATH
SSH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4")
DELEGATED = "HZ_DEV_VALIDATE_DELEGATED"  # set for the command the hook handed over: Core's hook does not hand it over again
SETUP_INPUTS = ("uv.lock", "pyproject.toml", "Makefile", "scripts/tools.toml", "*pnpm-lock.yaml", "*package.json", ".python-version")
LOCK_SECONDS = 900  # how long a run waits for another run in the same folder
NO_TREE = 70  # exit code of the host script when the tree there is not the tree here (or the folder cannot be prepared)
# A polite guest: everything a run starts there gets a lower QoS clamp and nice 10, so the host's own apps come first.
# background: efficiency cores and throttled I/O (Core's unit step then misses its 120 s cap); utility: below the
# owner's interactive work, still on all cores. Each: the wrapper, and how a receipt names it.
PRIORITIES = {"utility": ("taskpolicy -c utility nice -n 10", "taskpolicy -c utility, nice 10"),
              "background": ("taskpolicy -b nice -n 10", "taskpolicy -b, nice 10")}
IDENTITY = ("-c", "user.name=sm validate", "-c", "user.email=sm-validate@localhost")
SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


class Unreachable(Exception):
    """The host cannot take this run: the caller runs it here and says why."""


@dataclass(frozen=True)
class Tree:
    """What is validated: HEAD, the base it is compared with, the tree of the worktree as it is, and the commit carrying it."""

    head: str
    base: str
    tree: str
    commit: str  # HEAD when the worktree is clean, else a snapshot commit of the worktree on top of HEAD

    @property
    def dirty(self) -> bool:
        return self.commit != self.head


@dataclass
class Host:
    """One validation host reached through ssh, and the folder of one worktree there."""

    name: str
    commands: Any
    repo: str  # the repository's folder name on the host
    worktree: str  # this worktree's folder name on the host
    say: Callable[[str], None] = field(default=lambda text: None)

    @property
    def base_dir(self) -> str:
        return f"{ROOT}/{self.repo}"

    @property
    def dir(self) -> str:
        return f"{self.base_dir}/{self.worktree}"

    @property
    def bare(self) -> str:
        return f"{self.base_dir}/.repo.git"

    def ssh(self, script: str, timeout: float = 60) -> Any:
        return self.commands.run([*SSH, self.name, f"/bin/bash -c {quote(script)}"], timeout=timeout)

    def stream(self, script: str, timeout: float | None = None) -> int:
        """Run `script` on the host; its output goes to this terminal's stderr, its exit code comes back (255: ssh failed)."""
        return int(self.commands.passthrough([*SSH, self.name, f"/bin/bash -c {quote(script)}"], timeout=timeout))

    def reachable(self) -> None:
        res = self.ssh("true", timeout=20)
        if res.rc != 0:
            raise Unreachable(f"ssh {self.name} failed ({(res.err or res.out).strip().splitlines()[-1:] or ['exit ' + str(res.rc)]})")


def names(commands: Any, wt: Path) -> tuple[str, str]:
    """The repository name (the origin's last path part, else the common git dir's) and the worktree's folder name."""
    origin = commands.run(["git", "-C", str(wt), "remote", "get-url", "origin"], timeout=30)
    url = str(origin.out).strip() if origin.rc == 0 else ""
    repo = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git") if url else ""
    if not repo:
        common = commands.run(["git", "-C", str(wt), "rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=30)
        repo = Path(str(common.out).strip()).name.removesuffix(".git") or "repo"
    return safe(repo), safe(wt.name)


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", name).strip(".-") or "x"


def snapshot(commands: Any, wt: Path, base_ref: str) -> Tree:
    """The tree of `wt` as it is, through a private index (the worktree's own index and files stay as they are)."""
    def git(*args: str, env: dict[str, str] | None = None) -> str:
        res = commands.run(["git", "-C", str(wt), *args], timeout=120, env=env)
        if res.rc != 0:
            raise Unreachable(f"git {args[0]} in {wt} failed: {(res.err or res.out).strip()[:200]}")
        return str(res.out).strip()

    head = git("rev-parse", "HEAD")
    base = git("rev-parse", "--verify", f"{base_ref}^{{commit}}")
    with tempfile.TemporaryDirectory(prefix="sm-validate-") as scratch:
        env = child_environment(GIT_INDEX_FILE=str(Path(scratch) / "index"))
        git("read-tree", "HEAD", env=env)
        git("add", "-A", env=env)
        tree = git("write-tree", env=env)
    commit = head if tree == git("rev-parse", "HEAD^{tree}") else git(*IDENTITY, "commit-tree", tree, "-p", head, "-m", "sm validate: the worktree as it is")
    return Tree(head=head, base=base, tree=tree, commit=commit)


def send(host: Host, wt: Path, tree: Tree, base_ref: str) -> None:
    """Make the host's bare repository hold the commit and the base: a thin pack of what it does not have yet."""
    refs = f"refs/sm/{host.worktree}"
    known = host.ssh(f"set -e; cd; mkdir -p {quote(host.base_dir)}; [ -d {quote(host.bare)} ] || git init -q --bare {quote(host.bare)}; "
                     f"git -C {quote(host.bare)} for-each-ref --format='%(objectname)' {refs}/ refs/remotes/", timeout=60)
    if known.rc != 0:
        raise Unreachable(f"the repository on {host.name} cannot be read: {(known.err or known.out).strip()[:200]}")
    have = [sha for sha in dict.fromkeys(str(known.out).split()) if SHA.match(sha)
            and host.commands.run(["git", "-C", str(wt), "cat-file", "-e", f"{sha}^{{commit}}"], timeout=30).rc == 0]
    revs = "".join(f"{rev}\\n" for rev in [tree.commit, tree.base, *(f"^{sha}" for sha in have)])
    remote_ref = base_ref.split("/", 1)[1] if base_ref.startswith("origin/") else ""
    update = [f"git -C {quote(host.bare)} update-ref {refs}/head {tree.commit}", f"git -C {quote(host.bare)} update-ref {refs}/base {tree.base}",
              *([f"git -C {quote(host.bare)} update-ref refs/remotes/origin/{quote(remote_ref)} {tree.base}"] if remote_ref else [])]
    receive = f"set -e; cd; git -C {quote(host.bare)} index-pack --stdin --fix-thin >/dev/null; " + "; ".join(update)
    pipe = (f"printf {quote(revs)} | git -C {quote(str(wt))} pack-objects --revs --thin --stdout -q | "
            f"{join([*SSH, host.name])} {quote('/bin/bash -c ' + quote(receive))}")
    res = host.commands.run(["/bin/sh", "-c", pipe], timeout=900)
    if res.rc != 0:
        raise Unreachable(f"sending the tree to {host.name} failed: {(res.err or res.out).strip()[-300:]}")


def script(host: Host, tree: Tree, branch: str, command: str, *, setup: str, files: dict[str, bytes] | None = None, workers: int | None = None,
           priority: str = "utility") -> str:
    """The host's side of one run: the lock, the exact tree, the setup when its inputs changed, then `command` in the folder.

    The setup and the command run as a polite guest (`PRIORITIES[priority]`: the host's own apps come first), and
    pytest-xdist's `-n auto` starts at most `workers` workers (default: half the host's cores). The status file records both.

    `files` are written next to the folder before the command runs (a selection, a config), by their name under the
    folder's parent; `command` finds them as "$HOME/<base_dir>/<name>"."""
    d, bare, lock = host.dir, host.bare, f"{host.dir}.lock"
    polite, named = PRIORITIES[priority]
    status = f"$HOME/{host.dir}.status"
    writes = "".join(f"printf %s {quote(base64.b64encode(data).decode())} | base64 -d > {quote(f'{host.base_dir}/{name}')}\n"
                     for name, data in (files or {}).items())
    replay = f"git read-tree -u --reset {tree.commit}\ngit reset -q {tree.head}\n" if tree.dirty else ""
    inputs = " ".join(quote(pattern) for pattern in SETUP_INPUTS)
    return f"""set -uo pipefail
exec 1>&2
export PATH="{SEARCH}"
cd
fail() {{ echo "sm validate on $(hostname -s): $1"; echo "error=$1" >> {status}; exit {NO_TREE}; }}
mkdir -p {quote(host.base_dir)} || fail "no folder"
: > {status}
waited=0
until mkdir {quote(lock)} 2>/dev/null; do
  pid=$(cat {quote(lock)}/pid 2>/dev/null || true)
  if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then rm -rf {quote(lock)}; continue; fi
  [ "$waited" -ge {LOCK_SECONDS} ] && fail "another run holds {d} for {LOCK_SECONDS} s"
  sleep 5; waited=$((waited + 5))
done
echo $$ > {quote(lock)}/pid
trap 'rm -rf "$HOME/{lock}"' EXIT
{writes}if [ ! -e {quote(d)}/.git ]; then git -C {quote(bare)} worktree add -q -f --detach "$HOME/{d}" {tree.head} || fail "worktree add failed"; fi
cd {quote(d)} || fail "no worktree"
git checkout -q -f --ignore-other-worktrees -B {quote(branch)} {tree.head} || fail "checkout failed"
git clean -q -fd || fail "clean failed"
{replay}idx=$(mktemp) && rm -f "$idx"
there=$(GIT_INDEX_FILE="$idx" git read-tree {tree.head} && GIT_INDEX_FILE="$idx" git -c core.excludesFile=/dev/null add -A && GIT_INDEX_FILE="$idx" git write-tree)
rm -f "$idx"
[ "$there" = {tree.tree} ] || fail "tree $there is not the tree {tree.tree} of the worktree here"
echo "tree={tree.tree}" >> {status}
echo "sm validate on $(hostname -s): tree {tree.tree[:12]} ({'HEAD ' + tree.head[:12] + ' plus uncommitted changes' if tree.dirty else 'HEAD ' + tree.head[:12]}) in ~/{d}"
workers={workers if workers else '$(( $(sysctl -n hw.ncpu) / 2 ))'}
[ "$workers" -ge 1 ] 2>/dev/null || workers=1
export PYTEST_XDIST_AUTO_NUM_WORKERS="$workers"
echo "workers=$workers" >> {status}
echo "priority={named}" >> {status}
stamp=$(git ls-files -co --exclude-standard -- {inputs} | LC_ALL=C sort | while read -r f; do shasum "$f"; done | shasum | cut -c1-40)
if [ "$(cat "$HOME/{d}.setup" 2>/dev/null)" != "$stamp" ]; then
  echo "sm validate: setup ({setup}): its inputs changed"
  {polite} /bin/bash -c {quote(setup)} || fail "setup failed: {setup}"
  echo "$stamp" > "$HOME/{d}.setup"
fi
{polite} /bin/bash -c {quote(command)}
rc=$?
echo "rc=$rc" >> {status}
exit $rc
"""


def outcome(host: Host, *extra: str) -> tuple[dict[str, str], list[str]]:
    """The status the host script wrote (`tree=`, `rc=`, `error=`) and the text of each further file, in order."""
    files = [f"{host.dir}.status", *extra]
    res = host.ssh("cd; " + "; ".join(f"cat {quote(name)} 2>/dev/null; echo; echo '--sm-validate--'" for name in files), timeout=60)
    parts = str(res.out).split("\n--sm-validate--\n") if res.rc == 0 else []
    parts += [""] * (len(files) - len(parts))
    status = dict(line.split("=", 1) for line in parts[0].splitlines() if "=" in line)
    return status, [part.strip() for part in parts[1:len(files)]]


def wheels_digest(wheels: list[Path], config: bytes) -> str:
    digest = hashlib.sha256(config)
    for wheel in sorted(wheels):
        digest.update(wheel.name.encode() + b"\0" + hashlib.sha256(wheel.read_bytes()).digest())
    return digest.hexdigest()[:16]


def install_sm(host: Host, wheels: list[Path], config: bytes) -> str:
    """The same sm as here on the host (built from the same wheels, all in one folder, with the same user config); returns
    its folder."""
    folder = f"{ROOT}/.sm/{wheels_digest(wheels, config)}"
    if host.ssh(f"cd; test -x {quote(folder)}/venv/bin/steuermaschine", timeout=30).rc == 0:
        return folder
    host.say(f"sm validate: installing this sm on {host.name} ({', '.join(w.name for w in wheels)})")
    setup = (f"set -e; export PATH=\"{SEARCH}\"; cd; rm -rf {quote(folder)}; mkdir -p {quote(folder)}/wheels; "
             f"tar -xf - -C {quote(folder)}/wheels; "
             f"printf %s {quote(base64.b64encode(config).decode())} | base64 -d > {quote(folder)}/user-config.toml; "
             f"uv venv -q --python 3.15 {quote(folder)}/venv; uv pip install -q --python {quote(folder)}/venv/bin/python {quote(folder)}/wheels/*.whl")
    tar = host.commands.run(["/bin/sh", "-c", f"tar -cf - -C {quote(str(wheels[0].parent))} {join(sorted(w.name for w in wheels))} | "
                                              f"{join([*SSH, host.name])} {quote('/bin/bash -c ' + quote(setup))}"], timeout=900)
    if tar.rc != 0:
        raise Unreachable(f"installing sm on {host.name} failed: {(tar.err or tar.out).strip()[-300:]}")
    return folder
