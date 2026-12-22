"""`sm why [SUBJECT]`: one place to ask why something does not move. The subject says what is read:

    sm why                nothing named: the merge queue and the release in flight (was `queue why`, `release status`)
    sm why 890            a pull request: why it does not merge; a red check adds the CI cause, a red merge gate Sonar
    sm why 44934734258    a run id (over 100000): why the run failed (was `ci why RUN`)
    sm why 0.9.54         a version: the release in flight for that version (was `release status`)
    sm why main           main's CI evidence (was `ci main`)
    sm why fix/topic      a branch: its pull request, as above
    sm why https://github.com/OWNER/NAME/pull/38   a pull request of the repository the URL names, as above
    sm why lb7p           a bead: the bead in full

Read-only. The functions of the old commands do the reading; this module only picks one by the subject.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import typer

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from . import ci_evidence, ci_read, gh_auth, queue, readmemo, rejudge, release_read, release_stages
from .admission_lib.identity import SHORT
from .ci_evidence import CiMain
from .ci_read import CiWhy
from .go import world
from .queue import QueueWhy
from .queue_lib import core_facts
from .release_lib import rc, stage
from .release_read import ReleaseStatus
from .tasks_lib import beads
from .tasks_lib.beads import TaskShown
from .why import PullRequestWhy, explain

RUN_IDS = 100000  # a number at or above this is a run id, below it a pull request
VERSION = re.compile(rf"v?({rc.VERSION})")  # a stable version or a release candidate X.Y.ZrcN
PR_URL = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)(?:[/?#]\S*)?")


class WhyNow(Model):
    """Nothing named: why the merge queue does not merge, and where the release in flight stands."""

    queue: QueueWhy | None = None
    release: ReleaseStatus | None = None
    unknown: list[str] = []

    def render(self) -> list[str]:
        out = ["QUEUE"] + [f"  {line}" for line in (self.queue.render() if self.queue else [])]
        out += ["RELEASE"] + [f"  {line}" for line in (self.release.render() if self.release else ["no release in flight"])]
        return out + [f"UNKNOWN  {u}" for u in self.unknown]


class WhyRelease(Model):
    """A version: the release in flight, or that this version is not in flight."""

    version: str
    status: ReleaseStatus
    stages: list[release_stages.Stage] = []
    about: stage.About | None = None  # what the number is now: candidate or release, and since when
    about_line: str = ""
    newest: rc.Rc | None = None  # of a promoted candidate: the same proofs and clock `sm why` gave while it was on Beta

    def render(self) -> list[str]:
        return [*filter(None, [self.about_line]), *self.flight_lines()]

    def flight_lines(self) -> list[str]:
        if self.status.active and self.status.version and self.status.version != self.version:
            return [f"v{self.version} is not in flight; the release in flight is v{self.status.version}:", *self.status.render()]
        lines = [*(self.status.render() or [f"v{self.version}: no release in flight"]), *self.stage_lines()]
        released = any(row.name == "tag and release" and row.end for row in self.stages) or bool(self.about and self.about.stage)  # on Beta, public, or unread
        return lines if released or self.status.active else [*lines, f"NEXT     sm release drive {self.version}   (cuts it, or goes on where it stopped)"]

    def stage_lines(self) -> list[str]:
        return ["STAGES", *(f"  {line}" for line in release_stages.render(self.stages))] if self.stages else []


def kind(subject: str | None) -> str:
    """none, pr, run, version, main, branch or bead."""
    if not subject:
        return "none"
    if subject.isdigit():
        return "run" if int(subject) >= RUN_IDS else "pr"
    if VERSION.fullmatch(subject):
        return "version"
    if subject == "main":
        return "main"
    if PR_URL.fullmatch(subject):
        return "url"
    return "branch" if "/" in subject else "bead"


def checkout_repo() -> str | None:
    """The queue repository of the current checkout when it is not the core one (a plugins worktree), else None."""
    from .ship_lib import repos

    found = repos.repo_of_checkout(runtime().providers.commands)
    return found if found and found.lower() != world().repo.lower() else None


def about(version: str) -> stage.About:
    """What the plain number X.Y.Z is now. A stage that cannot be read is said, never guessed: the release view follows."""
    from .release_ci import client
    from .release_lib.binding import core_repo

    try:
        return stage.about(stage.reader(client(), core_repo()), version)
    except RuntimeError as error:
        return stage.About(version=version, stage="unknown", why=str(error))


def release_candidate(version: str) -> rc.RcView:
    """`sm why VERSION` of a candidate: its stages and G1 (read only); not published: Core's readiness for it."""
    from . import driver
    from .release_ci import client
    from .release_lib import ios
    from .release_lib.binding import core_repo
    from .status_lib import activity, goals

    w, repo = world(), core_repo()
    host = driver.this_host()
    macs = rc.this_mac(runtime().providers.store, host.name if host else "")
    unknown: list[str] = []
    requests = rc.request_history(w, runtime().providers.store, [version], unknown)
    sample = goals.load(Path(w.state_dir) / "status-metrics-samples.json")["g1"].get(f"v{version}")
    gh = client()
    found, why = rc.one(gh, repo, f"v{version}", goals.pypi_upload, lambda v: ios.delivered_at(ios.read_receipt(w.state_dir, v) or {}), requests,
                        lambda v: ios.mapping(ios.read_receipt(w.state_dir, v)),
                        lambda v: ios.accepted_at(ios.read_receipt(w.state_dir, v) or {}), sample=sample)
    if found is None:
        return rc.RcView(tried=f"v{version}", absent=why == "not found", why=why, named=True, macs=macs, unknown=unknown)
    now = runtime().providers.clock.now()
    releases, history_error = activity.core_publications(gh, repo, now)
    tags = [(row.tag, row.published_at) for row in releases]
    if found.published_at and not any(tag == found.tag and rc.epoch(at) == rc.epoch(found.published_at) for tag, at in tags):
        history_error = history_error or "the release list does not match the requested publication"
    hour, week = (None, None) if history_error else rc.publication_counts(tags, now, {row.tag for row in releases if row.candidate})
    return rc.RcView(newest=found, named=True, macs=macs, published_1h=hour, published_7d=week, history_error=history_error, unknown=unknown)


def pull_request(number: int, url: str = "") -> PullRequestWhy:
    """The PR explained; a red required check adds its CI cause, a red merge gate adds Sonar's verdict. A full PR `url`
    reads the repository it names; a bare number is a PR of the configured (core) repository."""
    w, key, other = world(), None, False
    if found_url := PR_URL.fullmatch(url):
        repo = found_url.group(1)
        other = repo.lower() != w.repo.lower()
        if other:
            word = next((k for k, v in SHORT.items() if k and v.lower() == repo.lower()), None)
            w, key = dataclasses.replace(w, repo=repo), f"{word} #{number}" if word else f"{repo} #{number}"
    found = explain(w, number, key) if key else explain(w, number)
    red = {c.name for c in found.checks if c.latest == "FAILURE"}
    more: list[str] = []
    if red:
        try:
            ci = ci_read.explain_ci(w, number)
            if other:  # the `sm ci` repair commands read the core repository; the watch reads the URL's own
                ci.next = f"sm ci watch {url}"
            more += ["CI"] + [f"  {line}" for line in ci.render()]
        except Exception as error:
            more.append(f"CI       unknown: {type(error).__name__}: {error}")
    sonar_repo = w.repo if other else ""
    if red & set(core_facts.API_CHECKS) and (not other or sonar_repo.lower() in {str(k).lower() for k in (w.settings.get("sonar_projects") or {})}):
        try:  # the merge gate's checks (Core's release policy); another repository only with its own Sonar project
            more += ["SONAR"] + [f"  {line}" for line in rejudge.sonar_head(number, sonar_repo).render()]
        except Exception as error:
            more.append(f"SONAR    unknown: {type(error).__name__}: {error}")
    elif red and (not other or sonar_repo.lower() in {str(k).lower() for k in (w.settings.get("sonar_projects") or {})}):
        try:  # any other red check: the new-code security rating, so a Sonar C or D is seen before the next push
            more.append(rejudge.sonar_security(number, sonar_repo))
        except Exception as error:
            more.append(f"SONAR    new-code security unknown: {type(error).__name__}: {error}")
    found.more = more
    return found


def branch(name: str) -> PullRequestWhy:
    w = world()
    rows, _ = w.gh.try_json(["pr", "list", "-R", w.repo, "--head", name, "--state", "all", "--json", "number", "--limit", "1"], timeout=30)
    if not rows:
        raise Refuse(f"no pull request has the head branch {name}", "sm why PR")
    return pull_request(int(rows[0]["number"]))


def stage_table(version: str) -> list[release_stages.Stage]:
    """The stage table of the version from GitHub run timings; empty when it cannot be read (the table is extra, never a failure)."""
    from .release import receipt_of, runner

    try:
        return release_stages.gather(world(), version, receipt_of(runner(), version)[1], persist=False)
    except Exception:
        return []


def now() -> WhyNow:
    """The queue and the release, read at the same time (each waits on GitHub, not on the processor)."""
    out = WhyNow()
    reads = {"queue": queue.queue_why, "release": lambda: release_read.release_status(line=False)}
    for field, found in zip(reads, readmemo.parallel(*reads.values()), strict=True):
        if isinstance(found, Refuse):
            out.unknown.append(f"{field}: {found.message}")
        elif isinstance(found, BaseException):
            raise found
        else:
            setattr(out, field, found)
    return out


@native("why", writes=False, replaces=("hz-why",), help=H(
    "Why does this not move? A pull request, a version, a run, a branch or an issue; nothing named: the queue and the release.",
    "Use when something is unclear or stuck: a green PR unmerged after 15 minutes, a red run, a release that stopped.",
    "nothing (read-only; GitHub reads, the queue state and the hold files).",
    "sm why 795        (sm why 0.9.54, sm why 44934734258, sm why main, sm why fix/topic, sm why lb7p, sm why)",
    "the command on the WHY or NEXT line it prints",
    "SUBJECT: a number under 100000 is a pull request of the repository of the current checkout (plugins, acme, sf), else of\n"
    "the core repository; `plugins 141` (or `sm 139`) names that repository's PR from anywhere; a larger number is a run id;\n"
    "X.Y.Z a version: first whether it is a release candidate on Beta or the release, and since when (read from GitHub, for the\n"
    "number does not say it), then its stages; X.Y.ZrcN a build (its stages to published and its G1 clock);\n"
    "`main` the main branch; a full GitHub PR URL that pull request in the repository it names; a word with a slash a branch\n"
    "(its pull request); any other word an issue. Without SUBJECT: why the merge queue does not merge, and the release in\n"
    "flight. A pull request with a red required check also shows the CI cause; a red merge gate of a core PR also shows\n"
    "Sonar's verdict, any other red check the new-code security rating of its last Sonar analysis (one line: a C or D\n"
    "fails the Sonar ratings check, so fix it before the next push)."))
def why(subject: str | None = typer.Argument(None, metavar="[SUBJECT]", help="A PR number, a version, a run id, `main`, a branch or an issue; none: the queue and the release."),
        number: str | None = typer.Argument(None, metavar="[N]", help="With a repository word as SUBJECT (plugins, acme, sf): that repository's PR N.")
        ) -> PullRequestWhy | CiWhy | WhyNow | WhyRelease | CiMain | TaskShown | rc.RcView:
    with readmemo.memo():  # read-only: a GitHub read asked twice is answered once
        try:
            return answer(subject, number)
        except Exception as error:
            if gh_auth.is_unreadable(error):
                raise gh_auth.refusal(error, f"sm why {' '.join(w for w in (subject, number) if isinstance(w, str))}".strip()) from None
            raise


def answer(subject: str | None, number: str | None) -> PullRequestWhy | CiWhy | WhyNow | WhyRelease | CiMain | TaskShown | rc.RcView:
    if isinstance(number, str):  # a direct call passes no second word
        from .queue_lib import hzlib

        repo = (SHORT.get(str(subject)) or hzlib.queue_repos().get(str(subject).lower())) if subject else None  # `sm 139` too
        if not repo or not number.lstrip("#").isdigit():
            raise Refuse(f"`sm why {subject} {number}`: two words name a PR of another repository, as `plugins 141`", "sm why --help", code=2)
        return pull_request(int(number.lstrip("#")), f"https://github.com/{repo}/pull/{number.lstrip('#')}")
    what = kind(subject)
    if what == "pr":
        if (here := checkout_repo()) is not None:  # run from a plugins worktree: its PR, not the core PR with that number
            return pull_request(int(str(subject)), f"https://github.com/{here}/pull/{subject}")
        return pull_request(int(str(subject)))
    if what == "run":
        return ci_read.explain_ci(world(), int(str(subject)))
    if what == "version":
        found = VERSION.fullmatch(str(subject))
        version = found.group(1) if found else str(subject)
        if rc.is_rc(version):
            return release_candidate(version)
        known = about(version)
        said = known.line(runtime().providers.clock.now())
        if known.stage == stage.CANDIDATE:
            return release_candidate(version).model_copy(update={"about": said})
        status = release_read.release_status(line=False)
        if status.version == version and status.phase == release_read.REVIEWED_PHASE:
            return WhyRelease(version=version, status=status)
        if not status.version and (reviewed := release_read.reviewed_resume_status(version, status)):
            return WhyRelease(version=version, status=reviewed)
        if not known.stage and status.version != version:
            return WhyRelease(version=version, status=status, about=known, about_line=f"v{version}: nothing is tagged or published under this number")
        proofs = release_candidate(version).newest if known.promoted_at else None
        return WhyRelease(version=version, status=status, stages=stage_table(version), about=known, about_line=said, newest=proofs)
    if what == "main":
        return ci_evidence.ci_main()
    if what == "url":
        found_url = PR_URL.fullmatch(str(subject))
        return pull_request(int(found_url.group(2)) if found_url else 0, str(subject))
    if what == "branch":
        return branch(str(subject))
    if what == "bead":
        try:
            return beads.Tracker(runtime()).show(str(subject))
        except Exception as error:
            try:
                return branch(str(subject))
            except Refuse:
                raise Refuse(f"'{subject}' is no PR number, version, run id, branch or bead ({type(error).__name__})", "sm why --help", code=2) from None
    return now()
