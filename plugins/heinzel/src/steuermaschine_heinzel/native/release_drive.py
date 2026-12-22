"""`sm release drive VERSION`: the release driver, the one command that cuts a release. It takes every option of `sm release resume`
(the same function runs) and refuses first what is surely a typo: a VERSION that is no version, or one that is neither
the release in flight, the latest release, nor the next patch or minor after it. A release candidate X.Y.ZrcN is taken
only for the next patch or minor after the latest FINAL release, with N one above its highest rc tag or GitHub
release (else 1); naming an rc that is tagged but not yet published resumes it. The release train calls `sm release resume` itself, so its runs never pass this guard; its `daemon train` tick brings the journals up to date.
After a run the subject journals follow the working files (journal_view.mirrored)."""

from __future__ import annotations

import contextlib
import inspect
import re
from collections.abc import Callable
from typing import Any

from steuermaschine.engine import Refuse, Wait
from steuermaschine.helpdoc import H
from steuermaschine.native import native

from .. import state as statedir
from . import release_ios
from .coord_lib import journal
from .go import world
from .journal_view import mirrored
from .release import IOS_AT_PUBLISH, ReleaseRun, release_resume

VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
RC = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)rc([1-9][0-9]*)")  # one spelling only: never rc0, RC1, rc01, X.Yrc1, .devN
GAP_EXITS = (1, 70)  # a refusal or a tool error: the driver writes the `sm gap` note itself
WORDS = ("patch",)  # the unfinished release, else the next patch: the runner resolves it


def released(rows: list[dict[str, Any]]) -> str:
    """The highest X.Y.Z among the release tags."""
    found = [tuple(int(x) for x in m.groups()) for r in rows if (m := VERSION.fullmatch(str(r.get("tagName", "")).removeprefix("v")))]
    return ".".join(map(str, max(found))) if found else ""


def release_history(repo: str, read: Callable[[list[str]], Any]) -> list[dict[str, Any]] | None:
    """Keep the candidate tags and widen a full window until a final appears or the history runs out."""
    limit = 10
    while True:
        rows = read(["release", "list", "-R", repo, "-L", str(limit), "--json", "tagName"])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return None
        if len(rows) < limit or released(rows):
            return rows
        limit *= 4


def allowed(latest: str, in_flight: str) -> list[str]:
    """The versions `sm release drive VERSION` takes: in flight, the latest, and the next patch and minor after the latest."""
    out = [v for v in (in_flight, latest) if v]
    if (m := VERSION.fullmatch(latest)) is not None:
        major, minor, patch = (int(x) for x in m.groups())
        out += [f"{major}.{minor}.{patch + 1}", f"{major}.{minor + 1}.0"]
    return list(dict.fromkeys(out))


def next_rc(base: str, rows: list[dict[str, Any]]) -> int:
    """N of the next release candidate of `base` X.Y.Z: one above its highest rc among the rows read (the GitHub
    releases and, from the driver, the rc tags), else 1."""
    found = [int(m[4]) for r in rows if (m := RC.fullmatch(str(r.get("tagName", "")).removeprefix("v"))) and ".".join(m.groups()[:3]) == base]
    return max(found, default=0) + 1


def rc_tags(repo: str, read: Callable[[list[str]], Any]) -> Callable[[str], list[dict[str, Any]] | None]:
    """The rc tags of one base X.Y.Z on GitHub as release rows, else None (unreadable). An rc counts from its tag, not
    from its GitHub release (bead bq0vx: the next RC may start once the previous one is tagged)."""
    def tags(base: str) -> list[dict[str, Any]] | None:
        try:
            refs = read(["api", f"repos/{repo}/git/matching-refs/tags/v{base}rc"])
        except RuntimeError:
            return None
        if not isinstance(refs, list) or not all(isinstance(ref, dict) and isinstance(ref.get("ref"), str)
                                                 and ref["ref"].startswith("refs/tags/") for ref in refs):
            return None
        return [{"tagName": ref["ref"].removeprefix("refs/tags/")} for ref in refs]
    return tags


def guard_rc(version: str, found: re.Match[str], rows: list[dict[str, Any]], in_flight: str,
             tags: Callable[[str], list[dict[str, Any]] | None] | None = None) -> None:
    """A release candidate: of the next patch or minor after the latest FINAL release, numbered one above its highest
    rc (GitHub release or, with `tags`, tag)."""
    if version == in_flight:
        return
    latest, base = released(rows), ".".join(found.groups()[:3])
    nexts = allowed(latest, "")[1:]
    if base not in nexts:
        hint = "sm release drive patch"
        if nexts:
            seen = tags(nexts[0]) if tags is not None else []
            hint = f"sm release drive {nexts[0]}rc{next_rc(nexts[0], [*rows, *seen])}" if seen is not None else f"sm release drive {nexts[0]}rcN"
        raise Refuse(f"{version} is no build of the next patch or minor after the latest release "
                     f"{latest or '(none known)'} ({', '.join(nexts) or 'none known'})", hint, code=2)
    if tags is not None:
        tagged = tags(base)
        if tagged is None:
            raise Wait("the rc tags of GitHub could not be read, so the build number cannot be checked", "GitHub")
        published = {str(r.get("tagName", "")) for r in rows}
        if f"v{version}" in {str(t["tagName"]) for t in tagged} - published:
            return  # tagged, no GitHub release yet: the same command resumes it (publish, TestFlight, gap notes, journal)
        rows = [*rows, *tagged]
    if int(found[4]) != (want := next_rc(base, rows)):
        why = f"that is {base}rc{want}" + (" (this one is already tagged and published)" if int(found[4]) < want else "")
        raise Refuse(f"{version} is not the next build of {base}: {why}", f"sm release drive {base}rc{want}", code=2)


def guard(version: str, rows: list[dict[str, Any]] | None, in_flight: str,
          tags: Callable[[str], list[dict[str, Any]] | None] | None = None) -> None:
    if version in WORDS:
        return
    rc = RC.fullmatch(version)
    if not VERSION.fullmatch(version) and rc is None:
        raise Refuse(f"'{version}' is no version: give X.Y.Z (for example 0.9.55), X.Y.ZrcN (for example 0.9.56rc1) or `patch`",
                     "sm release drive patch", code=2)
    if rows is None:
        raise Wait("the release list of GitHub could not be read, so the version cannot be checked", "GitHub")
    if rc is not None:
        guard_rc(version, rc, rows, in_flight, tags)
        return
    latest = released(rows)
    ok = allowed(latest, in_flight)
    if version not in ok:
        nxt = allowed(latest, "")[1:2] or ["patch"]
        raise Refuse(f"{version} is neither the release in flight nor the latest or the next one ({', '.join(ok) or 'none known'})",
                     f"sm release drive {in_flight or nxt[0]}", code=2)


def rc_on_branch(version: str) -> bool:
    """The setting sends candidates to the release branch and VERSION was not started on the old path before."""
    from steuermaschine.native import runtime

    try:
        path = runtime().settings.get("rc_path")
    except RuntimeError:  # called outside a command, as the driver's own tests do
        return False
    return path == "branch" and not statedir.path("release").joinpath(f"v{version}.json").exists()


def candidates_only(version: str, in_flight: str, w: Any) -> str:
    """Why VERSION is not cut as a release from main ('' when it may be): candidates carry plain numbers now, so X.Y.Z is
    first a candidate and becomes the release with its own files. What is already under way on the older path goes on."""
    from .release_lib import rc

    if RC.fullmatch(version) or version == in_flight or (version in WORDS and in_flight) or not rc_on_branch(version):
        return ""
    plain, why = rc.plain_numbers(w.gh, w.repo)
    if why:
        raise Wait(f"how Core numbers a candidate could not be read ({why}), so it is not known whether {version} may be cut from main", "GitHub")
    return (f"Core's variable RELEASE_CHANNELS names beta: a new version is cut as a candidate with a plain number, and Core's promotion makes the same "
            f"files the release; {version} is not cut from main") if plain else ""


def release_drive(**options: Any) -> ReleaseRun:
    from . import driver

    driver.require("sm release drive")
    version = str(options.get("version") or "")
    if not options.get("absorb"):  # --absorb names a finished release by its version: the runner checks it
        w = world()
        journals = getattr(w, "journals", None)
        requested = w.now() if journals is not None else 0.0
        try:
            rows = release_history(w.repo, w.gh_json)
        except RuntimeError:
            rows = None
        from .release_read import release_status

        if RC.fullmatch(version) and rc_on_branch(version):
            raise Refuse(f"builds are cut on their release branch now (rc_path = branch): Core would not tag {version} from main",
                         "sm release build; back to the old path: rc_path = main, after the owner removed the rc rulesets", code=2)
        try:
            status = release_status(line=False)
            in_flight = status.version if status.active else ""
        except Refuse:
            in_flight = ""
        guard(version, rows, in_flight, rc_tags(w.repo, w.gh_json))
        if why := candidates_only(version, in_flight, w):
            raise Refuse(why, "sm release build", code=2)
        if journals is not None and RC.fullmatch(version):
            journals.append("version", version, "requested", {"version": version}, requested)
    at_publish = IOS_AT_PUBLISH.set(True)  # the iOS build starts when the release is published, beside the tail
    try:
        done = release_resume(**options)
    except Refuse as refusal:
        if refusal.code in GAP_EXITS:
            gap_note(version, refusal.code, refusal.message)
        raise
    except Exception as error:  # a tool error ends with exit 70: the gap is written before it propagates
        gap_note(version, 70, f"{type(error).__name__}: {str(error)[:200]}")
        raise
    finally:
        IOS_AT_PUBLISH.reset(at_publish)
    if not isinstance(done, ReleaseRun):  # the train's stand-ins and tests hand back other shapes: nothing to add
        return done
    if done.exit == 0 and done.finished and done.accepted and not done.ios:  # a candidate too: TestFlight X.Y.Z, the next build
        done.ios = release_ios.stage(world(), done.version)  # not started at publish by this call: still a stage of an accepted release
    if done.exit in GAP_EXITS:
        gap_note(version, done.exit, done.stopped or next((line for line in reversed(done.lines) if line.strip()), "no reason shown"))
    return done


def gap_note(version: str, code: int, reason: str) -> None:
    """What `sm note` does: one line `sm gap: ...` in the log of the day. It never raises: the run's own exit stays."""
    text = " ".join(f"sm gap: `sm release drive {version}` exited {code}: {reason}".split())
    with contextlib.suppress(Exception):
        journal.note(text)


release_drive.__signature__ = inspect.signature(release_resume, eval_str=True)  # type: ignore[attr-defined]  # every option of `release resume`
release_drive.__annotations__ = {name: p.annotation for name, p in release_drive.__signature__.parameters.items()} | {"return": ReleaseRun}
release_drive = native("release drive", writes=True, help=H(
    "Release one version: cut, merge, tag, publish and accept it from this host, with a guard against a mistyped version.",
    "Use when a release is due, or to go on with one that stopped: the same command continues where it stopped.",
    "what `sm release resume` changes: the freeze, the release PR and its merge, the tag, PyPI, compose, acceptance and the iOS build (TestFlight).",
    "sm release drive 0.9.55", "sm why 0.9.55",
    "VERSION must be X.Y.Z or `patch`, and the release in flight, the latest release or the next patch or minor after it;\n"
    "or a build X.Y.ZrcN of the next patch or minor after the latest release, N one above its highest\n"
    "rc tag or GitHub release (else 1; an rc tagged but not yet published resumes by naming it again): it stays a pre-release, never Latest, and never runs with --live (the Mini follows stable).\n"
    "Anything else refuses with exit 2 before anything runs. Every option of `sm release resume` works here.\n"
    "At publish it starts the iOS stage for that version, internal TestFlight group only (NOT-CLEAN is an alarm, never an\n"
    "un-publish; it never holds acceptance or the Mini update; not for a release already NOT ACCEPTED). The command\n"
    "ends only when that step has ended, also after a stop (its line says so). Exit 75: a fact is\n"
    "not true yet (the wheel asset or PyPI), run the same command again. Every exit 1 or 70 writes its own gap note."))(mirrored(release_drive))
