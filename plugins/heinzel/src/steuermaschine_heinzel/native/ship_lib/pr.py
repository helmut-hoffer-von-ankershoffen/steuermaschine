"""From a committed head in a worktree to a queued PR: checks, one push, the PR from a body file, then the ship step.

New code, not a move. The former route ran the repository's own `make pr` (scripts/pr.sh), which is not run on this
machine any more; its steps are done here, in its order, through the core's runner and the one GitHub client:

  1  the branch and its head SHA, resolved once; a work branch, a clean tree, a title of at most 72 characters, the
     worktree's origin is the repository the PR is opened on, a readable body (read once, into memory)
  2  the CI meta preflight of the local commits and the branch name, and the check of the TITLE and BODY that are
     about to be published (commit-message rule, confidential terms); the preflight area owns both. Publishing a
     confidential term is irreversible: a problem, or a check that could not be made (a refusal), ends here with
     nothing written. Nothing the user wrote is printed before this step passed; its lines name positions only.
     The branch and head are read again: moved means refused
  3  not behind origin/main; every commit of the head on origin/main was checked; the remote branch, if it exists,
     is contained in this head (nothing is rebased or forced). A read that GitHub does not answer is asked again
     (`steuermaschine.fetching`); when it never answers: exit 75, nothing pushed, the same command later
  4  the push check (main CI starved, release candidate): WAIT ends here with exit 75
  --- without --live the command stops here and prints what it would run ---
  5  ONE push of the checked commit under the run lock: `sm gate run --max-wait N -- git push origin SHA:refs/heads/BRANCH`
     (exit 75 when the lock is not free within the setting head_pr_lock_max_wait_seconds); HEAD moved meanwhile: no PR
  6  the PR: created through the GitHub client from a private copy of the checked body, or the open PR of the branch
     adopted; either is read back and shipped only when it is this repository's (no fork), on the branch, at the
     pushed SHA, into main; an adopted PR's title and body are checked as in step 2 and never printed
     An existing PR's number and the remote tip are recorded before pushing. If Git confirms the pushed tip while
     GitHub still reports an older head, one recheck can finish the readback. Otherwise exit 75 lets the same command
     resume by PR number. It does not push again after Git confirms the expected tip.
  6b the ownership record of the PR (`native/pr_owned.py`): focused admission of a later head for this PR accepts it
  7  the title read back (at most 72 characters)
  8  the ship step: guard, then queue (NEEDS_REVIEW is exit 2); with a reason, pinned to the pushed SHA

Different from the old route on purpose: no full local preflight (it never ran one: NO_PREFLIGHT=1), no rebase onto
a moved remote branch (refused instead), an existing PR keeps its title, no draft PRs, dry by default, and auto-merge
is never switched on: merging is the queue's job.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from steuermaschine import fetching, pushing
from steuermaschine.engine import Refuse
from steuermaschine.github.models import PullRequest, PullRequestDraft
from steuermaschine.protocols import Store

from ... import dropped_release
from ... import state as statedir
from .. import pr_owned
from ..flow_lib import names as flow_names
from ..flow_lib import record as flow_record
from ..flow_lib import words as flow_words
from ..queue_lib import auto_arm, direct, hzlib
from . import deps, push_failure, push_gate, repos
from .deps import Done

TITLE_MAX = 72
NOT_A_WORK_BRANCH = ("main", "master", "HEAD", "")
VIEW = "number,state,title,body," + pr_owned.IDENTITY_FIELDS.removeprefix("number,state,") + ",autoMergeRequest"
SHA = re.compile(r"[0-9a-f]{40}")
TIMED_OUT, GAVE_UP = 124, 75  # the run lock: stopped by its timeout; gave up waiting, nothing ran


class Stop(Exception):
    def __init__(self, code: int, text: str):
        self.code, self.text = code, text


def slug(url: str) -> str:
    """OWNER/NAME of a git remote URL (https, ssh or scp form), lower case; "" when it has no two path parts."""
    path = re.sub(r"^[a-z+]+://[^/]+/|^[^@/]+@[^:]+:", "", url.strip()).removesuffix("/").removesuffix(".git")
    parts = [p for p in path.split("/") if p]
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else ""


def confirmed_pr(forge: Any, git: Callable[..., Any], repo: str, number: int, branch: str, head: str, *, adopted: bool) -> dict[str, Any]:
    """Confirm the pinned PR with at most one extra read when the Git and GitHub views disagree."""
    pending = (f"PR #{number} is still reporting an older head or its head cannot be confirmed. Waiting for GitHub to show "
               f"the pushed {head[:8]}; it is not shipped. Run the same command again for this branch")

    def read() -> dict[str, Any]:
        view, why = forge.gh.try_json(["pr", "view", str(number), "-R", repo, "--json", VIEW], timeout=15, retry=False)
        if why or not isinstance(view, dict):
            if adopted:
                raise Stop(GAVE_UP, pending)
            raise Stop(1, f"the branch is pushed, but PR #{number} cannot be read back ({why or 'no answer'}); it is not shipped")
        wrong = pr_owned.identity_problems(view, repo, number, branch)
        if wrong:
            mismatch(", ".join(wrong))
        return view

    def mismatch(reason: str) -> None:
        if adopted:
            raise Stop(1, f"the original PR #{number} is {reason}; it is not shipped. Inspect that PR before publishing anything else")
        raise Stop(1, f"PR #{number} of the branch is {reason}; it is not shipped. The pushed head is {head[:8]}; "
                      f"publish it under a new branch name (git switch -c {branch}-2, then this command again)")

    def stale(view: dict[str, Any]) -> bool:
        actual = view.get("headRefOid")
        if actual == head:
            return False
        if adopted and (not isinstance(actual, str) or not SHA.fullmatch(actual)):
            raise Stop(GAVE_UP, pending)
        if not adopted or git("merge-base", "--is-ancestor", actual, head, timeout=5).rc:
            mismatch(f"not at the pushed head {head[:8]}")
        return True

    view = read()
    if not stale(view):
        return view
    ref = f"refs/heads/{branch}"
    remote = git("ls-remote", "--heads", "origin", ref, timeout=15)
    tip = remote.out.split()
    if remote.rc or len(tip) != 2 or tip[1] != ref or not SHA.fullmatch(tip[0]):
        raise Stop(GAVE_UP, pending)
    if tip[0] != head:
        raise Stop(1, f"origin/{branch} now points at {tip[0][:8]}, not the pushed {head[:8]}; PR #{number} is not shipped")
    view = read()
    if stale(view):
        raise Stop(GAVE_UP, pending)
    return view


def resume_existing_pr(forge: Any, repo: str, branch: str, pending: dict[str, Any], remote_sha: str, head: str) -> PullRequestDraft:
    number = pending.get("number")
    if type(number) is not int or number <= 0:
        raise Stop(1, "the recorded PR identity is invalid; nothing was pushed or shipped")
    if remote_sha != head:
        if not remote_sha:
            raise Stop(GAVE_UP, "cannot confirm the pushed branch during pending PR readback; run the same command again")
        if pending.get("pushed") or pending.get("before") != remote_sha:
            raise Stop(1, "the remote branch moved away from the recorded pre-push or pushed head; the PR is not shipped")
        view, why = forge.gh.try_json(["pr", "view", str(number), "-R", repo, "--json", VIEW], timeout=15, retry=False)
        if why or not isinstance(view, dict):
            raise Stop(GAVE_UP, f"cannot confirm the original PR #{number} before retrying the push")
        if wrong := pr_owned.identity_problems(view, repo, number, branch):
            raise Stop(1, f"the original PR #{number} is {', '.join(wrong)}; nothing was pushed or shipped")
        if view.get("headRefOid") != remote_sha:
            raise Stop(GAVE_UP, f"Git and GitHub disagree about the original PR #{number}; nothing was pushed")
    return PullRequestDraft(state="exists", pr=PullRequest(state="open", number=number, url=str(pending.get("url") or "")))


def unqueued_authorization(repo: str, head: str) -> str:
    """Why --authorize-guard is refused for a repository without a merge queue: its PR is merged by the tick's direct
    merge, which reads only an independent review of the head. Silently dropping the authorization left a flagged PR
    waiting with no word (steuermaschine #138, 2026-12-08)."""
    word = next((w for w, r in hzlib.QUEUE_ONLY.items() if r.lower() == repo.lower()), "")
    start = f"{repo} has no merge queue: `sm ship` cannot pass --authorize-guard to the merge of its PR; nothing was pushed or opened. Ship without --authorize-guard; "
    if word and not hzlib.requires_independent_review(repo):  # no review rule here: only the operator's queue entry clears a flag
        return start + f'for a PR the diff guard flags the operator then queues it by hand: sm queue add {word} N --expected-head {head} --authorize-guard "REASON"'
    return start + f"a PR the diff guard flags then needs an independent review (sm review dispatch N -R {repo} --live)"


def unholdable(repo: str) -> str:
    """Why `--hold` cannot hold a PR of REPO ("" when it can)."""
    if repos.queued(repo):
        return f"--hold is for a repository without a merge queue; {repo} has one: --no-queue opens the PR and queues nothing. Nothing was pushed"
    if not direct.release_command(repo, "N"):
        return f"--hold: sm queue add has no word for {repo} that could release the PR again; --no-queue leaves it open. Nothing was pushed"
    return ""


def hold_now(store: Store, clock: Any, repo: str, head: str, number: int | None, branch: str) -> None:
    """Record the hold; on an open PR also the label and auto-merge off. Any part that fails stops the command."""
    try:
        direct.hold(store, clock, repo, head, number=number, branch=branch)
    except direct.HoldFailed as error:
        raise Stop(1, str(error)) from None
    if number is None:
        return
    if not direct.mark(repo, number):
        raise Stop(1, f"PR #{number} is held on this Mac, but the label {direct.LABEL} could not be put on it: run this command again")
    view = hzlib.ghj("pr", "view", str(number), "-R", repo, "--json", "state,autoMergeRequest", default=None)
    if not isinstance(view, dict) or view.get("state") != "OPEN":
        raise Stop(1, f"PR #{number} is not open or cannot be read: it may have merged before the hold (sm why {number})")
    if view.get("autoMergeRequest") and not auto_arm.disarm(repo, str(number)):
        raise Stop(1, f"PR #{number} is held here, but its auto-merge on GitHub could not be switched off: gh pr merge {number} -R {repo} --disable-auto")


def in_queue(repo: str, number: int) -> bool:
    from .. import queue as area

    items = area._queue().load().get("items", [])
    return any(str(i.get("pr")) == str(number) and str(i.get("repo")).lower() == repo.lower() and i.get("status") == "queued" for i in items)


def guard_only(key: str, lines: list[str], say: Callable[[str], None], record: Callable[[str], None]) -> Done:
    """The ship step without the queue (`--no-queue`): the diff guard's verdict on the open PR, recorded for a later ship."""
    say(f"guard {key} (--no-queue: the PR is not queued)")
    found = deps.captured(hzlib.load("diff_guard").main, key.split())
    verdict = (found.stdout + found.stderr).rstrip("\n").splitlines()
    passed = bool(verdict) and verdict[0].startswith("PASS")
    lines.extend(verdict[:1] if passed else [f"NEEDS_REVIEW {key}", *verdict[:6]])
    lines.append(key.split()[-1])
    record("done" if passed else "needs_review")
    return Done(0 if passed else 2, "".join(f"{line}\n" for line in lines))


def open_pr(worktree: Path, bead: str, title: str, body_file: Path | None, reason: str | None, *, commands, forge, live: bool, store: Store,
            max_wait: int = 1800, critical: bool = False, queue: bool = True, authorize: str | None = None, hold: bool = False, clock: Any = None) -> Done:
    """Run the route. `commands` is the core's process runner, `forge` the GitHub provider (`create_pr`, `.gh`).

    No text the user gave (title, body, branch name, commit subjects) and no text of an adopted PR is printed before
    the checks have passed, and a problem line names where a text is, never the text. The head is resolved once,
    before the checks; what is pushed is that commit (`SHA:refs/heads/BRANCH`), the PR body is the checked text
    (a private copy written after the check), and the PR is shipped only when it is this repository's, on that
    branch, at that commit, into main. `queue=False` (`--no-queue`): the diff guard runs and the PR stays out of the
    queue (exit 0 PASS, 2 NEEDS_REVIEW); a later ship of the same head queues it.
    `hold` (`--hold`, a repository without a merge queue): the PR is opened and held: the queue loop and `sm queue auto`
    leave it open, later heads too, until `sm queue add WORD N --expected-head SHA` releases it.
    `critical`: the head is a declared focus head: its push goes ahead of the other fast checks. A release/* push is a full,
    exclusive run under the load bars; every other push is a fast check (beside others, at any load)."""
    lines: list[str] = []
    worktree = Path(worktree).expanduser().resolve()

    def say(text: str) -> None:
        lines.append(f"head pr: {text}")

    def git(*args: str, timeout: float = 120) -> Any:
        return commands.run(["git", "-C", str(worktree), *args], timeout=timeout)

    def need(done: Any, what: str, code: int = 1) -> str:
        if done.rc:
            raise Stop(code, f"{what}: {(done.err or done.out).strip()[:400]}")
        return str(done.out.strip())

    def asked(what: str, *args: str) -> Any:
        """A read of origin, asked again when GitHub does not answer. When it never does, the ship waits: the checks are kept."""
        done = fetching.fetch(["git", "-C", str(worktree), *args], run=commands.run)
        if done.lost:
            raise Stop(GAVE_UP, f"{what}: {done.lost}; this run pushed nothing. Run the same command again later")
        return done

    def where() -> tuple[str, str]:
        return (need(git("rev-parse", "--abbrev-ref", "HEAD"), f"{worktree} is not a git worktree", 2),
                need(git("rev-parse", "HEAD"), "cannot read HEAD"))

    with tempfile.TemporaryDirectory(prefix="head-pr-") as private:
        try:
            branch, head = where()  # resolved once: everything below is checked against, and pushes, this commit
            if branch in NOT_A_WORK_BRANCH:
                raise Stop(1, f"refusing: branch is '{branch}', not a work branch")
            dirty = need(git("status", "--porcelain"), "git status failed")
            if dirty:
                raise Stop(1, f"refusing: uncommitted changes ({len(dirty.splitlines())} paths; untracked files count), commit or remove them first (git status)")
            if len(title) > TITLE_MAX:
                raise Stop(1, f"title is {len(title)} chars, the limit is {TITLE_MAX}")
            repo, why = forge.gh.repo()
            if why:
                raise Stop(2, f"cannot tell the repository of the PR: {why}")
            origin = slug(need(git("remote", "get-url", "origin"), "the worktree has no remote origin", 2))
            if origin != repo.lower():
                raise Stop(2, f"the worktree's origin is not {repo}, the repository the PR would be opened on; nothing was pushed (setting repo, or the right worktree)")
            if repo.lower() == hzlib.CORE.lower() and (retired := dropped_release.dropped_heads(statedir.root()).get(head)):
                raise Stop(1, retired.reason())
            if hold and (why := unholdable(repo)):
                raise Stop(2, why)
            if repos.queued(repo):
                try:
                    repos.pr_key(repo, 1)  # refuse before publishing if the ship step cannot name this repository
                except ValueError as error:
                    raise Stop(2, f"{error}; nothing was pushed or opened") from None
            elif authorize is not None:
                raise Stop(2, unqueued_authorization(repo, head))
            if body_file is None:
                body = f"Bead {bead}.\n"
            else:
                try:
                    body = Path(body_file).expanduser().read_text()
                except (OSError, UnicodeDecodeError) as error:
                    raise Stop(2, f"the body file {body_file} cannot be read: {error}") from None
            if not body.strip():
                raise Stop(2, f"the body file {body_file} is empty")
            try:
                problems, checked = deps.commit_meta(worktree, ref=branch)
                if problems:
                    raise Stop(1, "fix the CI meta problems BEFORE pushing (they cost a full CI attempt); nothing was pushed or opened:\n  " + "\n  ".join(problems))
                published = deps.texts_problems(worktree, title, body)
            except Refuse as refused:
                raise Stop(1, f"{refused}; nothing was pushed or opened") from None
            if published:
                raise Stop(1, "the title or body must not be published as it is; nothing was pushed or opened:\n  " + "\n  ".join(published))
            if where() != (branch, head):
                raise Stop(1, "the branch or its head moved while it was checked; nothing was pushed or opened. Run this command again")
            say(f"CI meta preflight clean; title and body may be published; branch {branch} at {head[:8]}")
            body_copy = Path(private) / "body.md"  # what gh reads is the checked text, not the user's file
            body_copy.write_text(body)
            need(asked("cannot fetch origin/main", "fetch", "--quiet", "origin", "main"), "cannot fetch origin/main", 2)
            if git("merge-base", "--is-ancestor", "origin/main", head).rc:
                raise Stop(2, "behind origin/main: bring main into the branch first; nothing was pushed")
            ahead = need(git("rev-list", "--count", f"origin/main..{head}"), "cannot count the commits of the head", 2)
            if not ahead.isdigit() or not 0 < int(ahead) <= checked:
                raise Stop(1, f"the head has {ahead} commits on origin/main, the CI meta preflight checked {checked}: not every commit was checked; nothing was pushed")
            pending = pr_owned.pending_pr(store, repo, branch, head)
            remote_result = asked("cannot read the remote branch", "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
            if pending and remote_result.rc:
                raise Stop(GAVE_UP, "cannot confirm the pushed branch during pending PR readback; run the same command again")
            remote = need(remote_result, "cannot read the remote branch", 2)
            verified_remote = remote.split() == [head, f"refs/heads/{branch}"]
            ref = remote.split()
            if ref and (len(ref) != 2 or ref[1] != f"refs/heads/{branch}" or not SHA.fullmatch(ref[0])):
                raise Stop(GAVE_UP if pending else 2, "cannot confirm the exact remote branch; nothing was pushed")
            remote_sha = ref[0] if ref else ""
            if remote_sha:
                if remote_sha != head:
                    need(asked("cannot fetch the remote branch", "fetch", "--quiet", "origin", branch), "cannot fetch the remote branch", 2)
                    if git("merge-base", "--is-ancestor", remote_sha, head).rc:
                        raise Stop(2, f"origin/{branch} ({remote_sha[:8]}) has commits this head does not contain (rewritten here, or updated there). "
                                      "This command never rebases and never forces. Nothing was pushed. Either bring them in "
                                      f"(git merge origin/{branch}, then this command again), or publish this head under a new name, which opens a "
                                      f"new PR (git switch -c {branch}-2, then this command again; close the old PR)")
            say(f"head {head[:8]} contains origin/main" + (" and the remote branch" if remote else "; the branch is new on the remote"))
            if not (pending and verified_remote):
                code, gate = push_gate.check(branch)
                lines.extend(gate)
                if code:
                    raise Stop(code, f"DO NOT PUSH now. Commit locally, batch commits into ONE push, retry: sm head pr {bead} \"{title}\"")
            release = branch.startswith("release/")  # a release push keeps the machine to itself: a full, exclusive run
            push = [*deps.gate(max_wait, exclusive=release, priority=2 if critical else 0), "git", "push", "origin", f"{head}:refs/heads/{branch}"]
            if pending:
                planned = resume_existing_pr(forge, repo, branch, pending, remote_sha, head)
            else:
                planned = forge.create_pr(branch, title, str(body_copy), live=False)
            if str(planned.state).startswith("unknown"):
                raise Stop(1, f"cannot tell whether {branch} has a pull request: {planned.state}; nothing was pushed")
            if hold and planned.pr is not None and in_queue(repo, planned.pr.number):
                words = direct.release_command(repo, planned.pr.number).split()[3:5]
                raise Stop(1, f"PR #{planned.pr.number} is in the merge queue already, nothing was pushed: sm queue drop {' '.join(words)}, then this command again")
            if not live:
                say("dry run; with --live it would run, in this order:")
                say("  " + " ".join(["sm", *push[3:]]) + f"   (in {worktree})")
                say("  " + (planned.would_run if planned.state == "dry_run" else f"adopt the open PR #{planned.pr.number if planned.pr else '?'} of the branch, if it is this repository's at {head[:8]}"))
                say("  the ship step: guard, then queue" + (f" as reviewed, pinned to {head[:8]}" if reason else "")
                    + (f" with the operator's guard authorization, pinned to {head[:8]}" if authorize else ""))
                return Done(0, "".join(f"{line}\n" for line in lines))
            if hold:  # before the push and its wait for the run lock: a green PR merges meanwhile
                hold_now(store, clock, repo, head, planned.pr.number if planned.pr else None, branch)
            how = "; release: a full run, exclusive, on an idle machine" if release else "; critical path: ahead of the other pushes" if critical else ""
            if planned.pr is not None and not pending:
                pending = {"number": planned.pr.number, "url": planned.pr.url, "before": remote_sha}
                pr_owned.save_pending(store, repo, branch, head, pending)
            if verified_remote and planned.pr is not None:
                say(f"origin/{branch} already has {head[:8]}; no push needed")
            else:
                say(f"one push of {head[:8]} under the run lock (waits at most {max_wait}s{how})")
                pushed = pushing.push(push, run=commands.run, where=worktree, sha=head, ref=f"refs/heads/{branch}", before=remote_sha, timeout=max_wait + 3600)
                for note in pushed.notes:
                    say(note)
                lines.extend((pushed.out + pushed.err).strip().splitlines())
                if pushed.rc == GAVE_UP:
                    raise Stop(GAVE_UP, f"the run lock was not free within {max_wait}s (setting head_pr_lock_max_wait_seconds); nothing was pushed. Run this command again later")
                if pushed.refused:
                    raise Stop(pushed.rc, pushed.refused)
                if pushed.lost:
                    raise Stop(pushed.rc, f"{pushed.lost}; no PR was opened. No check refused the push: run this command again")
                if pushed.rc:
                    why = push_failure.digest(f"{pushed.out}\n{pushed.err}")
                    raise Stop(pushed.rc, f"the push exited {pushed.rc}; no PR was opened" + (f": {why}" if why else ""))
                if pending:
                    pending = {**pending, "pushed": True}
                    pr_owned.save_pending(store, repo, branch, head, pending)
            if where() != (branch, head):
                raise Stop(1, f"HEAD moved while this command waited for the run lock; the checked head {head[:8]} was pushed, nothing else. No PR was opened: "
                              "run this command again for the new head")
            made = planned if planned.pr is not None else forge.create_pr(branch, title, str(body_copy), live=True)
            if made.pr is None or made.pr.number <= 0:
                raise Stop(1, f"the branch is pushed but the PR was not opened: {made.state}")
            number = made.pr.number
            if hold and planned.pr is None:  # the branch was held until now; the open PR carries the label
                hold_now(store, clock, repo, head, number, branch)
            if not pending:
                pending = {"number": number, "url": made.pr.url, "before": remote_sha, "pushed": True}
                pr_owned.save_pending(store, repo, branch, head, pending)
            view = confirmed_pr(forge, git, repo, number, branch, head, adopted=made.state != "created")
            pr_owned.record(repo, number, branch, head, "created" if made.state == "created" else "adopted")  # m598: a later head may update it
            says = flow_words.said(body) if made.state == "created" else ""  # only of the text checked above; an adopted one is checked below
            flow_record.write("review", repo=flow_names.word(repo), pr_repository=repo.lower(), pr=number, branch=branch, sha=head, bead=bead, title=title, says=says, folder=str(worktree))
            got = str(view.get("title") or "")
            if made.state == "created":
                say(f"PR #{number} opened: {made.pr.url}")
                if got != title:
                    raise Stop(1, f"PR #{number} opened, but its title reads back different from the checked one; it is not shipped")
            else:
                say(f"PR #{number} exists and is adopted: {made.pr.url}")
                try:
                    adopted = deps.texts_problems(worktree, got, str(view.get("body") or ""))
                except Refuse as refused:
                    raise Stop(1, f"{refused}; PR #{number} is not shipped") from None
                if adopted:
                    raise Stop(1, f"the title or body of the open PR #{number} must not be merged as it is; it is not shipped (gh pr edit {number}, then this command again):\n  "
                                  + "\n  ".join(adopted))
                say("its title and body are checked; they stay as they are")
                if view.get("autoMergeRequest"):
                    say("note: auto-merge is already on for this PR (this command did not switch it on)")
            say(f"title read back ({len(got)} chars)")
            if not got or len(got) > TITLE_MAX:
                raise Stop(1, f"PR #{number} opened but title read back as {len(got)} chars (limit {TITLE_MAX}); fix the title, then: sm head ship {number}")
            if not repos.queued(repo):  # no merge queue here: the PR merges when CI and the Gate review are green
                if why := direct.refusal(store, repo, number):
                    if why.startswith(direct.UNREADABLE):
                        raise Stop(1, why)
                    say(f"PR #{number} is held{'' if hold else ' since an earlier sm ship --hold'}: nothing of sm merges it until {direct.release_command(repo, number, head)}")
                elif queue:
                    direct.remember(store, repo, number, head)
                    say(f"{repo} has no merge queue: the queue loop squashes PR #{number} when its required checks are green (by hand: sm queue auto --live)")
                else:
                    say(f"{repo} has no merge queue and --no-queue: PR #{number} stays open")
                lines.append(str(number))
                pr_owned.save_pending(store, repo, branch, head, pending)
                return Done(0, "".join(f"{line}\n" for line in lines))
            if not queue:
                return guard_only(repos.pr_key(repo, number), lines, say, lambda guard: pr_owned.save_pending(store, repo, branch, head, {**pending, "guard": guard}))
            say(f"ship {number}")
            shipped = deps.ship(repos.pr_key(repo, number), reason or "", head, authorize)
            lines.extend(shipped.stdout.splitlines())
            lines.append(str(number))
            if shipped.returncode == 0 or "NEEDS_REVIEW" in shipped.stdout:
                guard = "done" if shipped.returncode == 0 else "needs_review"
                pr_owned.save_pending(store, repo, branch, head, {**pending, "guard": guard})
            return Done(shipped.returncode, "".join(f"{line}\n" for line in lines), shipped.stderr)
        except Stop as stop:
            return Done(stop.code, "".join(f"{line}\n" for line in lines), f"head pr: {stop.text}\n")
