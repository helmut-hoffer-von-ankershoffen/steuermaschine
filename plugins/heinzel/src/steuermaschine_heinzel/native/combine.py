"""head combine status | plan | build: one combine PR per area per release window.

The selection, caps and output lines are the moved code of combine_lib/combine.py; this module gives it its IO (GitHub
reads through the one process runner, the clock provider, collected output lines) and turns its results into models.
`build` is the one write: a new branch from origin/main in its own worktree with one squash commit per member, nothing
pushed. Checking and shipping it is `sm check` and `sm ship`; rebasing and bisecting a combine are not ported.
"""

from __future__ import annotations

import dataclasses
import re
import time
from pathlib import Path
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine import fetching
from steuermaschine.engine import Refuse
from steuermaschine.github.client import Gh
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import Group, native, runtime

from .combine_lib import combine as moved

COMBINE = Group("head combine", H(
    "head combine: one combine PR per area per release window, from ready member PRs (status, plan, build).",
    "Use when several small PRs wait for CI one after the other, to send them through CI as one head.",
    "status and plan: nothing (GitHub reads). build: one new local branch and worktree, nothing pushed.",
    "sm head combine status",
    "sm head combine plan --area web, then sm head combine build --area web"))


class CombineSettings(BaseModel):
    """Settings of `sm head combine` (mixin of the plugin's settings table)."""

    combine_plugins_repo: str | None = Field(None, description="OWNER/NAME of the plugins repository, for `--repo plugins` (one combine per plugin). None: refused.")


class InFlight(Model):
    number: int
    branch: str = ""
    area: str = ""
    after: int | None = None  # the in-flight combine this one is chained after
    members: list[int] = []


class CombineMember(Model):
    number: int
    title: str
    head: str
    sha: str
    base: str
    area: str
    lines: int
    files: int
    reason: str = ""  # why it cannot join a combine of its area; empty: ready


class CombineStatus(Model):
    """Combines in flight against the caps, and the draft members per area."""

    repo: str
    cap: str
    inflight: list[InFlight]
    drafts: list[CombineMember]
    lines: list[str]
    read_only: bool = True

    def render(self) -> list[str]:
        return self.lines


class Refused(Model):
    number: int
    reason: str


class CombinePlan(Model):
    """What one combine of an area would carry now."""

    repo: str
    area: str
    members: list[CombineMember]
    deferred: list[Refused]
    refused: list[Refused]
    files: list[str]
    lines_changed: int
    after: int | None = None
    overlap: list[str] = []
    notes: list[str] = []
    inflight: int = 0
    lines: list[str] = []
    read_only: bool = True

    def render(self) -> list[str]:
        return self.lines


def sm_words(line: str) -> str:
    """The moved code names its old command in its hints; what sm prints names sm."""
    return line.replace("combine build", "sm head combine build")


class Ctx:
    """The IO of the moved combiner: GitHub reads through the one process runner, the clock provider, lines collected."""

    def __init__(self, repo: str, plugins: bool, rt: Any):
        self.repo, self.plugins = repo, plugins
        self.lines: list[str] = []
        self._gh = Gh(rt.providers.commands, repo=repo, timeout=60.0, clock=rt.providers.clock)
        self.now = rt.providers.clock.now

    def gh(self, *args: str) -> tuple[int, str]:
        res = self._gh.run(list(args))
        return res.rc, (res.out.strip() if res.rc == 0 else (res.out + res.err).strip())

    def say(self, line: str = "") -> None:
        self.lines.append(sm_words(line))


def _context(repo_choice: str) -> Ctx:
    rt = runtime()
    settings = rt.settings
    if repo_choice == "plugins":
        repo = settings.get("combine_plugins_repo")
        if not repo:
            raise Refuse("--repo plugins needs the setting combine_plugins_repo (OWNER/NAME of the plugins repository)", "sm self config", code=2)
        return Ctx(str(repo), True, rt)
    if not settings.get("repo"):
        raise Refuse("the setting repo (OWNER/NAME of the core repository) is not set", "sm self config", code=2)
    return Ctx(str(settings["repo"]), False, rt)


def _guard(call: Any) -> Any:
    """The moved code stops with SystemExit (a failed GitHub read, no ready plugin member); sm refuses with that line."""
    try:
        return call()
    except SystemExit as stop:
        raise Refuse(str(stop.code), "sm head combine status", code=1) from None


def _member(m: moved.Member, area: str) -> CombineMember:
    return CombineMember(number=m.number, title=m.title, head=m.head, sha=m.sha, base=m.base, area=m.area, lines=m.lines, files=len(m.files),
                         reason=moved.refusal(m, area.split(":")[0]))


REPO = typer.Option("core", "--repo", help="core, or plugins (one combine per plugin; needs the setting combine_plugins_repo).")


@native("head combine status", writes=False, replaces=("hz-combine",), help=H(
    "Combines in flight against the caps (4, hard cap 8) and the ready draft members per area.",
    "Use before building a combine, and when draft PRs pile up in one area.",
    "nothing (read-only: one GitHub read of the open PRs).",
    "sm head combine status",
    "sm head combine plan --area AREA for the area marked with ->.",
    "Members are open DRAFT PRs labelled combine:<area>: no hosted CI of their own, focused tests through the gate.\n"
    "An area with 4 ready members, or a ready member older than 60 minutes, is due (-> on its line)."))
def combine_status(repo: str = REPO) -> CombineStatus:
    c = _context(repo)
    combiner = moved.Combiner(c)
    prs = _guard(combiner.open_prs)
    combiner.open_prs = lambda: prs  # type: ignore[method-assign]  # one read serves the model and the moved status lines
    members, inflight = combiner.split(prs)
    _guard(combiner.status)
    drafts = [_member(m, m.area) for m in members if m.draft and not m.head.startswith("release/")]
    return CombineStatus(repo=c.repo, cap=moved.cap_line(len(inflight)), inflight=[_inflight(f) for f in inflight], drafts=drafts, lines=c.lines)


def _inflight(f: dict[str, Any]) -> InFlight:
    return InFlight(number=f["number"], branch=str(f.get("branch") or ""), area=str(f.get("area") or ""), after=f.get("after"),
                    members=[n for n, _ in f.get("members", [])])


@native("head combine plan", writes=False, replaces=("hz-combine",), help=H(
    "What one combine of an area would carry now: members in build order, deferred and refused PRs with the reason.",
    "Use before building a combine, or to see why a draft PR is not picked.",
    "nothing (read-only: one GitHub read of the open PRs).",
    "sm head combine plan --area web            (named PRs, without the label rule: sm head combine plan 801 802)",
    "sm head combine build with the same options; fix a refused member as its reason says.",
    "Members: not CONFLICTING, no failing draft check, no pinned release file outside area tools, no\n"
    "update/install/auth/recovery file (those ship alone); stacked bases first; members sharing a file stay together\n"
    "(generated files and docs do not count); at most 6 members, 3000 changed lines web / 1500 system, 60 files.\n"
    "A combine that overlaps one in flight is chained after it."))
def combine_plan(prs: list[int] = typer.Argument(None, help="Explicit member PRs (skips the label requirement)."),
                 area: str = typer.Option("web", "--area", help=f"One of {', '.join(moved.AREAS)}."),
                 plugin: str | None = typer.Option(None, "--plugin", help="With --area plugin: the plugin (one combine per plugin)."),
                 without: list[int] = typer.Option([], "--without", metavar="PR[,PR...]", help="Leave this PR out; repeatable."),
                 repo: str = REPO) -> CombinePlan:
    if area not in moved.AREAS:
        raise Refuse(f"--area must be one of {', '.join(moved.AREAS)}", "sm head combine plan --help", code=2)
    c = _context("plugins" if area == "plugin" else repo)
    combiner = moved.Combiner(c)
    p, inflight = _guard(lambda: combiner.plan(area, plugin, prs or [], without))
    combiner.print_plan(p, inflight)
    return CombinePlan(repo=c.repo, area=p.area, members=[_member(m, p.area) for m in p.members],
                       deferred=[Refused(number=m.number, reason=why) for m, why in p.deferred],
                       refused=[Refused(number=m.number, reason=sm_words(why)) for m, why in p.refused],
                       files=p.files, lines_changed=p.lines, after=p.after, overlap=p.overlap, notes=p.notes, inflight=len(inflight), lines=c.lines)


class Skipped(Model):
    number: int
    reason: str


class Built(Model):
    number: int
    sha: str  # the member head that was squashed
    subject: str


class CombineBuilt(Model):
    """What `sm head combine build` left on this machine: a branch from origin/main with one squash commit per member."""

    repo: str
    area: str
    branch: str
    worktree: str
    base: str  # origin/main the branch started from
    head: str = ""
    built: list[Built] = []
    skipped: list[Skipped] = []
    title: str = ""
    body: str = ""

    def render(self) -> list[str]:
        lines = [f"{self.repo} {self.branch} in {self.worktree}: {len(self.built)} member(s) on origin/main {self.base[:8]}, head {self.head[:8]}; nothing pushed"]
        lines += [f"  + {b.subject}  [{b.sha[:8]}]" for b in self.built]
        lines += [f"  - #{s.number}: {s.reason}" for s in self.skipped]
        lines += ["PR body:", *("  " + line for line in self.body.splitlines())]
        lines.append(f'next: sm check {self.worktree}, then sm ship {self.worktree} --live --set title="{self.title}"; '
                     "put the PR body above on the PR (gh pr edit N --body-file FILE); after the merge: sm head combine-close")
        return lines


def _chosen(c: Ctx, area: str, plugin: str | None, prs: list[int], without: list[int]) -> tuple[str, list[moved.Member], list[Skipped]]:
    """(area, members in build order, skipped). Named PRs need no label and may be ready PRs (the operator names them to
    save their separate CI runs); every other rule of the plan holds for them: conflicts, failing checks, pinned release
    files, the solo class, release and combine branches."""
    combiner: Any = moved.Combiner(c)  # the moved class is untyped
    if not prs:
        p, _ = _guard(lambda: combiner.plan(area, plugin, [], without))
        return p.area, list(p.members), [Skipped(number=m.number, reason=sm_words(why)) for m, why in [*p.refused, *p.deferred]]
    members, inflight = combiner.split(_guard(combiner.open_prs))
    taken = {n: f["number"] for f in inflight for n, _ in f.get("members", [])}
    by_number = {m.number: m for m in members}
    root, ready, skipped = area.split(":")[0], [], []
    for n in dict.fromkeys(prs):
        m = by_number.get(n)
        why = (f"already in combine #{taken[n]}" if n in taken else "not an open PR of this repository (or a combine itself)" if m is None
               else moved.refusal(dataclasses.replace(m, draft=True), root, explicit=True))
        if m is None or why:
            skipped.append(Skipped(number=n, reason=why))
        else:
            ready.append(m)
    heads = {m.head for m in ready}
    for m in [m for m in ready if m.base != "main" and m.base not in heads]:
        skipped.append(Skipped(number=m.number, reason=f"stacked on {m.base}, which is not a member"))
        ready.remove(m)
    return area, moved.topo_order(ready), skipped


def _title(area: str, members: list[Built]) -> str:
    scope = moved.SCOPES.get(area.split(":")[0], "system")
    kinds = {m.group("type") for b in members if (m := moved.TYPE.match(b.subject))}
    kind = "feat" if "feat" in kinds else "fix" if "fix" in kinds or not kinds else sorted(kinds)[0]
    return moved.shorten(f"{kind}({scope}): combine of {len(members)}: " + ", ".join(f"#{b.number}" for b in members), moved.MAX_SUBJECT)


def build(rt: Any, c: Ctx, word: str, area: str, members: list[moved.Member], skipped: list[Skipped], worktree: str | None) -> CombineBuilt:
    from .pr_update import main_clone

    run = rt.providers.commands.run
    if not members:
        raise Refuse("no member to build: " + ("; ".join(f"#{s.number} {s.reason}" for s in skipped) or "no ready member PR"),
                     "sm head combine plan", code=1)
    clone = main_clone(rt, word)
    slug = re.sub(r"[^a-z0-9]+", "-", area.lower()).strip("-")
    branch = f"combine/{slug}-{time.strftime('%m%d-%H%M', time.gmtime(c.now()))}"
    where = Path(worktree).expanduser() if worktree else clone.parent / f"{clone.name}-{branch.replace('/', '-')}"

    def need(done: Any, what: str) -> str:
        if done.rc:
            raise Refuse(f"{what}: {(done.err or done.out).strip()[:300]}", f"git -C {clone} worktree list", code=1)
        return str(done.out).strip()

    need(fetching.fetch(["git", "-C", str(clone), "fetch", "--quiet", "origin", "main"], run=run, timeout=300), "cannot fetch origin/main")
    base = need(run(["git", "-C", str(clone), "rev-parse", "origin/main"], timeout=30), "cannot read origin/main")
    need(run(["git", "-C", str(clone), "worktree", "add", "-b", branch, str(where), "origin/main"], timeout=300),
         f"cannot add the worktree {where} on the new branch {branch}")
    out = CombineBuilt(repo=c.repo, area=area, branch=branch, worktree=str(where), base=base, skipped=list(skipped))

    def git(*args: str, timeout: float = 300) -> Any:
        return run(["git", "-C", str(where), *args], timeout=timeout)

    for m in members:
        why = _squash(git, m)
        if why:
            git("reset", "--hard", "--quiet", "HEAD")  # the new worktree of this run: back to the last member that went in
            out.skipped.append(Skipped(number=m.number, reason=why))
        else:
            out.built.append(Built(number=m.number, sha=m.sha, subject=moved.member_subject(m.title, m.number)))
    if not out.built:
        raise Refuse(f"no member went in: {'; '.join(f'#{s.number} {s.reason}' for s in out.skipped)}; the empty branch {branch} is in {where}",
                     f"git -C {clone} worktree remove {where} && git -C {clone} branch -D {branch}", code=1)
    out.head = need(git("rev-parse", "HEAD", timeout=30), "cannot read the built head")
    out.title = _title(area, out.built)
    marker = moved.meta_line(area, branch, base, [(b.number, b.sha) for b in out.built])
    out.body = "\n".join([*(f"Combines #{b.number} {moved.strip_suffix(b.subject)}" for b in out.built), "", marker])
    return out


def _squash(git: Any, m: moved.Member) -> str:
    """One member as one commit on the combine branch; the reason when it does not go in (the caller resets)."""
    fetched = fetching.fetch(["fetch", "--quiet", "origin", f"refs/pull/{m.number}/head"], run=lambda argv, timeout: git(*argv, timeout=timeout), timeout=300)
    if fetched.rc:
        return f"its head cannot be fetched: {(fetched.err or fetched.out).strip()[:160]}"
    got = git("rev-parse", "FETCH_HEAD", timeout=30)
    if got.rc or str(got.out).strip() != m.sha:
        return f"its head moved while building (planned {m.sha[:8]}, fetched {str(got.out).strip()[:8]}): build again"
    merged = git("merge", "--squash", "FETCH_HEAD")
    if merged.rc:
        conflicts = str(git("diff", "--name-only", "--diff-filter=U", timeout=30).out).split()
        return ("conflicts with main or an earlier member in " + ", ".join(conflicts[:6]) if conflicts else
                f"the squash merge failed: {(merged.err or merged.out).strip()[:160]}")
    if not git("diff", "--cached", "--quiet", timeout=30).rc:
        return "nothing to add: origin/main or an earlier member already has its changes"
    subject = moved.member_subject(m.title, m.number)
    done = git("commit", "--quiet", "-m", subject, "-m", f"Combines #{m.number} {moved.strip_suffix(m.title)}\n\nMember head {m.sha}.")
    return f"the commit was refused (a hook?): {(done.err or done.out).strip()[-200:]}" if done.rc else ""


@native("head combine build", writes=True, replaces=("hz-combine",), help=H(
    "Build one combine locally: a new branch from origin/main in its own worktree, one squash commit per member PR.",
    "Use when several PRs would otherwise run the full CI one after the other; then check and ship the one head.",
    "one new branch combine/<area>-<MMDD-HHMM> and one new worktree beside the main clone; nothing is pushed, no PR is touched.",
    "sm head combine build --area web            (named PRs: sm head combine build 1101 1104 --area system)",
    "the next line it prints: sm check, sm ship --live with the title, the printed body on the PR; later sm head combine-close.",
    "Without PRs: the members of `sm head combine plan` with the same options. Named PRs need no label and may be\n"
    "ready (not draft) PRs; every other rule holds: no conflict with main, no failing check, no pinned release file\n"
    "outside area tools, no update/install/auth/recovery file, no release or combine branch. Each member is fetched at\n"
    "the head the plan read (a moved head is skipped) and squash-merged in build order, stacked bases first; commit\n"
    "hooks run. A member that conflicts, adds nothing or is refused by a hook is skipped with the reason and the\n"
    "branch stays at the members before it. Its commit body and the printed PR body carry `Combines #N type: title`."))
def combine_build(prs: list[int] = typer.Argument(None, help="Explicit member PRs, in any order (no label needed; ready PRs allowed)."),
                  area: str = typer.Option("web", "--area", help=f"One of {', '.join(moved.AREAS)}."),
                  plugin: str | None = typer.Option(None, "--plugin", help="With --area plugin: the plugin (one combine per plugin)."),
                  without: list[int] = typer.Option([], "--without", metavar="PR[,PR...]", help="Leave this PR out; repeatable."),
                  worktree: str | None = typer.Option(None, "--worktree", metavar="PATH", help="Where the new worktree goes; default: beside the main clone."),
                  repo: str = REPO) -> CombineBuilt:
    if area not in moved.AREAS:
        raise Refuse(f"--area must be one of {', '.join(moved.AREAS)}", "sm head combine build --help", code=2)
    choice = "plugins" if area == "plugin" else repo
    c = _context(choice)
    full, members, skipped = _chosen(c, area, plugin, [n for n in prs or [] if n not in without], without)
    return build(runtime(), c, choice, full, members, skipped, worktree)
