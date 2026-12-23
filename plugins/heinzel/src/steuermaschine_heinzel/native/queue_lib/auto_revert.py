"""Auto-revert: when Core's main CI turns red on a merge commit and the failure is not a known flake, revert that merge.

Owner decision 2026-11-22: with auto-merge and no "up to date with main" rule, a red main is reverted by the tool.
One check per queue tick (`auto_arm.tick`):

1. The newest completed push run of Core's CI on main failed, and the completed run before it (an older commit) passed:
   main TURNED red on exactly that commit. Main red before it: no revert (the commit is not proven to be the cause).
2. Every failing job of that attempt is classified against the known-failure registry, as `sm queue main-rerun` does.
   All KNOWN: a flake; the main rerun handles it. One UNKNOWN job: the merge is the cause.
3. The commit is a squash merge of a PR (`subject (#N)`), not a release or integration commit (a release/* or
   integrate/* head, a `release`, `chore(release)` or `feat: integrate` subject) and not itself a revert. Anything
   else: an ALERT naming the failing jobs, never a revert (the 0.9.59 integration PR #1009 was reverted after a flake).
4. One revert PR per merge, idempotent by branch name `revert/pr-N`: a blob-less shallow clone in a temporary directory,
   `git revert --no-commit`, one commit authored and committed as the owner's noreply identity (never the reverted
   PR's author), a plain push of the new branch (never a force), `gh pr create`, and then the same rules as any PR: the
   diff guard reads the revert PR; a PR that touches guarded paths is NOT queued (it needs `sm ship` with its review),
   any other is queued, and `auto_arm` applies the merge rule (checks, protected-path verdict, red-main hold) before it arms.
5. An ALERT alarm names the run, the merge and the revert PR. When its exact push run recovers on the tip,
   retire only the unchanged, owned revert after confirming its closure (revert_recovery).
"""

from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path
from typing import Any

from steuermaschine import pushing

from . import hzlib, main_lanes, revert_recovery, wire

SQUASH = re.compile(r"^(?P<title>.+) \(#(?P<pr>\d+)\)$")
RELEASE = re.compile(r"^(release\b|revert\b|chore\(release\)|feat(\([^)]*\))?!?: integrate\b)", re.IGNORECASE)
NEVER_HEADS = ("release/", "integrate/")  # a release or integration PR carries the whole train: never reverted by the tool
OWNER_NAME = hzlib.OWNER
OWNER_EMAIL = hzlib.OWNER_EMAIL
RED = ("failure", "timed_out")
DEPTH = 50  # the shallow clone: a merge further back than this is not reverted by the tool
MAX_SUBJECT = 72


def subject_of(title: str, number: str) -> str:
    """`revert: TITLE (#N)`, shortened inside TITLE to the 72-character subject rule."""
    tail = f" (#{number})"
    room = MAX_SUBJECT - len("revert: ") - len(tail)
    short = title if len(title) <= room else title[: room - 3].rstrip() + "..."
    return f"revert: {short}{tail}"


def clear_recovered(green_run: int) -> None:
    """Main passed again: the alerts of older red runs say nothing anymore (they stayed for days until acked by hand)."""
    from . import stall

    for key in list(stall.load()):
        name, _, run = key.partition(":")
        if name == "main-red" and run.isdigit() and int(run) < green_run:
            wire.clear_alarm(key)


def turned_red(q: Any) -> dict[str, Any]:
    """{run, sha, attempt} of the newest completed main push run when it failed and the run before it passed, else {}."""
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", q.ci_workflow(), "--branch", "main", "-L", "10",
                     "--json", "status,conclusion,databaseId,headSha,attempt,displayTitle", default=None)
    if not isinstance(rows, list) or not rows or not all(q.valid_main_run(r) for r in rows):
        return {}
    rows, _ = main_lanes.split_runs(rows)
    done = [r for r in rows if r["status"] == "completed"]
    if done and done[0]["conclusion"] == "success":
        clear_recovered(done[0]["databaseId"])
        revert_recovery.reconcile(q, done[0])
    if len(done) < 2 or done[0]["conclusion"] not in RED:
        return {}
    before = next((r for r in done[1:] if r["headSha"] != done[0]["headSha"]), None)
    if before is None or before["conclusion"] != "success":
        return {}  # main was red (or unknown) before this commit: the commit is not proven to be the cause
    return {"run": done[0]["databaseId"], "sha": done[0]["headSha"], "attempt": int(done[0].get("attempt") or 1)}


def unknown_failures(q: Any, red: dict[str, Any]) -> list[str] | None:
    """The failing jobs no in-date registry entry covers; None when the job list cannot be read."""
    jobs = q.attempt_jobs(red["run"], red["attempt"])
    if jobs is None or any(j.get("status") != "completed" for j in jobs):
        return None
    _failed, beads, _infra = q.main_attempt_failures(red["run"], red["sha"], jobs)
    return [job for job, bead in beads.items() if not bead]


def merge_of(sha: str) -> dict[str, Any]:
    """{pr, title} of a squash merge commit of a PR, or {"why": reason} when the tool must not revert it."""
    commit = hzlib.ghj("api", f"repos/{hzlib.CORE}/commits/{sha}", default=None)
    if not isinstance(commit, dict):
        return {"why": f"commit {sha[:8]} cannot be read"}
    message = str((commit.get("commit") or {}).get("message") or "")
    subject = message.splitlines()[0] if message else ""
    found = SQUASH.match(subject)
    if not found:
        return {"why": f"commit {sha[:8]} is not the squash merge of a PR ({subject[:60]!r})"}
    if RELEASE.match(subject):
        return {"why": f"commit {sha[:8]} is a release, integration or revert commit: never reverted by the tool"}
    pull = hzlib.ghj("pr", "view", found["pr"], "-R", hzlib.CORE, "--json", "headRefName,mergeCommit", default=None)
    if not isinstance(pull, dict) or str((pull.get("mergeCommit") or {}).get("oid") or "") != sha:
        return {"why": f"PR #{found['pr']} cannot be read, or its merge commit is not {sha[:8]}"}
    head = str(pull.get("headRefName", ""))
    if head.startswith(NEVER_HEADS):
        kind = "a release" if head.startswith("release/") else "an integration"
        return {"why": f"PR #{found['pr']} is {kind} PR ({head}): never reverted by the tool"}
    return {"pr": found["pr"], "title": found["title"]}


def revert_exists(branch: str) -> bool:
    """A PR from BRANCH exists in any state (or the list is unreadable): the tool made it already, never twice."""
    rows = hzlib.ghj("pr", "list", "-R", hzlib.CORE, "--head", branch, "--state", "all", "--json", "number", default=None)
    return not isinstance(rows, list) or bool(rows)


def words(cwd: Path, *argv: str) -> list[str]:
    return ["git", "-C", str(cwd), *argv]


def git(cwd: Path, *argv: str) -> Any:
    """One git call in the disposable clone, through the plugin's process runner."""
    return wire.run(words(cwd, *argv), capture_output=True, text=True, timeout=600)


def make_revert(sha: str, merge: dict[str, Any], branch: str, subject: str, body: str) -> tuple[str, str]:
    """Push BRANCH with the one revert commit; its exact SHA and an empty reason, else an empty SHA and why. Nothing is forced."""
    with tempfile.TemporaryDirectory(prefix="sm-revert-") as tmp:
        work = Path(tmp) / "core"
        cloned = wire.run(["git", "clone", "--quiet", "--filter=blob:none", f"--depth={DEPTH}", "--branch", "main", "--single-branch",
                           f"https://github.com/{hzlib.CORE}.git", str(work)], capture_output=True, text=True, timeout=900)
        if cloned.returncode != 0:
            return "", "the clone of Core failed"
        if git(work, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
            return "", f"{sha[:8]} is not within the last {DEPTH} commits of main"
        who = ("-c", f"user.name={OWNER_NAME}", "-c", f"user.email={OWNER_EMAIL}")  # author and committer: the owner, never the reverted PR's author
        if git(work, *who, "revert", "--no-commit", sha).returncode != 0:
            return "", f"{sha[:8]} does not revert cleanly on main"
        if git(work, *who, "commit", "--author", f"{OWNER_NAME} <{OWNER_EMAIL}>", "-m", subject, "-m", body).returncode != 0:
            return "", "the revert commit failed"
        tip = git(work, "rev-parse", "HEAD")
        if tip.returncode or not re.fullmatch(r"[a-f0-9]{40}", tip.stdout.strip()):
            return "", "cannot pin the revert commit"
        ref = f"refs/heads/{branch}"
        pushed = pushing.push(words(work, "push", "origin", f"HEAD:{ref}"), run=pushing.completed(wire.run), where=work, sha=tip.stdout.strip(), ref=ref, before="", timeout=600)
        return (tip.stdout.strip(), "") if pushed.rc == 0 else ("", pushed.refused or f"the push of {branch} failed")


def check(q: Any) -> str:
    """One look at Core's main; returns what was done (also logged). Mutating callers hold the queue lock."""
    watch_red_builders(q)
    red = turned_red(q)
    if not red:
        return ""
    if str(red["run"]) in q.load().get("auto_reverts", {}):
        return ""
    unknown = unknown_failures(q, red)
    if unknown is None:
        return ""  # the next tick reads the jobs again
    if not unknown:
        return ""  # every failing job is a known flake: the main rerun handles it
    merge = merge_of(red["sha"])
    key = f"main-red:{red['run']}"
    jobs = ", ".join(unknown)
    if not merge.get("why"):
        start_red_builder(q, red, merge, jobs)  # beside the revert, never instead of it (wjbsq)
    if why := merge.get("why"):
        text = f"main run {red['run']} turned red at {red['sha'][:8]} ({jobs}); no auto-revert: {why}"
        return finish(q, red, key, text, {"why": why})
    branch = f"revert/pr-{merge['pr']}"
    subject = subject_of(merge["title"], merge["pr"])
    if revert_exists(branch):
        return finish(q, red, key, f"main run {red['run']} red at #{merge['pr']}; the revert branch {branch} has a PR already", {"branch": branch})
    body = (f"This reverts commit {red['sha']} (#{merge['pr']}).\n\nMain CI run {red['run']} turned red on that merge, and "
            f"the failing job(s) {jobs} are not known flakes. Opened by `sm` (auto-revert).")
    created, why = make_revert(red["sha"], merge, branch, subject, body)
    if why:
        return finish(q, red, key, f"main run {red['run']} turned red at #{merge['pr']} ({jobs}); auto-revert failed: {why}", {"why": why})
    code, out = hzlib.gh("pr", "create", "-R", hzlib.CORE, "--head", branch, "--base", "main", "--title", subject, "--body", body)
    found = re.search(r"/pull/(\d+)", out)
    if code != 0 or not found:
        return finish(q, red, key, f"main run {red['run']} red at #{merge['pr']}; {branch} pushed, the PR could not be opened", {"branch": branch})
    number = found.group(1)
    head = (hzlib.ghj("pr", "view", number, "-R", hzlib.CORE, "--json", "headRefOid", default={}) or {}).get("headRefOid", "")
    if head != created:
        return finish(q, red, key, f"revert PR #{number} head changed or unreadable; NOT queued", {"branch": branch})
    record = {"pr": number, "branch": branch, "head": created, "attempt": red["attempt"], "content": revert_recovery.digest(subject, body)}
    found, _shown = q.guard_findings(hzlib.CORE, number)  # the diff guard reads the revert PR like any other PR
    if found is None or found:
        what = "an unreadable diff" if found is None else ", ".join(sorted({f[2] for f in found}))
        return finish(q, red, key, f"main run {red['run']} turned red at #{merge['pr']} ({jobs}): revert PR #{number} opened but NOT queued: "
                      f"it touches guarded paths ({what}); review it and ship it with `sm ship`", record)
    with q.state_lock():
        data = q.load()
        if any(i["key"] == number for i in data["items"]):
            return finish(q, red, key, f"revert PR #{number} was queued independently; leaving it alone", {"branch": branch})
        record["queued"] = True
        data["items"].append({
            "key": number, "repo": hzlib.CORE, "pr": number, "after": [], "status": "queued", "detail": "auto-revert", "reruns": 0, "noted": "",
            "added": int(time.time()), "fixes_main": True, "revert_run": str(red["run"]), "reviewed_head": "", "guarded_head": head, "bead": ""})
        q.save(data)
    return finish(q, red, key, f"main run {red['run']} turned red at #{merge['pr']} ({jobs}): revert PR #{number} opened, auto-merge follows",
                  record)


def watch_red_builders(q: Any) -> None:
    """Every tick: the cap and the report of a running red-main builder (wjbsq)."""
    from steuermaschine.models import Tokens

    from . import red_builder

    def tokens_of(log: Path) -> int:
        try:
            return Tokens.count(log.read_text(errors="replace").splitlines()).total
        except OSError:
            return 0

    try:
        io = red_builder_io()
        red_builder.watch(io["store"], io["settings"], tokens_of=tokens_of, note=lambda text: hzlib.note(f"sm queue: {text}"))
    except Exception as error:  # noqa: BLE001 - never stops the revert check
        q.log(f"red builder watch failed: {error!r}")


def red_builder_io() -> dict[str, Any]:
    """The seams of the red-main builder in the queue tick: the plugin's store and settings, the process runner, a
    detached start and the standard tier's argv. A test replaces this function."""
    from steuermaschine import background, config
    from steuermaschine.native import runtime

    from ..agent_tiers import AgentTier, AgentTiersSettings, agent_argv

    rt = runtime()
    settings = rt.settings or {}
    tiers = {k: (v if isinstance(v, AgentTier) else AgentTier.model_validate(v))
             for k, v in (settings.get("agent_tiers") or AgentTiersSettings.model_fields["agent_tiers"].default).items()}
    return {"store": rt.providers.store, "settings": settings, "run": rt.providers.commands.run, "now": rt.providers.clock.now(),
            "core": str(Path(str(settings.get("core_repo_dir") or "")).expanduser()) if settings.get("core_repo_dir") else "",
            "spawn": lambda argv, cwd, log: background.spawn_detached(argv, config.child_environment(), cwd, log),
            "argv_of": lambda brief: agent_argv(tiers, "standard", brief, paid_allowed=bool(settings.get("agent_paid_allowed")))}


def start_red_builder(q: Any, red: dict[str, Any], merge: dict[str, Any], jobs: str) -> None:
    from . import red_builder

    try:
        io = red_builder_io()
        if not io["core"]:
            return
        text = red_builder.maybe_start(io["store"], io["settings"], red, merge, jobs, core=io["core"], run=io["run"], spawn=io["spawn"],
                                       argv_of=io["argv_of"], now=io["now"])
    except Exception as error:  # noqa: BLE001 - the builder is extra; the revert below always runs
        text = f"red builder failed to start: {error!r}"
    if text:
        q.log(f"auto-revert: {text}")
        hzlib.note(f"sm queue: {text}")


def finish(q: Any, red: dict[str, Any], key: str, text: str, record: dict[str, Any]) -> str:
    """Record the run as handled (never twice), log, note and raise the alarm."""
    q.update(auto_reverts={**q.load().get("auto_reverts", {}), str(red["run"]): {"sha": red["sha"], **record}})
    q.log(f"auto-revert: {text}")
    hzlib.note(f"sm queue: auto-revert: {text}")
    try:
        wire.raise_alarm(key, "ALERT", text)
    except Exception as error:  # noqa: BLE001 - the log and the note already say it
        q.log(f"alarm failed: {error!r}")
    return text
