"""`sm release promote X.Y.Z`: Core's workflow "Promote" makes a candidate on Beta the Stable release, the very same files.

Core judges every proof itself, now and about exactly this version (scripts/release_promote.py), and only a run of its
promote.yml may write. sm does the rest a person would forget: it asks what the version is, reads the open P0 and P1 bugs from the
tracker (Core cannot, and takes a list at most an hour old), starts the run, follows it, and says in its own words which proof is
missing and what brings it. Without --live the run is Core's dry run: every proof is judged and nothing is written.

A promotion that stopped halfway is resumed by the same command: Core skips each step that is done. The bugs go to a public
repository, so only their ids do.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import typer

from steuermaschine import WAITING
from steuermaschine.engine import Refuse, Wait
from steuermaschine.github import Gh
from steuermaschine.github.logs import job_log
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from . import driver
from .release_ci import EXACT, chain_model, client, read_run, start, watch
from .release_lib import rc, stage
from .release_lib.binding import core_repo
from .tasks_lib import export, schema
from .tasks_lib.beads import Tracker, rows_of

OPEN = "open,in_progress,blocked"  # the states of a bug that is not done
WORKFLOW, STABLE_UPDATE = "promote.yml", "stable-update.yml"
JUDGED = re.compile(r"^(?:\S+Z )?(ok  |MISSING|dry |refused:|error:) ?(.*)$", re.MULTILINE)
PRODUCT = frozenset({"core", "plugin", "desktop", "apple"})  # what a candidate ships; a bug of sm or of the site is none of it
URGENT = 20  # characters at least: the reason is printed in the run and kept


class Proof(Model):
    name: str
    detail: str = ""


class Promotion(Model):
    """One run of Core's workflow "Promote" for a version, with what it judged."""

    version: str
    live: bool = False
    run_id: int | None = None
    url: str = ""
    status: str = ""
    conclusion: str = ""
    open_bugs: list[str] = []  # the ones that block
    other_bugs: list[str] = []  # what is open all the same, one line each; Core keeps it in the record
    missing: list[Proof] = []
    exit: int = 0
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


PRODUCT_LABELS = PRODUCT | {"sm", "site", "management"}  # the repository labels of the tracker's schema; a bug without one counts
NUMBER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?")


def vkey(text: str) -> tuple[int, ...] | None:
    """The order of a version, an rc before its release; None for anything else (`main`, `main@SHA`, nothing)."""
    found = NUMBER.fullmatch(text.strip())
    return (*(int(part) for part in found.groups()[:3]), int(found[4]) if found[4] else 1 << 30) if found else None


MERGED = re.compile(r"\bPR #(\d+) merged\s*$|\bmerged_in: PR #(\d+)\b", re.MULTILINE)


def placed(said: dict[str, str], people: list[str]) -> bool:
    """Whether somebody named the version a bug was found in. sm fills in the newest release when nobody does, and that says
    nothing about Stable: `sm work add --found-in` and `sm work set ID found_in=V` keep what was named in `named_in`; the report
    of a person (`via` one of PEOPLE) counts as well, unless its version is marked as filled in."""
    found = said.get("found_in", "")
    return bool(found) and (said.get("named_in") == found or (said.get("via") in people and "found_in" not in said.get("inferred", "").split(",")))


def has_fix(gh: Gh, version: str, row: dict[str, Any], repos: frozenset[str]) -> bool:
    """Whether the commit of VERSION contains every merged pull request the bead names. Its `fixed_in` is no proof: that is the next
    number at the merge, so the number of a candidate that is on Beta already. No pull request named, one of another repository,
    or no answer from GitHub: not proven."""
    numbers = {a or b for a, b in MERGED.findall(str(row.get("notes") or ""))}
    if not schema.metadata(row).get("fixed_in") or repos != {"core"} or not numbers:
        return False
    for number in sorted(numbers):
        pull = gh.api(f"pulls/{number}")[0]
        sha = pull.get("merge_commit_sha") if isinstance(pull, dict) and pull.get("merged") is True else None
        both = gh.api(f"compare/{sha}...v{version}?per_page=1")[0] if sha else None
        if not isinstance(both, dict) or both.get("status") not in ("ahead", "identical"):
            return False
    return True


class Bugs(Model):
    """The open P0 and P1 bugs of the product, as they count for one candidate beside one Stable."""

    stable: str
    new: list[str] = []  # Stable does not have them, or nobody named where they were found: they block
    urgent: list[str] = []  # P0 that Stable has too: they block without a written reason
    known: list[str] = []  # P1 that Stable has too: the candidate is no worse
    fixed: list[str] = []  # the candidate has the fix, the bead is still open

    def blocking(self, reason: str) -> list[str]:
        return sorted([*self.new, *([] if reason else self.urgent)])

    def told(self, reason: str) -> list[str]:
        """What does not block and must be known all the same: one line each, for the output and for Core's record."""
        out = []
        if self.known:
            out.append(f"{len(self.known)} open P1 that Stable {self.stable} has too: {', '.join(self.known)}")
        if self.urgent and reason:
            out.append(f"{len(self.urgent)} open P0 that Stable {self.stable} has too: {', '.join(self.urgent)}, promoted all the same: {reason}")
        if self.fixed:
            out.append(f"{len(self.fixed)} fixed in it, bead still open: {', '.join(self.fixed)}")
        return out


def open_bugs(rt: Any, gh: Gh, version: str, stable: str) -> Bugs:
    """Every open P0 and P1 bug of the product, from the tracker (coordinator, 23 Dec 2026): it blocks when Stable does not have it,
    found above STABLE, on main, or nowhere anybody named (`placed`); a P0 blocks always, unless the candidate has the fix
    (`has_fix`). Raises Wait when the tracker cannot be read: an unread list is never an empty one."""
    tracker = Tracker(rt)
    if found := tracker.export(within=export.KEEP_SECONDS):  # a promotion is decided on what is known now, never on an old list
        rows: Any = [row for row in found.select(OPEN) if row.get("issue_type") == "bug"]
    else:
        done = tracker.commands.run(["bd", "list", "--type", "bug", "--status", OPEN, "--json", "--limit", "0"], cwd=tracker.root, env=tracker.env, timeout=60)
        rows = rows_of(done.out) if done.rc == 0 else None
    if rows is None:
        raise Wait("the open bugs cannot be read from the tracker, so nobody can say that no P0 or P1 is open", "the issue tracker")
    bugs, last, people = Bugs(stable=stable), vkey(stable) or (), schema.load().meta("person_via")
    for row in sorted(rows, key=lambda row: str(row.get("id"))):
        repos = PRODUCT_LABELS & set(schema.labels(row))
        if row.get("priority") not in (0, 1) or (repos and not repos & PRODUCT):
            continue
        said, name = schema.metadata(row), str(row["id"]).rpartition("-")[2]
        found = vkey(said.get("found_in", "")) if placed(said, people) else None
        (bugs.fixed if has_fix(gh, version, row, repos) else bugs.new if not found or found > last else bugs.urgent if row["priority"] == 0 else bugs.known).append(name)
    return bugs


def latest(gh: Gh) -> str:
    """The version that is Stable now. Raises Wait when GitHub does not say."""
    row, why = gh.api("releases/latest")
    tag = str(row.get("tag_name") or "") if isinstance(row, dict) else ""
    if not EXACT.fullmatch(tag.removeprefix("v")):
        raise Wait(f"which version is Stable now cannot be read ({why or tag or 'no answer'}), so nobody can say which bugs are new", "GitHub")
    return tag.removeprefix("v")


def may_promote(gh: Gh, version: str) -> tuple[str, bool]:
    """(what VERSION is, as a line; whether a promotion of it began already) when Core may be asked to promote it.

    Raises:
        Refuse: It never can be: a build, an rc, a release cut from main, or nothing at all.
        Wait: Nobody can say what it is.
    """
    if not EXACT.fullmatch(version):
        why = "an X.Y.ZrcN stays a candidate for good; only a plain number becomes the release" if rc.is_rc(f"v{version}") else f"{version!r} is no version X.Y.Z"
        raise Refuse(why, "sm why", code=2)
    about = stage.about(stage.reader(gh, core_repo()), version)
    line = about.line(runtime().providers.clock.now())
    if about.stage == "unknown":
        raise Wait(line, "facts about this version that can be read and agree", next_cmd=f"sm why {version}")
    if not about.stage or (about.stage == stage.CANDIDATE and not about.published_at):
        raise Refuse(f"v{version} is not on Beta: {line.partition(': ')[2] or 'nothing is tagged or published under this number'}", f"sm why {version}")
    if about.stage == stage.RELEASE and not about.promoted_at:
        raise Refuse(f"{line}; it was never a candidate, there is nothing to promote", f"sm why {version}")
    return line, about.stage == stage.RELEASE


def running(gh: Gh, title: str) -> int | None:
    """The unfinished run with exactly this title, so a second call follows it instead of starting another one."""
    rows, _ = gh.try_json(["run", "list", "-R", core_repo(), "--workflow", WORKFLOW, "-L", "20", "--json", "databaseId,displayTitle,status"])
    return next((int(row["databaseId"]) for row in rows or [] if isinstance(row, dict) and row.get("displayTitle") == title and row.get("status") != "completed"), None)


def judged(gh: Gh, data: dict[str, Any]) -> list[tuple[str, str]]:
    """(word, text) of every line the workflow's jobs printed about a proof or a step, in order."""
    found = []
    for job in data.get("jobs") or []:
        if job.get("conclusion") in ("success", "failure") and job.get("databaseId"):
            done = gh.run(job_log(core_repo(), job["databaseId"]), timeout=60)
            found += [(word.strip(" :"), text.strip()) for word, text in JUDGED.findall(done.out if done.rc == 0 else "")]
    return list(dict.fromkeys(found))


def hint(name: str, version: str, bugs: list[str], p0: list[str]) -> str:
    """What brings a missing proof."""
    if name in ("stable update", "performance"):
        return f"gh workflow run {STABLE_UPDATE} -R {core_repo()} --ref main -f version={version} -f apply=true   (two clean Macs, then this command again)"
    if name == "open bugs":
        return (f"{', '.join(bugs) or 'sm work list'}: fix them; one that a release up to Stable has: sm work set ID found_in=VERSION (a version that sm "
                f"filled in by itself does not count); one that this candidate fixes: sm work verify ID HOW REF --in {version}"
                + (f'; the P0 that Stable has too ({", ".join(p0)}): --despite-p0 "REASON"' if p0 else ""))
    if name == "time on Beta":
        return 'nothing but time; an urgent fix: --urgent "REASON" (60 minutes at least, every other proof stays)'
    return f"sm why {version}"


@native("release promote", writes=True, help=H(
    "Make a candidate on Beta the Stable release with the very same files, by Core's workflow \"Promote\"; without --live its dry run.",
    "Use when a candidate X.Y.Z has been on Beta long enough, or to go on with a promotion that stopped.",
    "without --live: starts Core's dry run, which judges every proof and writes nothing. With --live the workflow records the proofs, "
    "clears the pre-release flag, sets Latest, uploads the same wheel to PyPI and makes the same standard app the latest one.",
    "sm release promote 0.9.100", "sm release after 0.9.100",
    "Core judges the proofs, sm none of them: files, tests, acceptance, fresh install, standard app, time on Beta, stable update,\n"
    "performance, open bugs, order, PyPI space. sm reads the open P0 and P1 bugs of the product from the tracker for it and sends\n"
    "their ids only. A bug blocks when Stable does not have it: found above Latest, on main, or nowhere anybody named (a version\n"
    "that sm filled in by itself does not count: sm work set ID found_in=VERSION). A P1 that\n"
    "Stable has too is named, in the output and in Core's record, and does not block. A P0 blocks always, unless the candidate has\n"
    "the fix (its merged PRs are in the candidate's commit) or --despite-p0 REASON says why not; the reason is kept in the record too.\n"
    "A missing proof is named with what brings it. --live only on the driver, and not while a bug blocks.\n"
    "--urgent REASON: an urgent fix needs 60 minutes on Beta instead of 24 hours; it replaces no other proof.\n"
    "A run for the same version that still goes is followed, not started again. Exit 0: every proof is there (with --live: it is\n"
    "Stable); 1: refused, the missing proofs are named; 75: still running after --timeout, or a fact cannot be read."))
def release_promote(version: str = typer.Argument(..., metavar="VERSION", help="The candidate X.Y.Z on Beta."),
                    live: bool = typer.Option(False, "--live", help="Promote it; without: Core's dry run."),
                    urgent: str = typer.Option("", "--urgent", metavar="REASON", help="Why an urgent fix takes less than 24 hours on Beta."),
                    despite_p0: str = typer.Option("", "--despite-p0", metavar="REASON", help="Why a P0 that Stable has too does not hold this candidate back."),
                    timeout: int = typer.Option(120, "--timeout", metavar="MINUTES", help="Minutes to follow the run (default 120).")) -> Promotion:
    rt, version = runtime(), version.removeprefix("v")
    despite = " ".join(despite_p0.split())
    for flag, reason in (("--urgent", urgent.strip()), ("--despite-p0", despite)):
        if reason and len(reason) < URGENT:
            raise Refuse(f"{flag} needs a reason of at least {URGENT} characters: Core prints and keeps it", "sm release promote --help", code=2)
    if live:
        driver.require("sm release promote --live")
    gh = client()
    line, begun = may_promote(gh, version)
    rt.say(line)
    known = open_bugs(rt, gh, version, latest(gh))
    bugs, others = known.blocking(despite), known.told(despite)
    p0 = [] if despite else known.urgent
    title = f"Promote v{version}" + ("" if live else " (dry run)")
    run_id = running(gh, title)
    if run_id is None:
        if live and bugs and not begun:  # a promotion that began has its proofs: only the steps that are left are done
            raise Refuse(f"{len(bugs)} open P0 or P1 bug(s) hold v{version} back: {', '.join(bugs)}", hint("open bugs", version, bugs, p0))
        said = {"version": version, "checked_at": datetime.fromtimestamp(rt.providers.clock.now(), UTC).isoformat(timespec="seconds"), "open": bugs,
                "query": "; ".join([f"open P0 and P1 bugs of core, plugin, desktop and apple that Stable {known.stable} does not have", *others])}
        run_id = start(gh, WORKFLOW, {"version": version, "apply": str(live).lower(), "open_bugs": json.dumps(said), "urgent": urgent.strip()}, title)
        rt.say(f"started {title}: run {run_id} (https://github.com/{core_repo()}/actions/runs/{run_id})")
    else:
        rt.say(f"{title} runs already: run {run_id} is followed")
    data, _shown = watch(gh, run_id, timeout)
    told = chain_model(data, [], 0, version)
    out = Promotion(version=version, live=live, run_id=run_id, url=told.url, status=told.status, conclusion=told.conclusion, open_bugs=bugs, other_bugs=others)
    if told.status != "completed":
        return out.model_copy(update={"exit": WAITING, "lines": [f"{title}: run {run_id} is still {told.status} after {timeout} min; the same command follows it"]})
    said_there = judged(gh, read_run(gh, run_id))
    out.missing = [Proof(name=name, detail=detail) for word, text in said_there if word == "MISSING" for name, _, detail in [text.partition(": ")]]
    out.lines = [f"{word:8}{text}" for word, text in said_there if word in ("ok", "MISSING", "error")]
    out.lines += [f"open    {text}" for text in others]
    if told.conclusion == "success":
        out.lines.append(f"v{version} is Stable: the files of its Beta. NEXT  sm release after {version}" if live else
                         f"every proof is there; nothing was written. NEXT  sm release promote {version} --live")
        return out
    out.exit = 1
    if out.missing:
        out.lines += [f"v{version} stays on Beta: {len(out.missing)} proof(s) missing", *(f"  {proof.name}: {hint(proof.name, version, bugs, p0)}" for proof in out.missing)]
    else:
        out.lines.append(f"{title}: run {run_id} ended {told.conclusion}: gh run view {run_id} -R {core_repo()} --log-failed; after the fix the same command goes on where it stopped")
    return out
