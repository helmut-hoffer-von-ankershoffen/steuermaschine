"""`sm release resume X.Y.Z --replace-tag --reason R`: replace an unpublished Core tag whose publication failed.

The owner's standing authorization of 28 November 2026 (hz-release, "Failed publication with an existing tag") covers
exactly this, in this order; every step is checked first, so the same command continues where it stopped:

1. record    the original producer is terminal and no other release writer is active; no release surface has the
             version (GitHub release or draft, PyPI, the Standard app, an acceptance marker or tail, an iOS build; a
             build that the step started at this tag uploaded and never confirmed is none: it is recorded under
             `original.ios_unconfirmed` and its receipt marked NOT-CLEAN, superseded, never deleted);
             the annotated tag object, its peeled commit, the failed run, the original PR and the reason are written
             to the receipt under `tag_replacement` and never changed afterwards.
2. candidate the merge freeze, the main gate (the train path with --candidate-gate), a notes-only release commit on
             current main (only CHANGELOG.md changes, the version stays), its release PR, and its first-attempt CI.
             A failed first attempt closes that PR, deletes its branch at its exact head, lifts the freeze and stops:
             after a fix on main the same command cuts a fresh candidate (never on a main it already failed on).
3. merge     right before the protected squash merge: the old tag object is still the recorded one (compare and
             swap), every surface is still absent, main is the candidate's base and the candidate's proof is the same
             run, attempt 1, head and tree. Then the merge commit must be that base plus exactly the tested tree.
4. replace   Core's Release tag run on that merge replaces the tag (scripts/release_retag.py). Verified: the new tag
             object peels to the merge, its annotation and the `release-retag` record name the recorded old object,
             commit and failed run, and the publisher run is the push run of that merge on protected main.
             The release checkout's own tag is then force-fetched to the verified new object before anything reads it
             (0.9.83: the iOS step archived the old local tag).
5. tail      the receipt pins the new release PR and candidate, the original identities stay under
             `tag_replacement.original`, and the normal tail continues: publish, PyPI, compose, acceptance.

A version that any surface already contains is refused: it keeps its tag, and the fix ships as a new version.

The untagged case (21 Dec 2026: v0.9.99rc19, Release tag run 50840431791 ended startup_failure on the merge 26317ba1, no tag):
the recorded release PR merged and its merge has exactly one Release tag run, ended startup_failure, failure or timed_out,
and no tag exists. Step 1 records the merge (as `commit`), that run and its conclusion, with `untagged: true` and no tag
object; step 3 compares and swaps on "the tag is still absent"; step 4 accepts Core's plain create (no `release-retag`
record), still bound to an annotated tag that peels to the new merge, made by the push run of protected main.
"""

from __future__ import annotations

import io
import json
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from steuermaschine.engine import Refuse

from ... import state as statedir
from ..queue_lib import core_policy, release_candidate
from . import ios, recovery_pr, recovery_preflight, rejection, versions

FIELD = "tag_replacement"
TAG_WORKFLOW = "release-tag.yml"
RETAG_ARTIFACT = "release-retag"
SHA = re.compile(r"[0-9a-f]{40}")
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
TERMINAL_UNSUCCESSFUL = set(recovery_preflight.TERMINAL_UNSUCCESSFUL)
NEW_VERSION = "it is never replaced: keep its tag and ship the fix as a new version (sm release resume patch)"


def run(r: Any, version: str, reason: str, timeout: float, candidate_gate: bool, snapshot_acceptance: bool) -> int:
    """The whole route; `r` is the release runner module (its receipt, lock and step helpers)."""
    reason = (reason or "").strip()
    if not r.EXACT_VERSION.fullmatch(version or "") or len(reason) < 10:
        raise r.Stop("replace-tag refused: it needs an exact version X.Y.Z and --reason with at least 10 characters")
    r.refuse_tag_on_main(version, "--replace-tag")
    sole_writer(r, version)
    data = r.state()
    if data.get("version") != version or data.get("finished"):
        raise r.Stop(f"replace-tag refused: the release receipt is for {data.get('version') or 'no release'}"
                     f"{' (finished)' if data.get('finished') else ''}, not the unfinished {version}")
    if not data.get(FIELD):
        record_original(r, version, reason, data)
    record = current(r)
    original = record["original"]
    if original.get("untagged"):
        r.hzlib.say(f"release v{version}: tagging anew; the release merge {original['commit'][:12]} stayed untagged (Release tag run "
                  f"{original['failed_run']} ended {original.get('conclusion')})")
    else:
        r.hzlib.say(f"release v{version}: replacing the unpublished tag object {original['tag_object'][:12]} (commit "
                  f"{original['commit'][:12]}, failed run {original['failed_run']})")
    if record.get("replaced"):
        r.hzlib.say("ok   tag replaced (already)")
    else:
        if not record.get("merge"):
            merge_corrected(r, version, timeout, candidate_gate)
        verify_replaced(r, version, timeout)
    sync_local_tag(r, version)
    lift_own_freeze(r)
    return int(r.release_core(version, "", timeout, snapshot_acceptance, candidate_gate=candidate_gate))


# ----------------------------------------------------------------------------- receipt
def current(r: Any) -> dict[str, Any]:
    record = r.state().get(FIELD)
    if not isinstance(record, dict) or not isinstance(record.get("original"), dict):
        raise r.Stop("replace-tag: the receipt has no recorded original tag; preserving it for review")
    return record


def save(r: Any, **fields: Any) -> dict[str, Any]:
    record = current(r) | fields
    r.remember(**{FIELD: record})
    return record


def sole_writer(r: Any, version: str) -> None:
    """No other release command and no other unfinished release: the global lock is held for the whole call."""
    if r.GLOBAL_LOCK is None:
        r.acquire_global_lock()
    other = r.read_json_object(r.global_receipt())
    if other and other.get("version") not in (None, version) and not other.get("finished"):
        raise r.Stop(f"replace-tag refused: release {other.get('version')} is unfinished (another release writer); "
                     "finish or withdraw it first")


def preflight(version: str, original: dict[str, Any]) -> None:
    """The read-only recovery observation of the recorded original: tagged, or the untagged merge."""
    if original.get("untagged"):
        recovery_preflight.verify_untagged(version, original["commit"], original["failed_run"])
    else:
        recovery_preflight.verify(version, original["tag_object"], original["commit"], original["failed_run"])


def refuse(r: Any, exc: Exception) -> Exception:
    detail = exc.message if isinstance(exc, Refuse) else str(exc)
    stop: Exception = r.Stop(f"replace-tag refused: {detail}")
    return stop


# ----------------------------------------------------------------------------- 1 record
def read_tag(r: Any, tag: str, route: str = "replace-tag") -> tuple[str, str, str]:
    """(object, its type, peeled commit) of the remote tag ref; ("", "", "") when there is no tag."""
    if not r.has_tag(r.CORE, tag):
        return "", "", ""
    ref = r.hzlib.ghj("api", f"repos/{r.CORE}/git/ref/tags/{tag}", default=None)
    target = ref.get("object") if isinstance(ref, dict) else None
    if not isinstance(target, dict) or not SHA.fullmatch(str(target.get("sha"))):
        raise r.Stop(f"{route}: cannot read the tag ref {tag}")
    kind, obj = str(target.get("type")), str(target["sha"])
    if kind != "tag":
        return obj, kind, obj
    annotated = r.hzlib.ghj("api", f"repos/{r.CORE}/git/tags/{obj}", default=None)
    peeled = annotated.get("object") if isinstance(annotated, dict) else None
    if not isinstance(peeled, dict) or peeled.get("type") != "commit" or not SHA.fullmatch(str(peeled.get("sha"))):
        raise r.Stop(f"{route}: the tag object {obj[:12]} does not peel to a commit")
    return obj, kind, str(peeled["sha"])


def published_on(r: Any, version: str, data: dict[str, Any], commit: str = "") -> list[str]:
    """Every release surface that already has the version; fails closed on an unreadable one. An iOS build that a step
    started at the tag COMMIT uploaded and never confirmed (the publish never came) is none: see `ios.unconfirmed_build`."""
    tag, found = f"v{version}", []
    releases = r.hzlib.ghj("api", f"repos/{r.CORE}/releases?per_page=100", default=None)
    if not isinstance(releases, list):
        raise r.Stop("replace-tag: cannot read the Core releases")
    for row in releases:
        if isinstance(row, dict) and row.get("tag_name") == tag:
            found.append("the GitHub release" + (" (draft)" if row.get("draft") else ""))
    try:
        r.verify_drop_unpublished_on_pypi(version)
    except r.Stop as exc:
        if "is on PyPI" not in str(exc):
            raise r.Stop(f"replace-tag: cannot prove heinzel {version} is absent from PyPI") from None
        found.append("PyPI")
    for name, path in (("the Standard app release", f"releases/tags/app-{tag}"), ("the Standard app tag", f"git/ref/tags/app-{tag}")):
        code, out = r.hzlib.gh("api", f"repos/{r.PLUGINS}/{path}")
        if code == 0:
            found.append(name)
        elif "Not Found" not in out and '"404"' not in out:
            raise r.Stop(f"replace-tag: cannot read {name} of {tag}")
    if r.hosted_marker(tag) is not None or any(data.get(key) is not None for key in ("acceptance_run", "accepted", "acceptance_identity")):
        found.append("an acceptance marker")
    if r.hosted_tail_run(version) is not None:
        found.append("a hosted release tail run")
    root = statedir.root()
    if (ios.read_receipt(root, version) is not None or ios.submission_path(root, version).exists()) and not (
            commit and ios.unconfirmed_build(root, version, commit)):
        found.append("an iOS build")
    return found


def failed_producer(r: Any, commit: str) -> dict[str, Any]:
    """The one terminal failed Release tag run of the tagged commit; anything running or ambiguous refuses."""
    try:
        rows = rejection.paginated(f"repos/{r.CORE}/actions/workflows/{TAG_WORKFLOW}/runs?head_sha={commit}", "workflow_runs")
    except (rejection.InvalidRejection, KeyError, TypeError, ValueError) as exc:
        raise r.Stop("replace-tag: the release runs of the tagged commit are unreadable") from exc
    if any(row.get("status") in ACTIVE for row in rows):
        raise r.Stop(f"replace-tag refused: a release run of {commit[:12]} is still running; the original producer must be terminal")
    failed = [row for row in rows if row.get("conclusion") == "failure"]
    if len(failed) != 1 or type(failed[0].get("id")) is not int:
        raise r.Stop(f"replace-tag refused: {len(failed)} failed release runs of {commit[:12]}, not exactly one")
    return dict(failed[0])


def untagged_producer(r: Any, merge: str) -> dict[str, Any]:
    """The one Release tag run of the release merge, ended without success; anything running or ambiguous refuses."""
    try:
        rows = rejection.paginated(f"repos/{r.CORE}/actions/workflows/{TAG_WORKFLOW}/runs?head_sha={merge}", "workflow_runs")
    except (rejection.InvalidRejection, KeyError, TypeError, ValueError) as exc:
        raise r.Stop("replace-tag: the Release tag runs of the release merge are unreadable") from exc
    if any(row.get("status") in ACTIVE for row in rows):
        raise r.Stop(f"replace-tag refused: a Release tag run of the merge {merge[:12]} is still running; it may still tag")
    if len(rows) != 1 or type(rows[0].get("id")) is not int:
        raise r.Stop(f"replace-tag refused: {len(rows)} Release tag runs of the merge {merge[:12]}, not exactly one")
    if rows[0].get("status") != "completed" or rows[0].get("conclusion") not in TERMINAL_UNSUCCESSFUL:
        raise r.Stop(f"replace-tag refused: the Release tag run {rows[0]['id']} of the merge {merge[:12]} ended "
                     f"{rows[0].get('conclusion')}, not {', '.join(sorted(TERMINAL_UNSUCCESSFUL))}")
    return dict(rows[0])


def untagged_original(r: Any, version: str, data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """No tag: only a merged recorded release PR whose one Release tag run ended without success qualifies."""
    tag, number = f"v{version}", r.recorded_release_pr(data)
    untagged = f"replace-tag refused: {tag} does not exist; an untagged candidate is recut (--recut) or withdrawn (--withdraw)"
    if number is None:
        raise r.Stop(untagged)
    pr = pr_state(r, str(number))
    merge = str((pr.get("mergeCommit") or {}).get("oid") or "")
    if pr.get("state") != "MERGED" or not SHA.fullmatch(merge):
        raise r.Stop(f"{untagged}; its release PR #{number} is not merged")
    if pr.get("headRefOid") != (data.get("release_pr_opened") or {}).get("head"):
        raise r.Stop(f"replace-tag refused: release PR #{number} merged another head than the recorded one")
    if surfaces := published_on(r, version, data, merge):
        raise r.Stop(f"replace-tag refused: {tag} is already on {', '.join(surfaces)}; {NEW_VERSION}")
    failed = untagged_producer(r, merge)
    try:
        recovery_preflight.verify_untagged(version, merge, int(failed["id"]))
    except Refuse as exc:
        raise refuse(r, exc) from None
    return {"tag": tag, "tag_object": "", "untagged": True, "commit": merge, "merge": merge, "failed_run": int(failed["id"]),
            "failed_run_url": str(failed.get("html_url") or ""), "conclusion": str(failed.get("conclusion")), "pr": number}, merge


def tagged_original(r: Any, version: str, data: dict[str, Any], obj: str, kind: str, commit: str) -> dict[str, Any]:
    tag = f"v{version}"
    if versions.is_rc(version):  # its tag is never replaced: the run that made it publishes it again
        raise r.Stop(f"replace-tag refused: {tag} is a tagged release candidate; publish the same tag again: "
                     f"sm release resume {version} --republish --reason REASON")
    if kind != "tag":
        raise r.Stop(f"replace-tag refused: {tag} is a lightweight tag; only an annotated release tag is replaced")
    if surfaces := published_on(r, version, data, commit):
        raise r.Stop(f"replace-tag refused: {tag} is already on {', '.join(surfaces)}; {NEW_VERSION}")
    number = r.recorded_release_pr(data)
    if number is None:
        raise r.Stop("replace-tag refused: the receipt pins no original release PR (release_pr_opened)")
    failed = failed_producer(r, commit)
    try:
        recovery_preflight.verify(version, obj, commit, int(failed["id"]))
    except Refuse as exc:
        raise refuse(r, exc) from None
    return {"tag": tag, "tag_object": obj, "commit": commit, "failed_run": int(failed["id"]),
            "failed_run_url": str(failed.get("html_url") or ""), "pr": number}


def record_original(r: Any, version: str, reason: str, data: dict[str, Any]) -> dict[str, Any]:
    tag = f"v{version}"
    obj, kind, commit = read_tag(r, tag)
    if obj:
        original = tagged_original(r, version, data, obj, kind, commit)
    else:
        original, commit = untagged_original(r, version, data)
    original |= {"release_pr_opened": data.get("release_pr_opened"), "candidate_ci": data.get("candidate_ci")}
    root = statedir.root()
    if unconfirmed := ios.unconfirmed_build(root, version, commit):
        original["ios_unconfirmed"] = unconfirmed  # the build of the old tag that never saw its release published
    record = {"schema": 1, "reason": reason, "recorded_at": r.now_iso(), "original": original}
    if unconfirmed:  # marked before the record: a rerun after a failed marking finds the receipt unmarked and marks it then
        what = f"build {unconfirmed['build']}" if unconfirmed["build"] else "the step (it stopped before any upload; no build exists)"
        ios.mark_superseded(root, version, f"superseded by --replace-tag of {tag}: {what} of the old tag commit {commit[:12]} was never confirmed"
                                           + (f" ({ios.UNPUBLISHED})" if unconfirmed["build"] else ""))
        r.hzlib.say(f"ok   iOS receipt of the old tag marked NOT-CLEAN, superseded ({what}); its receipt and any submission kept")
    r.remember(**{FIELD: record})
    if obj:
        r.hzlib.say(f"ok   recorded the original tag object {obj}, commit {commit}, failed run {original['failed_run']} and the reason")
    else:
        r.hzlib.say(f"ok   recorded the untagged release merge {commit}, Release tag run {original['failed_run']} "
                  f"({original['conclusion']}) and the reason")
    return record


# ----------------------------------------------------------------------------- 2 candidate
def merge_corrected(r: Any, version: str, timeout: float, candidate_gate: bool) -> None:
    take_freeze(r)
    r.disarm_core_auto_merge()
    record = current(r)
    if record.get("merged_pr") is None:
        candidate = record.get("candidate")
        if not candidate or not candidate.get("head"):
            gate_main(r, timeout, candidate_gate)
            candidate = prepare(r, version)
        if not candidate.get("pr"):
            candidate = open_pr(r, version)
        evidence = await_candidate(r, version, timeout)
        merge(r, version, evidence)
    bind_merge(r, version)


def take_freeze(r: Any) -> None:
    freeze = r.paths()[0]
    if freeze.exists():
        r.hzlib.say("ok   freeze (already)")
        return
    save(r, froze=True)  # first the intent: a stop between the two leaves nothing that is not lifted later
    freeze.touch()
    r.hzlib.say("ok   freeze (merges held for the replacement candidate)")


def lift_own_freeze(r: Any) -> None:
    record = r.state().get(FIELD) or {}
    if record.get("froze"):
        r.paths()[0].unlink(missing_ok=True)
        save(r, froze=False, freeze_lifted_at=r.now_iso())
        r.hzlib.say("ok   merge freeze of the replacement lifted")


def gate_main(r: Any, timeout: float, candidate_gate: bool) -> None:
    """The main gate judged afresh for the replacement (the version's memo of the original cut is never reused)."""
    if not candidate_gate:
        r.step("main tip green", r.main_tip_green, None, timeout)
        return
    tip = r.hzlib.gh("api", f"repos/{r.CORE}/commits/main", "--jq", ".sha")[1].strip()
    gate = r.hzlib.main_release_gate(tip)
    if gate.get("verdict") != "ok":
        raise r.Stop(f"main gate (train path) refused: {gate.get('why')}")
    r.hzlib.say(f"ok   main gate (train path, candidate is the gate): {gate.get('why')}")


def git(r: Any, work: str, *args: str) -> str:
    done = r.git_run(work, *args)
    if done.returncode:
        raise r.Stop(f"replace-tag: git {args[0]} failed in the release checkout: {(done.stderr or '').strip()[-200:]}")
    return str(done.stdout).strip()


def clear_local_branch(r: Any, work: str, version: str) -> None:
    """The release checkout may still hold release/vX: the original PR's merged head, or a replacement commit a stop
    left before its push. Each is deleted at its exact head; anything else is preserved and refuses."""
    record, branch = current(r), f"release/v{version}"
    sha = r.git_ref(work, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    if not sha:
        return
    original = (record["original"].get("release_pr_opened") or {}).get("head")
    parents = r.git_ref(work, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    if sha != original and not (record.get("preparing") and parents == [record["preparing"]]):
        raise r.Stop(f"replace-tag refused: the local {branch} is at {sha[:12]}, neither the original release head nor an "
                     "unpushed replacement commit; it is preserved for review")
    if r.git_ref(work, "rev-parse", "--abbrev-ref", "HEAD") == branch:
        if r.git_ref(work, "status", "--porcelain") == "M CHANGELOG.md" and sha != original:
            git(r, work, "checkout", "--", "CHANGELOG.md")  # the notes this command was writing when it stopped
        git(r, work, "switch", "-q", "main")
    git(r, work, "update-ref", "-d", f"refs/heads/{branch}", sha)
    r.hzlib.say(f"  the local {branch} was deleted at {sha[:12]}")


def prepare(r: Any, version: str) -> dict[str, Any]:
    """The notes-only release commit on current main: the version stays, CHANGELOG.md gains the commits since."""
    record, work = current(r), r.wire.release_dir()
    tag, branch, original = f"v{version}", f"release/v{version}", current(r)["original"]
    clear_local_branch(r, work, version)
    if r.git_ref(work, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"):
        raise r.Stop(f"replace-tag refused: the remote {branch} exists; it is preserved for review")
    if r.git_ref(work, "status", "--porcelain"):
        raise r.Stop("replace-tag refused: the release checkout is dirty")
    git(r, work, "switch", "-q", "main")
    git(r, work, "pull", "--ff-only", "-q")
    base = git(r, work, "rev-parse", "HEAD")
    tip = r.hzlib.gh("api", f"repos/{r.CORE}/commits/main", "--jq", ".sha")[1].strip()
    if base != tip or base == original["commit"] or r.git_run(work, "merge-base", "--is-ancestor", original["commit"], base).returncode:
        raise r.Stop(f"replace-tag refused: main {base[:12]} is not protected main ({tip[:12]}) or does not follow the tagged {original['commit'][:12]}")
    if base in {failed.get("base") for failed in record.get("failed_candidates", [])}:
        lift_own_freeze(r)  # the fix has to merge first
        raise r.Stop(f"replace-tag: main is still {base[:12]}, where a replacement candidate failed; fix forward on main first."
                     + held_freeze(r))
    save(r, preparing=base)
    git(r, work, "switch", "-q", "-c", branch)
    write_notes(r, work, version)
    git(r, work, "add", "CHANGELOG.md")
    git(r, work, "commit", "-q", "-m", f"chore(release): {tag}")
    head = git(r, work, "rev-parse", "HEAD")
    try:
        recovery_pr.local(work, version, original["commit"], base, head)
    except Refuse as exc:
        raise refuse(r, exc) from None
    if absent := r.release_notes_audit.audit(work, "origin/main"):
        raise r.Stop("replace-tag: the release notes drop combine members " + ", ".join("#" + n for n in absent) + "; nothing pushed")
    candidate = {"base": base, "head": head, "prepared_at": r.now_iso()}
    save(r, candidate=candidate, preparing=None)
    r.hzlib.say(f"ok   replacement release commit {head[:12]} on main {base[:12]} (CHANGELOG.md only)")
    return dict(candidate)


def notes_inputs(r: Any, text: str, version: str) -> tuple[str, str]:
    """(the changelog without the version's section, that section's introduction)."""
    headings = list(re.finditer(r"(?m)^## \[([^\]]+)\]", text))
    if len(headings) < 2 or headings[0].group(1) != version:
        raise r.Stop(f"replace-tag: CHANGELOG.md does not begin with the {version} section followed by an older one")
    body = text[headings[0].start():headings[1].start()].split("\n", 1)[1]
    intro = re.split(r"(?m)^#{2,3} ", body, maxsplit=1)[0].strip()
    if not intro:
        raise r.Stop(f"replace-tag: the {version} section has no introduction to keep")
    return text[:headings[0].start()] + text[headings[1].start():], intro


def write_notes(r: Any, work: str, version: str) -> None:
    """Core's own changelog tools, as scripts/release.sh runs them, with the unpublished tag ignored."""
    tag = f"v{version}"
    previous, intro = notes_inputs(r, (Path(work) / "CHANGELOG.md").read_text(encoding="utf-8"), version)
    uv = ["uv", "run", "--frozen", "--no-sync", "--no-build"]
    with tempfile.TemporaryDirectory(prefix="sm-replace-tag-") as directory:
        kept = Path(directory) / "previous.md"
        kept.write_text(previous, encoding="utf-8")
        for argv in ([*uv, "git-cliff", "--offline", "--tag", tag, "--ignore-tags", f"^{re.escape(tag)}$", "--output", "CHANGELOG.md"],
                     [*uv, "python", "scripts/changelog_intros.py", str(kept), "CHANGELOG.md", "--version", version, "--intro", intro],
                     [*uv, "python", "scripts/changelog_combines.py", "CHANGELOG.md", "--version", version]):
            done = r.wire.run(argv, cwd=work, env=r.child_environment(), capture_output=True, text=True, check=False)
            if done.returncode:
                raise r.Stop(f"replace-tag: {argv[5]} failed; the release checkout is preserved: {(done.stderr or '').strip()[-200:]}")


def guard_open(r: Any, version: str, pushed: bool) -> None:
    record = current(r)
    original, candidate = record["original"], record["candidate"]
    try:
        recovery_pr.local(r.wire.release_dir(), version, original["commit"], candidate["base"], candidate["head"])
        preflight(version, original)
        recovery_pr.remote(version, original["commit"], original["pr"], candidate["base"], candidate["head"], pushed)
    except Refuse as exc:
        raise refuse(r, exc) from None


def open_prs(r: Any, version: str) -> list[dict[str, Any]]:
    found = r.hzlib.ghj("pr", "list", "-R", r.CORE, "--head", f"release/v{version}", "--state", "open",
                      "--json", "number,headRefOid,isCrossRepository", default=None)
    if not isinstance(found, list):
        raise r.Stop("replace-tag: cannot read the open release PRs")
    return [pr for pr in found if isinstance(pr, dict) and not pr.get("isCrossRepository")]


def delete_remote_branch(r: Any, version: str, head: str) -> None:
    """Delete release/vX on GitHub only while it is still at `head` (compare and swap)."""
    node = r.hzlib.gh("api", f"repos/{r.CORE}", "--jq", ".node_id")
    if node[0] or not node[1].strip():
        raise r.Stop("replace-tag: cannot read the Core repository id")
    r.delete_drop_ref(node[1].strip(), f"refs/heads/release/v{version}", head)


def open_pr(r: Any, version: str) -> dict[str, Any]:
    record, work, tag = current(r), r.wire.release_dir(), f"v{version}"
    candidate = record["candidate"]
    head, base = candidate["head"], candidate["base"]
    found = open_prs(r, version)
    if len(found) == 1 and found[0].get("headRefOid") == head:  # opened before a stop: adopted once verified
        number = r.verify_opened_release_pr(tag, head, int(found[0]["number"]), expected_base=base)
    elif found:
        raise r.Stop(f"replace-tag refused: release PR #{found[0].get('number')} is open at another head; it is preserved")
    else:
        remote = r.git_ref(work, "ls-remote", "--heads", "origin", f"refs/heads/release/v{version}")
        if remote == f"{head}\trefs/heads/release/v{version}":
            delete_remote_branch(r, version, head)  # pushed before a stop, PR never created: pushed again below
        elif remote:
            raise r.Stop(f"replace-tag refused: the remote release/v{version} is not at the prepared head {head[:12]}")
        number = r.publish_release_pr(work, tag, head, recovery_guard=lambda pushed: guard_open(r, version, pushed), recovery_base=base)
    candidate = candidate | {"pr": number, "opened_at": r.now_iso()}
    save(r, candidate=candidate)
    r.hzlib.say(f"ok   replacement release PR #{number} open at {head[:12]} (auto-merge off)")
    return dict(candidate)


def first_attempt(r: Any, head: str) -> dict[str, Any] | None:
    """Attempt 1 of the one candidate CI run of `head`; None while no run is listed yet."""
    get = r.release_candidate_policy._api
    try:
        policy = core_policy.at_commit_api(get, head)
        rows = [row for row in get(f"{policy.workflow_runs}?head_sha={head}&event=pull_request&per_page=100").get("workflow_runs", [])
                if row.get("head_sha") == head]
        if not rows:
            return None
        if len(rows) != 1 or type(rows[0].get("id")) is not int:
            raise r.Stop(f"replace-tag: {len(rows)} candidate runs on {head[:12]}, not exactly one")
        attempt = get(f"actions/runs/{rows[0]['id']}/attempts/1")
    except release_candidate.CandidateError as exc:
        raise r.Stop(f"replace-tag: the candidate run of {head[:12]} is unreadable: {exc}") from exc
    return {"id": rows[0]["id"], "status": attempt.get("status"), "conclusion": attempt.get("conclusion")}


def await_candidate(r: Any, version: str, timeout: float) -> dict[str, Any]:
    record = current(r)
    candidate = record["candidate"]
    if (record.get("evidence") or {}).get("head") == candidate["head"]:
        r.hzlib.say("ok   replacement candidate passed on its first attempt (already)")
        return dict(record["evidence"])
    seen: dict[str, Any] = {}

    def completed() -> bool:
        seen["run"] = first_attempt(r, candidate["head"])
        return bool(seen["run"]) and seen["run"]["status"] == "completed"

    r.wait(f"replacement candidate of PR #{candidate['pr']} (first attempt)", completed, timeout)
    run = seen["run"]
    if run["conclusion"] != "success":
        reroll(r, version, run)
    try:
        evidence = r.release_candidate_policy.verify_pr(candidate["pr"])
    except Exception as exc:  # malformed or unavailable evidence never authorizes a merge
        raise r.Stop(f"replace-tag: the candidate proof of PR #{candidate['pr']} is refused: {exc}") from exc
    if (evidence.get("event"), evidence.get("run_id"), evidence.get("run_attempt"), evidence.get("head"), evidence.get("base")) != (
            "pull_request", run["id"], 1, candidate["head"], candidate["base"]):
        raise r.Stop("replace-tag: the candidate proof is not the first attempt of the replacement head on its base")
    save(r, evidence=evidence)
    r.hzlib.say(f"ok   replacement candidate run {run['id']} passed on its first attempt (tree {evidence.get('tree', '')[:12]})")
    return dict(evidence)


def reroll(r: Any, version: str, run: dict[str, Any]) -> None:
    """A failed first attempt: its PR is closed, its branches deleted at the exact head, the freeze lifted."""
    record, work = current(r), r.wire.release_dir()
    candidate, branch = record["candidate"], f"release/v{version}"
    number, head = str(candidate["pr"]), candidate["head"]
    pr = r.hzlib.ghj("pr", "view", number, "-R", r.CORE, "--json", "state,headRefOid", default=None)
    if not isinstance(pr, dict) or pr.get("headRefOid") != head:
        raise r.Stop(f"replace-tag: release PR #{number} is not at the candidate head {head[:12]}; it is preserved")
    if pr.get("state") == "OPEN":
        kept = (f"v{version} is still untagged" if record["original"].get("untagged")
                else f"The unpublished tag object {record['original']['tag_object']} is untouched")
        comment = (f"Replacement candidate of v{version}: run {run['id']} ended {run['conclusion']} on its first attempt at {head}. "
                   f"{kept}. {record['reason']}")
        if r.hzlib.gh("pr", "comment", number, "-R", r.CORE, "--body", comment)[0] or r.hzlib.gh("pr", "close", number, "-R", r.CORE)[0]:
            raise r.Stop(f"replace-tag: closing the failed replacement PR #{number} failed; run the same command again")
    if r.git_ref(work, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"):
        delete_remote_branch(r, version, head)
    if r.git_ref(work, "rev-parse", "--verify", "-q", f"refs/heads/{branch}") == head:
        if r.git_ref(work, "rev-parse", "--abbrev-ref", "HEAD") == branch:
            git(r, work, "switch", "-q", "main")
        git(r, work, "update-ref", "-d", f"refs/heads/{branch}", head)
    failed = [*record.get("failed_candidates", []), candidate | {"run": run["id"], "conclusion": run["conclusion"], "at": r.now_iso()}]
    save(r, candidate=None, evidence=None, failed_candidates=failed)
    lift_own_freeze(r)
    raise r.Stop(f"replacement candidate run {run['id']} ended {run['conclusion']} on its first attempt; PR #{number} closed, its "
                 f"branch deleted, the old tag untouched and nothing published. Fix forward on main, then run the same command "
                 "again: it cuts a fresh candidate from the new main." + held_freeze(r))


# ----------------------------------------------------------------------------- 3 merge
def tag_unchanged(r: Any, version: str) -> None:
    """Compare and swap: the tag is still the recorded object, or (untagged case) still absent."""
    original = current(r)["original"]
    obj, _, commit = read_tag(r, f"v{version}")
    if original.get("untagged"):
        if obj:
            raise r.Stop(f"replace-tag: v{version} appeared ({obj[:12]} on {commit[:12]}) since it was recorded absent; nothing is merged")
        return
    if (obj, commit) != (original["tag_object"], original["commit"]):
        raise r.Stop(f"replace-tag: v{version} is no longer the recorded tag object {original['tag_object'][:12]}; nothing is merged")


def merge_guard(r: Any, version: str, evidence: dict[str, Any]) -> bool:
    """Everything again, right before the merge; any doubt is a refusal that merges nothing."""
    record = current(r)
    original, candidate = record["original"], record["candidate"]
    try:
        tag_unchanged(r, version)
        preflight(version, original)
        pr = rejection.api(f"repos/{r.CORE}/pulls/{candidate['pr']}")
        if (pr["state"], pr["draft"], pr["head"]["sha"], pr["head"]["ref"], pr["head"]["repo"]["full_name"], pr["base"]["ref"],
                pr["base"]["sha"], pr["auto_merge"], pr["title"]) != ("open", False, candidate["head"], f"release/v{version}", r.CORE,
                                                                     "main", candidate["base"], None, f"chore(release): v{version}"):
            raise r.Stop("the replacement PR identity, base or auto-merge state differs")
        if r.hzlib.gh("api", f"repos/{r.CORE}/commits/main", "--jq", ".sha")[1].strip() != candidate["base"]:
            raise r.Stop("protected main moved off the candidate's base")
        fresh = r.release_candidate_policy.verify_pr(candidate["pr"])
        if (fresh.get("run_id"), fresh.get("run_attempt"), fresh.get("head"), fresh.get("tree")) != (
                evidence["run_id"], 1, evidence["head"], evidence["tree"]):
            raise r.Stop("the candidate proof changed since it passed")
    except Exception as exc:  # the merge train reads False as "do not merge"
        r.hzlib.say(f"replace-tag merge guard: {exc.message if isinstance(exc, Refuse) else exc}")
        return False
    return True


def merge(r: Any, version: str, evidence: dict[str, Any]) -> None:
    candidate = current(r)["candidate"]
    number = str(candidate["pr"])
    if pr_state(r, number).get("state") != "MERGED":
        r.disarm_core_auto_merge()
        merged, detail = r.hzlib.load("merge_train").train(
            r.CORE, number, ignore_freeze=True, queue_core=True, expected_head=candidate["head"],
            pre_merge_guard=lambda: merge_guard(r, version, evidence), immediate_merge=True, immutable_recovery=True)
        if not merged and pr_state(r, number).get("state") != "MERGED":
            raise r.Stop(f"replacement PR #{number} not merged: {detail}; the old tag is untouched, the same command tries again")
    save(r, merged_pr=int(number))


def pr_state(r: Any, number: str) -> dict[str, Any]:
    pr = r.hzlib.ghj("pr", "view", number, "-R", r.CORE, "--json", "state,headRefOid,mergeCommit", default=None)
    if not isinstance(pr, dict):
        raise r.Stop(f"replace-tag: cannot read release PR #{number}")
    return pr


def bind_merge(r: Any, version: str) -> None:
    """The protected merge is the candidate's base plus exactly the tested tree."""
    record = current(r)
    candidate, evidence = record["candidate"], record["evidence"]
    pr = pr_state(r, str(record["merged_pr"]))
    sha = str((pr.get("mergeCommit") or {}).get("oid") or "")
    try:
        commit = rejection.api(f"repos/{r.CORE}/commits/{sha}") if SHA.fullmatch(sha) else {}
        parents, tree = [p["sha"] for p in commit["parents"]], commit["commit"]["tree"]["sha"]
        subject = str(commit["commit"]["message"]).split("\n", 1)[0]
    except (KeyError, TypeError, rejection.InvalidRejection) as exc:
        raise r.Stop(f"replace-tag: the merge of PR #{record['merged_pr']} is unreadable") from exc
    if pr.get("state") != "MERGED" or pr.get("headRefOid") != candidate["head"] or parents != [candidate["base"]] \
            or tree != evidence["tree"] or not subject.startswith(f"chore(release): v{version}"):
        raise r.Stop(f"replace-tag: the merge {sha[:12]} is not the tested tree {evidence['tree'][:12]} on base {candidate['base'][:12]}; "
                     "the tag is not touched by sm, review Core's Release tag run before anything else")
    save(r, merge=sha)
    r.hzlib.say(f"ok   protected release merge {sha[:12]} has exactly the tested tree {tree[:12]}")


# ----------------------------------------------------------------------------- 4 replace
def publisher_run(r: Any, merge_sha: str) -> dict[str, Any] | None:
    rows = r.hzlib.ghj("api", f"repos/{r.CORE}/actions/workflows/{TAG_WORKFLOW}/runs?head_sha={merge_sha}&event=push", default=None)
    runs = [row for row in (rows or {}).get("workflow_runs", []) if row.get("head_sha") == merge_sha] if isinstance(rows, dict) else None
    if runs is None or len(runs) > 1:
        raise r.Stop(f"replace-tag: the Release tag runs of {merge_sha[:12]} are unreadable or ambiguous")
    return runs[0] if runs else None


def retag_record(r: Any, run_id: int) -> dict[str, Any] | None:
    """The `release-retag` record Core's Release tag run uploaded; None while it is absent."""
    listed = r.hzlib.ghj("api", f"repos/{r.CORE}/actions/runs/{run_id}/artifacts", default=None)
    found = [a for a in (listed or {}).get("artifacts", []) if a.get("name") == RETAG_ARTIFACT] if isinstance(listed, dict) else []
    if not found:
        return None
    done = r.wire.run(["gh", "api", f"repos/{r.CORE}/actions/artifacts/{found[0]['id']}/zip"], capture_output=True, check=False, timeout=30)
    try:
        with zipfile.ZipFile(io.BytesIO(done.stdout)) as archive:
            data = json.loads(archive.read("release-retag.json"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        raise r.Stop(f"replace-tag: the {RETAG_ARTIFACT} record of run {run_id} is unreadable") from exc
    return data if isinstance(data, dict) else None


def tag_job_passed(r: Any, run: dict[str, Any], tag: str) -> bool:
    """Attempt 1 of the publisher run has its one `Tag the release` job passed; False while it has not ended or the
    jobs are unreadable (the wait times out: no answer is never proof); a Tag job that ended otherwise stops."""
    listed = r.hzlib.ghj("api", f"repos/{r.CORE}/actions/runs/{run['id']}/attempts/1/jobs?per_page=100", default=None)
    jobs = [job for job in (listed or {}).get("jobs", []) if job.get("name") == "Tag the release"] if isinstance(listed, dict) else []
    if len(jobs) != 1 or jobs[0].get("status") != "completed":
        return False
    if jobs[0].get("conclusion") != "success":
        raise r.Stop(f"replace-tag: {tag} exists but the Tag job of the publisher run {run['id']} ended {jobs[0].get('conclusion')}; "
                     "review that run")
    return True


def held_freeze(r: Any) -> str:
    """The stop text's note on a merge freeze this command did not set (the stopped release drive's): it still holds."""
    return (" The merge freeze of the stopped release drive still holds main (this command did not set it): a fix can merge "
            "only once it is lifted.") if r.paths()[0].exists() else ""


def verify_replaced(r: Any, version: str, timeout: float) -> None:
    record, tag = current(r), f"v{version}"
    original, merge_sha = record["original"], record["merge"]
    untagged = bool(original.get("untagged"))
    seen: dict[str, Any] = {}

    def replaced() -> bool:
        obj, kind, commit = read_tag(r, tag)
        run = publisher_run(r, merge_sha)
        if obj == original["tag_object"]:  # untagged: "" while the tag is still absent
            if run and run.get("status") == "completed" and run.get("conclusion") != "success":
                still = "still absent: Core did not tag the merge" if untagged else "still the old object: Core refused the replacement"
                raise r.Stop(f"Core's Release tag run {run.get('id')} of the merge {merge_sha[:12]} ended {run.get('conclusion')} and "
                             f"{tag} is {still}; read that run (sm why {version})")
            return False
        if commit != merge_sha or kind != "tag":
            raise r.Stop(f"replace-tag: {tag} now points at {commit[:12] or 'nothing'}, neither the recorded original nor the merge "
                         f"{merge_sha[:12]}; nothing more is done")
        if untagged:  # Core's plain create: no release-retag record; the run's own Tag job is the proof
            seen.update(obj=obj, run=run, retag=None)
            return run is not None and tag_job_passed(r, run, tag)
        seen.update(obj=obj, run=run, retag=retag_record(r, int(run["id"])) if run else None)
        return bool(run) and seen["retag"] is not None

    r.wait(f"{'new' if untagged else 'replaced'} tag {tag} on {merge_sha[:12]}", replaced, timeout)
    run, retag = seen["run"], seen["retag"]
    annotated = r.hzlib.ghj("api", f"repos/{r.CORE}/git/tags/{seen['obj']}", default=None)
    message = str(annotated.get("message") or "") if isinstance(annotated, dict) else ""
    if untagged:
        target = (annotated.get("object") or {}) if isinstance(annotated, dict) else {}
        if not isinstance(annotated, dict) or (annotated.get("tag"), target.get("type"), target.get("sha"), message.strip()) != (
                tag, "commit", merge_sha, tag):
            raise r.Stop(f"replace-tag: the annotation of {tag} ({seen['obj'][:12]}) is unreadable or not Core's plain create on the merge "
                         f"{merge_sha[:12]}; review run {run['id']}")
        if run.get("run_attempt") != 1:
            raise r.Stop(f"replace-tag: the publisher run {run.get('id')} is attempt {run.get('run_attempt')}, not its first attempt")
    else:
        expected = {"tag": tag, "replaced_object": original["tag_object"], "replaced_commit": original["commit"],
                    "failed_run": original["failed_run"], "commit": merge_sha}
        if f"Replaces tag object {original['tag_object']} (commit {original['commit']}) after failed release run {original['failed_run']}" not in message \
                or {key: retag.get(key) for key in expected} != expected:
            raise r.Stop(f"replace-tag: {tag} replaced another object than the recorded {original['tag_object'][:12]}; review run {run['id']}")
    if (run.get("path"), run.get("head_branch"), run.get("event"), (run.get("repository") or {}).get("full_name")) != (
            f".github/workflows/{TAG_WORKFLOW}", "main", "push", r.CORE):
        raise r.Stop(f"replace-tag: the publisher run {run.get('id')} is not the push run of protected main")
    candidate, evidence = record["candidate"], record["evidence"]
    save(r, replaced={"tag_object": seen["obj"], "commit": merge_sha, "publisher_run": run["id"], "at": r.now_iso()})
    r.remember(release_pr_opened={"pr": candidate["pr"], "head": candidate["head"], "at": candidate.get("opened_at")}, candidate_ci=evidence)
    before = f"the untagged merge {original['commit'][:12]}" if untagged else f"the original {original['tag_object'][:12]}"
    r.hzlib.say(f"ok   {tag} {'created' if untagged else 'replaced'}: tag object {seen['obj'][:12]} on the merge {merge_sha[:12]}, "
              f"publisher run {run['id']}; {before} and run {original['failed_run']} stay recorded")


def sync_local_tag(r: Any, version: str) -> None:
    """The release checkout's vX force-fetched to the verified replacement: a clone that fetched the old tag keeps it
    (git never moves an existing tag on a plain fetch), and the tail's iOS step archived that stale commit (0.9.83)."""
    replaced, tag, work = current(r)["replaced"], f"v{version}", r.wire.release_dir()
    git(r, work, "fetch", "--no-tags", "origin", f"+refs/tags/{tag}:refs/tags/{tag}")
    local = (r.git_ref(work, "rev-parse", "--verify", "-q", f"refs/tags/{tag}"),
             r.git_ref(work, "rev-parse", "--verify", "-q", f"refs/tags/{tag}^{{commit}}"))
    if local != (replaced["tag_object"], replaced["commit"]):
        raise r.Stop(f"replace-tag: the release checkout's {tag} is {local[0][:12] or 'missing'} after the fetch, not the verified "
                     f"replacement {replaced['tag_object'][:12]} on {replaced['commit'][:12]}; nothing more is done")
    r.hzlib.say(f"ok   the release checkout's {tag} is the replacement {replaced['tag_object'][:12]} on {replaced['commit'][:12]}")
