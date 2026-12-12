"""Core's generated references on a queued PR: the queue merges main in and regenerates them, so they never conflict.

Core's `scripts/generate_docs.py` names the files (REFERENCE_FILES) and writes them (`--references`); both are read
from Core at run time, nothing here lists them. Two PRs that change a reference conflict or go stale once the first one
merges. For a queued PR whose own diff holds such a file and that main moved past, the queue does in a disposable clone:
merge origin/main, run the generator, commit the merge, push the branch (a plain push, never a force). The entry's pin
moves to exactly that commit, its checks run again, and it merges when they are green.

The generator is the PR's own code, so it runs only for a PR the owner's account opened from a branch of this
repository (never a bot, never a fork), and only inside `sandbox-exec`: no network, no read of HOME (keys, tokens and
App Store Connect files with it), no Keychain service, writes only to the disposable clone (not its .git) and a scratch
folder. Its packages come from a cache of this run alone, filled from main before the PR is checked out. Without
sandbox-exec, or with a package main does not have, nothing is regenerated.

Only one such PR is in flight at a time (the next one would be stale again when the first merges). Anything else keeps
the old behaviour: a conflict outside the references, a head an independent review, an operator authorization or a
main-failure lane is bound to, a head with a full PR obligation, a generator or push that fails.
"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from steuermaschine.config import child_environment

from . import edge, full_pr, hzlib

SCRIPT = "scripts/generate_docs.py"
GENERATE = ["uv", "run", "--frozen", "--offline", "python", SCRIPT, "--references"]
PREPARE = ["uv", "sync", "--frozen"]  # on main, before the PR is checked out: it fills the run's own package cache
SANDBOX = "/usr/bin/sandbox-exec"
SECRETS = (".ssh", ".appstoreconnect", ".config", "Library/Keychains")
"""Under HOME, denied last: no allowance above may reopen them."""
KEYCHAIN = ("com.apple.SecurityServer", "com.apple.securityd.xpc", "com.apple.secd", "com.apple.security.agent")
URL = f"https://github.com/{hzlib.CORE}.git"
SUBJECT = "chore: merge origin/main"
EMAIL = f"1826050+{hzlib.OWNER}@users.noreply.github.com"
ENVIRONMENT = ("PATH", "HOME", "LANG", "LC_ALL", "UV_PYTHON", "UV_PYTHON_INSTALL_DIR")
"""All that uv and the generator get of this process: no token or setting."""
BOUND = ("reviewed_head", "guard_authorization", "override", "fix_forward", "reviewed_progress_main", "diagnostics_main",
         "safety_fix_main", "mitigation_main")


class Failed(Exception):
    """Why the references of this PR were not regenerated."""


def reference_files(source: str) -> set[str]:
    """The paths Core's generator regenerates on a PR branch: its `REFERENCE_FILES`, under docs/. Read, never executed."""
    try:
        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "REFERENCE_FILES" for t in node.targets):
                return {f"docs/{name}" for name in ast.literal_eval(node.value)}
    except (SyntaxError, ValueError, TypeError):
        pass
    return set()


def run(argv: list[str], cwd: Path, **kwargs: Any) -> str:
    done = edge.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=900, **kwargs)
    if done.returncode != 0:
        raise Failed(f"{' '.join(argv[:3])} exited {done.returncode}: {(done.stderr or done.stdout or '').strip()[-200:]}")
    return str(done.stdout or "").strip()


def readable(environment: dict[str, str]) -> list[str]:
    """What the generator may read under HOME besides its clone and scratch: uv and the Pythons it installed."""
    python = environment.get("UV_PYTHON_INSTALL_DIR") or str(Path(environment["HOME"]) / ".local/share/uv/python")
    uv = shutil.which("uv", path=environment.get("PATH"))
    return [python, *([uv] if uv else [])]


def profile(home: str, work: Path, scratch: Path, extra: list[str]) -> str:
    """The sandbox of the generator. The last matching rule wins."""

    def paths(*items: Any, kind: str = "subpath") -> str:
        return " ".join(f"({kind} {json.dumps(str(Path(i).resolve()))})" for i in items)

    return "\n".join([
        "(version 1)", "(allow default)", "(deny network*)", "(deny appleevent-send)", "(deny lsopen)",
        f"(deny mach-lookup {' '.join(f'(global-name {json.dumps(name)})' for name in KEYCHAIN)})",
        f"(deny file-read* {paths(home)})", "(allow file-read-metadata)",
        f"(allow file-read* {paths(work, scratch, *extra)})",
        f"(deny file-read* {paths(*(Path(home) / name for name in SECRETS))})",
        "(deny file-write*)", f"(allow file-write* {paths(work, scratch)} (literal \"/dev/null\"))",
        f"(deny file-write* {paths(work / '.git')} {paths(work, kind='literal')})",  # the queue runs git there afterwards
    ])


def generate(work: Path, scratch: Path, environment: dict[str, str]) -> None:
    """Run the merged tree's generator in the sandbox; fail closed without one."""
    if not Path(SANDBOX).is_file():
        raise Failed(f"no {SANDBOX}: the generator never runs outside a sandbox")
    rules = profile(environment["HOME"], work, scratch, readable(environment))
    python = environment.get("UV_PYTHON_INSTALL_DIR") or str(Path(environment["HOME"]) / ".local/share/uv/python")
    inside = {**environment, "HOME": str(scratch), "TMPDIR": str(scratch), "UV_PYTHON_INSTALL_DIR": python,
              "UV_NO_CONFIG": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    run([SANDBOX, "-p", rules, *GENERATE], work, env=inside)


def merge_and_regenerate(branch: str, pinned: str) -> str:
    """The pushed merge commit of origin/main into BRANCH (at PINNED) with fresh references; "" when the PR changes no
    reference or already holds main."""
    with tempfile.TemporaryDirectory(prefix="sm-references-") as tmp:
        root = Path(tmp).resolve()
        work, scratch = root / "core", root / "scratch"
        scratch.mkdir()
        run(["git", "clone", "--quiet", "--filter=blob:none", URL, str(work)], root)
        run(["git", "checkout", "--quiet", "--detach", f"origin/{branch}"], work)
        if run(["git", "rev-parse", "HEAD"], work) != pinned:
            raise Failed("the branch is not at the pinned head")
        source = run(["git", "show", f"origin/main:{SCRIPT}"], work)
        references = reference_files(source) if "--references" in source else set()
        if not references & set(run(["git", "diff", "--name-only", "origin/main...HEAD"], work).splitlines()):
            return ""
        environment = {name: value for name, value in child_environment().items() if name in ENVIRONMENT}
        environment["UV_CACHE_DIR"] = str(scratch / "cache")
        run(["git", "checkout", "--quiet", "--detach", "origin/main"], work)
        run(PREPARE, work, env=environment)
        run(["git", "checkout", "--quiet", "--detach", pinned], work)
        who = ["-c", f"user.name={hzlib.OWNER}", "-c", f"user.email={EMAIL}",  # the owner's noreply identity, as auto-revert
               "-c", "core.hooksPath=/dev/null"]
        merged = edge.run(["git", *who, "merge", "--no-ff", "--no-commit", "origin/main"], cwd=str(work), capture_output=True, text=True, timeout=900)
        if edge.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=str(work), capture_output=True, text=True, timeout=60).returncode != 0:
            if merged.returncode != 0:
                raise Failed(f"the merge of origin/main failed: {(merged.stderr or merged.stdout or '').strip()[-200:]}")
            return ""  # already contained
        conflicts = set(run(["git", "diff", "--name-only", "--diff-filter=U"], work).splitlines())
        if other := sorted(conflicts - references):
            raise Failed(f"conflicts outside the generated references: {', '.join(other[:6])}")
        if conflicts:  # any side: the generator writes the file from the merged code
            run(["git", "checkout", "origin/main", "--", *sorted(conflicts)], work)
        generate(work, scratch, environment)
        written = sorted(name for name in references if (work / name).is_file())
        if linked := [name for name in written if (work / name).is_symlink()]:
            raise Failed(f"the generator made a link of {linked[0]}")
        run(["git", *who, "add", "--", *written], work)
        run(["git", *who, "commit", "--quiet", "-m", SUBJECT], work)
        head = run(["git", "rev-parse", "HEAD"], work)
        run(["git", *who, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"], work)
        return head


def in_flight(q: Any, item: dict[str, Any]) -> bool:
    """Another queued PR was regenerated and waits for its checks or its merge."""
    return any(i["key"] != item["key"] and i.get("status") == "queued" and i.get("refreshed_head")
               and i.get("refreshed_head") == i.get("guarded_head") for i in q.load()["items"])


def obliged(pinned: str) -> bool:
    """A head that owes a full PR proof keeps its pin: the obligation is recorded for that head alone. Unreadable counts."""
    try:
        return bool(full_pr.required(pinned))
    except Exception:  # noqa: BLE001 - unreadable evidence never moves a pin
        return True


def trusted(info: dict[str, Any]) -> bool:
    """The owner's account, no bot, a branch of this repository. Anything missing or unreadable is not."""
    author = info.get("author")
    return (info.get("isCrossRepository") is False and isinstance(author, dict) and author.get("is_bot") is False
            and str(author.get("login", "")).lower() == hzlib.OWNER.lower())


def refresh(q: Any, item: dict[str, Any], pinned: str) -> bool:
    """Regenerate the references of queued ITEM on main's tip and move its pin there. False: nothing was pushed, and
    the caller judges the entry as before. `q` is the queue module (state, log)."""
    if item["repo"] != hzlib.CORE or any(item.get(name) for name in BOUND) or in_flight(q, item):
        return False
    info = hzlib.ghj("pr", "view", item["pr"], "-R", hzlib.CORE, "--json", "files,headRefName,headRefOid,isCrossRepository,autoMergeRequest,author", default=None)
    if not isinstance(info, dict) or not trusted(info) or info.get("headRefOid") != pinned or not info.get("headRefName"):
        return False
    if not any(str(f.get("path", "")).startswith("docs/") and str(f.get("path", "")).endswith(".md") for f in info.get("files") or []):
        return False  # no document of the PR's own: no clone
    if obliged(pinned):
        return False
    # armed auto-merge would carry over to the pushed head: off first, the tick arms the new head by its own rules
    if info.get("autoMergeRequest") and hzlib.gh("pr", "merge", item["pr"], "-R", hzlib.CORE, "--disable-auto")[0] != 0:
        q.log(f"{item['key']}: generated references not refreshed: auto-merge could not be switched off")
        return False
    try:
        head = merge_and_regenerate(str(info["headRefName"]), pinned)
    except (Failed, OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired) as error:
        q.log(f"{item['key']}: generated references not refreshed: {error}")
        return False
    if not head:
        return False
    moved = {"guarded_head": head, "refreshed_head": head, "refreshed_at": int(time.time()), "queue_update": None,
             "detail": f"main merged in and references regenerated at {head[:8]}; waits for its checks"}
    if item.get("expected_head"):
        moved["expected_head"] = head
    q.update(item["key"], **moved)
    item.update(moved)
    q.log(f"{item['key']}: {moved['detail']} (was {pinned[:8]})")
    return True
