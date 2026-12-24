"""Require protected full PR evidence when a local check deferred the Vitest suite.

The queue rechecks main before an immediate, head-pinned REST merge. GitHub's
merge endpoint does not atomically pin the base; this retains Core's existing
non-strict base race rather than claiming an atomic base guarantee.
"""

import importlib
import json
import re
from pathlib import Path

from . import core_facts, hzlib, wire
from . import release_candidate as rc

SHA = re.compile(r"[0-9a-f]{40}")
LEGACY = "the whole Vitest suite"


def base_unchanged(proof):
    """Check the protected main ref after the reader and immediately before merge."""
    if not isinstance(proof, dict) or not isinstance(proof.get("base"), str) or not SHA.fullmatch(proof["base"]):
        return False
    ref = hzlib.ghj("api", f"repos/{hzlib.CORE}/git/ref/heads/main", default=None)
    return isinstance(ref, dict) and (ref.get("object") or {}).get("sha") == proof["base"]


def required(head):
    """Read the exact-head receipt, including receipts written before the explicit flag."""
    native = importlib.import_module("steuermaschine.native")
    receipt = native.runtime().providers.store.get_receipt("checks", head)
    if receipt is None:
        return None
    if not isinstance(receipt, dict) or receipt.get("head") != head or receipt.get("green") is not True:
        raise ValueError("the exact-head local check receipt is invalid")
    deferred = receipt.get("ci_must_run", [])
    if not isinstance(deferred, list) or not all(isinstance(item, str) for item in deferred):
        raise ValueError("the local CI obligations are unreadable")
    flag = receipt.get("requires_full_pr", False)
    if type(flag) is not bool:
        raise ValueError("the full PR obligation is unreadable")
    return receipt if flag or LEGACY in deferred else None


def refusal_line(stderr: bytes) -> str:
    """The reader's own refusal in one line: the last line of its stderr (the exception, never the traceback above
    it), without the exception's module path, at most 300 characters."""
    lines = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    last = re.sub(r"^[A-Za-z_][\w.]*(?:Error|Exception): ", "", lines[-1]) if lines else "no reason given"
    return last[-300:]


def isolated_reader(request):
    """Protected main's own reader (full_pr_reader.py), started as a program of its own beside Core's code."""
    result = wire.run(
        [
            "uv",
            "run",
            "--no-project",
            "--no-build",
            "--with",
            "coverage==7.17.0",
            "python",
            "-I",
            str(Path(__file__).with_name("full_pr_reader.py")),
        ],
        input=json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(),
        capture_output=True,
        timeout=300,  # a whole run repeated: about 150 reads of GitHub, one after another
        check=False,
    )
    rc.require(
        result.returncode == 0 and len(result.stdout) <= 5 * 1024 * 1024,
        "protected full PR reader refused: " + refusal_line(result.stderr),
    )
    return json.loads(result.stdout, object_pairs_hook=rc.unique_object)


def verify(pr, head, receipt):
    """Authenticate the head's newest green full PR run against current protected main and the tested merge tree.

    A rerun counts and the latest attempt decides (owner, 2 December 2026). Which attempt may count and what of the
    earlier ones it may keep is judged by protected main's own reader (scripts/focused_gate.py), never here: a main
    that knows no reruns yet refuses one.
    """
    if not SHA.fullmatch(head) or not str(pr).isdigit():
        raise ValueError("invalid PR or head")
    repo = hzlib.CORE
    base_doc = hzlib.ghj("api", f"repos/{repo}/git/ref/heads/main", default=None)
    base = ((base_doc or {}).get("object") or {}).get("sha", "")
    pull = hzlib.ghj("api", f"repos/{repo}/pulls/{pr}", default=None)
    if not isinstance(base, str) or not SHA.fullmatch(base) or not isinstance(pull, dict):
        raise ValueError("protected main or pull request unavailable")
    merge = pull.get("merge_commit_sha")
    if ((pull.get("head") or {}).get("sha") != head or (pull.get("base") or {}).get("sha") != base
            or not isinstance(merge, str) or not SHA.fullmatch(merge)):
        raise ValueError("the pull request head, base or merge commit changed")
    commit = hzlib.ghj("api", f"repos/{repo}/commits/{merge}", default=None)
    tree = (((commit or {}).get("commit") or {}).get("tree") or {}).get("sha", "")
    if not isinstance(tree, str) or not SHA.fullmatch(tree):
        raise ValueError("the tested merge tree is unavailable")
    policy = core_facts.at(base)
    if policy.repository != repo:
        raise ValueError("protected main's release policy names a different repository")
    runs = hzlib.ghj("api", f"repos/{repo}/{policy.workflow_runs}?event=pull_request&head_sha={head}&per_page=100", default=None)
    rows = runs.get("workflow_runs") if isinstance(runs, dict) else None
    if not isinstance(rows, list) or runs.get("total_count") != len(rows) or not rows:
        raise ValueError("the complete PR CI run inventory is unavailable")
    candidates = [row for row in rows if isinstance(row, dict) and row.get("head_sha") == head
                  and row.get("event") == "pull_request" and row.get("status") == "completed"
                  and row.get("conclusion") == "success"
                  and type(row.get("run_attempt")) is int and row["run_attempt"] >= 1
                  and type(row.get("id")) is int and row["id"] > 0]
    if not candidates:
        raise ValueError("no successful full PR CI run is available")
    worktree = receipt.get("worktree")
    if not isinstance(worktree, str) or not Path(worktree).is_absolute():
        raise ValueError("the local receipt has no absolute Core object source")
    newest = max(candidates, key=lambda row: row["id"])
    run_id, attempt = newest["id"], newest["run_attempt"]
    expected = {"type": "full-pr/v1", "head": head, "base": base, "tree": tree, "run": run_id, "attempt": attempt}
    proof = isolated_reader({"core_repo": worktree, "reader_head": base, "head": head, "tree": tree, "pr": int(pr), "run": run_id,
                             "attempt": attempt})
    if proof != expected:
        raise ValueError("protected full PR proof differs from the requested identity")
    return proof
