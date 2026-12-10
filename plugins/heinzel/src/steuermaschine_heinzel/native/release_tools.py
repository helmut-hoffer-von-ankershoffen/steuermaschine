"""`sm release tools VERSION` (819p): release the plugins repository's tools (tools-vVERSION) and prove it.

Dry run by default: it reads main's head and prints the dispatch it would make. With `--live`:
1. dispatch `tools-release.yml` with publish=true on the plugins repository's main, bound to main's exact head SHA;
2. follow exactly that run (a workflow_dispatch run on main of that SHA created after the dispatch; two candidates
   refuse, never guess) until it completes; a red run stops;
3. verify the tag tools-vVERSION points at the dispatched SHA (an annotated tag is peeled) and every asset of its
   GitHub release passes `gh attestation verify` against the repository.
The run ID is kept in a receipt per version, so running it again follows and verifies the same run instead of
dispatching a second one. `--run ID` verifies a run that was dispatched by hand. Never run in tests or CI with --live.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

import typer

from steuermaschine.engine import Refuse
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .admission_lib.identity import PLUGINS

WORKFLOW = "tools-release.yml"
RECEIPT = "heinzel.release.tools"  # store kind; key: the version
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
SHA = re.compile(r"^[0-9a-f]{40}$")
POLL_SECONDS, FIND_SECONDS = 20.0, 180.0


class ToolsRelease(Model):
    version: str
    tag: str
    repo: str
    sha: str = ""  # main's head that was (or would be) dispatched
    dispatch: list[str] = []  # the gh argv of the dispatch
    run_id: str = ""
    conclusion: str = ""
    assets: list[str] = []  # the release assets that passed attestation
    live: bool = False
    released: bool = False

    def render(self) -> list[str]:
        if not self.live:
            return [f"DRY RUN {self.tag}: would dispatch {WORKFLOW} on {self.repo} main {self.sha[:12]}", "    gh " + " ".join(self.dispatch),
                    f"then: sm release tools {self.version} --live"]
        return [f"RELEASED {self.tag}: run {self.run_id} {self.conclusion} on {self.sha[:12]}; tag on that commit; "
                f"{len(self.assets)} asset(s) attested: {', '.join(self.assets)}"]


class Stop(Exception):
    """A check that failed: nothing further is done."""


def dispatch_argv(repo: str) -> list[str]:
    return ["workflow", "run", WORKFLOW, "-R", repo, "--ref", "main", "-f", "publish=true"]


def main_sha(gh: Gh, repo: str) -> str:
    sha, why = gh.try_json(["api", f"repos/{repo}/commits/main", "--jq", "{sha: .sha}"])
    value = str((sha or {}).get("sha") or "") if isinstance(sha, dict) else ""
    if not SHA.fullmatch(value):
        raise Stop(f"cannot read the exact head of {repo} main ({why or 'no SHA'})")
    return value


def settled_main_sha(gh: Gh, repo: str) -> str:
    """Main's head as two reads in a row give it (bounded), so a main that is moving is not dispatched on its old head."""
    sha = main_sha(gh, repo)
    for _ in range(2):
        again = main_sha(gh, repo)
        if again == sha:
            break
        sha = again
    return sha


def find_run(gh: Gh, repo: str, sha: str, since: float, clock: Any, seconds: float = FIND_SECONDS, workflow: str = WORKFLOW,
             also: str = "") -> str:
    """The one dispatch run of `workflow` on main for `sha` (or `also`, the head main moved to around the dispatch)
    created at or after `since` (epoch seconds)."""
    waited = 0.0
    while True:
        runs, why = gh.try_json(["run", "list", "-R", repo, "--workflow", workflow, "--branch", "main", "--event", "workflow_dispatch",
                                 "--limit", "20", "--json", "databaseId,headSha,createdAt,status,conclusion"])
        if not isinstance(runs, list):
            raise Stop(f"cannot list the runs of {workflow}: {why}")
        ours = [r for r in runs if r.get("headSha") in (sha, also or sha) and _epoch(str(r.get("createdAt") or "")) >= since - 5]
        if len(ours) > 1:
            raise Stop(f"{len(ours)} runs of {workflow} on {sha[:12]} since the dispatch: which is ours is not known; "
                       f"verify one with --run ID")
        if ours:
            return str(ours[0]["databaseId"])
        if waited >= seconds:
            raise Stop(f"no run of {workflow} on {sha[:12]} appeared within {seconds:.0f}s of the dispatch")
        clock.sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def _epoch(stamp: str) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def wait_run(gh: Gh, repo: str, run_id: str, clock: Any, seconds: float, again: str = "sm release tools VERSION --run {run}") -> dict[str, Any]:
    waited = 0.0
    while True:
        run, why = gh.try_json(["run", "view", run_id, "-R", repo, "--json", "status,conclusion,headSha,workflowName,event,headBranch"])
        if not isinstance(run, dict):
            raise Stop(f"cannot read run {run_id}: {why}")
        if run.get("status") == "completed":
            return run
        if waited >= seconds:
            raise Stop(f"run {run_id} has not completed after {seconds / 60:.0f} min: {again.format(run=run_id)} follows it again")
        clock.sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def tag_commit(gh: Gh, repo: str, tag: str) -> str:
    ref, why = gh.try_json(["api", f"repos/{repo}/git/ref/tags/{tag}"])
    obj = ref.get("object") if isinstance(ref, dict) else None
    if not isinstance(obj, dict):
        raise Stop(f"the tag {tag} does not exist on {repo} ({why or 'no ref'})")
    if obj.get("type") == "tag":  # annotated: peel to the commit
        peeled, why = gh.try_json(["api", f"repos/{repo}/git/tags/{obj.get('sha')}"])
        obj = peeled.get("object") if isinstance(peeled, dict) else None
        if not isinstance(obj, dict):
            raise Stop(f"cannot peel the annotated tag {tag}: {why}")
    return str(obj.get("sha") or "")


def attested_assets(gh: Gh, commands: Any, repo: str, tag: str) -> list[str]:
    release, why = gh.try_json(["release", "view", tag, "-R", repo, "--json", "assets"])
    names = [str(a.get("name")) for a in (release.get("assets") or [])] if isinstance(release, dict) else []
    if not names:
        raise Stop(f"the GitHub release {tag} has no assets ({why or 'none listed'})")
    with tempfile.TemporaryDirectory(prefix="sm-tools-release-") as scratch:
        got = commands.run(["gh", "release", "download", tag, "-R", repo, "-D", scratch], timeout=300)
        if got.rc != 0:
            raise Stop(f"cannot download the assets of {tag}: {got.err.strip()[:200]}")
        for name in names:
            path = Path(scratch) / name
            proof = commands.run(["gh", "attestation", "verify", str(path), "-R", repo], timeout=120)
            if proof.rc != 0:
                raise Stop(f"the asset {name} of {tag} has no valid attestation: {(proof.err or proof.out).strip()[:200]}")
    return names


def release(rt: Any, version: str, live: bool, run_id: str, timeout_minutes: float) -> ToolsRelease:
    repo, tag = PLUGINS, f"tools-v{version}"
    commands, clock, store = rt.providers.commands, rt.providers.clock, rt.providers.store
    gh = Gh(commands, repo, clock=clock)
    out = ToolsRelease(version=version, tag=tag, repo=repo, dispatch=dispatch_argv(repo), live=live)
    receipt = store.load(RECEIPT, version) or {}
    if not live:
        out.sha = main_sha(gh, repo)
        return out
    if run_id or receipt.get("run_id"):  # follow the recorded (or given) run; never a second dispatch
        out.run_id = run_id or str(receipt["run_id"])
    else:
        out.sha = settled_main_sha(gh, repo)
        since = clock.now()
        done = commands.run(["gh", *out.dispatch], timeout=60)
        if done.rc != 0:
            raise Stop(f"dispatching {WORKFLOW} failed: {done.err.strip()[:200]}")
        after = main_sha(gh, repo)  # main may have moved around the dispatch: GitHub took one of these two heads
        out.run_id = find_run(gh, repo, out.sha, since, clock, also=after)
        if after != out.sha:
            built, why = gh.try_json(["run", "view", out.run_id, "-R", repo, "--json", "headSha"])
            if not isinstance(built, dict) or built.get("headSha") not in (out.sha, after):
                raise Stop(f"cannot read which head run {out.run_id} builds ({why or 'no SHA'}): verify it with --run {out.run_id}")
            out.sha = str(built["headSha"])
        store.save(RECEIPT, version, {"version": version, "sha": out.sha, "run_id": out.run_id, "at": since})
    run = wait_run(gh, repo, out.run_id, clock, timeout_minutes * 60)
    if run.get("headBranch") not in (None, "main") or run.get("event") not in (None, "workflow_dispatch"):
        raise Stop(f"run {out.run_id} is not a dispatch on main ({run.get('event')} on {run.get('headBranch')})")
    out.sha = out.sha or str(receipt.get("sha") or run.get("headSha") or "")
    if run.get("headSha") != out.sha:
        raise Stop(f"run {out.run_id} built {str(run.get('headSha'))[:12]}, not the dispatched {out.sha[:12]}")
    out.conclusion = str(run.get("conclusion") or "")
    if out.conclusion != "success":
        raise Stop(f"run {out.run_id} ended {out.conclusion or 'without a conclusion'}: nothing is released (sm ci watch {out.run_id})")
    pointed = tag_commit(gh, repo, tag)
    if pointed != out.sha:
        raise Stop(f"the tag {tag} points at {pointed[:12]}, not at the dispatched {out.sha[:12]}")
    out.assets = attested_assets(gh, commands, repo, tag)
    out.released = True
    store.save(RECEIPT, version, {**(store.load(RECEIPT, version) or {}), "version": version, "sha": out.sha, "run_id": out.run_id,
                                  "released": True, "assets": out.assets})
    return out


@native("release tools", writes=True, help=H(
    "Release the plugins repository's tools (tools-vVERSION) and prove the tag and its attested assets.",
    "Use when a new tools version is due on the plugins repository's main; never a raw `gh workflow run tools-release.yml`.",
    "nothing without --live (it reads main's head and prints the dispatch). With --live: one dispatch of tools-release.yml\n"
    "with publish=true on main (it publishes), recorded with its run ID in the store; then reads only.",
    "sm release tools 0.4.2", "sm release tools 0.4.2 --live",
    "The run followed is the dispatch run on main of the dispatched SHA (two candidates refuse). It refuses: a red run, a run\n"
    "of another SHA, a tag on another commit, a release without assets or an asset without a valid attestation.\n"
    "A recorded run is followed again instead of a second dispatch; --run ID verifies a run dispatched by hand."))
def release_tools(version: str = typer.Argument(..., metavar="VERSION", help="The tools version X.Y.Z (the tag is tools-vX.Y.Z)."),
                  live: bool = typer.Option(False, "--live", help="Dispatch (publishes) and verify; without it: a dry run."),
                  run: str = typer.Option("", "--run", metavar="ID", help="Verify this run of tools-release.yml instead of dispatching."),
                  timeout: float = typer.Option(60.0, "--timeout", metavar="MINUTES", help="Minutes to wait for the run to complete.")) -> ToolsRelease:
    if not VERSION.fullmatch(version):
        raise Refuse(f"VERSION must be X.Y.Z, not {version!r}", "sm release tools --help", code=2)
    if run and not run.isdigit():
        raise Refuse(f"--run must be a run ID, not {run!r}", "sm release tools --help", code=2)
    try:
        return release(runtime(), version, live is True, run, float(timeout))
    except Stop as stop:
        raise Refuse(f"tools-v{version}: {stop}", f"sm release tools {version} --live" + (f" --run {run}" if run else "")) from None
