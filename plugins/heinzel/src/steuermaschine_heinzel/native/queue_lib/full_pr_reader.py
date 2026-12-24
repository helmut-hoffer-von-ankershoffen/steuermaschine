"""Protected Core's own reader of a full PR run, executed unchanged from the authenticated main commit.

Started as a program of its own (`python -I FILE`, full_pr.isolated_reader): it imports nothing of this package.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import types
from pathlib import Path
from typing import Any

REPOSITORY = "helmut-hoffer-von-ankershoffen/heinzel"
MAX_INPUT = 8 * 1024 * 1024


def command(args, *, cwd=None, limit=16 * 1024 * 1024):
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            args,
            cwd=cwd,
            stdout=output,
            stderr=subprocess.PIPE,
            timeout=90,
            check=False,
        )
        if result.returncode or output.tell() > limit:
            raise ValueError("protected evidence command failed or exceeded its bound")
        output.seek(0)
        return output.read(limit + 1)


def api(path: str) -> Any:
    return json.loads(command(["gh", "api", f"repos/{REPOSITORY}/{path}"]))


def read(path):
    flags = ["--allow-escape-sequences"] if path.endswith("/logs") else []
    return command(["gh", "api", *flags, f"repos/{REPOSITORY}/{path}"], limit=5 * 1024 * 1024)


def verified_full_pr(request, fp, fg):
    """Consume protected Core's complete ordinary-PR proof, never a synthetic focused manifest."""
    if not callable(getattr(fg, "full_pr_jobs", None)):
        raise ValueError("protected Core does not yet support full PR evidence")  # noqa: TRY004 - a refusal, as every other line here
    head, base, tree = request["head"], request["reader_head"], request["tree"]
    fp.require(all(fp.valid_sha(value) for value in (head, base, tree)), "invalid full PR identity")
    # The legacy coverage reader reads the protected workflow from its working directory.
    workflow = Path(fg.WORKFLOW)
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_bytes(fg.git("show", f"{base}:{fg.WORKFLOW}"))

    class EvidenceGate(fg.Gate):
        def github(self, path):
            return api(path)

    gate = EvidenceGate(REPOSITORY, str(request["pr"]), head)
    verdict = fg.verify(gate, request["run"], "{}", read)
    fp.require(verdict == "Whole-project coverage measured by full PR CI", "not ordinary full PR evidence")
    # The judge reads the latest attempt itself: the proof must name the one it judged.
    judged = api(f"actions/runs/{request['run']}").get("run_attempt")
    fp.require(type(judged) is int and judged == request["attempt"], "the run was repeated while it was judged")
    _pr, merge, current = fg.pull_identity(gate, head)
    fp.require(current == base and fp.object_id(f"{merge}^{{tree}}") == tree, "full PR merge tree or main moved")
    return {"type": "full-pr/v1", "head": head, "base": base, "tree": tree, "run": request["run"], "attempt": request["attempt"]}


def main():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError("protected reader request exceeds bound")
    request = json.loads(raw)
    reader = request["reader_head"]
    if (
        not isinstance(reader, str)
        or len(reader) != 40
        or any(c not in "0123456789abcdef" for c in reader)
    ):
        raise ValueError("invalid authenticated source SHA")
    # The caller supplies only the shared local object source. Never run in it or
    # inherit its index/config; use a disposable clone and official remote.
    for name in command(["git", "rev-parse", "--local-env-vars"]).decode().splitlines():
        os.environ.pop(name, None)
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    with tempfile.TemporaryDirectory(prefix="sm-full-pr-") as directory:
        root = Path(directory)
        repo = root / "repo"
        source = root / "source"
        command(
            [
                "git",
                "clone",
                "--shared",
                "--no-checkout",
                "--",
                request["core_repo"],
                str(repo),
            ]
        )
        command(
            [
                "git",
                "remote",
                "set-url",
                "origin",
                f"https://github.com/{REPOSITORY}.git",
            ],
            cwd=repo,
        )
        command(["git", "fetch", "--no-tags", "origin", "refs/heads/main"], cwd=repo)
        if (
            command(["git", "rev-parse", "FETCH_HEAD"], cwd=repo).decode().strip()
            != reader
        ):
            raise ValueError("actual protected main differs from requested source")
        archive = command(["git", "archive", reader, "scripts"], cwd=repo)
        source.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
            bundle.extractall(source, filter="data")
        sys.path.insert(0, str(source))
        package = types.ModuleType("scripts")
        package.__path__ = [str(source / "scripts")]
        package.__package__ = "scripts"
        sys.modules["scripts"] = package
        from scripts import focused_gate as fg
        from scripts import focused_plan as fp

        os.chdir(repo)
        result = verified_full_pr(request, fp, fg)
        print(
            json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)
        )


if __name__ == "__main__":
    main()
