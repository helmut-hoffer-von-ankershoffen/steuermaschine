"""`sm release rc-follow [VERSION]`: carry a release candidate cut on its release branch from the dispatch to the
published pre-release (setting `rc_path` = "branch"; Core ADR 0114). Main is not frozen and gets no commit.

`sm release build` dispatches Core's cut and starts this command detached; the queue tick starts it again while a request is
open, so a stopped process or a restarted Mac loses nothing. One process per version (the store lock). It

- waits for the tag Core's cut pushes; a cut run that failed, or ended green without a tag, fails the request;
- proves the tag's origin with Core main's scripts (`rc_branch.proof`) before anything of the tag is checked out or built;
- then archives the iPhone app at once, beside Publish, and uploads it when the pre-release is published (`release_ios.Stage`);
- approves the macOS signing of the tag's Publish run when `rc_branch.mismatch` finds nothing (`signing.approve_candidate`);
- ends when the pre-release is public. Acceptance is Core's own tail; the queue's release watch alarms when it is red.

A request is `cutting` until the tag exists, then `tagged`, then `published` or `failed`; `nothing` when Core's cut found no
newer tested commit (no alarm, the timer asks again). While one is `cutting` the RC timer cuts nothing; a `tagged` one does
not hold the next cut. A failure, a crash of this command and two hours without a publication raise the ALERT
`rc-branch-failed`, and the timer waits until it is acknowledged. A failed cut run is told with its step and its last words
(`release_lib/cut_failure.py`); when GitHub was the cause, the live timer asks for the cut once more and there is no ALERT,
unless the request before it ended the same way or GitHub does not show whether the tag is there. `sm release resume VERSION --republish --reason R` publishes the
same tag of a failed one again (`republish`): the failed jobs of its Publish run, then this command with every check as before. A tag whose origin is refused raises `rc-branch-refused`
at once, one nobody asked for `rc-tag-unasked`.

Review unit: this file and `release_lib/rc_branch.py`.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import typer

from steuermaschine import WAITING
from steuermaschine.engine import Refuse, Wait
from steuermaschine.github import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import live_changed, native, runtime, writers_paused
from steuermaschine.protocols import Busy

from .. import state as statedir
from . import release_ios
from .release_ci import client
from .release_lib import cut_failure, rc, rc_branch, signing, stage
from .release_lib.binding import core_repo

POLL_SECONDS = 30
LOCK_SECONDS = 120
LIMIT_SECONDS = 2 * 3600  # Core's cut waits up to 20 min for a tested base, Publish takes about 10
GREEN_WITHOUT_TAG = 3  # looks after a green cut run before "no tag" counts: GitHub may show the run first
UNREAD = 5  # looks after a failed cut run before it is told without its words or the tags: GitHub may write the log later
ALARM, REFUSED, UNASKED = "rc-branch-failed", "rc-branch-refused", "rc-tag-unasked"
SEEN_KIND = "release.rc-tags"
LOG = "rc-follow.log"


class RcFollowed(Model):
    """What became of one candidate. Exit 0 published or nothing to follow, 1 failed, 75 another process follows it."""

    version: str = ""
    state: str = ""
    exit: int = 0
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


def mark(store: Any, candidate: str, **fields: Any) -> None:
    """Write FIELDS on the newest request of CANDIDATE; a dispatch that holds the lock right now is waited out.

    Raises:
        Busy: The lock stayed held for LOCK_SECONDS.
    """
    clock = runtime().providers.clock
    until = clock.now() + LOCK_SECONDS
    while True:
        try:
            with store.lock(rc.REQUEST_KIND):
                data = store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}
                row = next((r for r in data.get("requests") or [] if r.get("version") == candidate), None)
                if row is not None:
                    row.update(fields)
                    store.save(rc.REQUEST_KIND, rc.REQUEST_KEY, data)
                return
        except Busy:
            if clock.now() >= until:
                raise
            clock.sleep(1)


def failed(gh: Gh, path: str, what: str) -> str:
    """Why the newest run of the listing PATH ended without success ('' while it runs, is green or cannot be read)."""
    data, _ = gh.try_json(["api", path])
    rows = data.get("workflow_runs") if isinstance(data, dict) else None
    newest = max((r for r in rows or [] if isinstance(r, dict)), key=lambda r: int(r.get("id") or 0), default={})
    if newest.get("status") != "completed" or newest.get("conclusion") == "success":
        return ""
    return f"{what} run {newest.get('id')} ended {newest.get('conclusion')}"


def cut_run(gh: Gh, repo: str, since: str) -> tuple[int, str]:
    """(run, conclusion) of the first cut dispatched at SINCE or later; "" while it runs or cannot be read."""
    path = f"repos/{repo}/actions/workflows/{rc.CUT_WORKFLOW}/runs?branch=main&event=workflow_dispatch&created=%3E%3D{since}&per_page=20"
    data, _ = gh.try_json(["api", path])
    rows = data.get("workflow_runs") if isinstance(data, dict) else None
    first = min((r for r in rows or [] if isinstance(r, dict)), key=lambda r: int(r.get("id") or 0), default={})
    return int(first.get("id") or 0), str(first.get("conclusion") or "") if first.get("status") == "completed" else ""


def nothing_new(gh: Gh, repo: str, run: int) -> bool:
    """The green cut RUN printed a plan with `nothing`: the newest release already holds the newest tested base."""
    done = gh.run(["run", "view", str(run), "-R", repo, "--log"])
    return not done.rc and '"nothing":' in done.out


def numbered(tags: list[str], version: str) -> str:
    """The first of the candidate TAGS above VERSION, of its own kind of number ('' when none): Core numbers the candidate itself."""
    kind = stage.plain if stage.plain(version) else rc.is_rc
    return min((t.removeprefix("v") for t in tags if kind(t) and rc.key(t) > rc.key(version)), key=rc.key, default="")


def deadline(request: dict[str, Any], now: float) -> float:
    """LIMIT_SECONDS after the request, or after its tag was published again, however often the follower was started again."""
    asked = rc.epoch((request.get("republished") or {}).get("at") or request.get("at"))
    return (now if asked is None else asked) + LIMIT_SECONDS


class Follower:
    """One look after another at one candidate until it is published, failed or found to hold nothing new."""

    def __init__(self, gh: Gh, repo: str, request: dict[str, Any], say: Any) -> None:
        rt = runtime()
        self.gh, self.repo, self.request, self.say = gh, repo, request, say
        self.commands, self.core = rt.providers.commands, rc_branch.core_repository(rt.settings)
        self.clock, self.store = rt.providers.clock, rt.providers.store
        self.version, self.green, self.proven, self.prove_at = str(request["version"]), 0, "", 0.0
        self.unread, self.github = 0, 0  # looks at a failed cut run without its words; the cut run that GitHub ended
        self.told: dict[str, float] = {}
        self.testflight = release_ios.Stage()

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    def get(self, path: str) -> Any:
        return self.gh.try_json(["api", f"repos/{self.repo}/{path}"])[0]

    def ghj(self, *args: str, default: Any = None) -> Any:
        data, _ = self.gh.try_json(list(args))
        return default if data is None else data

    def write(self, *args: str) -> tuple[int, str]:
        done = self.gh.run(list(args), retry=False)
        return done.rc, done.out or done.err

    @contextlib.contextmanager
    def pause(self) -> Iterator[None]:
        """Wait without the writers' lock, so that the live sm can be switched, and end when it was (exit 75): the request
        stays open and the queue tick starts the follower of the new version. Not once the TestFlight step has begun: its
        archive ends with this process, so this version follows the candidate to its publication. The step's thread takes
        the lock for each receipt itself (`release_ios.Stage`)."""
        try:
            with writers_paused():
                yield
        finally:  # first of all, also after a refusal: this version writes nothing any more
            if live_changed() and not self.testflight.started:
                raise Wait(f"another sm is live now: this version stops following {self.tag}; its request stays open", "the queue tick, which starts the follower again")

    def refused(self, why: str) -> None:
        """Said and pushed at once: until a person looks, nothing of this tag is signed or built here."""
        from .queue_lib import wire

        wire.raise_alarm(REFUSED, "ALERT", f"BUILD NOT TRUSTED: {self.tag}: {why}; its signing is not approved and TestFlight not started; it is checked again "
                         f"every {int(signing.CHECK_AGAIN // 60)} min; sm why {self.version}")

    def cut(self) -> tuple[str, str] | None:
        """Before the tag: (state, why) once the cut ended without one, None while it runs or when the tag is there."""
        if isinstance(self.get(f"git/ref/tags/{self.tag}"), dict):
            self.tagged(self.version)
            return None
        run, conclusion = cut_run(self.gh, self.repo, str(self.request["at"]))
        if not conclusion:
            return None
        if conclusion != "success":
            return self.cut_failed(run, conclusion)
        if nothing_new(self.gh, self.repo, run):
            return rc.NOTHING, "the newest tested commit of main is in the newest release already"
        if other := numbered(rc.tags(self.gh, self.repo)[0], self.version):  # a leftover release branch: Core took a later number
            self.say(f"Core's cut numbered it {other}, not {self.version}")
            self.tagged(other)
            return None
        self.green += 1
        return (rc.FAILED, f"Core's cut run {run} ended green and pushed no tag for {self.version}: a dry run") if self.green >= GREEN_WITHOUT_TAG else None

    def cut_failed(self, run: int, conclusion: str) -> tuple[str, str] | None:
        """(failed, why) with the words of the failed step; None while GitHub does not show them or the tags, and when the tag is
        there: a push can arrive though its answer is lost. Only a GitHub that shows no such tag lets the timer ask again."""
        tags, unread = rc.tags(self.gh, self.repo)
        if pushed := self.version if self.tag in tags else numbered(tags, self.version):
            self.say(f"Core's cut run {run} ended {conclusion}, but its tag is there")
            self.tagged(pushed)
            return None
        found = cut_failure.read(self.gh, self.repo, run)
        if (unread or found is None) and self.unread < UNREAD:
            self.unread += 1
            return None
        self.github = run if found and found.github and not unread else 0
        words = "its log cannot be read" if found is None else found.why
        if unread:
            words += f"; whether {self.tag} was pushed cannot be read: {unread}"
        return rc.FAILED, f"Core's cut run {run} ended {conclusion}" + (f" ({words})" if words else "")

    def tagged(self, version: str) -> None:
        mark(self.store, self.version, version=version, state=rc.TAGGED, tagged=True)
        self.request.update(version=version, state=rc.TAGGED)
        self.version = version
        self.say(f"ok   {self.tag} is tagged on release/{self.tag}")

    def prove(self) -> None:
        """The tag's origin, asked again every CHECK_AGAIN seconds after a refusal; proven, the TestFlight archive starts."""
        from .queue_lib import wire

        if self.proven or self.clock.now() < self.prove_at:
            return
        try:
            self.proven = rc_branch.proof(self.tag, self.repo, self.get, self.commands, self.core, self.say, self.pause)
        except rc_branch.NotYet:
            return
        except rc_branch.Refused as refusal:
            self.prove_at = self.clock.now() + signing.CHECK_AGAIN
            self.say(f"{self.tag} is not trusted: {refusal}")
            self.refused(str(refusal))
            return
        wire.clear_alarm(REFUSED)
        self.say(f"ok   {self.tag} at {self.proven[:9]} is Core's own cut")
        self.testflight.start(self.version, self.proven)

    def publish(self) -> tuple[str, str] | None:
        """From the tag: (state, why) once the pre-release is public or its Publish run failed."""
        from .queue_lib import wire

        self.prove()
        release = self.get(f"releases/tags/{self.tag}")
        if isinstance(release, dict) and release.get("published_at") and not release.get("draft"):
            if self.proven:
                self.testflight.at_published(self.version)
            return rc.PUBLISHED, ""
        # the approval asks for the whole proof again, with the run that waits; once GitHub took it, an earlier refusal is over
        if self.proven and signing.approve_candidate(self.tag, self.repo, self.write, self.ghj, self.say, self.told, self.commands, self.core, self.clock.now(), self.refused):
            wire.clear_alarm(REFUSED)
        why = failed(self.gh, f"repos/{self.repo}/actions/workflows/publish.yml/runs?branch={self.tag}&event=push&per_page=5", f"the Publish run of {self.tag}:")
        return (rc.FAILED, f"{why}; once its cause is gone: sm release resume {self.version} --republish --reason REASON (the same tag, only the failed jobs), "
                           "or sm release build cuts the next number") if why else None

    def run(self) -> tuple[str, str]:
        until = deadline(self.request, self.clock.now())
        try:
            while True:
                found = self.publish() if self.request.get("state") == rc.TAGGED else self.cut()
                if found is not None:
                    return found
                if self.clock.now() >= until:
                    has = "tagged" if self.request.get("state") == rc.TAGGED else "no tag yet"
                    return rc.FAILED, f"not published within {LIMIT_SECONDS // 3600} h of the request ({has})"
                with self.pause():
                    self.clock.sleep(POLL_SECONDS)
        finally:
            with writers_paused():  # Apple's processing may take an hour
                lines = self.testflight.lines()
            for line in lines:
                self.say(line)


def again(rt: Any, row: dict[str, Any]) -> bool:
    """Whether the timer asks once more for the cut of ROW, which GitHub ended: it is live on this path, and the request before
    ROW did not end the same way."""
    if rt.settings.get("rc_timer") != "live" or rt.settings.get("rc_path") != "branch":
        return False
    rows = (rt.providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}).get("requests") or []
    older = [r for r in rows if isinstance(r, dict) and r.get("state") and str(r.get("at") or "") < str(row.get("at") or "")]
    return not (older and older[0].get("state") == rc.FAILED and older[0].get("github"))


def unasked_tags(rt: Any) -> list[str]:
    """The queue tick on the branch path: an ALERT for each candidate tag off main that no request here asked for (the
    deploy key was used elsewhere, or a cut was dispatched by hand). The tags of the first look only count as known."""
    from .queue_lib import wire

    store, repo = rt.providers.store, core_repo()
    gh = Gh(rt.providers.commands, repo=repo, timeout=20.0, clock=rt.providers.clock)
    tags, why = rc.tags(gh, repo)
    if why:
        return [f"rc follow: the candidate tags could not be read ({why})"]
    plain = {t for t in tags if stage.plain(t)}  # a release's tag, or a candidate's with a plain number: where it was cut tells
    found = {t for t in tags if rc.is_rc(t)} | plain
    kept = store.load(SEEN_KIND, rc.REQUEST_KEY) or {}
    seen = kept.get("tags")
    data = store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}
    if not isinstance(seen, list):
        store.save(SEEN_KIND, rc.REQUEST_KEY, {"tags": sorted(found), "plain": True})
        return []
    if not kept.get("plain"):  # the record of an older sm: it never looked at plain numbers, so this look only learns them
        seen = [*seen, *plain]
    if any(r["state"] == rc.CUTTING for r in rc.open_requests(data)):
        return []  # its follower may not know its number yet
    # a request that ended before its tag (nothing new, a failed cut) asked for no tag: its number may be used by anyone
    known, lines = set(seen) | {f"v{r.get('version')}" for r in data.get("requests") or [] if r.get("tagged")}, []

    def get(path: str) -> Any:
        return gh.try_json(["api", f"repos/{repo}/{path}"])[0]

    for tag in sorted(found - known, key=rc.key):
        reviewed = rc_branch.on_main(commit := rc_branch.tag_commit(tag, get), get)
        if reviewed is None:
            found.discard(tag)  # unreadable: looked at again
        elif not reviewed:  # on main: the older path's own release
            wire.raise_alarm(f"{UNASKED}:{tag}", "ALERT", f"BUILD TAG NOBODY ASKED FOR: {tag} at {commit[:9]} is off main and no `sm release build` here requested it: a cut "
                             f"dispatched by hand, or the deploy key was used elsewhere. Its signing is not approved here; sm why {tag.removeprefix('v')}")
            lines.append(f"rc follow: {tag} was requested by nobody here: ALERT {UNASKED}:{tag}")
    store.save(SEEN_KIND, rc.REQUEST_KEY, {"tags": sorted(found | set(seen)), "plain": True})
    return lines


def tagged_request(store: Any, version: str) -> dict[str, Any]:
    """The newest request of VERSION whose cut on a release branch got its tag; {} when nobody here asked for one."""
    data = (store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) or {}) if store is not None else {}
    return next((r for r in data.get("requests") or [] if isinstance(r, dict) and r.get("version") == version and r.get("tagged")), {})


STARTS = 20  # looks, POLL_SECONDS apart, until GitHub shows the rerun


def republish(version: str, reason: str, unpublished: Callable[[], None]) -> list[str]:
    """Publish the same tag of a failed candidate again: the failed jobs of its Publish run, and the request open for the follower,
    which proves the tag's origin and approves the signing by the same checks as the first time. UNPUBLISHED raises when any
    surface has the version already.

    Raises:
        Refuse: It is public, its run cannot be rerun, or it never failed.
        Busy: A follower is at it.
        Wait: GitHub cannot be read, or does not show the rerun yet; the same command goes on.
    """
    rt = runtime()
    store, gh, repo, tag = rt.providers.store, client(), core_repo(), f"v{version}"
    path = f"actions/workflows/publish.yml/runs?branch={tag}&event=push&per_page=20"

    def publish_run() -> dict[str, Any]:
        data, why = gh.api(path)
        rows = data.get("workflow_runs") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise Wait(f"the Publish runs of {tag} cannot be read ({why or 'no list'})", "GitHub")
        if len(rows) != 1 or type(rows[0].get("run_attempt")) is not int:
            raise Refuse(f"{tag} has {len(rows)} Publish runs of its tag, not exactly one, so none can be resumed", "sm release build")
        return dict(rows[0])

    with store.lock(lock_name(version)):
        unpublished()
        out, why = rc.out_now(gh, repo, store.load(rc.REQUEST_KIND, rc.REQUEST_KEY))
        if why:
            raise Wait(f"whether a newer build is out cannot be read ({why})", "GitHub")
        versions = [t.removeprefix("v") for t in out if re.fullmatch(rc.RC.pattern + "|" + rc.FINAL.pattern, t)]
        if (newest := max(versions, key=rc.key, default=version)) and rc.key(newest) > rc.key(version):
            raise Refuse(f"v{newest} is out or on its way: {tag} published after it would be the newest build on TestFlight, with the older content", f"sm why {newest}")
        run = publish_run()
        number, attempt, going = int(run["id"]), int(run["run_attempt"]), run.get("status") != "completed"
        if not going and run.get("conclusion") == "success":
            raise Refuse(f"Publish run {number} of {tag} succeeded, yet {tag} is not public: read that run first", f"sm why {number}")
        if not going and attempt >= rc_branch.MAX_ATTEMPTS:
            raise Refuse(f"Publish run {number} of {tag} used its {attempt} attempts, and Core signs no further one: cut the next number", "sm release build")
        if not going:
            done = gh.run(["api", "--method", "POST", f"repos/{repo}/actions/runs/{number}/rerun-failed-jobs"], retry=False)
            for _ in range(STARTS):  # also after an error: the request may have been taken, and a rerun never keeps its attempt
                now = publish_run()
                if now["run_attempt"] > attempt or now.get("status") != "completed":
                    attempt = int(now["run_attempt"])
                    break
                if done.rc:
                    raise Refuse(f"GitHub does not rerun the failed jobs of Publish run {number} ({gh.why(done)}); nothing was started", "sm release build")
                rt.providers.clock.sleep(POLL_SECONDS)
            else:
                raise Wait(f"the rerun of Publish run {number} was requested but is not visible yet", "GitHub")
        at = datetime.fromtimestamp(rt.providers.clock.now(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        mark(store, version, state=rc.TAGGED, ended=None, why="", told=False, republished={"run": number, "attempt": attempt, "reason": reason, "at": at})
    from .queue_lib import wire

    wire.clear_alarm(ALARM)
    start()
    return [f"Publish run {number} of {tag} runs {'already' if going else 'again, only its failed jobs'} (attempt {attempt} of {rc_branch.MAX_ATTEMPTS}); the tag is untouched",
            f"  its follower goes on: origin check, signing approval, TestFlight; look: sm why {version}"]


def start() -> None:
    """Start this command detached for the open request; its output goes to the log file. Tests replace this."""
    from steuermaschine import background
    from steuermaschine.config import child_environment

    background.spawn_detached([sys.executable, "-m", "steuermaschine.app", "release", "rc-follow"], child_environment(), os.getcwd(), statedir.path(LOG))


def resume(store: Any) -> bool:
    """The queue tick: start the follower again while a request is open and nobody follows it; whether it did."""
    rows = rc.open_requests(store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)) if store is not None else []
    for row in rows:
        try:
            with store.lock(lock_name(str(row["version"]))):
                pass
        except Busy:
            continue
        start()
        return True
    return False


def lock_name(version: str) -> str:
    return f"release.rc.{version}"


@native("release rc-follow", writes=True, help=H(
    "Carry a build cut on its release branch to its published pre-release: signing approval and TestFlight.",
    "Use when `sm release build` dispatched a cut and its follower stopped; the queue tick starts it again by itself.",
    "approves the macOS signing of the candidate's own tag run when every check passes, starts the TestFlight step, records the request's state.",
    "sm release rc-follow", "sm status --metrics (the build view); sm why X.Y.ZrcN",
    "VERSION: an open request; default: the oldest one nobody follows. The signing is approved only when Core main's own\n"
    "scripts, run from main, accept the tag, its base and the release settings, a green cut run of main made this very tag,\n"
    "one deploy key exists and RELEASE_HOLD is empty; anything else waits for a person, with the reason.\n"
    "The same origin check comes before TestFlight archives anything. Exit 0: published, nothing new to cut, or nothing open.\n"
    "1: failed (ALERT rc-branch-failed; none when GitHub ended the cut and the live build timer asks for it once more).\n"
    "75: every open request is followed already."))
def rc_follow(version: str = typer.Argument("", metavar="[VERSION]", help="The candidate X.Y.ZrcN of an open request; default: the oldest nobody follows.")) -> RcFollowed:
    from .queue_lib import wire

    store, out = runtime().providers.store, RcFollowed(version=version)

    def say(line: str) -> None:
        out.lines.append(line)
        print(line, file=sys.stderr, flush=True)  # the detached run's log shows each step when it happens

    rows = [r for r in rc.open_requests(store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)) if version in ("", r["version"])]
    if not rows:
        out.lines.append(f"no open request{f' for {version}' if version else ''}")
        return out
    for row in reversed(rows):
        out.version = str(row["version"])
        try:
            with store.lock(lock_name(out.version)):
                github = 0
                try:
                    follower = Follower(client(), core_repo(), row, say)
                    out.state, why = follower.run()
                    github = follower.github
                except Wait:  # another version is live: the request stays as it is
                    raise
                except Exception as error:  # a crash is a failed candidate: said, never repeated in silence
                    out.state, why = rc.FAILED, f"its follower crashed ({type(error).__name__}: {error})"
                out.version, out.exit = str(row["version"]), int(out.state == rc.FAILED)
                once_more = bool(github) and again(runtime(), row)
                if once_more:
                    why += "; GitHub was the cause, the build timer asks for it once more"
                elif out.state == rc.FAILED:  # before the state is written: writing it can fail too
                    wire.raise_alarm(ALARM, "ALERT", f"BUILD NOT PUBLISHED: v{out.version}: {why}; sm why {out.version}; the build timer waits until sm alarm ack {ALARM}")
                elif out.state not in (rc.FAILED, rc.NOTHING):
                    wire.clear_alarm(ALARM)  # a newer build is out: the failed one holds nothing up any more
                mark(store, out.version, state=out.state, ended=runtime().providers.clock.now(), why=why, github=github, again=once_more, told=False)
        except Busy:
            continue
        said = {rc.FAILED: f"BUILD FAILED v{out.version}: {why}", rc.NOTHING: f"NOTHING TO CUT: {why}"}
        out.lines.append(said.get(out.state, f"BUILD PUBLISHED v{out.version}"))
        return out
    out.exit = WAITING
    out.lines.append("every open request is followed by another process")
    return out
