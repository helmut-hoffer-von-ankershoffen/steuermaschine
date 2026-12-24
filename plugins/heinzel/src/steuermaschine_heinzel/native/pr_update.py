"""`sm pr update N`: bring a pull request's branch up to date with main the way a builder does, never GitHub's way.

GitHub's update-branch writes a merge commit with its own subject; that subject tripped the private-term deny-list on
sm #109 and #110 (0.9.59), and both PRs had to be rebuilt. This command merges origin/main into the PR's branch in a
local worktree with the subject `chore: merge origin/main` (the commit hooks run), and pushes it under the run lock
through the push hooks: never a force, never a rebase, never --no-verify. The agent guard refuses
`gh pr update-branch` and `gh api .../update-branch` and names this command.

The worktree: --worktree PATH, else the one worktree of the repository's main clone (setting brief_clones under
brief_code_dir) that has the PR's branch checked out, else a new worktree `<clone>-update-N` beside the clone.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import typer
from pydantic import Field

from steuermaschine import fetching, pushing
from steuermaschine.config import child_environment
from steuermaschine.engine import Refuse, Wait
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime
from steuermaschine.protocols import Result

from .queue_lib import hzlib, own_diff
from .ship_lib.public_identity import check_update

SUBJECT = "chore: merge origin/main"
SHA = re.compile(r"[0-9a-f]{40}")


class PrUpdated(Model):
    """What `sm pr update` did to one pull request's branch."""

    repo: str
    number: int
    branch: str = ""
    worktree: str = ""
    before: str = ""
    after: str = ""
    merged: bool = False  # a merge commit was made
    pushed: bool = False
    note: str = ""
    requeued: str = Field(default="", description="What happened to the PR's queue entry after the push: the queue's own lines.")
    requeue_refused: str = Field(default="", description="Why the entry was not carried to the new head, and the command that queues it.")

    def render(self) -> list[str]:
        head = f"{self.repo}#{self.number} {self.branch} in {self.worktree}"
        if not self.merged:
            return [f"{head}: {self.note or 'already contains origin/main; nothing to do'}"]
        return [f"{head}: merged origin/main as {self.after[:8]} ({SUBJECT}) on {self.before[:8]}" + (f" ({self.note})" if self.pushed and self.note else ""),
                f"pushed {self.after[:8]} to origin/{self.branch}" if self.pushed else (self.note or "not pushed"),
                *([f"queue: {self.requeued}"] if self.requeued else []), *([f"queue: NOT re-queued: {self.requeue_refused}"] if self.requeue_refused else [])]


def resolve_repo(repo: str | None) -> tuple[str, str]:
    """(OWNER/NAME, short word of brief_clones) of --repo: a short word (core, plugins, sm, ...) or OWNER/NAME; default Core."""
    text = (repo or "").strip()
    if not text or text.lower() == "core":
        return hzlib.CORE, "core"
    if "/" not in text:
        full = hzlib.queue_repos().get(text.lower())
        if not full:
            raise Refuse(f"unknown repository {text!r}", "sm pr update --help   (core, plugins, acme, sf, sm or OWNER/NAME)", code=2)
        text = full
    word = next((w for w, r in hzlib.queue_repos().items() if w and r.lower() == text.lower()), "")
    return text, "core" if text.lower() == hzlib.CORE.lower() else word


def main_clone(rt: Any, word: str) -> Path:
    """The main clone of the repository with the short word WORD (setting brief_clones under brief_code_dir)."""
    from .briefs_lib.builder import BriefSettings, get
    from .coord_lib.base import optional_path, tracker_dir

    settings = rt.settings.of("heinzel") if hasattr(rt.settings, "of") else rt.settings  # the plugin's table
    clones: dict[str, str] = dict(get(settings, "brief_clones"))
    known = hzlib.queue_repos()
    full = known.get(word, "")
    word = next((w for w in clones if w == word or (full and known.get(w, "").lower() == full.lower())), word)  # `sm` or `steuermaschine`
    if word not in clones:
        raise Refuse(f"no main clone of {word or 'this repository'} is configured", "sm self config   (setting brief_clones), or pass --worktree PATH", code=2)
    code = optional_path(settings, "brief_code_dir", BriefSettings) or tracker_dir(settings).parent
    return Path(code) / clones[word]


def verify_origin(rt: Any, worktree: Path, repo: str) -> None:
    """Verify every effective fetch and push URL, without printing a URL that might contain credentials."""
    urls = {f"{prefix}{repo}".lower() for prefix in ("https://github.com/", "ssh://git@github.com/", "git@github.com:")}
    for options in (["--all"], ["--push", "--all"]):
        result = rt.providers.commands.run(["git", "-C", str(worktree), "remote", "get-url", *options, "origin"], timeout=30)
        destinations = result.out.splitlines()
        if result.rc or len(destinations) != 1 or destinations[0].removesuffix(".git").lower() not in urls:
            raise Refuse("The worktree origin does not uniquely identify the selected GitHub repository for fetch and push.")


def fetch(run: Any, where: Path, what: str, *branches: str) -> Any:
    """BRANCHES of origin in WHERE. GitHub is asked again when it does not answer; when it never does, nothing has begun, and the
    same command later is the whole repair (the queue reads this: `branch_update.FETCH_WAIT`)."""
    done = fetching.fetch(["git", "-C", str(where), "fetch", "--quiet", "origin", *branches], run=run, timeout=300)
    if done.lost:
        raise Wait(f"cannot fetch {what}: {done.lost}; nothing was merged or pushed", "GitHub")
    return done


def find_worktree(rt: Any, clone: Path, branch: str, number: int, repo: str) -> Path:
    """The worktree of CLONE with BRANCH checked out; one is added beside the clone when there is none."""
    run = rt.providers.commands.run
    listed = run(["git", "-C", str(clone), "worktree", "list", "--porcelain"], timeout=30)
    if listed.rc:
        raise Refuse(f"cannot list the worktrees of {clone}: {(listed.err or listed.out).strip()[:200]}", "pass --worktree PATH", code=1)
    path = ""
    for line in listed.out.splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and path:
            return Path(path)
    target = clone.parent / f"{clone.name}-update-{number}"
    verify_origin(rt, clone, repo)
    fetched = fetch(run, clone, f"origin/{branch}", branch)
    if fetched.rc:
        raise Refuse(f"cannot fetch origin/{branch}: {(fetched.err or fetched.out).strip()[:200]}", "pass --worktree PATH", code=1)
    has_local = not run(["git", "-C", str(clone), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], timeout=30).rc
    argv = ["worktree", "add", str(target), branch] if has_local else ["worktree", "add", "-b", branch, str(target), f"origin/{branch}"]
    added = run(["git", "-C", str(clone), *argv], timeout=300)
    if added.rc:
        raise Refuse(f"cannot add a worktree for {branch}: {(added.err or added.out).strip()[:200]}", "pass --worktree PATH", code=1)
    return target


def update(rt: Any, repo: str, word: str, number: int, worktree: str | None, push: bool, requeue_after: bool = True,
           expected_head: str = "") -> PrUpdated:
    run = rt.providers.commands.run
    info = hzlib.ghj("pr", "view", str(number), "-R", repo, "--json", "state,headRefName,headRefOid,isCrossRepository", default=None)
    if not isinstance(info, dict) or not info.get("state"):
        raise Refuse(f"cannot read {repo}#{number}", "sm why " + str(number), code=1)
    if info["state"] != "OPEN":
        raise Refuse(f"{repo}#{number} is {str(info['state']).lower()}: nothing to update", "sm why " + str(number), code=1)
    if info.get("isCrossRepository"):
        raise Refuse(f"{repo}#{number} comes from a fork: its branch is not ours to push", "sm why " + str(number), code=1)
    branch, head = str(info.get("headRefName") or ""), str(info.get("headRefOid") or "")
    if not branch or not SHA.fullmatch(head):
        raise Refuse(f"{repo}#{number}: its branch or head cannot be read", "sm why " + str(number), code=1)
    if expected_head and head != expected_head:  # the queue's pin: a commit pushed since is never merged over unread
        raise Refuse(f"{repo}#{number} is at {head[:8]}, not the expected head {expected_head[:8]}: nothing was merged or pushed",
                     "sm why " + str(number), code=1)
    where = Path(worktree).expanduser() if worktree else find_worktree(rt, main_clone(rt, word), branch, number, repo)
    out = PrUpdated(repo=repo, number=number, branch=branch, worktree=str(where), before=head)

    def git(*args: str, timeout: float = 120) -> Any:
        return run(["git", "-C", str(where), *args], timeout=timeout)

    def need(done: Any, what: str) -> str:
        if done.rc:
            raise Refuse(f"{what}: {(done.err or done.out).strip()[:300]}", f"git -C {where} status", code=1)
        return str(done.out).strip()

    on = need(git("rev-parse", "--abbrev-ref", "HEAD"), f"{where} is not a git worktree")
    if on != branch:
        raise Refuse(f"{where} has {on} checked out, not the PR's branch {branch}", "pass the PR's worktree with --worktree PATH", code=2)
    if need(git("status", "--porcelain"), "git status failed"):
        raise Refuse(f"{where} has uncommitted changes; commit them on {branch} first", f"git -C {where} status", code=1)
    from .queue_lib.branch_update import main_tip_of

    verify_origin(rt, where, repo)
    need(fetch(run, where, "origin", "main", branch), "cannot fetch origin")
    main = need(git("rev-parse", "--verify", "FETCH_HEAD^{commit}"), "cannot identify fetched main")
    if not SHA.fullmatch(main) or main != main_tip_of(repo):
        raise Refuse("The fetched main commit could not be verified.")
    local = need(git("rev-parse", "HEAD"), "cannot read the local head")
    resumed = False
    if local != head:
        if not git("merge-base", "--is-ancestor", local, head).rc:
            need(git("merge", "--ff-only", "--quiet", head), f"cannot fast-forward to the PR head {head[:8]}")
        elif own_merges(git, head, local, main):
            resumed = True  # an earlier run merged and was stopped before or during the push: nothing is merged twice
        else:
            raise Refuse(f"the local {branch} ({local[:8]}) has commits the PR head {head[:8]} does not; push or drop them first",
                         f"git -C {where} log {head[:8]}..HEAD", code=1)
    current = not git("merge-base", "--is-ancestor", main, "HEAD").rc
    if current and not resumed:
        out.after, out.note = head, "already contains origin/main; nothing to do"
        return out
    merged = Result(0, "", "") if current else run(
        ["git", "-C", str(where), "merge", "--no-ff", "-m", SUBJECT, main], timeout=300,
        env=child_environment(GIT_AUTHOR_NAME=hzlib.OWNER, GIT_AUTHOR_EMAIL=hzlib.OWNER_EMAIL,
                              GIT_COMMITTER_NAME=hzlib.OWNER, GIT_COMMITTER_EMAIL=hzlib.OWNER_EMAIL),
    )
    if merged.rc:
        conflicts = git("diff", "--name-only", "--diff-filter=U").out.split()
        git("merge", "--abort")
        listed = ", ".join(conflicts[:8]) + (f" and {len(conflicts) - 8} more" if len(conflicts) > 8 else "")
        raise Refuse((f"origin/main does not merge cleanly into {branch}: conflicts in {listed}" if conflicts else
                      f"the merge of origin/main into {branch} failed (a hook refused it?): {(merged.err or merged.out).strip()[:300]}")
                     + "; nothing was pushed and the worktree is back at the PR head",
                     f"resolve it in {where}: git merge origin/main, commit as `{SUBJECT}`, then git push", code=1)
    out.merged, out.after = True, need(git("rev-parse", "HEAD"), "cannot read the merge commit")
    if resumed:
        out.note = "resumed: the merge commit of an interrupted run"
    check_update(rt, where, out.after, head, main)
    if not push:
        out.note = f"not pushed (--no-push); push it with: git -C {where} push --no-follow-tags origin {out.after}:refs/heads/{branch}"
        return out
    from .queue_lib import auto_arm
    from .queue_lib.branch_update import PROMOTE_WAIT
    from .ship_lib import deps, push_failure

    entry = queued_entry(repo, number) if requeue_after else None
    verify_origin(rt, where, repo)
    pushed = pushing.push([*deps.gate(), "git", "-C", str(where), "push", "--no-follow-tags", "origin", f"{out.after}:refs/heads/{branch}"],
                          run=run, where=where, sha=out.after, ref=f"refs/heads/{branch}", before=head, timeout=3600)
    if pushed.lost:
        raise Refuse(f"{pushed.lost}; the merge commit {out.after[:8]} stays in the worktree",
                     f"run sm pr update {number} again: it pushes this merge commit and merges nothing twice", code=1)
    if pushed.rc:
        cause = pushed.err.strip().splitlines()
        first = cause[0].removeprefix("sm: ") if cause else ""
        if (pushed.rc == 75 and not pushed.out.strip() and PROMOTE_WAIT.fullmatch(first)
                and cause == [f"sm: {first}", "  nothing was run; run the same command again in a minute"]):
            raise Refuse(first, f"the merge stays in the worktree; run sm pr update {number} after the switch", code=75)
        detail = push_failure.digest(f"{pushed.out}\n{pushed.err}")
        raise Refuse(f"the push of {out.after[:8]} to origin/{branch} was refused or timed out (exit {pushed.rc}): {detail}; "
                     "the merge commit stays in the worktree",
                     f"fix the cause, then run sm pr update {number} again: it pushes this merge commit and merges nothing twice", code=1)
    out.pushed = True
    if entry is not None:
        if now := queue_row(entry["key"]):
            requeue(out, now, word, main)
        else:
            out.requeue_refused = ("it left the queue during the push (sm queue drop), and nothing it was queued with comes back; "
                                   f"to queue it: {auto_arm.queue_command({'key': entry['key']})}")
    return out


LANES = ("diagnostics_main", "safety_fix_main", "mitigation_main", "reviewed_progress_main")


def queued_entry(repo: str, number: int) -> dict[str, Any] | None:
    """The PR's queue entry while it is queued or the merge rule took it out (diverged from main), read before the push
    (the loop may mark it moved right after)."""
    from . import queue
    from .queue_lib import auto_arm

    module = queue._queue()
    return next((i for i in queue._load(module)["items"] if i.get("repo") == repo and str(i.get("pr")) == str(number) and auto_arm.watched(i)), None)


def queue_row(key: str) -> dict[str, Any]:
    """The PR's entry as it stands now, whatever the loop wrote about its moved head; {} when it left the queue. The push can take
    an hour: what was taken back or given meanwhile counts, not what the entry held before."""
    from . import queue

    module = queue._queue()
    row: dict[str, Any] = module.entry_of(queue._load(module), key)
    return row


def repair_flag(entry: dict[str, Any]) -> str:
    """The flag of the PR that makes a red main green, for a command that is printed for a person to type."""
    return " --fixes-main" if entry.get("fixes_main") else ""


def by_hand(out: PrUpdated, main: str) -> str:
    """Why the head that OUT pushed may hold more than its old head and MAIN; '' when it does not. A merge that this command found
    in the worktree can be one that somebody made: after a conflict it asks for just that. What Git cannot tell counts as made."""
    try:
        return own_diff.beyond_main(Path(out.worktree), main, out.before, out.after)
    except Exception as error:  # the head is pushed: whatever fails here, the PR must be queued again
        return f"whether {out.after[:8]} adds only main cannot be read ({type(error).__name__})"


def requeue_argv(entry: dict[str, Any], word: str, number: int, head: str, authorization_holds: bool, old: str, made: str = "") -> tuple[list[str], str]:
    """(`sm queue add` words that queue ENTRY again at HEAD with its flags, "") or ([], why not). When HEAD adds nothing but
    origin/main to OLD, the marks of the entry are not given again: the queue takes them over as they stand, --fixes-main and an
    override with the red run each was given for (`queue_lib/marks.py`), and says which of them ended. MADE (`by_hand`) says that
    nobody may have read what HEAD holds: then it is a new head like any other. The operator's guard authorization moves along when the
    guard reads the same findings and the PR's own diff is unchanged (AUTHORIZATION_HOLDS; `requeue` reads both). An independent review or a main-failure lane is bound to its
    reviewed head and never moves."""
    words = [*([word] if word and word != "core" else []), str(number)]
    if entry.get("reviewed_head") or any(entry.get(lane) for lane in LANES) or entry.get("fix_forward"):
        return [], "its independent review or main-failure lane is bound to the old head; review the new head and queue it with the lane's options"
    auth = entry.get("guard_authorization") or {}
    if auth and not authorization_holds:
        return [], ("the diff guard reads other findings at the new head than the operator authorized; read them, then: "
                    f'sm queue add {" ".join(words)}{repair_flag(entry)} --expected-head {head} --authorize-guard "REASON"')
    argv = ["--expected-head", head, *(["--by-hand", made] if made else ["--updated-from", old])]
    if auth:
        argv += ["--authorize-guard", str(auth.get("reason") or "")]
    if entry.get("bead"):
        argv += ["--bead", str(entry["bead"])]
    for after in entry.get("after") or []:
        argv += ["--after", str(after)]
    return [*argv, *words], ""


def requeue(out: PrUpdated, entry: dict[str, Any], word: str, main: str) -> None:
    """Queue ENTRY again at the pushed head, into which MAIN was merged, with its flags; what the queue said goes into OUT."""
    from . import queue

    module = queue._queue()
    holds = True
    if auth := entry.get("guard_authorization"):
        words = " ".join([*([word] if word and word != "core" else []), str(out.number)])
        again = f'sm queue add {words}{repair_flag(entry)} --expected-head {out.after} --authorize-guard "REASON"'
        if not auth.get("own_diff"):  # bound to its old head only (recorded before u4fit, or its diff was unreadable)
            out.requeue_refused = ("the operator's guard authorization is bound to the old head (no digest of the PR's own diff): "
                                   f"it is dropped; read the diff at the new head, then: {again}")
            return
        if module.own_diff_digest(out.repo, out.after) != auth["own_diff"]:
            out.requeue_refused = ("the PR's own diff at the new head is not the one the operator authorized (a commit, a mode "
                                   "change or a conflict resolution changed it, or it cannot be read): the authorization is "
                                   f"dropped; read the diff, then: {again}")
            return
        found, _ = module.guard_findings(out.repo, str(out.number))
        holds = found is not None and module.findings_digest(found) == auth.get("digest")
    argv, why = requeue_argv(entry, word, out.number, out.after, holds, out.before, by_hand(out, main))
    if why:
        out.requeue_refused = why
        return
    flags = [w for w in argv if w.startswith("--") and w not in ("--updated-from", "--by-hand")]
    if auth:  # the audit line first, as the queue's own carry (rebind.carry): no carried authorization goes unaudited
        from .queue_lib import overrides

        audit = {"repo": out.repo, "pr": str(out.number), "old": str(auth.get("head") or ""), "new": out.after,
                 "base": "", "own_diff": auth.get("own_diff"), "authorized": auth.get("reason", "")}
        try:
            overrides.auto_audit("carry-guard-authorization", **audit, reason="sm pr update: its own merge of main, the own diff unchanged")
        except OSError as error:
            out.requeue_refused = f"the audit line of the carried guard authorization cannot be written ({error}): not queued; {again}"
            return
    done = queue._changed("add", ["add", *argv], [*([word] if word and word != "core" else []), str(out.number)])
    if done.exit:
        out.requeue_refused = "; ".join(done.errors) or f"sm queue add exit {done.exit}"
        if auth:  # the carry audited above did not happen
            overrides.auto_audit("carry-guard-authorization-refused", **audit, reason=out.requeue_refused)
        return
    out.requeued = "; ".join(done.lines) + (f" at {out.after[:8]}, kept: {', '.join(flags)}" if flags else f" at {out.after[:8]}")


def own_merges(git: Any, head: str, local: str, main: str) -> bool:
    """LOCAL is the PR head plus nothing but merges of origin/main this command made (subject SUBJECT, the second parent on
    origin/main): what an interrupted run leaves behind. A commit of any other kind is never pushed from here."""
    listed = git("log", "--first-parent", "--format=%P%x09%s", f"{head}..{local}")
    rows = [line.split("\t", 1) for line in str(listed.out).splitlines() if line.strip()]
    if listed.rc or not rows or git("merge-base", "--is-ancestor", head, local).rc:
        return False
    for parents, subject in ([*row, ""][:2] for row in rows):
        other = parents.split()
        if len(other) != 2 or subject != SUBJECT or git("merge-base", "--is-ancestor", other[1], main).rc:
            return False
    own = git("rev-list", "--count", f"{head}..{local}", f"^{main}")  # every commit beyond the head that main does not have
    return not own.rc and str(own.out).strip() == str(len(rows))


@native("pr update", writes=True, help=H(
    "Merge origin/main into a pull request's branch in a local worktree and push it: never GitHub's update-branch.",
    "Use when a PR is behind main (BEHIND), or a check needs main's newest commits; instead of `gh pr update-branch`.",
    "one merge commit `chore: merge origin/main` on the PR's branch (commit hooks run), pushed under the run lock through the "
    "push hooks; with --no-push only the local commit. A new worktree beside the main clone when none has the branch.",
    "sm pr update 109 --repo sm", "sm queue why (a queued PR is queued again at the new head), or sm why 109",
    "--repo: a short word (core, plugins, acme, sf, sm) or OWNER/NAME; default Core. Never forces, rebases or skips a hook;\n"
    "a conflict aborts the merge and names the files. A PR already containing origin/main is left alone. Stopped after\n"
    "the merge and before the push (a timeout under load)? Run it again: it pushes the merge commit it finds.\n"
    "A queued PR is queued again at the pushed head with its flags (--fixes-main and an --override with the red run each was\n"
    "given for, --bead, --after; an --override of a red main ends when another run makes main red now, and after a merge\n"
    "that somebody resolved or changed by hand both flags end as at any new head: the output says why; the operator's\n"
    "--authorize-guard when the guard reads the same findings and the PR's own diff, read by git, is unchanged; an\n"
    "authorization without that digest is dropped); the\n"
    "queue's gates run again. An independent review or a main-failure lane is bound to its head: it is not carried, and\n"
    "the output says what to run. An entry that `sm queue drop` took out during the push stays out. --no-requeue leaves the\n"
    "entry at the old head."))
def pr_update(number: int = typer.Argument(..., metavar="N", min=1, help="The pull request number."),
              repo: str | None = typer.Option(None, "--repo", metavar="REPO", help="The repository: core, plugins, acme, sf, sm or OWNER/NAME (default: Core)."),
              worktree: str | None = typer.Option(None, "--worktree", metavar="PATH", help="The worktree with the PR's branch checked out; default: found or added beside the main clone."),
              no_push: bool = typer.Option(False, "--no-push", help="Only make the local merge commit; push it yourself."),
              no_requeue: bool = typer.Option(False, "--no-requeue", help="Leave a queued PR's entry at the old head (the loop then reports the moved head)."),
              expected_head: str = typer.Option("", "--expected-head", metavar="SHA", help="Refuse unless the PR's head is exactly this commit (the queue passes its pin).")) -> PrUpdated:
    full, word = resolve_repo(repo)
    return update(runtime(), full, word, number, worktree, not no_push, not no_requeue, expected_head.strip())
