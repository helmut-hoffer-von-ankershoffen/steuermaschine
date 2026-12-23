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
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from . import driver
from .alarm_lib.asks import child_env, tracker_dir
from .release_ci import EXACT, chain_model, client, core_repo, read_run, start, watch
from .release_lib import rc, stage
from .tasks_lib import schema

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
    open_bugs: list[str] = []
    missing: list[Proof] = []
    exit: int = 0
    lines: list[str] = []

    def render(self) -> list[str]:
        return self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


def open_bugs(rt: Any) -> list[str]:
    """The ids of every open P0 and P1 bug of the product, from the tracker. Raises Wait when it cannot be read: an unread list
    is never an empty one."""
    done = rt.providers.commands.run(["bd", "list", "--type", "bug", "--status", "open,in_progress,blocked", "--json", "--limit", "0"],
                                     cwd=str(tracker_dir(rt.settings)), env=child_env(rt.settings), timeout=60)
    try:
        rows = json.loads(done.out[done.out.index("["):]) if done.rc == 0 else None
    except ValueError:
        rows = None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise Wait("the open bugs cannot be read from the tracker, so nobody can say that no P0 or P1 is open", "the issue tracker")
    found = [str(row["id"]) for row in rows if row.get("priority") in (0, 1) and (not (repos := PRODUCT_LABELS & set(schema.labels(row))) or repos & PRODUCT)]
    return sorted(name.rpartition("-")[2] for name in found)


PRODUCT_LABELS = PRODUCT | {"sm", "site", "management"}  # the repository labels of the tracker's schema; a bug without one counts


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
            done = gh.run(["api", "--allow-escape-sequences", f"repos/{core_repo()}/actions/jobs/{job['databaseId']}/logs"], timeout=60)
            found += [(word.strip(" :"), text.strip()) for word, text in JUDGED.findall(done.out if done.rc == 0 else "")]
    return list(dict.fromkeys(found))


def hint(name: str, version: str, bugs: list[str]) -> str:
    """What brings a missing proof."""
    if name in ("stable update", "performance"):
        return f"gh workflow run {STABLE_UPDATE} -R {core_repo()} --ref main -f version={version} -f apply=true   (two clean Macs, then this command again)"
    if name == "open bugs":
        return f"fix or re-rank them in the tracker: {', '.join(bugs) or 'sm work list'}"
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
    "their ids only. A missing proof is named with what brings it. --live only on the driver, and not while such a bug is open.\n"
    "--urgent REASON: an urgent fix needs 60 minutes on Beta instead of 24 hours; it replaces no other proof.\n"
    "A run for the same version that still goes is followed, not started again. Exit 0: every proof is there (with --live: it is\n"
    "Stable); 1: refused, the missing proofs are named; 75: still running after --timeout, or a fact cannot be read."))
def release_promote(version: str = typer.Argument(..., metavar="VERSION", help="The candidate X.Y.Z on Beta."),
                    live: bool = typer.Option(False, "--live", help="Promote it; without: Core's dry run."),
                    urgent: str = typer.Option("", "--urgent", metavar="REASON", help="Why an urgent fix takes less than 24 hours on Beta."),
                    timeout: int = typer.Option(120, "--timeout", metavar="MINUTES", help="Minutes to follow the run (default 120).")) -> Promotion:
    rt, version = runtime(), version.removeprefix("v")
    if urgent and len(urgent.strip()) < URGENT:
        raise Refuse(f"--urgent needs a reason of at least {URGENT} characters: Core prints and keeps it", "sm release promote --help", code=2)
    if live:
        driver.require("sm release promote --live")
    gh = client()
    line, begun = may_promote(gh, version)
    rt.say(line)
    bugs = open_bugs(rt)
    title = f"Promote v{version}" + ("" if live else " (dry run)")
    run_id = running(gh, title)
    if run_id is None:
        if live and bugs and not begun:  # a promotion that began has its proofs: only the steps that are left are done
            raise Refuse(f"{len(bugs)} open P0 or P1 bug(s) of the product: {', '.join(bugs)}; Core promotes nothing then", hint("open bugs", version, bugs))
        said = {"version": version, "checked_at": datetime.fromtimestamp(rt.providers.clock.now(), UTC).isoformat(timespec="seconds"), "open": bugs,
                "query": "open P0 and P1 bugs of core, plugin, desktop and apple in the issue tracker, read by sm"}
        run_id = start(gh, WORKFLOW, {"version": version, "apply": str(live).lower(), "open_bugs": json.dumps(said), "urgent": urgent.strip()}, title)
        rt.say(f"started {title}: run {run_id} (https://github.com/{core_repo()}/actions/runs/{run_id})")
    else:
        rt.say(f"{title} runs already: run {run_id} is followed")
    data, _shown = watch(gh, run_id, timeout)
    told = chain_model(data, [], 0, version)
    out = Promotion(version=version, live=live, run_id=run_id, url=told.url, status=told.status, conclusion=told.conclusion, open_bugs=bugs)
    if told.status != "completed":
        return out.model_copy(update={"exit": WAITING, "lines": [f"{title}: run {run_id} is still {told.status} after {timeout} min; the same command follows it"]})
    said_there = judged(gh, read_run(gh, run_id))
    out.missing = [Proof(name=name, detail=detail) for word, text in said_there if word == "MISSING" for name, _, detail in [text.partition(": ")]]
    out.lines = [f"{word:8}{text}" for word, text in said_there if word in ("ok", "MISSING", "error")]
    if told.conclusion == "success":
        out.lines.append(f"v{version} is Stable: the files of its Beta. NEXT  sm release after {version}" if live else
                         f"every proof is there; nothing was written. NEXT  sm release promote {version} --live")
        return out
    out.exit = 1
    if out.missing:
        out.lines += [f"v{version} stays on Beta: {len(out.missing)} proof(s) missing", *(f"  {proof.name}: {hint(proof.name, version, bugs)}" for proof in out.missing)]
    else:
        out.lines.append(f"{title}: run {run_id} ended {told.conclusion}: gh run view {run_id} -R {core_repo()} --log-failed; after the fix the same command goes on where it stopped")
    return out
