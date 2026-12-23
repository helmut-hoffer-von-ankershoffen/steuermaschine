"""The tag path of `sm release plugin NAME` (n2i2): a standalone plugin repository released by tag, not through PyPI.

The repository's own flow: `release.yml` opens a "chore(release): vX.Y.Z" PR on release/vX.Y.Z, `release-tag.yml`
tags the merge commit, `publish.yml` makes the GitHub release. sm drives and checks it, one step per call:

1. dispatch (--live): `release.yml` on main, bound to main's exact SHA; the run ID goes into the receipt (per repo);
2. the run must end green; then the release PR it opened is read: title, branch, head and its changed files, which
   must all be version files (the repository's `version_files` patterns); the version and the head go into the receipt;
3. the merge is the coordinator's, pinned to that head (the printed `gh pr merge ... --match-head-commit ... --author-email`): this slice
   never merges, until one reviewed live run of acme;
4. after the merge: the PR's head is still the recorded one, the tag vX.Y.Z points at its merge commit, and the GitHub
   release vX.Y.Z has its assets. The receipt is then also keyed by repository and version, like plugin_dispatch; a
   rerun answers from it, and `--new` starts the next release.
Without --live nothing is written and nothing is dispatched.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any

from pydantic import BaseModel, Field

from steuermaschine.github import Gh
from steuermaschine.models import Model

from ..admission_lib.identity import OWNER
from ..queue_lib import merge_author
from ..release_tools import Stop, find_run, main_sha, tag_commit, wait_run

RECEIPT = "heinzel.release.tag-plugin"  # store kind; key: the repository (in flight) or REPO@VERSION (released)
TITLE = re.compile(r"^chore\(release\): v(\d+\.\d+\.\d+)$")
DEFAULT_FILES = ["pyproject.toml", "*/pyproject.toml", "uv.lock", "CHANGELOG.md"]


class TagPlugin(BaseModel):
    kind: str = Field(default="tag", description="tag: released by tag (GitHub release); pypi: through the plugins repository (the default path).")
    repo: str = Field(..., description="OWNER/NAME of the plugin's own repository.")
    release_workflow: str = Field(default="release.yml", description="The workflow that opens the chore(release) PR.")
    tag_workflow: str = Field(default="release-tag.yml", description="The workflow that tags the merged release PR (named in the report).")
    publish_workflow: str = Field(default="publish.yml", description="The workflow that makes the GitHub release (named in the report).")
    version_files: list[str] = Field(default=DEFAULT_FILES, description="fnmatch patterns: the only files a release PR may change.")


class TagPluginSettings(BaseModel):
    """Settings of the tag path of `sm release plugin` (mixin of the plugin's settings table)."""

    release_repos: dict[str, TagPlugin] = Field(default={"acme": TagPlugin(repo=f"{OWNER}/heinzel-acme")},
                                                description="Plugin name -> its own repository, for plugins released by tag (kind = tag) "
                                                            "instead of through the plugins repository.")


class TagRelease(Model):
    name: str
    repo: str
    step: str  # dry-run | dispatched | ready-to-merge | released
    run_id: str = ""
    sha: str = ""
    version: str = ""
    pr: int = 0
    head: str = ""
    merge_commit: str = ""
    assets: list[str] = []
    next: str = ""

    def render(self) -> list[str]:
        head = {"dry-run": f"DRY RUN {self.name}: would dispatch release.yml on {self.repo} main {self.sha[:12]}",
                "ready-to-merge": f"READY {self.name} v{self.version}: release PR #{self.pr} at {self.head[:12]} changes only version files",
                "released": f"RELEASED {self.name} v{self.version}: tag on merge commit {self.merge_commit[:12]}; assets: {', '.join(self.assets)}"}
        return [head.get(self.step, f"{self.step} {self.name}"), *([f"next: {self.next}"] if self.next else [])]


def entry(settings: Any, name: str) -> TagPlugin | None:
    table = (settings or {}).get("release_repos") or TagPluginSettings.model_fields["release_repos"].default
    found = table.get(name.removeprefix("heinzel-"))
    if found is None:
        return None
    plugin = found if isinstance(found, TagPlugin) else TagPlugin.model_validate(found)
    return plugin if plugin.kind == "tag" else None


def release_pr(gh: Gh, repo: str, since: float) -> dict[str, Any]:
    from .. import release_tools

    prs, why = gh.try_json(["pr", "list", "-R", repo, "--state", "all", "--search", "chore(release) in:title", "--limit", "10",
                            "--json", "number,title,headRefName,headRefOid,state,createdAt,mergeCommit,files"])
    if not isinstance(prs, list):
        raise Stop(f"cannot list the release PRs of {repo}: {why}")
    ours = [p for p in prs if (m := TITLE.match(str(p.get("title") or ""))) and p.get("headRefName") == f"release/v{m.group(1)}"
            and release_tools._epoch(str(p.get("createdAt") or "")) >= since - 5]
    if len(ours) != 1:
        raise Stop(f"{len(ours)} release PRs of {repo} since the dispatch (one is expected)")
    return dict(ours[0])


def only_version_files(pr: dict[str, Any], patterns: list[str]) -> None:
    files = [str(f.get("path") or "") for f in pr.get("files") or []]
    if not files:
        raise Stop(f"release PR #{pr.get('number')} lists no changed files")
    if other := [f for f in files if not any(fnmatch.fnmatch(f, p) for p in patterns)]:
        raise Stop(f"release PR #{pr.get('number')} changes files that are not version files: {', '.join(other[:5])}")


def release(rt: Any, name: str, plugin: TagPlugin, live: bool, timeout_minutes: float, new: bool = False) -> TagRelease:
    commands, clock, store = rt.providers.commands, rt.providers.clock, rt.providers.store
    repo = plugin.repo
    gh = Gh(commands, repo, clock=clock)
    receipt = dict(store.load(RECEIPT, repo) or {})
    if receipt.get("released") and not new:  # idempotent: the last release stays the answer until a new one is asked for
        return TagRelease(name=name, repo=repo, step="released", run_id=str(receipt.get("run_id") or ""), sha=str(receipt.get("sha") or ""),
                          version=str(receipt.get("version") or ""), pr=int(receipt.get("pr") or 0), head=str(receipt.get("head") or ""),
                          merge_commit=str(receipt.get("merge_commit") or ""), assets=list(receipt.get("assets") or []),
                          next=f"sm release plugin {name} --live --new   (the next release)")
    if new and receipt.get("released"):
        receipt = {}
    out = TagRelease(name=name, repo=repo, step="dry-run", run_id=str(receipt.get("run_id") or ""), sha=str(receipt.get("sha") or ""))
    if not live:
        out.sha = out.sha or main_sha(gh, repo)
        out.next = f"sm release plugin {name} --live" + ("   (follows the recorded run)" if out.run_id else "")
        return out
    if not out.run_id:
        out.sha, since = main_sha(gh, repo), clock.now()
        done = commands.run(["gh", "workflow", "run", plugin.release_workflow, "-R", repo, "--ref", "main", "-f", "bump=auto"], timeout=60)
        if done.rc != 0:
            raise Stop(f"dispatching {plugin.release_workflow} failed: {done.err.strip()[:200]}")
        out.run_id = find_run(gh, repo, out.sha, since, clock, workflow=plugin.release_workflow)
        receipt = {"repo": repo, "run_id": out.run_id, "sha": out.sha, "at": since}
        store.save(RECEIPT, repo, receipt)
    run = wait_run(gh, repo, out.run_id, clock, timeout_minutes * 60, again=f"sm release plugin {name} --live")
    if run.get("headSha") != out.sha:
        raise Stop(f"run {out.run_id} built {str(run.get('headSha'))[:12]}, not the dispatched {out.sha[:12]}")
    if run.get("conclusion") != "success":
        raise Stop(f"run {out.run_id} ended {run.get('conclusion') or 'without a conclusion'}: no release PR (sm ci watch {out.run_id})")
    pr = release_pr(gh, repo, float(receipt.get("at") or 0.0))
    only_version_files(pr, plugin.version_files)
    m = TITLE.match(str(pr["title"]))
    out.version, out.pr, out.head = (m.group(1) if m else ""), int(pr["number"]), str(pr.get("headRefOid") or "")
    if receipt.get("head") and receipt["head"] != out.head:
        raise Stop(f"release PR #{out.pr} moved from the checked head {str(receipt['head'])[:12]} to {out.head[:12]}: check it again by hand")
    store.save(RECEIPT, repo, {**receipt, "version": out.version, "pr": out.pr, "head": out.head})
    if pr.get("state") != "MERGED":
        out.step = "ready-to-merge"
        author, why = merge_author.read(repo)
        if why:
            raise Stop(f"release PR #{out.pr} is ready, and nothing may merge it: {why}")
        out.next = (f"gh pr merge {out.pr} -R {repo} --merge --match-head-commit {out.head} --author-email {author}   "
                    f"(the coordinator, pinned to this head; "
                    f"then sm release plugin {name} --live verifies {plugin.tag_workflow} and {plugin.publish_workflow})")
        return out
    out.merge_commit = str((pr.get("mergeCommit") or {}).get("oid") or "")
    tag = f"v{out.version}"
    pointed = tag_commit(gh, repo, tag)
    if not out.merge_commit or pointed != out.merge_commit:
        raise Stop(f"the tag {tag} points at {pointed[:12]}, not at the merge commit {out.merge_commit[:12]} of #{out.pr} ({plugin.tag_workflow})")
    found, why = gh.try_json(["release", "view", tag, "-R", repo, "--json", "assets"])
    out.assets = [str(a.get("name")) for a in (found.get("assets") or [])] if isinstance(found, dict) else []
    if not out.assets:
        raise Stop(f"the GitHub release {tag} of {repo} has no assets yet ({why or plugin.publish_workflow + ' not done'})")
    out.step = "released"
    done = {**receipt, "version": out.version, "pr": out.pr, "head": out.head, "merge_commit": out.merge_commit, "assets": out.assets, "released": True}
    store.save(RECEIPT, f"{repo}@{out.version}", done)
    store.save(RECEIPT, repo, done)
    return out
