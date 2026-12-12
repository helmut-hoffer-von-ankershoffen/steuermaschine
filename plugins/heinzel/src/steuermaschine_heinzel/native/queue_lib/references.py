"""Core's generated references on a queued PR: the queue merges main in and regenerates them, so they never conflict.

Core's `scripts/generate_docs.py` names the files (REFERENCE_FILES) and writes them (`--references`); both are read
from Core at run time, nothing here lists them. Two PRs that change a reference conflict or go stale once the first one
merges. For a queued PR whose own diff holds such a file and that main moved past, the queue does in a disposable clone:
merge origin/main, run the generator, commit the merge, push the branch (a plain push, never a force). The entry's pin
moves to exactly that commit, its checks run again, and it merges when they are green.

Only one such PR is in flight at a time (the next one would be stale again when the first merges). Anything else keeps
the old behaviour: a conflict outside the references, a head an independent review, an operator authorization or a
main-failure lane is bound to, a head with a full PR obligation, a generator or push that fails.
"""

from __future__ import annotations

import ast
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from steuermaschine.config import child_environment

from . import edge, full_pr, hzlib

SCRIPT = "scripts/generate_docs.py"
GENERATE = ["uv", "run", "--frozen", "python", SCRIPT, "--references"]
URL = f"https://github.com/{hzlib.CORE}.git"
SUBJECT = "chore: merge origin/main"
EMAIL = f"1826050+{hzlib.OWNER}@users.noreply.github.com"
ENVIRONMENT = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "UV_CACHE_DIR", "UV_PYTHON", "UV_PYTHON_INSTALL_DIR")
"""All the generator gets: it imports the PR's own code, so no token or setting of this process reaches it."""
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


def merge_and_regenerate(branch: str, pinned: str) -> str:
    """The pushed merge commit of origin/main into BRANCH (at PINNED) with fresh references; "" when the PR changes no
    reference or already holds main."""
    with tempfile.TemporaryDirectory(prefix="sm-references-") as tmp:
        work = Path(tmp) / "core"
        run(["git", "clone", "--quiet", "--filter=blob:none", URL, str(work)], Path(tmp))
        run(["git", "checkout", "--quiet", "--detach", f"origin/{branch}"], work)
        if run(["git", "rev-parse", "HEAD"], work) != pinned:
            raise Failed("the branch is not at the pinned head")
        source = run(["git", "show", f"origin/main:{SCRIPT}"], work)
        references = reference_files(source) if "--references" in source else set()
        if not references & set(run(["git", "diff", "--name-only", "origin/main...HEAD"], work).splitlines()):
            return ""
        who = ["-c", f"user.name={hzlib.OWNER}", "-c", f"user.email={EMAIL}"]  # the owner's noreply identity, as auto-revert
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
        environment = {name: value for name, value in child_environment().items() if name in ENVIRONMENT}
        run(GENERATE, work, env=environment)
        run(["git", "add", "--", *sorted(name for name in references if (work / name).is_file())], work)
        run(["git", *who, "commit", "--quiet", "-m", SUBJECT], work)
        head = run(["git", "rev-parse", "HEAD"], work)
        run(["git", "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"], work)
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


def refresh(q: Any, item: dict[str, Any], pinned: str) -> bool:
    """Regenerate the references of queued ITEM on main's tip and move its pin there. False: nothing was pushed, and
    the caller judges the entry as before. `q` is the queue module (state, log)."""
    if item["repo"] != hzlib.CORE or any(item.get(name) for name in BOUND) or in_flight(q, item):
        return False
    info = hzlib.ghj("pr", "view", item["pr"], "-R", hzlib.CORE, "--json", "files,headRefName,headRefOid,isCrossRepository,autoMergeRequest", default=None)
    if not isinstance(info, dict) or info.get("isCrossRepository") or info.get("headRefOid") != pinned or not info.get("headRefName"):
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
