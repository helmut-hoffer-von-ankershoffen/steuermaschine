#!/usr/bin/env python3
"""The automatic sm release: the CI gate, the release steps and the Mini follower, one module.

    release_ci.py record PR --reviewer NAME     the reviewer's verdict: status `Gate review` = success on the PR's head
    release_ci.py gate --sha SHA                CI (release.yml): is the merge commit SHA releasable, and as which version?
    release_ci.py draft --version X --sha SHA   CI: keep the built files in a draft release vX (the resume point), or resume it
    release_ci.py match --version X             CI acceptance: PyPI's files of both packages equal the release's, by sha256
    release_ci.py follow                        the Mini (launchd, every 5 min): install the Latest release's wheels, switch

The official release workflow uses successful push CI on main, the exact merged pull request and equality of the
merge and PR-head trees. Other repositories also require an independent verdict. Legacy CI-review receipts and the
explicit record command keep their original verification rules. A refusal is red (exit 1, an `::error::` line); the one exception is a
merge already in a release (exit 0). The version is the commitizen bump from the commits since the last tag (a patch
bump when they carry no release note); steuermaschine and steuermaschine-heinzel get it in lockstep, the plugin pins
steuermaschine==X. Order: draft release with the files, core to PyPI, plugin to PyPI (skip-existing: a rerun resumes),
publish the release (this makes the tag), clean-container acceptance, then Latest.

The follower. It reads the Latest GitHub release (Latest only after acceptance), checks the source of that tag's merge
the same way, takes the PyPI wheels of both packages whose sha256 equal the release's assets, installs them into
$SM_STABLE/releases/vX (its own uv venv) beside the live one, migrates the user config, smokes, and makes it the canary
for one tick (`canary`; only the follower's probe and the coordinator's bin/sm-canary run it). The next run after the tick
swaps with the release's bin/promote_lib.sh (waits for running admission and release steps, moves state, points
`current`) and restarts the launchd loops that run the stable `sm`, unless the canary had an exit 70 or a red probe
(rejected) or a release driver step holds the release runner's lock, or a release driver or its Mini/iOS tail runs (the swap
waits; alarm after 6 h or when it cannot tell). For 15 minutes after a swap the tool-stall
alarm (two exit 70 within 10 minutes) rolls `current` back to `previous` by bin/rollback and rejects the release. Its own code is the clone ($SM_FOLLOW_CLONE, default ~/Code/steuermaschine-follow)
checked out at the tag. It never goes forward to a rejected release. bin/rollback (by hand: the fallback, as bin/promote)
switches to the previous release. Exit 0: live, canary or nothing to do; 1: refused or ALARM (the line says why); 75: wait.

Every pass of `follow` ends with the live release's `sm work sync --unsent` (send_unsent): only the signed-in session can read
GitHub's login, so this job is how the tracker writes of a Mac without the service's tick reach GitHub. Its failure is one
line and changes neither the pass's line nor its exit code.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import promote_verdict as pv
from follower_install import environment_digest

CONTEXT = "Gate review"
BOT = "github-actions[bot]"
WORKFLOW_REVIEWER = "gate-review-workflow"
GATE_WORKFLOW = ".github/workflows/gate-review.yml"
DESCRIPTION = re.compile(r"APPROVE reviewer=(\S.*)")
RELEASE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
RELEASE_COMMIT = re.compile(r"[0-9a-f]{40}")
ASSET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")
ASSET_DIGEST = re.compile(r"[0-9a-f]{64}")
CANARY_VERIFIER = Path(__file__).resolve().with_name("follower_install.py").read_bytes()
OFFICIAL_REPO = "helmut-hoffer-von-ankershoffen/steuermaschine"
REPO = os.environ.get("SM_RELEASE_REPO", OFFICIAL_REPO)
LOOPS = re.compile(r"steuermaschine-stable|\.local/bin/sm<|/sm</string>")
Run = Callable[..., str]


class Refused(Exception):
    """Not releasable or not promotable; the message says why."""


class Wait(Exception):
    """bin/promote exited 75: wait and run the same command again."""


def sh(*cmd: str, cwd: Path | None = None, check: bool = True) -> str:
    done = subprocess.run(cmd, capture_output=True, check=False, text=True, cwd=cwd, timeout=900)
    if check and done.returncode != 0:
        raise Refused(f"{' '.join(cmd[:3])} failed: {(done.stderr or done.stdout).strip()[:300]}")
    return done.stdout


def api(path: str, run: Run = sh) -> object:
    return json.loads(run("gh", "api", "-H", "Accept: application/vnd.github+json", path))


def creators(get: Callable[[str], object]) -> set[str]:
    """Logins allowed to set the `Gate review` status by hand: $SM_GATE_CREATORS (CI passes the repo variable), else read the
    repository variable GATE_REVIEW_CREATORS. Empty means none: fail closed. github-actions[bot] is never one."""
    raw = os.environ.get("SM_GATE_CREATORS")
    if raw is None:
        variable = get(f"repos/{REPO}/actions/variables/GATE_REVIEW_CREATORS")
        raw = str(variable.get("value", "")) if isinstance(variable, dict) else ""
    return {c.strip() for c in raw.split(",") if c.strip()} - {BOT}


def verdict_for(sha: str, api_get: Callable[[str], object] | None = None) -> tuple[int, str, str]:
    """(PR number, PR head, reviewer) of the merged pull request of commit SHA; Refused when there is no valid verdict.
    Two sources, the first that holds wins: the check run `Gate review` of the Gate review workflow (an app check run: only
    the workflow can make one, the model reviewer is `gate-review-workflow`), or the commit status `Gate review` set by hand
    (`record`) by a login of the allowlist. Limit: every agent shares the owner's token, so the allowlist cannot tell
    agents apart; independence rests on the reviewer name against the commit's authors (promote_verdict.independent)."""
    get = api_get or api
    number, head = merged_pull(sha, get)
    return number, head, review_of_head(number, head, get)


def merged_pull(sha: str, get: Callable[[str], object], *, official_main: bool = False) -> tuple[int, str]:
    pulls = get(f"repos/{REPO}/commits/{sha}/pulls")
    merged = [p for p in pulls if isinstance(p, dict) and p.get("merge_commit_sha") == sha and p.get("merged_at")] if isinstance(pulls, list) else []
    if official_main:
        merged = [p for p in merged if p.get("base", {}).get("ref") == "main"
                  and p["base"].get("repo", {}).get("full_name") == OFFICIAL_REPO]
        if len(merged) > 1:
            raise Refused(f"{sha[:12]} matches multiple merged pull requests on main")
    if not merged:
        raise Refused(f"{sha[:12]} was not merged from a pull request: no review verdict, no release")
    pull = merged[0]
    head = pull["head"]["sha"]
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise Refused("the merged pull request does not identify an exact head commit")
    number = int(pull["number"])
    return number, head


def review_of_head(number: int, head: str, get: Callable[[str], object]) -> str:
    runs = get(f"repos/{REPO}/commits/{head}/check-runs?per_page=100")
    mine = [r for r in (runs.get("check_runs", []) if isinstance(runs, dict) else [])
            if r.get("name") == CONTEXT and (r.get("app") or {}).get("slug") == "github-actions"]
    forged = ""
    if mine:
        latest_run = max(mine, key=lambda r: int(r.get("id", 0)))
        if latest_run.get("conclusion") == "success":
            # Any workflow of the PR's own files can name a job `Gate review`: only the base branch's gate-review.yml counts.
            suite = (latest_run.get("check_suite") or {}).get("id")
            found = get(f"repos/{REPO}/actions/runs?check_suite_id={suite}") if suite else {}
            runs_of = found.get("workflow_runs", []) if isinstance(found, dict) else []
            if any(w.get("path") == GATE_WORKFLOW and w.get("event") == "pull_request_target" and w.get("head_sha") == head
                   and w.get("conclusion") == "success" for w in runs_of):
                return WORKFLOW_REVIEWER
            forged = f" (a check run `{CONTEXT}` exists but does not come from {GATE_WORKFLOW} on pull_request_target for this head)"
    statuses = get(f"repos/{REPO}/commits/{head}/statuses?per_page=100")
    latest = next((s for s in statuses if s.get("context") == CONTEXT), None) if isinstance(statuses, list) else None  # newest first
    if latest is None or latest.get("state") != "success":
        raise Refused(f"PR #{number} head {head[:12]} has no `{CONTEXT}` success: the independent review is missing{forged}")
    login = (latest.get("creator") or {}).get("login", "")
    if login == BOT or login not in creators(get):
        raise Refused(f"the `{CONTEXT}` status of PR #{number} was set by {login or 'nobody'}, who is not in GATE_REVIEW_CREATORS")
    match = DESCRIPTION.fullmatch((latest.get("description") or "").strip())
    if not match:
        raise Refused(f"the `{CONTEXT}` of PR #{number} is not `APPROVE reviewer=NAME`: {(latest.get('description') or '')[:60]!r}")
    return match.group(1).strip()


def verify(repo: Path, sha: str, api_get: Callable[[str], object] | None = None, run: Run = sh, *, release: bool = False) -> tuple[int, str, str]:
    """Recheck the merged source. Legacy verdict receipts and third-party releases also require independent review."""
    get = api_get or api
    official_release = release and REPO == OFFICIAL_REPO
    number, head = merged_pull(sha, get, official_main=official_release)
    reviewed = get(f"repos/{REPO}/git/commits/{head}")
    tree = reviewed["tree"]["sha"] if isinstance(reviewed, dict) and isinstance(reviewed.get("tree"), dict) else ""
    merged = run("git", "rev-parse", f"{sha}^{{tree}}", cwd=repo).strip()
    if not tree or tree != merged:
        raise Refused(f"{sha[:12]} is not what was reviewed: its tree {merged[:12]} differs from the head {head[:12]} of PR #{number} ({tree[:12] or 'unknown'})")
    if official_release:
        return number, head, ""
    reviewer = review_of_head(number, head, get)
    independent(repo, sha, reviewer)
    return number, head, reviewer


def independent(repo: Path, sha: str, reviewer: str) -> None:
    try:
        pv.independent(repo, f"{sha}~1", sha, reviewer)  # a squash merge is one commit; its parent is the base
    except pv.Refused as exc:
        raise Refused(str(exc)) from None


def next_version(repo: Path, run: Run = sh) -> str:
    """The Commitizen bump against release tags, with a patch fallback that cannot reuse a tag."""
    tags = [t[1:] for t in run("git", "tag", "--list", "v*", cwd=repo).split() if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    if not tags:
        raise Refused("no release tag vX.Y.Z to bump from")
    latest = max(tuple(map(int, tag.split("."))) for tag in tags)
    try:
        # The workflow sets package versions only in the build checkout. Use the
        # released tags for this calculation without changing local package bumping.
        settings = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["commitizen"]
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "release.json"
            config.write_text(json.dumps({"commitizen": {**settings, "version_provider": "scm"}}), encoding="utf-8")
            got = run("uv", "run", "cz", "--config", str(config), "bump", "--get-next", "--yes", cwd=repo).strip().splitlines()
        if got and re.fullmatch(r"\d+\.\d+\.\d+", got[-1]) and tuple(map(int, got[-1].split("."))) > latest:
            return got[-1]
    except (OSError, KeyError, TypeError, ValueError, Refused):
        pass
    major, minor, patch = latest
    return f"{major}.{minor}.{patch + 1}"


PACKAGES = ("steuermaschine", "steuermaschine-heinzel")  # one version, from one commit, in this order


def pypi_files(name: str, version: str) -> list[dict[str, str]] | None:
    """The files of NAME VERSION on PyPI as {filename, sha256, url, kind}; None when PyPI has no such release (404).
    Any other answer refuses."""
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=30) as resp:
            data = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise Refused(f"PyPI answered {exc.code} for {name} {version}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise Refused(f"PyPI cannot be read: {exc}") from None
    return [{"filename": str(u.get("filename", "")), "sha256": str((u.get("digests") or {}).get("sha256", "")),
             "url": str(u.get("url", "")), "kind": str(u.get("packagetype", ""))} for u in data.get("urls", []) if isinstance(u, dict)]


def pypi_has(version: str, name: str = "steuermaschine") -> bool:
    """Is NAME VERSION on PyPI? Any answer but 200 or 404 refuses."""
    return pypi_files(name, version) is not None


class AlreadyReleased(Refused):
    """The merge is in a release already: the one refusal that is not a failure."""


def gate(repo: Path, sha: str, api_get: Callable[[str], object] | None = None, run: Run = sh) -> dict[str, str]:
    """Return the release identity for the exact merge after checking its source."""
    if run("git", "tag", "--list", "v*", "--contains", sha, cwd=repo).strip():
        raise AlreadyReleased(f"{sha[:12]} is already in a release")
    number, head, reviewer = verify(repo, sha, api_get, run, release=True)
    version = next_version(repo, run)
    return {"version": version, "reviewer": reviewer, "pr": str(number), "head": head}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def release_of(tag: str, get: Callable[[str], object]) -> dict[str, Any] | None:
    """The GitHub release named TAG, drafts included (the token must have push access to see drafts)."""
    found = get(f"repos/{REPO}/releases?per_page=100")
    return next((r for r in found if isinstance(r, dict) and r.get("tag_name") == tag), None) if isinstance(found, list) else None


def draft(version: str, sha: str, dist: Path, api_get: Callable[[str], object] | None = None, run: Run = sh,
          pypi: Callable[[str, str], list[dict[str, str]] | None] = pypi_files) -> str:
    """Build once, keep the files in a draft release before PyPI sees them: the draft is the resume point. A draft of
    this commit (an earlier run of the same merge) replaces DIST with its files, so PyPI and the GitHub release always
    carry the same bytes. A draft or a PyPI release of VERSION from another commit refuses: nothing is overwritten."""
    get = api_get or (lambda p: api(p, run))
    tag = f"v{version}"
    found = release_of(tag, get)
    if found is not None:
        target = str(found.get("target_commitish", ""))
        if not found.get("draft"):
            raise Refused(f"{tag} is published already (target {target[:12]}), but {sha[:12]} is in no release tag: the tag and the release disagree")
        if target != sha:
            raise Refused(f"{tag} is a draft of {target[:12]}, not of {sha[:12]}: finish that run first (re-run its failed jobs)")
        for old in dist.glob("*"):
            old.unlink()
        run("gh", "release", "download", tag, "--repo", REPO, "--dir", str(dist), "--clobber")
        return f"resume {tag}: {len(list(dist.glob('*')))} file(s) of the draft of {sha[:12]}"
    for name in PACKAGES:
        if pypi(name, version) is not None:
            raise Refused(f"{name} {version} is on PyPI but there is no release {tag}: nothing is overwritten (yank it or bump the version)")
    files = sorted(dist.glob("*"))
    names = {f.name for f in files}
    for name in PACKAGES:
        if not any(n.startswith(f"{name.replace('-', '_')}-{version}-") and n.endswith(".whl") for n in names):
            raise Refused(f"dist has no wheel of {name} {version}: {sorted(names)}")
    notes = "\n".join(f"{sha256(f)}  {f.name}" for f in files)
    run("gh", "release", "create", tag, *map(str, files), "--repo", REPO, "--draft", "--target", sha, "--title", tag,
        "--notes", f"sha256 of the files (the same as on PyPI):\n\n```\n{notes}\n```")
    return f"draft {tag} of {sha[:12]} with {len(files)} file(s)"


def asset_digests(tag: str, get: Callable[[str], object], run: Run = sh) -> dict[str, str]:
    """{filename: sha256} of the assets of the GitHub release TAG (GitHub's own `digest`; downloaded and hashed when absent)."""
    found = release_of(tag, get) or get(f"repos/{REPO}/releases/tags/{tag}")
    assets = found.get("assets", []) if isinstance(found, dict) else []
    out: dict[str, str] = {}
    for a in assets:
        name = a.get("name") if isinstance(a, dict) else None
        if not isinstance(name, str) or not ASSET_NAME.fullmatch(name) or name in out:
            raise Refused(f"{tag} has invalid or duplicate asset names")
        digest = str(a.get("digest") or "")
        if digest.startswith("sha256:"):
            value = digest.removeprefix("sha256:")
            if not ASSET_DIGEST.fullmatch(value):
                raise Refused(f"{tag} has an invalid sha256 for {name}")
            out[name] = value
        else:
            with tempfile.TemporaryDirectory() as tmp:
                run("gh", "release", "download", tag, "--repo", REPO, "--dir", tmp, "--pattern", name)
                out[name] = sha256(Path(tmp) / name)
    return out


def matching_wheels(version: str, get: Callable[[str], object], run: Run = sh,
                    pypi: Callable[[str, str], list[dict[str, str]] | None] = pypi_files) -> list[dict[str, str]]:
    """The PyPI wheels of both packages at VERSION, each with the sha256 of the same file on the GitHub release."""
    assets = asset_digests(f"v{version}", get, run)
    wheels: list[dict[str, str]] = []
    for name in PACKAGES:
        files = pypi(name, version)
        if not files:
            raise Refused(f"{name} {version} is not on PyPI")
        for f in files:
            if f["filename"] not in assets:
                raise Refused(f"{f['filename']} is on PyPI but not on the release v{version}")
            if assets[f["filename"]] != f["sha256"]:
                raise Refused(f"{f['filename']}: PyPI sha256 {f['sha256'][:12]} differs from the release asset's {assets[f['filename']][:12]}")
        wheel = [f for f in files if f["kind"] == "bdist_wheel"]
        if len(wheel) != 1:
            raise Refused(f"{name} {version} has {len(wheel)} wheels on PyPI, not one")
        prefix = f"{name.replace('-', '_')}-{version}-"
        if not wheel[0]["filename"].startswith(prefix) or not wheel[0]["filename"].endswith(".whl"):
            raise Refused(f"{name} {version} has a wheel with an unexpected name")
        wheels.append(wheel[0])
    return wheels


def record(pr: int, reviewer: str, run: Run = sh) -> str:
    pull = api(f"repos/{REPO}/pulls/{pr}", run)
    head = str(pull["head"]["sha"])  # type: ignore[index]
    run("gh", "api", f"repos/{REPO}/statuses/{head}", "-f", "state=success", "-f", f"context={CONTEXT}",
        "-f", f"description=APPROVE reviewer={reviewer}", "-f", "target_url=https://github.com/" + REPO + f"/pull/{pr}")
    return head


def loops(home: Path) -> list[str]:
    """Labels of the launchd agents that run the stable `sm` (a --loop daemon restarts onto the new release)."""
    found = []
    for plist in sorted((home / "Library" / "LaunchAgents").glob("*.plist")):
        try:
            if LOOPS.search(plist.read_text(encoding="utf-8", errors="replace")):
                found.append(plist.stem)
        except OSError:
            continue
    return found


SWITCH = r"""
set -u
export PYTHONDONTWRITEBYTECODE=1
. "$LIB"
trap clear_switch_pending EXIT
live=""; [ -x "$STABLE/current/venv/bin/steuermaschine" ] && live="$(cd "$STABLE/current" && pwd -P)"
releases=("$REL/venv/bin/steuermaschine" "$REL/user-config.toml" "${live:+$live/venv/bin/steuermaschine}" "${live:+$live/user-config.toml}")
moves="$(state_to_move "${releases[@]}")"
if [ -n "$moves" ]; then
  echo "follow: $ID moves state, so the switch waits for the commands that write: $(head -3 <<<"$moves" | paste -sd ';' -)" >&2
  # While it only waits it announces nothing, so everybody works on; the follower asks again every five minutes.
  wait_idle "$SM_SWITCH_WAIT" 5 >/dev/null || { echo "follow: an admission or release step still runs after ${SM_SWITCH_WAIT}s" >&2; exit 75; }
  wait_checks "$VERIFIER_PYTHON" "$(dirname "$WRITERS_LOCK")"
  wait_quiet "$VERIFIER_PYTHON" "$WRITERS_LOCK" "$SM_SWITCH_WAIT" || echo "follow: write commands followed each other for ${SM_SWITCH_WAIT}s; new ones wait now for up to ${SM_SWITCH_HOLD}s" >&2
  mark_switch_pending || echo "follow: (the switch-pending file could not be written)" >&2
fi
"$VERIFIER_PYTHON" -I "$STABLE/bin/verify_canary.py" "$REL" "$SEAL" || { echo "follow: canary environment changed before the switch" >&2; exit 1; }
if [ -n "$moves" ]; then
  moved="$(mktemp)" || exit 1
  migrate_state_to "${releases[@]}" > "$moved" 2>&1
  code=$?; cat "$moved" >&2
  # a write command (it holds the writers' lock shared) still runs after migrate-state's wait: a wait, not a failure
  if [ "$code" != 0 ]; then grep -q "a write command still runs" "$moved" && { rm -f "$moved"; exit 75; }; rm -f "$moved"; exit 1; fi
  rm -f "$moved"
fi
install_launcher "$STABLE" || exit 1
point_current "$STABLE" "$ID" || exit 1
link_sm "$STABLE" || exit 1
[ -n "$moves" ] || tidy_state "$REL/venv/bin/steuermaschine" "$REL/user-config.toml" >&2
exit 0
"""


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


def live_release(stable: Path) -> dict[str, str]:
    """What runs now: {kind: none|wheel|commit, name, version (wheel) or commit (commit)}."""
    current = stable / "current"
    if not current.is_symlink() and not current.exists():
        return {"kind": "none", "name": ""}
    name = Path(os.readlink(current)).name if current.is_symlink() else current.resolve().name
    meta = current / "release.json"
    if meta.is_file():
        data = json.loads(meta.read_text(encoding="utf-8"))
        return {"kind": "wheel", "name": name, "version": str(data["version"]), "commit": str(data.get("commit", ""))}
    return {"kind": "commit", "name": name}


def smoke(rel: Path, run: Run = sh) -> None:
    """The installed pair answers from its own directory, with the heinzel plugin loaded under the migrated config."""
    exe = str(rel / "venv" / "bin" / "steuermaschine")
    env = {**os.environ, "STEUERMASCHINE_USER_CONFIG": str(rel / "user-config.toml"), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("STEUERMASCHINE_PINNED", None)
    with tempfile.TemporaryDirectory() as empty:
        for args, want in ((["--help"], "Commands, in the order of a working day"), (["self", "config"], "plugin: heinzel (loaded)"),
                           (["self", "plugins"], "1. heinzel (base")):
            done = subprocess.run([exe, *args], capture_output=True, text=True, cwd=empty, env=env, check=False, timeout=300)
            if done.returncode != 0 or want not in done.stdout + done.stderr:
                raise Refused(f"smoke: sm {' '.join(args)} exited {done.returncode} without {want!r}: {(done.stdout + done.stderr).strip()[-200:]}")
    code = f"import sys, steuermaschine, steuermaschine_heinzel; sys.exit(any(not m.__file__.startswith({str(rel) + '/'!r}) for m in (steuermaschine, steuermaschine_heinzel)))"
    if subprocess.run([str(rel / "venv" / "bin" / "python"), "-B", "-c", code], check=False, timeout=120).returncode:
        raise Refused(f"smoke: the release in {rel} imports code from outside its own directory")


def download(url: str, path: Path) -> None:
    if not url.startswith("https://files.pythonhosted.org/"):
        raise Refused(f"{url[:80]} is not a PyPI file URL")
    urllib.request.urlretrieve(url, path)


def latest_tag(get: Callable[[str], object]) -> str:
    latest = get(f"repos/{REPO}/releases/latest")
    tag = latest.get("tag_name") if isinstance(latest, dict) else None
    if not isinstance(tag, str) or not RELEASE_TAG.fullmatch(tag):
        raise Refused("Latest does not name an exact vX.Y.Z release")
    return tag


def release_path(stable: Path, tag: str) -> Path:
    """A wheel release is a real directory immediately below this install's releases directory."""
    rel = stable.resolve() / "releases" / tag
    if rel.parent.is_symlink() or rel.is_symlink() or (rel.exists() and not rel.is_dir()):
        raise Refused(f"{tag}: the release path is not a directory of this install")
    return rel


def follower_commit(tag: str, clone: Path, run: Run) -> str:
    if not clone.exists():
        run("gh", "repo", "clone", REPO, str(clone))
    ref = f"refs/tags/{tag}"
    run("git", "fetch", "--quiet", f"https://github.com/{REPO}.git", f"+{ref}:{ref}", cwd=clone)
    commit = run("git", "rev-parse", f"refs/tags/{tag}^{{commit}}", cwd=clone).strip()
    if not RELEASE_COMMIT.fullmatch(commit):
        raise Refused(f"{tag}: the tag does not resolve to a full commit")
    return commit


def release_evidence(tag: str, commit: str, clone: Path, get: Callable[[str], object], run: Run,
                     pypi: Callable[[str, str], list[dict[str, str]] | None]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    number, head, reviewer = verify(clone, commit, get, run, release=True)
    version = tag.removeprefix("v")
    wheels = matching_wheels(version, get, run, pypi)
    meta: dict[str, Any] = {"tag": tag, "version": version, "commit": commit, "pr": number, "head": head,
                            "wheels": {w["filename"]: w["sha256"] for w in wheels}}
    if reviewer:
        meta["reviewer"] = reviewer
    return meta, wheels


def require_forward(stable: Path, clone: Path, live: dict[str, str], tag: str, commit: str) -> None:
    if live["kind"] == "wheel" and version_key(tag) <= version_key(live["version"]):
        raise Refused(f"{tag} is not newer than the live v{live['version']}: not going back")
    if live["kind"] == "commit":
        try:
            base = pv.promoted_base(stable, clone)
        except pv.Refused as exc:
            raise Refused(str(exc)) from None
        if subprocess.run(["git", "-C", str(clone), "merge-base", "--is-ancestor", base, commit], check=False).returncode != 0:
            raise Refused(f"{tag} ({commit[:12]}) does not descend from the live {base[:12]}: not going back or sideways")


def verify_installed_release(rel: Path, expected: dict[str, Any], run: Run) -> None:
    """Require the persisted identity, retained wheel bytes and local execution paths before reusing an install."""
    try:
        manifest = rel / "release.json"
        if not stat.S_ISREG(manifest.lstat().st_mode) or json.loads(manifest.read_text(encoding="utf-8")) != expected:
            raise Refused(f"{rel.name}: installed release manifest differs from verified release evidence")
        for directory in (rel / "wheels", rel / "venv", rel / "venv" / "bin"):
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise Refused(f"{rel.name}: {directory.name} is not a local release directory")
        for name, digest in expected["wheels"].items():
            wheel = rel / "wheels" / name
            if not stat.S_ISREG(wheel.lstat().st_mode) or sha256(wheel) != digest:
                raise Refused(f"{rel.name}: retained wheel {name} differs from the accepted asset")
        launcher = rel / "venv" / "bin" / "steuermaschine"
        if not stat.S_ISREG(launcher.lstat().st_mode) or not os.access(launcher, os.X_OK):
            raise Refused(f"{rel.name}: installed launcher is not a local executable")
        interpreter = (launcher.parent / "python").resolve(strict=True)
        if not interpreter.is_relative_to(launcher.parent):
            managed = Path(run("uv", "python", "dir").strip())
            if not managed.is_absolute() or not interpreter.is_relative_to(managed.resolve(strict=True)):
                raise Refused(f"{rel.name}: interpreter is outside the release and managed Python directory")
        if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
            raise Refused(f"{rel.name}: the release interpreter is not executable")
    except (OSError, ValueError) as exc:
        raise Refused(f"{rel.name}: installed release is incomplete or unreadable") from exc


def install_seal(rel: Path, expected: dict[str, Any]) -> str:
    try:
        seal = rel / "install.json"
        if not stat.S_ISREG(seal.lstat().st_mode):
            raise ValueError
        data = json.loads(seal.read_text(encoding="utf-8"))
        digest = environment_digest(rel)
        if data != {"release": expected, "environment": digest}:
            raise ValueError
    except (OSError, RuntimeError, ValueError) as exc:
        raise Refused(f"{rel.name}: installed environment differs from its verified installation seal") from exc
    return digest


def preserve_install(stable: Path, rel: Path) -> None:
    if any((stable / name).resolve() == rel for name in ("current", "previous", "canary")):
        raise Refused(f"{rel.name}: cannot rebuild an install referenced by a release pointer")
    saved = Path(tempfile.mkdtemp(dir=rel.parent, prefix=f".preserved-{rel.name}-"))
    rel.rename(saved / rel.name)  # this saved environment is never run from its new location


def write_release_record(path: Path, data: dict[str, Any]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}-", delete=False) as stream:
        stream.write(json.dumps(data) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def prepare_install(stable: Path, rel: Path, expected: dict[str, Any], run: Run) -> str | None:
    """Reuse sealed installs or claim a fresh final path before running any installation steps."""
    manifest, attempt = rel / "release.json", rel / "install-in-progress.json"
    if rel.exists():
        if manifest.exists() or manifest.is_symlink():
            verify_installed_release(rel, expected, run)
            seal = rel / "install.json"
            if seal.exists() or seal.is_symlink():
                return install_seal(rel, expected)
        else:
            try:
                if not stat.S_ISREG(attempt.lstat().st_mode) or json.loads(attempt.read_text(encoding="utf-8")) != expected:
                    raise ValueError
            except (OSError, ValueError) as exc:
                raise Refused(f"{rel.name}: incomplete directory has no matching follower installation record") from exc
        preserve_install(stable, rel)
    rel.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=rel.parent, prefix=".stage-install-") as tmp:
        stage = Path(tmp) / rel.name
        stage.mkdir()
        write_release_record(stage / attempt.name, expected)
        stage.rename(rel)  # the environment is built at its final path, so its launcher stays valid
    return None


def follow(stable: Path, clone: Path, home: Path, run: Run = sh, api_get: Callable[[str], object] | None = None,
           pypi: Callable[[str, str], list[dict[str, str]] | None] = pypi_files,
           fetch: Callable[[str, Path], None] | None = None, now: float | None = None) -> str:
    stable.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(stable / "follower.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Wait("a follower pass is already running") from exc
        return follow_once(stable, clone, home, run, api_get, pypi, fetch, now)


def follow_once(stable: Path, clone: Path, home: Path, run: Run, api_get: Callable[[str], object] | None,
                pypi: Callable[[str, str], list[dict[str, str]] | None], fetch: Callable[[str, Path], None] | None, now: float | None) -> str:
    """Install the Latest release (marked Latest only after its clean-container acceptance) as a user installs it: the
    PyPI wheels of steuermaschine and steuermaschine-heinzel at that version, each equal by sha256 to the GitHub
    release's asset, into STABLE/releases/vX beside the live one; smoke; make it the canary for one tick (canary_tick swaps
    `current` on a later run, watch_swap rolls a stalled swap back). Never back or sideways. Returns a one-line outcome;
    Refused when nothing is installed, Alarm when a canary is rejected or a swap is rolled back."""
    get = api_get or (lambda p: api(p, run))
    at = time.time() if now is None else now
    if (stable / "canary").is_symlink():
        return canary_tick(stable, clone, home, run, at, get, pypi)
    if (stable / "canary").exists():
        raise Refused("canary is not a release symlink")
    if watched := watch_swap(stable, clone, home, run, at):
        return watched
    tag = latest_tag(get)
    live = live_release(stable)
    if live["name"] == tag:
        return f"{tag} is live"
    if (stable / "rejected" / tag).is_file():
        return f"{tag} was rejected here ({(stable / 'rejected' / tag).read_text(encoding='utf-8').strip()}); waiting for a newer release"
    commit = follower_commit(tag, clone, run)
    require_forward(stable, clone, live, tag, commit)
    meta, wheels = release_evidence(tag, commit, clone, get, run, pypi)
    rel = release_path(stable, tag)
    seal = prepare_install(stable, rel, meta, run)
    if seal is None:
        run("git", "checkout", "--quiet", "--force", "--detach", commit, cwd=clone)  # install helpers from the verified release
        (rel / "wheels").mkdir()
        for w in wheels:
            target = rel / "wheels" / w["filename"]
            (fetch or download)(w["url"], target)
            if sha256(target) != w["sha256"]:
                raise Refused(f"{w['filename']} downloaded from PyPI does not have the sha256 PyPI and the release name")
        python = (clone / ".python-version").read_text(encoding="utf-8").strip()
        run("uv", "venv", "--quiet", "--managed-python", "--python", python, str(rel / "venv"))
        run("uv", "pip", "install", "--quiet", "--python", str(rel / "venv" / "bin" / "python"), *(str(rel / "wheels" / w["filename"]) for w in wheels))
        source = stable / "current" / "user-config.toml"
        if not source.is_file():
            source = home / ".config" / "steuermaschine" / "config.toml"
        run(str(rel / "venv" / "bin" / "python"), str(clone / "bin" / "migrate_config.py"), str(source),
            str(home / ".config" / "steuermaschine" / "migrate-values.toml"), str(rel / "user-config.toml"))
        smoke(rel, run)
        seal = environment_digest(rel)
        write_release_record(rel / "install.json", {"release": meta, "environment": seal})
        write_release_record(rel / "release.json", meta)
        (rel / "install-in-progress.json").unlink()
    verify_installed_release(rel, meta, run)
    start_canary(stable, rel, tag, meta, seal, at)
    return (f"{tag} ({commit[:12]}) is the canary: the follower's probe and {stable / 'bin' / 'sm-canary'} use it for one tick "
            f"({CANARY_SECONDS}s); builders stay on {live['name'] or 'the live release'}")


# ----------------------------------------------------------------------------- canary, swap, rollback
# A new release is installed beside the live one and is the canary for one tick: the follower probes it, and the
# coordinator runs it through STABLE/bin/sm-canary; every builder's `bin/sm` stays on `current` (it is not rewritten
# before the swap). A stable release's sm appends each of its exit 70 (a tool error) to STABLE/exits.log as
# `EPOCH RELEASE 70` (steuermaschine.app.record_tool_error). No exit 70 of the canary and a
# green probe for one tick: the symlink `current` swaps. It waits for no command: a running process tree keeps its release
# (STEUERMASCHINE_PINNED), and no release directory is ever deleted here. Two exceptions, where the swap waits and nobody
# else does: a release driver step holds the release runner's lock, and a release that moves state (state_to_move in
# bin/promote_lib.sh) waits for the commands that write. A Core release between its cut and LIVE-OK is no reason to wait:
# sm is internal and must be current on every Mac (owner rule 12-12).
# Within WATCH_SECONDS after a swap, STALL_COUNT exit 70 of the new release within STALL_SECONDS (the tool-stall alarm)
# set `current` back to `previous` by bin/rollback. A canary that fails or a release that is rolled back is rejected: STABLE/rejected/vX, and on GitHub a prerelease that is no longer Latest.
CANARY_SECONDS = int(os.environ.get("SM_CANARY_SECONDS", "300"))  # one follower tick (launchd: every 5 min)
STALL_COUNT, STALL_SECONDS, WATCH_SECONDS = 2, 600, 900


class Alarm(Refused):
    """The follower rejected a canary or rolled a release back: done, and loud (exit 1)."""


def now_stamp(at: float) -> str:
    return datetime.datetime.fromtimestamp(at, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def tool_errors(stable: Path, name: str, since: float) -> list[float]:
    """The times of the exit-70 lines of release NAME in STABLE/exits.log at or after SINCE."""
    try:
        lines = (stable / "exits.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 3 and parts[1] == name and parts[2] == "70" and parts[0].isdigit() and int(parts[0]) >= since:
            out.append(float(parts[0]))
    return sorted(out)


def stalled(times: list[float]) -> bool:
    """The tool-stall alarm: STALL_COUNT exit 70 within STALL_SECONDS."""
    return any(times[i + STALL_COUNT - 1] - times[i] <= STALL_SECONDS for i in range(len(times) - STALL_COUNT + 1))


HOLD_ALARM_SECONDS = 6 * 3600  # a swap held this long alarms every tick (the old Core window limit); it still never swaps
HELD = "swap-held.json"  # STABLE/swap-held.json: {tag, since} of the hold that keeps the canary from swapping
PS = ("ps", "-axo", "pid=,command=")
# The release driver and its tail, as `ps` lines: `sm release drive|resume|cut|run|admit|train|patch|ios|X.Y.Z`, `sm mini
# update`, the train's `sm daemon train --run`, the scripted release driver of the old tools. After the runner frees
# release.lock and vX.lock, the same driver process still updates the Mini and waits for the iOS/TestFlight step
# (release.py), holding no lock.
DRIVER = re.compile(r"(^|[\s/])(steuermaschine|sm|sm-dev)( --format[ =][a-z]+)? "
                    r"(release (drive|resume|cut|run|admit|train|patch|ios|[0-9]+\.[0-9]+\.[0-9]+)|mini update|daemon train --run)( |$)"
                    r"|(^|[\s/])hz-release( |$)")


def release_state(stable: Path) -> Path | str:
    """The Heinzel project's state directory, where the release runner keeps its locks, as the LIVE release names it
    (`current/venv/bin/steuermaschine --format json self config` -> home, as bin/promote reads it): the follower's own
    launchd environment may differ from the runner's. A str: why it cannot be told (the swap waits). Only an install
    whose `current` has no venv (no wheel release has run here) falls back to the default path. SM_RELEASE_STATE
    overrides it (tests, an operator)."""
    if os.environ.get("SM_RELEASE_STATE"):
        return Path(os.environ["SM_RELEASE_STATE"])
    live = stable / "current"
    exe = live / "venv" / "bin" / "steuermaschine"
    if not exe.exists():
        return Path.home() / ".local" / "state" / "steuermaschine" / "heinzel"
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("STEUERMASCHINE_PINNED", None)
    if (live / "user-config.toml").is_file():
        env["STEUERMASCHINE_USER_CONFIG"] = str(live / "user-config.toml")
    try:
        done = subprocess.run([str(exe), "--format", "json", "self", "config"], capture_output=True, text=True, env=env, check=False, timeout=120)
        home = json.loads(done.stdout).get("home") if done.returncode == 0 else None
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        home = None
    if not isinstance(home, str) or not home:
        return f"the live release does not name its state directory ({exe} --format json self config)"
    return Path(home)


def driver_processes() -> list[str] | None:
    """The running release driver and tail commands (all `ps` lines); None when the processes cannot be listed."""
    try:
        done = subprocess.run(PS, capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return [line.strip() for line in done.stdout.splitlines() if DRIVER.search(line)]


PROC_LOCKS = Path("/proc/locks")  # Linux: the kernel's table of file locks
UNREADABLE = "unreadable"


def flock_held(path: Path) -> bool | str:
    """True when another process holds an flock on PATH, False when none does, UNREADABLE when the probe cannot tell
    (the caller waits: it fails closed). Never takes the lock itself: a probe that took it, even for a moment, would make
    the runner's non-blocking acquire refuse a real release step. macOS answers F_GETLK for flock locks too; Linux lists
    them in /proc/locks."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return UNREADABLE
    try:
        return darwin_held(fd) if sys.platform == "darwin" else proc_held(os.fstat(fd).st_ino)
    except OSError:
        return UNREADABLE
    finally:
        os.close(fd)


def darwin_held(fd: int) -> bool:
    layout = "qqihh"  # struct flock of macOS: l_start, l_len, l_pid, l_type, l_whence
    got = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack(layout, 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET))
    return bool(struct.unpack(layout, got)[3] != fcntl.F_UNLCK)


def proc_held(inode: int) -> bool:
    """A line of /proc/locks: `1: FLOCK ADVISORY WRITE PID MAJ:MIN:INODE 0 EOF`. Only the inode is compared: a match on
    another device makes the swap wait one tick more, never swap early. On overlayfs /proc/locks names the inode of the
    underlying file, which can differ from st_ino and read as not held: the follower runs under launchd on macOS only."""
    with PROC_LOCKS.open(encoding="ascii", errors="replace") as table:
        return any(len(f := line.split()) > 5 and f[1] == "FLOCK" and f[5].rsplit(":", 1)[-1] == str(inode) for line in table)


def release_step(stable: Path) -> tuple[str, bool]:
    """Why the swap waits, and whether that is never a normal state (alarm on the first tick). It waits while a release
    driver step holds the release runner's lock (the global release.lock from the freeze to the tag, the tail lock
    release/vX.Y.Z.lock of one release's tail; steuermaschine_heinzel.native.release_lib.runner), while a release driver
    or its Mini/iOS tail runs without a lock (DRIVER), and whenever it cannot tell: a state directory the live release
    cannot name or that does not exist, a lock or lock directory it cannot read, processes it cannot list. ("", False)
    when nothing holds the swap. Quiet: nothing is written and switch-pending is not set."""
    state = release_state(stable)
    if isinstance(state, str):
        return state, True
    if not state.is_dir():
        return f"the release runner's state directory {state} does not exist (cannot tell whether a release step runs)", True
    tails = state / "release"
    try:
        found = sorted(p for p in tails.iterdir() if p.name.startswith("v") and p.name.endswith(".lock"))
    except FileNotFoundError:
        found = []
    except OSError as exc:
        return f"the release runner's lock directory {tails} cannot be read ({exc.strerror or exc})", True
    for lock in [state / "release.lock", *found]:
        if (held := flock_held(lock)) == UNREADABLE:
            return f"the release runner's lock {lock} cannot be read", True
        if held:
            return f"a release driver step holds {lock}", False
    drivers = driver_processes()
    if drivers is None:
        return "the running processes cannot be listed (cannot tell whether a release driver runs)", True
    if drivers:
        return f"a release driver or its Mini/iOS tail runs: {'; '.join(drivers[:3])}", False
    return "", False


def hold(stable: Path, tag: str, why: str, blind: bool, at: float) -> str:
    """The swap of TAG waits for WHY; STABLE/swap-held.json keeps since when. Fails closed but loud: Alarm (no swap) on
    the first tick when the follower cannot tell (BLIND), and on every tick once one hold lasted HOLD_ALARM_SECONDS."""
    path = stable / HELD
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
        since = float(meta["since"]) if meta.get("tag") == tag else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        since = None
    if since is None or not 0 <= since <= at:
        since = at
        path.write_text(json.dumps({"tag": tag, "since": int(at), "at": now_stamp(at)}) + "\n", encoding="utf-8")
    line = f"{tag} passed its canary tick; the swap waits: {why}"
    if blind:
        raise Alarm(f"{line}; the follower cannot tell whether a release step runs, so it does not swap (fix the cause)")
    if at - since >= HOLD_ALARM_SECONDS:
        raise Alarm(f"{line}; held for {int((at - since) // 3600)}h since {now_stamp(since)}: no swap (a hung release step?)")
    return line


def point(stable: Path, name: str, target: str | None) -> None:
    """STABLE/NAME -> TARGET, atomically (a new link renamed over the old); None removes it."""
    link = stable / name
    if target is None:
        if link.is_symlink():
            link.unlink()
        return
    tmp = stable / f".{name}.{os.getpid()}"
    if tmp.is_symlink():
        tmp.unlink()
    tmp.symlink_to(target)
    os.replace(tmp, link)


def lib_env(clone: Path, stable: Path, home: Path, **more: str) -> dict[str, str]:
    return {**os.environ, "LIB": str(clone / "bin" / "promote_lib.sh"), "STABLE": str(stable), "HOME": str(home), **more}


CANARY_LAUNCHER = r"""#!/bin/sh
# sm-canary: the coordinator's `sm` on the canary release of this install (release_ci.py follow), `bin/sm` when there is
# none. Builders run `bin/sm`, which never reads `canary`: they stay on `current` until the swap. An sm this one starts
# stays on the canary through STEUERMASCHINE_PINNED (bin/sm honours a pin to a release of this install).
root="$(cd "$(dirname "$0")/.." && pwd -P)" || exit 70
expected="$root/releases/@CANARY_TAG@"
rel="$(cd "$root/canary" 2>/dev/null && pwd -P)" || rel=""
[ "$rel" = "$expected" ] && [ ! -L "$rel/venv" ] && [ ! -L "$rel/venv/bin" ] &&
    [ -x "$rel/venv/bin/steuermaschine" ] && [ ! -L "$rel/venv/bin/steuermaschine" ] || exec "$root/bin/sm" "$@"
@VERIFIER_PYTHON@ -I "$root/bin/verify_canary.py" "$rel" "@CANARY_SEAL@" || exec "$root/bin/sm" "$@"
export PYTHONDONTWRITEBYTECODE=1
export STEUERMASCHINE_PINNED="$rel" STEUERMASCHINE_LIVE="$(cd "$root/current" 2>/dev/null && pwd -P)"
if [ -f "$rel/user-config.toml" ]; then export STEUERMASCHINE_USER_CONFIG="$rel/user-config.toml"; fi
export STEUERMASCHINE_RELEASE="$root/current"
exec "$rel/venv/bin/steuermaschine" "$@"
"""


def start_canary(stable: Path, rel: Path, tag: str, release: dict[str, Any], seal: str, at: float) -> None:
    """STABLE/canary -> releases/vX and STABLE/bin/sm-canary, the coordinator's way to it. `current` and `bin/sm` (every
    builder's launcher) are untouched: the new release's launcher is installed only by the swap."""
    if not RELEASE_TAG.fullmatch(tag) or rel.name != tag:
        raise Refused("canary requires an exact release directory and tag")
    (stable / "bin").mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=stable / "bin", prefix=".verify-canary-", delete=False) as verifier:
        verifier.write(CANARY_VERIFIER)
    os.replace(verifier.name, stable / "bin" / "verify_canary.py")
    tmp = stable / "bin" / f".sm-canary.{os.getpid()}"
    launcher = CANARY_LAUNCHER.replace("@CANARY_TAG@", tag).replace("@CANARY_SEAL@", seal).replace("@VERIFIER_PYTHON@", shlex.quote(sys.executable))
    tmp.write_text(launcher, encoding="utf-8")
    tmp.chmod(0o755)
    os.replace(tmp, stable / "bin" / "sm-canary")
    write_release_record(stable / "canary.json", {"tag": tag, "release": release, "environment": seal, "since": int(at), "at": now_stamp(at)})
    point(stable, "canary", f"releases/{rel.name}")


def reject(stable: Path, tag: str, reason: str, at: float, run: Run = sh) -> str:
    """vX is never installed again here; on GitHub it becomes a prerelease that is no longer Latest (users stop taking it).
    TAG names a file here and an argument of gh: anything but a release tag is refused."""
    if not RELEASE_TAG.fullmatch(tag):
        raise Refused("only a release tag vX.Y.Z can be rejected")
    (stable / "rejected").mkdir(exist_ok=True)
    (stable / "rejected" / tag).write_text(f"{now_stamp(at)} {reason}\n", encoding="utf-8")
    try:
        run("gh", "release", "edit", tag, "--repo", REPO, "--prerelease", "--latest=false")
        return f"{tag} is marked rejected on GitHub (prerelease, not Latest)"
    except Refused as exc:
        return f"{tag} could NOT be marked rejected on GitHub ({exc}); it is rejected here"


def restart_loops(home: Path, run: Run) -> int:
    uid = os.getuid()
    labels = loops(home)
    for label in labels:
        run("launchctl", "kickstart", f"gui/{uid}/{label}", check=False)  # no -k: a tick that runs is never killed mid-step
    return len(labels)


def canary_tick(stable: Path, clone: Path, home: Path, run: Run, at: float, get: Callable[[str], object] | None = None,
                pypi: Callable[[str, str], list[dict[str, str]] | None] = pypi_files) -> str:
    """The canary's verdict after its tick: drop it when it is no longer Latest or was rejected, reject it, keep it, hold
    the swap, or swap `current` to it for all. Latest is read again on every tick: a swap never promotes a demoted release."""
    get = get or (lambda p: api(p, run))
    try:
        record = stable / "canary.json"
        if not stat.S_ISREG(record.lstat().st_mode):
            raise ValueError
        meta = json.loads(record.read_text(encoding="utf-8"))
        tag, since = meta["tag"], meta["since"]
        if (not isinstance(tag, str) or not RELEASE_TAG.fullmatch(tag) or type(since) not in (int, float)
                or not 0 <= since <= at or not math.isfinite(since)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        point(stable, "canary", None)
        raise Refused("the canary has no readable canary.json: it is dropped; the next run installs Latest again") from None
    if (stable / "rejected" / tag).is_file():
        point(stable, "canary", None)
        (stable / "canary.json").unlink(missing_ok=True)
        return f"{tag} was rejected here: its canary is dropped, no swap"
    try:
        latest = latest_tag(get)
    except (Refused, KeyError, TypeError, ValueError, OSError) as exc:
        return f"{tag}: Latest cannot be read ({exc}); the swap waits"  # fails closed: no swap on a guess
    if latest != tag:
        point(stable, "canary", None)
        (stable / "canary.json").unlink(missing_ok=True)
        return f"{tag} is no longer Latest ({latest}): its canary is dropped, no swap"
    rel = release_path(stable, tag)
    if os.readlink(stable / "canary") != f"releases/{tag}" or not rel.is_dir():
        raise Refused(f"{tag}: canary does not point to its canonical release directory")
    commit = follower_commit(tag, clone, run)
    expected, _ = release_evidence(tag, commit, clone, get, run, pypi)
    verify_installed_release(rel, expected, run)
    if "release" not in meta or "environment" not in meta:
        point(stable, "canary", None)
        (stable / "canary.json").unlink()
        return f"{tag}: canary has no pinned release evidence; its tick will restart"
    if meta["release"] != expected:
        raise Refused(f"{tag}: canary release evidence changed since staging")
    if install_seal(rel, expected) != meta["environment"]:
        raise Refused(f"{tag}: canary installed environment changed since staging")
    live = live_release(stable)
    if live["name"] == tag and (stable / "current").resolve() == rel:
        point(stable, "canary", None)
        (stable / "canary.json").unlink(missing_ok=True)
        return f"{tag} is live"
    require_forward(stable, clone, live, tag, commit)
    errors = tool_errors(stable, rel.name, since)
    reason = f"{len(errors)} exit 70 of the canary" if errors else ""
    if not reason:
        try:
            smoke(rel, run)
        except Refused as exc:
            reason = str(exc)
    if reason:
        point(stable, "canary", None)
        (stable / "canary.json").unlink(missing_ok=True)
        marked = reject(stable, tag, f"canary: {reason}", at, run)
        raise Alarm(f"{tag} REJECTED by its canary tick: {reason}; builders never left {(stable / 'current').resolve().name}; {marked}")
    if at - since < CANARY_SECONDS:
        return f"{tag} is the canary for {int(CANARY_SECONDS - (at - since))}s more; no exit 70 so far"
    why, blind = release_step(stable)
    if why:
        return hold(stable, tag, why, blind, at)
    writers = release_state(stable)  # a path: `release_step` would have held the swap otherwise
    run("git", "checkout", "--quiet", "--force", "--detach", commit, cwd=clone)
    done = subprocess.run(["bash", "-c", SWITCH], check=False,
                          env=lib_env(clone, stable, home, REL=str(rel), ID=rel.name, VERIFIER_PYTHON=sys.executable, SEAL=meta["environment"],
                                      WRITERS_LOCK=str(Path(writers) / "writers.lock")))
    if done.returncode == 75:
        raise Wait(hold(stable, tag, "a write step still runs (the switch waited for it, for this release moves state); the next run swaps", False, at))
    if done.returncode != 0:
        raise Refused(f"the swap to {tag} failed with exit {done.returncode}; the lines above say why")
    point(stable, "canary", None)
    (stable / "canary.json").unlink(missing_ok=True)
    (stable / HELD).unlink(missing_ok=True)
    (stable / "swapped.json").write_text(json.dumps({"tag": tag, "release": rel.name, "since": int(at), "at": now_stamp(at)}) + "\n", encoding="utf-8")
    (rel / "live-at").write_text(now_stamp(at) + "\n", encoding="utf-8")  # the stage `Mini live` of the release's timings
    return f"{tag} passed its canary tick and is live for all from the PyPI wheels; restarted {restart_loops(home, run)} loop(s)"


def watch_swap(stable: Path, clone: Path, home: Path, run: Run, at: float) -> str:
    """After a swap: the tool-stall alarm of the new release sets `current` back to `previous` (bin/rollback). "" when
    there is nothing to watch or nothing went wrong."""
    try:
        meta = json.loads((stable / "swapped.json").read_text(encoding="utf-8"))
        tag, name, since = str(meta["tag"]), str(meta["release"]), float(meta["since"])
        if not RELEASE_TAG.fullmatch(tag) or name != tag:  # as canary.json: the swap writes nothing else
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if at - since > WATCH_SECONDS or (stable / "current").resolve().name != name:
        return ""
    errors = tool_errors(stable, name, since)
    if not stalled(errors):
        return ""
    done = subprocess.run(["bash", str(clone / "bin" / "rollback")], check=False, env={**os.environ, "SM_STABLE": str(stable), "HOME": str(home)})
    if done.returncode != 0:
        raise Alarm(f"tool-stall alarm on {tag} ({len(errors)} exit 70 since the swap), and the rollback failed with exit {done.returncode}")
    (stable / "swapped.json").unlink(missing_ok=True)
    marked = reject(stable, tag, f"tool-stall alarm: {len(errors)} exit 70 within {STALL_SECONDS}s after the swap", at, run)
    raise Alarm(f"{tag} ROLLED BACK to {(stable / 'current').resolve().name}: tool-stall alarm, {len(errors)} exit 70 after the swap; "
                f"restarted {restart_loops(home, run)} loop(s); {marked}")


SYNC_SECONDS = 300


def send_unsent(stable: Path) -> str:
    """Run `sm work sync --unsent` of the LIVE release, never the canary: the line for the log when it failed, else "". Exit 2
    is a release from before the option. Never raises."""
    live = (stable / "current").resolve()
    exe = live / "venv" / "bin" / "steuermaschine"
    if not exe.exists():
        return ""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "STEUERMASCHINE_PINNED": str(live), "STEUERMASCHINE_LIVE": str(live),
           "STEUERMASCHINE_RELEASE": str(stable / "current")}  # as STABLE/bin/sm sets them
    if (live / "user-config.toml").is_file():
        env["STEUERMASCHINE_USER_CONFIG"] = str(live / "user-config.toml")
    what = "the tracker's unsent writes may not be on GitHub"
    try:
        with tempfile.TemporaryFile() as said:  # a file, not a pipe: a grandchild that lives on holds nothing up
            child = subprocess.Popen([str(exe), "work", "sync", "--unsent"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=said, env=env, cwd=Path.home(), start_new_session=True)
            try:
                code = child.wait(timeout=SYNC_SECONDS)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)  # the group of the child started here, bd and dolt included
                child.wait()
                return f"{what}: sm work sync --unsent did not end within {SYNC_SECONDS}s"
            said.seek(0)
            lines = [line.strip() for line in said.read().decode(errors="replace").splitlines() if line.strip()]
    except OSError as exc:
        return f"{what}: {exe} did not run ({exc.strerror or exc})"
    if code in (0, 2):
        return ""
    return f"{what} (exit {code}): {re.sub(r'[^ <>()]+@[^ <>()]+', '<address>', ' | '.join(lines))[:300]}"


def outputs(lines: list[str]) -> None:
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="release_ci.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="verb", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("pr", type=int)
    rec.add_argument("--reviewer", required=True)
    gt = sub.add_parser("gate")
    gt.add_argument("--sha", required=True)
    dr = sub.add_parser("draft")
    dr.add_argument("--version", required=True)
    dr.add_argument("--sha", required=True)
    dr.add_argument("--dist", default="dist")
    mt = sub.add_parser("match")
    mt.add_argument("--version", required=True)
    sub.add_parser("follow")
    args = parser.parse_args(argv)
    try:
        if args.verb == "record":
            print(f"release_ci: `{CONTEXT}` success on {record(args.pr, args.reviewer)[:12]} (PR #{args.pr}, reviewer {args.reviewer})")
        elif args.verb == "gate":
            out = gate(Path.cwd(), args.sha)
            lines = ["release=true", *(f"{k}={v}" for k, v in out.items())]
            outputs(lines)
            print("release_ci: releasing " + " ".join(lines[1:]))
        elif args.verb == "draft":
            print("release_ci: " + draft(args.version, args.sha, Path(args.dist)))
        elif args.verb == "match":
            wheels = matching_wheels(args.version, lambda p: api(p))
            print(f"release_ci: PyPI and the release v{args.version} carry the same files: " + ", ".join(w["filename"] for w in wheels))
        else:
            stable = Path(os.environ.get("SM_STABLE", Path.home() / "Code" / "steuermaschine-stable"))
            try:
                print("release_ci: " + follow(stable, Path(os.environ.get("SM_FOLLOW_CLONE", Path.home() / "Code" / "steuermaschine-follow")), Path.home()), flush=True)
            finally:  # whatever the pass said
                if line := send_unsent(stable):
                    print(f"release_ci: {line}", file=sys.stderr)
    except Wait as exc:
        print(f"release_ci: WAIT: {exc}", file=sys.stderr)
        return 75
    except Alarm as exc:
        print(f"release_ci: ALARM: {exc}", file=sys.stderr)
        return 1
    except AlreadyReleased as exc:
        outputs(["release=false"])
        print(f"release_ci: nothing to release: {exc}", file=sys.stderr)
        return 0  # the one refusal that is no failure: a later run released this merge with its successor
    except Refused as exc:
        if args.verb == "gate":
            outputs(["release=false"])
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error title=Not released::{exc}")
        print(f"release_ci: NOT {'released' if args.verb in ('gate', 'draft', 'match') else 'promoted'}: {exc}", file=sys.stderr)
        return 1  # a refusal is red: a gate never fails quietly
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
