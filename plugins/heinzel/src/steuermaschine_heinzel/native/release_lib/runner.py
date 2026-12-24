#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""hz-release X.Y.Z|patch [--intro "what changed for users"] [--snapshot-acceptance] [--timeout MINUTES]   |   hz-release --plugin NAME

The release steps of AGENTS.md section 6 as one resumable command. Every step is checked against GitHub or PyPI first,
so running it again continues where it stopped: freeze merges, wait for a green main tip, open and merge the release
PR (its intro: `--intro`, else drafted from the commit subjects), wait for the tag, unfreeze (the freeze covers cut -> tag only), PyPI, wait
until no compose runs, compose, acceptance, then print the verdict with the failing cases. `patch` reuses the version
of an unfinished release.
Dispatch times are kept in ~/.cache/hz-release.json to tell our workflow runs from other people's. Exit 0 accepted.

`--snapshot-acceptance` pins acceptance to an exact, tag-pinned public snapshot (the freeze is lifted at the tag anyway).
The tagged workflow must support expected artifact digests and a run marker; older tags retain the default path.
A release owns its freeze, one core coordinator runs at a time, and a changed resume identity stops for review.
`--pause` releases only an unfinished, pre-tag release-owned hold after fail-closed remote checks; normal resume
reacquires that same hold before contacting GitHub. Incident holds are never removed.
Without a hold identity (default path, stopped before the release PR) `--pause` removes only the freeze sentinel that
driver provably set: empty, made after the receipt, with no release PR, branch, tag or PyPI version.
A pause before the release PR also deletes the local-only release branch of the release checkout at its exact head.
`X.Y.Z --withdraw --reason TEXT` takes back an unpublished, untagged release, also after its PR opened: the PR closed,
its runs cancelled, both branches deleted at the recorded head, its freeze lifted and the receipt archived.
`X.Y.Z --replace-tag --reason TEXT` replaces the unpublished tag of a failed publication (release_lib/replace_tag.py).
`--prepare-only` resumes the exact paused hold and original PR readiness, audits the preparation and exits before
main validation, merge, dispatch or publication. Refresh the release branch only after this preparation succeeds.
`X.Y.Z --drop-candidate --reason TEXT [--close-pr]` drops a candidate that is provably before publication (a red
candidate that will be cut again), so a fresh `hz-release X.Y.Z` starts clean. It proves from typed replies: no tag
vX.Y.Z and no GitHub release on the remote, PyPI answers 404 for the version, no merged release PR, the release PR
closed or absent, the branch release/vX.Y.Z absent and no workflow run on that branch still active (a candidate
that still runs is never dropped, with or without `--close-pr`: wait for it or cancel it yourself). `--close-pr`
requests conditional deletion of the exact recorded branch and verifies that GitHub closed its PR. It cancels no workflow run. Then it removes ONLY the hold this release
owns (never the incident sentinel or another release's hold) and moves the receipt, with the reason and the evidence,
to ~/.cache/hz-release-dropped/vX.Y.Z-<UTC>.json; an owner waiver recorded for this version moves there too. Every
other case is refused with the exact unmet condition; a transport failure is never read as absence. Not for a
tag-on-green-main release, a finished release or a tail (past its tag: reject or absorb instead).
`--plugin NAME` releases a plugin whose version in heinzel-plugins main is not on PyPI yet, and verifies PyPI.

Pipelined (research/pipelined-release-train-2026-11-08.md): at the tag the receipt moves to ~/.cache/hz-release/vX.json
(lock vX.lock) and the global lock is freed, so the next candidate starts while this tail runs; `hz-release X` resumes
a tail by name. Before its merge (= publication) a release waits at `previous release accepted` for the previous tail's
verdict: ACCEPTED, or `hz-release --absorb X --reason "fixed in Y by #PR"` after a fix-forward (no waiver).
`hz-release migrate-legacy` (one time, no release command running): moves a FINISHED global receipt written by the
pre-handoff hz-release to ~/.cache/hz-release/vX.json; a missing `accepted` is recorded as false (NOT accepted).

Tag-on-green-main (core ADR 0144; research/continuous-release-2026-11-08.md), behind the flag HZ_RELEASE_TAG_ON_MAIN
(env =1 or the file ~/.cache/hz-release-tag-on-main; default OFF; read once per version and pinned in
~/.cache/hz-release-flow/vX.json, see tools/release_flow.py). Steps: main gate, `bump PR open` (release.sh --on-main:
branch bump/vX), `bump PR merged` (hz-ship: the queue merges it like any lean PR; no freeze, no pre-merge guard),
`candidate verified` (release_candidate_policy.verify_commit on the bump commit's first-attempt full main push run, the
existing waiver rule only), `tag` (dispatch release-tag.yml with that sha; the tag must point at it), handoff, release
published, `previous release accepted` (now before PyPI), PyPI, compose, acceptance. A refused candidate stops with
`fix forward on main, then hz-release X --refresh`: --refresh cuts `chore(release): vX (refresh)` at the same version
and its commit is the next candidate. Current restriction: this optional flow only adopts already-created bump or
refresh PRs. Fresh creation is refused until its push path has separately reviewed focused hook inputs; keep the
mode disabled for new cuts. Existing tagged tails and the ordinary release/vX flow remain supported."""

import argparse
import ast
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from steuermaschine import fetching, pushing
from steuermaschine.config import child_environment

from ... import state as statedir  # the plugin's state paths
from ..queue_lib import (
    core_facts,
    hzlib,  # noqa: E402
    main_lanes,
    main_tip,
    overrides,
    release_candidate,
    release_flow,
    runner_lost,
)
from . import acceptance_capacity as release_acceptance_capacity
from . import (
    base_lanes,
    compose_dependency,
    versions,
    wire,  # moved: siblings are imported relatively, no sys.path entry
)
from . import candidate_capacity as release_candidate_capacity
from . import candidate_policy as release_candidate_policy
from . import notes_audit as release_notes_audit  # noqa: E402
from . import pr_body as release_pr_body  # noqa: E402
from . import rejection as release_rejection
from . import signing as release_signing
from . import snapshot as release_snapshot  # noqa: E402
from . import stage as release_stage

CORE, PLUGINS = hzlib.CORE, hzlib.PLUGINS
POLL = 10  # one hand-off costs at most this much; four of them made 1.5 min per release at 30 s
# PyPI lists a fresh upload a few moments after the publishing run ends: a successful run without the version on PyPI
# is a failure only after this many seconds of polling (heinzel-resource 0.1.5, run 43442192106).
PYPI_PROPAGATION = 300
ACCEPTED = ("ACCEPTED", "ACCEPTED_EXCEPT_UNPROVABLE")
# Exact historical rebuild workflows retain their original resume path. Unknown/new workflows require a producer
# manifest; absence can never downgrade them to the historical path. This is readiness only, not upload authority.
LEGACY_PYPI_WORKFLOWS = {
    "cc04ac52621d09a63ac8563cbc8cc5dfa65e6ddac2d7f0b4d9da790334d42ebd",  # e822215e5 (through 0.9.16)
    "d19c2376cca0f47565dba9a348820ee83553736f5810db47ca07f3b766d05d05",  # e29b41f85
    "da07d80b89a55fdd20e7fa3ddefed29cb33d52837d3a1d7b5c164f93aab29dce",  # d6f8113d1
    "4ebd6e9f19cfd67a2207c81c4737c4cdfa5b0c30e1e3f378c58799c52be88147",  # ab415cb7d
    "9d6625b25aef8ef64a3d4f9df4e63dd74eaed3e069510189561e1bdeaef1c466",  # 2cdeb3afd
}
MAX_PRODUCER_MANIFEST = 64 * 1024
VERDICT = re.compile(r'^(?P<job>[^\t]+)\t[^\t]*\t\S+\s+(?P<json>\{"verdict".*\})\s*$')


class Stop(Exception):
    code = 1


class NoAnswer(Stop):
    """GitHub did not answer a read, and nothing that the read was for has begun: the same command later goes on."""

    code = 75


# Pipelined train (research/pipelined-release-train-2026-11-08.md): the global receipt ~/.cache/hz-release.json and
# the global lock ~/.cache/hz-release.lock cover only freeze -> tag (one candidate at a time). At the tag the receipt is
# handed off to ~/.cache/hz-release/vX.Y.Z.json under its own lock vX.Y.Z.lock and the global lock is freed, so the
# next candidate can be cut while this release's tail (PyPI, compose, acceptance) runs. RECEIPT_OVERRIDE then points
# every receipt read and write (state, remember, rejection, capacity) at the tail receipt; key sets are unchanged.
RECEIPT_OVERRIDE: Path | None = None
GLOBAL_LOCK = None  # open file object holding the global release lock (main)
TAIL_LOCK: tuple[str, object] | None = None  # (version, open file object holding vX.Y.Z.lock)
FINAL_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
EXACT_VERSION = re.compile(FINAL_VERSION.pattern + versions.RC_SUFFIX)  # a final X.Y.Z or a release candidate X.Y.ZrcN


def global_receipt() -> Path:
    return statedir.path("release.json")


def plugin_receipt() -> Path:
    """Plugin release dispatch stamps: their own file, never keys of the core release receipt."""
    return statedir.path("release-plugins.json")


PLUGIN_KEY = re.compile(r"plugin-heinzel-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9]+\.[0-9]+\.[0-9]+(?:_[a-z_]+)?")


def plugin_keys(data: dict) -> dict:
    """The plugin dispatch stamps (and their run bindings) inside a receipt."""
    return {key: value for key, value in data.items() if PLUGIN_KEY.fullmatch(key)}


def paths() -> tuple[Path, Path]:
    return statedir.path("merge-freeze"), RECEIPT_OVERRIDE or global_receipt()


def tail_dir() -> Path:
    return statedir.path("release")


def tail_receipt(version: str) -> Path:
    return tail_dir() / f"v{version}.json"


def tail_lock(version: str) -> Path:
    return tail_dir() / f"v{version}.lock"


def vkey(version: str) -> versions.Version:
    """PEP 440 order (X.Y.ZrcN below X.Y.Z); never int() per part, which crashes on `99rc1`."""
    return versions.key(version)


def acquire_global_lock() -> None:
    """Core and plugin commands share the global receipt; they take this lock before reading or writing any state."""
    global GLOBAL_LOCK
    path = global_receipt().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock.close()
        raise Stop("another release command is running") from exc
    GLOBAL_LOCK = lock


def free_global_lock() -> None:
    global GLOBAL_LOCK
    if GLOBAL_LOCK is not None:
        fcntl.flock(GLOBAL_LOCK, fcntl.LOCK_UN)
        GLOBAL_LOCK.close()
        GLOBAL_LOCK = None


def take_tail_lock(version: str) -> None:
    """One process per release tail. Non-blocking: a second tail command for the same version stops."""
    global TAIL_LOCK
    if TAIL_LOCK is not None:
        if TAIL_LOCK[0] == version:
            return
        raise Stop(f"this command already owns the tail of v{TAIL_LOCK[0]}")
    tail_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = tail_lock(version).open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        lock.close()
        raise Stop(f"tail of v{version} is running") from exc
    TAIL_LOCK = (version, lock)


def free_tail_lock() -> None:
    global TAIL_LOCK
    if TAIL_LOCK is not None:
        fcntl.flock(TAIL_LOCK[1], fcntl.LOCK_UN)
        TAIL_LOCK[1].close()
        TAIL_LOCK = None


def route_to_tail(version: str) -> None:
    """Resume, reject or absorb a release past its tag: its own receipt and lock; the global lock is freed."""
    global RECEIPT_OVERRIDE
    take_tail_lock(version)
    RECEIPT_OVERRIDE = tail_receipt(version)
    free_global_lock()


def fsync_dir(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def hand_off_tail() -> None:
    """At the tag: move the receipt to ~/.cache/hz-release/vX.json under vX.lock, then free the global lock. The
    global receipt is then absent, which starts the next release (one candidate at a time stays: freeze -> tag).
    Idempotent: a resume past the handoff is already routed to the tail receipt by main()."""
    global RECEIPT_OVERRIDE
    if RECEIPT_OVERRIDE is not None:
        return
    version = state().get("version")
    if not isinstance(version, str) or not EXACT_VERSION.fullmatch(version):
        raise Stop("cannot hand off a receipt without an exact version")
    target = tail_receipt(version)
    take_tail_lock(version)
    if target.exists():
        raise Stop(f"tail receipt {target} already exists next to the global receipt; preserving both for recovery")
    try:
        os.replace(global_receipt(), target)
        fsync_dir(target.parent)
        fsync_dir(global_receipt().parent)
    except OSError as exc:
        raise Stop("cannot hand off the release receipt to its tail receipt") from exc
    RECEIPT_OVERRIDE = target
    free_global_lock()
    hzlib.say(f"ok   handed off to the tail receipt v{version}.json (release lock free for the next candidate)")


def legacy_finished_receipt() -> dict | None:
    """The global receipt when it is a FINISHED release with an exact version (written before the handoff existed)."""
    try:
        data = json.loads(global_receipt().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Stop("release receipt is unreadable or corrupt; preserving it for recovery") from exc
    if (isinstance(data, dict) and data.get("finished") and isinstance(data.get("version"), str)
            and EXACT_VERSION.fullmatch(data["version"])):
        return data
    return None


def migrate_legacy_receipt() -> str | None:
    """A FINISHED global receipt written before the handoff existed (e.g. 0.9.31) becomes its tail receipt, so
    `previous release accepted` and `--absorb` see it. A missing `accepted` counts as NOT accepted (the old verdict
    line did not record it): the next release then needs `--absorb X --reason` with a fix PR or a review line.
    Caller holds the global lock. Takes vX.lock only for the move, so N's tail commands are never held up."""
    try:
        data = json.loads(global_receipt().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Stop("release receipt is unreadable or corrupt; preserving it for recovery") from exc
    if not isinstance(data, dict) or not data.get("finished"):
        return None
    version = data.get("version")
    if not isinstance(version, str) or not EXACT_VERSION.fullmatch(version):
        raise Stop("finished legacy receipt has no exact version; preserving it for recovery")
    target = tail_receipt(version)
    if target.exists():
        raise Stop(f"tail receipt {target} already exists next to the finished global receipt; preserving both for recovery")
    tail_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    with tail_lock(version).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Stop(f"tail of v{version} is running") from exc
        moved = data | {"accepted": data.get("accepted") is True, "migrated_from_global_at": now_iso()}
        global RECEIPT_OVERRIDE
        saved, RECEIPT_OVERRIDE = RECEIPT_OVERRIDE, target
        try:
            write_state(moved)
        finally:
            RECEIPT_OVERRIDE = saved
        global_receipt().unlink()
        fsync_dir(global_receipt().parent)
    hzlib.say(f"ok   migrated the finished legacy receipt {version} to the tail receipt v{version}.json "
              f"(accepted: {moved['accepted']})")
    return version


def tail_receipts() -> list[tuple[str, dict]]:
    """(version, receipt) of every tail receipt, oldest first. Unreadable tail receipts fail closed."""
    out = []
    for path in tail_dir().glob("v*.json") if tail_dir().is_dir() else []:
        version = path.stem[1:]
        if not EXACT_VERSION.fullmatch(version):
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise Stop(f"tail receipt {path.name} is unreadable or corrupt; preserving it for recovery") from exc
        if not isinstance(data, dict):
            raise Stop(f"tail receipt {path.name} is not an object; preserving it for recovery")
        out.append((version, data))
    return sorted(out, key=lambda item: vkey(item[0]))


def guard_tails(version: str) -> None:
    """Never cut at or below a release that is past its tag: the tail owns its version (resume it by name)."""
    if RECEIPT_OVERRIDE is not None:
        return
    for other, data in tail_receipts():
        if other == version:
            raise Stop(f"release {version} is past its tag (tail receipt v{version}.json): run sm release resume {version}")
        if vkey(other) > vkey(version) and not data.get("finished"):
            raise Stop(f"release {other} is past its tag and unfinished; never cut {version} below it")


def previous_release(version: str) -> tuple[str, dict[str, Any]] | None:
    """The newest release below `version` that has a tail receipt (or a finished legacy receipt), else None."""
    previous = [(other, data) for other, data in tail_receipts() if vkey(other) < vkey(version)]
    legacy = legacy_finished_receipt()  # pre-handoff hz-release: a missing `accepted` is NOT accepted
    if legacy and vkey(legacy["version"]) < vkey(version) and legacy["version"] not in {v for v, _ in previous}:
        previous = sorted(previous + [(legacy["version"], legacy)], key=lambda item: vkey(item[0]))
    return previous[-1] if previous else None


def previous_accepted(version: str) -> bool:
    """N+1's merge publishes it, so it waits for N's verdict: ok when N is ACCEPTED or explicitly absorbed."""
    found = previous_release(version)
    if found is None:
        return True
    other, data = found
    if not data.get("finished"):
        return False
    if data.get("accepted") is True or data.get("absorbed_by"):
        return True
    raise Stop(f"previous release {other} NOT ACCEPTED (run {data.get('acceptance_run')}): fix forward and "
               f"sm release resume {other} --absorb --reason ..., or sm release train clear")


def resolved(data: dict[str, Any]) -> bool:
    """A finished tail with a verdict the next release may build on: ACCEPTED or explicitly absorbed."""
    return bool(data.get("finished")) and (data.get("accepted") is True or bool(data.get("absorbed_by")))


def open_tails_below(version: str) -> list[tuple[str, dict[str, Any]]]:
    """Every unresolved release below `version` above the newest resolved FINAL, newest first. An ACCEPTED release
    candidate does not end the walk: a red rc1 under an ACCEPTED rc2 (rc2 cut while rc1 ran, bead bq0vx) stays open
    until it is absorbed. Before bq0vx each release waited for its previous one, so this was at most that release."""
    found = [(other, data) for other, data in tail_receipts() if vkey(other) < vkey(version)]
    legacy = legacy_finished_receipt()
    if legacy and vkey(legacy["version"]) < vkey(version) and legacy["version"] not in {v for v, _ in found}:
        found.append((legacy["version"], legacy))
    out = []
    for other, data in sorted(found, key=lambda item: vkey(item[0]), reverse=True):
        if resolved(data):
            if not versions.is_rc(other):
                break
            continue
        out.append((other, data))
    return out


def not_accepted(other: str, data: dict[str, Any]) -> Stop:
    return Stop(f"previous release {other} NOT ACCEPTED (run {data.get('acceptance_run')}): fix forward and "
                f"sm release resume {other} --absorb --reason ..., or sm release train clear")


TAIL_START_LIMIT = 3600
"""Seconds after its publication by which a published release's hosted tail has at least one run; none by then means
its dispatch was lost: the gate stops instead of waiting forever."""


def published_age(release: dict[str, Any]) -> float | None:
    """Seconds since GitHub published the release, else None (unreadable)."""
    stamp = release.get("published_at")
    try:
        at = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC) if isinstance(stamp, str) else None
    except ValueError:
        return None
    return None if at is None else (datetime.now(UTC) - at).total_seconds()


def tail_state(other: str, data: dict[str, Any]) -> str:
    """'' when release candidate `other` is published and its tail is not red so far, else why the next RC waits.
    Red stops: a finished NOT ACCEPTED verdict, a marker without ACCEPTED, a missing tail run past TAIL_START_LIMIT.
    Red waits: a rejection in progress, a newest completed tail run that is not a success (a retry running after a
    failure included). A running tail counts as green so far, never as ACCEPTED: nothing is written. Read live on every
    call; any doubt or API error waits."""
    if data.get("finished"):
        if resolved(data):
            return ""
        raise not_accepted(other, data)
    if data.get("rejection") or data.get("release_status") in {"REJECTING", "REJECTED"} or data.get("accepted") is False:
        return "its rejection is in progress"
    tag = f"v{other}"
    release = published_release(CORE, tag)
    if release is None or not isinstance(release.get("assets"), list):
        return "it is not published"
    names = [asset.get("name") if isinstance(asset, dict) else None for asset in release["assets"]]
    if None in names:
        return "its release assets are unreadable"
    if ACCEPTANCE_ASSET in names:
        marker = hosted_marker(tag)
        if marker is None or marker.get("accepted") is not True:
            raise Stop(f"previous release {other}: its release marker holds no ACCEPTED verdict; sm release resume {other} "
                       f"records it (then fix forward and absorb it)")
    rows = hzlib.ghj("run", "list", "-R", CORE, "--workflow", HOSTED_TAIL, "-L", TAIL_RUN_WINDOW, "--json",
                     "databaseId,status,conclusion,displayTitle,createdAt", default=None)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return "its hosted tail run list is unreadable"
    mine = sorted((row for row in rows if row.get("displayTitle") == f"Release tail v{other}"),
                  key=lambda row: (str(row.get("createdAt") or ""), str(row.get("databaseId"))))
    if not mine:
        age = published_age(release)
        if age is not None and age > TAIL_START_LIMIT:
            raise Stop(f"previous release {other}: published {int(age // 60)} min ago and its hosted tail never started; "
                       f"{tail_again(other)}")
        return "its hosted tail has not started"
    completed = [row for row in mine if row.get("status") == "completed"]
    if completed and completed[-1].get("conclusion") != "success":
        return f"its hosted tail run {completed[-1].get('databaseId')} ended {completed[-1].get('conclusion')}"
    return ""


def final_state(other: str, data: dict[str, Any]) -> str:
    """'' when release `other` is resolved, else why it blocks: unfinished waits, finished NOT ACCEPTED stops."""
    if resolved(data):
        return ""
    if data.get("finished"):
        raise not_accepted(other, data)
    return "its verdict is open"


LAST_WAIT: dict[str, str] = {}


def previous_ok(version: str) -> bool:
    """The `previous release accepted` gate. A final (and so Latest) waits for the previous release's verdict
    (`previous_accepted`) and for every open release below it. A release candidate (owner 18 Dec, bead bq0vx: RC after
    RC) waits until every open release candidate below it is published and its tail is not red; an open FINAL below it
    still needs its verdict. A rejected, NOT ACCEPTED or failed tail blocks; the wait names it."""
    rc = versions.is_rc(version)
    if not rc and not previous_accepted(version):
        return False
    for other, data in open_tails_below(version):
        why = tail_state(other, data) if rc and versions.is_rc(other) else final_state(other, data)
        if why:
            line = f"wait previous release {other}: {why}"
            if LAST_WAIT.get(version) != line:
                LAST_WAIT[version] = line
                hzlib.say(line)
            return False
    return True


TAIL_RUN_CAP = 3
"""Core's Release tail dispatches itself again after a failure only while a version has fewer than this many runs."""
TAIL_RUN_WINDOW = "100"
PREVIOUS_CHECK_EVERY = 300  # seconds between two live reads of the previous release's hosted tail while a final waits
RC_PREVIOUS_CHECK_EVERY = 30  # the same for a release candidate (bead zpp4m): its poll lag cost up to 5 min per cut


def previous_check_every(version: str) -> int:
    """Seconds between two live reads of the previous release's hosted tail: 30 for a release candidate, 300 for a final."""
    return RC_PREVIOUS_CHECK_EVERY if versions.is_rc(version) else PREVIOUS_CHECK_EVERY


def hosted_tail_exhausted(version: str, data: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """(exhausted, why not, evidence): True only when the receipt AND GitHub both show a published release whose hosted
    tail ended without a verdict after using its run cap. Any doubt or API error answers False (fail closed)."""
    if data.get("version") != version or data.get("hosted_tail") is not True:
        return False, "its receipt is not a hosted-tail receipt", {}
    if data.get("finished") or "accepted" in data or data.get("absorbed_by"):
        return False, "its receipt already holds a verdict", {}
    rows = hzlib.ghj("run", "list", "-R", CORE, "--workflow", HOSTED_TAIL, "-L", TAIL_RUN_WINDOW, "--json",
                     "databaseId,status,conclusion,displayTitle,createdAt", default=None)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False, "the hosted tail run list is unreadable", {}
    mine = [row for row in rows if row.get("displayTitle") == f"Release tail v{version}"]
    if any(type(row.get("databaseId")) is not int for row in mine):
        return False, "a hosted tail run has no run ID", {}
    if any(row.get("status") != "completed" for row in mine):
        return False, "its hosted tail is running", {}
    if len(mine) < TAIL_RUN_CAP:
        return False, f"its hosted tail has runs left ({len(mine)} of {TAIL_RUN_CAP})", {}
    if any(row.get("conclusion") == "success" for row in mine):
        return False, f"a hosted tail run succeeded: sm release resume {version} records its verdict", {}
    release = hzlib.ghj("api", f"repos/{CORE}/releases/tags/v{version}", default=None)
    if not isinstance(release, dict) or release.get("draft") is not False or not isinstance(release.get("assets"), list):
        return False, f"the GitHub release v{version} is unreadable or not published", {}
    names = [asset.get("name") if isinstance(asset, dict) else None for asset in release["assets"]]
    if None in names or ACCEPTANCE_ASSET in names:
        return False, f"the release v{version} carries a verdict marker: sm release resume {version} records it", {}
    if not pypi_has("heinzel", version):
        return False, f"heinzel {version} is not on PyPI", {}
    runs_seen = sorted(mine, key=lambda row: str(row.get("createdAt") or ""))
    return True, "", {"runs": [row["databaseId"] for row in runs_seen],
                      "conclusions": [row.get("conclusion") for row in runs_seen], "cap": TAIL_RUN_CAP, "checked_at": now_iso()}


def previous_gate(version: str) -> tuple[Callable[[], None], Callable[[], None]]:
    """(announce, check) for the `previous release accepted` wait: one line naming the release waited for and what it
    needs; a check that stops at once when that release's hosted tail is exhausted and so can never finish by itself."""
    last = {"at": 0.0}

    def announce() -> None:
        found = previous_release(version)
        if found is not None:
            other = found[0]
            need = ("is published and its tail is not red (release candidate)"
                    if versions.is_rc(version) and versions.is_rc(other) else "is ACCEPTED or absorbed")
            hzlib.say(f"wait previous release {other}: {version} merges only after {other} {need} "
                      f"(sm why {other}; polling every {POLL}s)")

    def check() -> None:
        if time.time() - last["at"] < previous_check_every(version):
            return
        last["at"] = time.time()
        for other, data in open_tails_below(version):
            if data.get("finished") or data.get("hosted_tail") is not True:
                continue
            exhausted, _, evidence = hosted_tail_exhausted(other, data)
            if exhausted:
                raise Stop(f"previous release {other}: its hosted tail used all {TAIL_RUN_CAP} runs "
                           f"({', '.join(str(run) for run in evidence['runs'])}) and ended without a verdict; it never "
                           f"finishes by itself. Fix the cause and {tail_again(other)}; or, if {other} can never be accepted, "
                           f"sm release resume {other} --absorb --reason \"fixed in {version} by #PR\"; then sm release resume {version}")

    return announce, check


def newest_core_tag() -> tuple[int, str]:
    """(gh exit, newest vX.Y.Z tag): held pre-releases count (Publish holds every release until acceptance, core
    ADR 0114), so a held or absorbed N is never cut again; Dev builds, app-v tags and drafts never count."""
    code, out = hzlib.gh("release", "list", "-R", CORE, "--exclude-drafts", "-L", "200", "--json", "tagName", "--jq", ".[].tagName")
    tags = [t for t in out.split() if t.startswith("v") and FINAL_VERSION.fullmatch(t[1:])] if code == 0 else []
    if tags:  # a release candidate is never the latest core release: the next patch after it is its final
        return 0, max(tags, key=lambda t: vkey(t[1:]))
    return hzlib.gh("api", f"repos/{CORE}/releases/latest", "--jq", ".tag_name")


def absorber_version(version: str) -> str:
    """The release that absorbs X: the open release/* PR above X, else releases/latest + 1 patch."""
    prs = hzlib.ghj("pr", "list", "-R", CORE, "--state", "open", "--json", "headRefName", default=None)
    if isinstance(prs, list):
        found = sorted((p["headRefName"].removeprefix("release/v") for p in prs if isinstance(p, dict)
                        and str(p.get("headRefName", "")).startswith("release/v")
                        and FINAL_VERSION.fullmatch(p["headRefName"].removeprefix("release/v"))), key=vkey)
        above = [v for v in found if vkey(v) > vkey(version)]
        if above:
            return above[0]
    code, out = newest_core_tag()
    latest = out.strip().removeprefix("v")
    if code != 0 or not FINAL_VERSION.fullmatch(latest):
        raise Stop("cannot determine the absorbing release (no open release PR, latest release unreadable)")
    top = max(latest, version, key=vkey)
    if versions.is_rc(top):  # an absorbed release candidate is absorbed by its final
        return versions.base(top)
    major, minor, patch = vkey(top).release
    return f"{major}.{minor}.{patch + 1}"


def never_published(version: str) -> bool:
    """True only on GitHub's and PyPI's own "not found": any other answer, an outage included, is not evidence."""
    code, out = hzlib.gh("api", f"repos/{CORE}/releases/tags/v{version}")
    if code == 0 or '"Not Found"' not in out:
        return False
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/heinzel/{version}/json", timeout=20):
            return False
    except urllib.error.HTTPError as error:
        return error.code == 404
    except (urllib.error.URLError, OSError):
        return False


def absorb_release(version: str, reason: str) -> int:
    """Record that the next release absorbs a finished NOT ACCEPTED release (fix forward), so N+1 may merge.

    A tagged release that was never published (its Publish refused) has no verdict to wait for and is absorbed too."""
    reason = (reason or "").strip()
    if not EXACT_VERSION.fullmatch(version or ""):
        raise Stop("--absorb requires an exact version X.Y.Z")
    if len(reason) < 10 or not re.search(r"#[0-9]+|review:", reason):
        raise Stop('--absorb needs --reason naming the fix PR ("fixed in N+1 by #PR") or, for a harness/infra-only '
                   'failure, an independent review line ("review: ...")')
    if RECEIPT_OVERRIDE != tail_receipt(version):
        raise Stop(f"no tail receipt for {version}: only a release past its tag can be absorbed")
    data = state()
    if data.get("version") != version:
        raise Stop("tail receipt version does not match")
    if not data.get("finished"):
        if never_published(version):
            remember(finished=True, accepted=False, never_published=True)
            data = state()
        else:
            exhausted, why, evidence = hosted_tail_exhausted(version, data)
            if not exhausted:
                raise Stop(f"release {version} is unfinished ({why}): wait for its verdict before absorbing it")
            by = absorber_version(version)  # before any write: a refusal leaves the receipt as it was
            remember(finished=True, accepted=False, hosted_tail_exhausted=evidence,
                     absorbed_by=by, absorb_reason=reason, absorbed_at=now_iso())
            hzlib.say(f"ABSORBED {version} by {by}: {reason} (hosted tail exhausted: runs "
                      f"{', '.join(str(run) for run in evidence['runs'])}, no verdict)")
            return 0
    if data.get("accepted") is True:
        raise Stop(f"release {version} is ACCEPTED: nothing to absorb")
    if data.get("absorbed_by"):
        if data.get("absorb_reason") == reason:
            hzlib.say(f"ABSORBED {version} by {data['absorbed_by']} (already)")
            return 0
        raise Stop(f"release {version} is already absorbed by {data['absorbed_by']}")
    by = absorber_version(version)
    remember(absorbed_by=by, absorb_reason=reason, absorbed_at=now_iso())
    hzlib.say(f"ABSORBED {version} by {by}: {reason}")
    return 0


def state() -> dict:
    """An absent receipt starts a release; an unreadable or malformed receipt never does."""
    try:
        data = json.loads(paths()[1].read_text())
    except FileNotFoundError:
        if paths()[1] != plugin_receipt() and hzlib.release_holds_present():
            raise Stop("release receipt is missing while a snapshot hold is active")
        return {}
    except (OSError, ValueError) as exc:
        raise Stop("release receipt is unreadable or corrupt; preserving it for recovery") from exc
    if not isinstance(data, dict):
        raise Stop("release receipt is not an object; preserving it for recovery")
    return data


def read_json_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Stop(f"{path.name} is unreadable or corrupt; preserving it for recovery") from exc
    if not isinstance(data, dict):
        raise Stop(f"{path.name} is not an object; preserving it for recovery")
    return data


def repair_receipt(apply: bool) -> int:
    """One-time repair (bead heinzel-management-98cw): plugin dispatch stamps written into the core receipt move to
    their own file. The core receipt keeps every other key; if nothing else is left it is removed, which is the state a
    tag handoff leaves (a global receipt with only `version` would read as an unfinished candidate and block the next
    cut). A backup copy is written first. Without apply it only prints the plan. Caller holds the global lock."""
    core = read_json_object(global_receipt())
    if core is None or not plugin_keys(core):
        hzlib.say("nothing to repair: the release receipt holds no plugin stamps")
        return 0
    moved = plugin_keys(core)
    rest = {key: value for key, value in core.items() if key not in moved}
    plugins = read_json_object(plugin_receipt()) or {}
    clash = sorted(key for key in moved if key in plugins and plugins[key] != moved[key])
    if clash:
        raise Stop(f"plugin receipt already holds other values for {', '.join(clash)}; preserving both for recovery")
    merged = plugins | moved
    tails = sorted((path.stem[1:] for path in tail_dir().glob("v*.json") if EXACT_VERSION.fullmatch(path.stem[1:])), key=vkey)
    latest = read_json_object(tail_receipt(tails[-1])) if tails else None
    backup = global_receipt().with_name(f"release.json.bak-{now_iso().replace(':', '')}")
    hzlib.say(f"core receipt {global_receipt()}: {json.dumps(core, sort_keys=True)}")
    hzlib.say(f"  -> {json.dumps(rest, sort_keys=True) if rest else 'absent (as after the tag handoff)'}")
    hzlib.say(f"plugin receipt {plugin_receipt()}: {json.dumps(plugins, sort_keys=True)}")
    hzlib.say(f"  -> {json.dumps(merged, sort_keys=True)}")
    if latest is not None:
        hzlib.say(f"core evidence: tail receipt v{tails[-1]}.json version={latest.get('version')} finished={latest.get('finished')} "
                  f"accepted={latest.get('accepted')} acceptance_run={latest.get('acceptance_run')}")
    hzlib.say(f"backup {backup}")
    if not apply:
        hzlib.say("DRY-RUN nothing written; run with --apply to repair")
        return 0
    shutil.copy2(global_receipt(), backup)
    global RECEIPT_OVERRIDE
    previous, RECEIPT_OVERRIDE = RECEIPT_OVERRIDE, plugin_receipt()
    try:
        write_state(merged)
    finally:
        RECEIPT_OVERRIDE = previous
    if rest:
        write_state(rest)
    else:
        global_receipt().unlink()
        fsync_dir(global_receipt().parent)
    hzlib.say(f"REPAIRED moved {len(moved)} plugin stamps; backup at {backup}")
    return 0


def write_state(data: dict) -> None:
    """Publish a complete durable receipt atomically while the command owns the shared release lock."""
    target = paths()[1]
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=target.parent, prefix=".sm-release-", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise Stop("cannot atomically persist the release receipt") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def remember(**fields) -> None:
    write_state(state() | fields)


def pypi_has(name: str, version: str) -> bool:
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20) as reply:
            return reply.status == 200
    except (urllib.error.URLError, OSError):
        return False


def now_iso(offset: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")


def runs(repo: str, workflow: str, **extra) -> list[dict]:
    args = ["run", "list", "-R", repo, "--workflow", workflow, "-L", "10", "--json", "databaseId,status,conclusion,createdAt,headSha,displayTitle,attempt"]
    for flag, value in extra.items():
        args += [f"--{flag}", value]
    return hzlib.ghj(*args, default=[]) or []


def check_capacity_replacement(data: dict[str, Any], run: dict[str, Any], run_id: int) -> None:
    try:
        release_acceptance_capacity.validate_replacement(data, run, CORE, run_id)
    except release_candidate_capacity.InvalidCapacity as exc:
        raise Stop(str(exc)) from None


def ours(repo: str, workflow: str, key: str) -> dict | None:
    """Once a marked run is found, resume by its persisted ID rather than a moving newest-runs window."""
    data = state()
    since, marker, commit = (data.get(name) for name in (key, f"{key}_marker", f"{key}_commit"))
    run_id = data.get(f"{key}_run_id")
    if marker and run_id:
        if type(run_id) is not int or run_id <= 0:
            raise Stop("persisted workflow run ID is invalid")
        run = hzlib.ghj("api", f"repos/{repo}/actions/runs/{run_id}", default=None)
        if not isinstance(run, dict):
            return None
        if (run.get("id") != run_id or run.get("path") != f".github/workflows/{workflow}"
                or run.get("head_sha") != commit or run.get("display_title", "").split()[-1:] != [marker]):
            raise Stop("persisted workflow run identity changed")
        if key == "acceptance" and data.get("acceptance_identity"):
            recorded = data.get("acceptance_run_attempt")
            if type(recorded) is not int or type(run.get("run_attempt")) is not int or run["run_attempt"] < recorded:
                raise Stop("acceptance run attempt is unreadable or went back; retain original rejection")
            if run["run_attempt"] > recorded:  # a rerun counts (owner 2026-12-02)
                remember(acceptance_run_attempt=run["run_attempt"])
        if key == "acceptance":
            check_capacity_replacement(data, run, run_id)
        return {"databaseId": run["id"], "status": run["status"], "conclusion": run.get("conclusion"),
                "headSha": run["head_sha"], "createdAt": run["created_at"], "displayTitle": run["display_title"], "attempt": run.get("run_attempt")}
    asked = data.get(f"{key}_dispatch") if not marker else None
    if isinstance(asked, dict):
        return bound_run(repo, workflow, key, since, asked, data)
    listed = runs(repo, workflow)
    if marker and any(r.get("displayTitle", "").split()[-1:] == [marker]
                      and r.get("headSha") != commit for r in listed):
        raise Stop("marked workflow ref changed after harness resolution")
    found = [r for r in listed if since and r["createdAt"] >= since
             and (not marker or r.get("displayTitle", "").split()[-1:] == [marker])
             and (not commit or r.get("headSha") == commit)]
    if marker and len(found) > 1:
        raise Stop("ambiguous marked workflow dispatch; preserve all runs for review")
    selected = max(found, key=lambda r: r["createdAt"]) if found else None
    if marker and selected:
        if key == "acceptance" and data.get("acceptance_capacity") is not None:
            selected_id = selected.get("databaseId")
            if type(selected_id) is not int or selected_id <= 0:
                raise Stop("capacity replacement run ID is invalid")
            run = hzlib.ghj("api", f"repos/{repo}/actions/runs/{selected_id}", default=None)
            if not isinstance(run, dict):
                raise Stop("capacity replacement run identity cannot be verified")
            check_capacity_replacement(data, run, selected_id)
        remember(**{f"{key}_run_id": selected["databaseId"], f"{key}_run_attempt": selected.get("attempt")})
    return selected


def bound_run(repo: str, workflow: str, key: str, since: str | None, asked: dict, data: dict) -> dict | None:
    """The run of an unmarked dispatch: exactly its workflow, event workflow_dispatch, the dispatched head SHA and
    created after the dispatch. Once adopted it is read by its persisted ID. Every run looked at and not taken is
    recorded with the reason under `{key}_rejected`; the adopted one under `{key}_adopted`. Two candidates stop."""
    if asked.get("repo") != repo or asked.get("workflow") != workflow:
        raise Stop(f"the recorded {key} dispatch is for another workflow; preserving it")
    run_id = data.get(f"{key}_run_id")
    if run_id is not None:
        if type(run_id) is not int or run_id <= 0:
            raise Stop("persisted workflow run ID is invalid")
        run = hzlib.ghj("api", f"repos/{repo}/actions/runs/{run_id}", default=None)
        if not isinstance(run, dict):
            return None
        if (run.get("id") != run_id or run.get("path") != f".github/workflows/{workflow}" or run.get("head_sha") != asked.get("sha")
                or run.get("event") != "workflow_dispatch"):
            raise Stop("persisted workflow run identity changed")
        return {"databaseId": run["id"], "status": run["status"], "conclusion": run.get("conclusion"), "headSha": run["head_sha"],
                "createdAt": run["created_at"], "displayTitle": run.get("display_title", ""), "attempt": run.get("run_attempt")}
    found, rejected = [], dict(data.get(f"{key}_rejected") or {})
    listed = hzlib.ghj("run", "list", "-R", repo, "--workflow", workflow, "-L", "20", "--json",
                       "databaseId,status,conclusion,createdAt,headSha,displayTitle,attempt,event", default=[]) or []
    for r in listed:
        if not since or r.get("createdAt", "") < since:
            continue  # before this dispatch: never a candidate, not worth a record
        why = ("not a workflow_dispatch run" if r.get("event") != "workflow_dispatch"
               else f"head {str(r.get('headSha'))[:12]} is not the dispatched {asked.get('sha', '')[:12]}"
               if r.get("headSha") not in {asked.get("sha"), asked.get("sha_after", asked.get("sha"))} else "")
        if why:
            rejected[str(r.get("databaseId"))] = why
        else:
            found.append(r)
    if rejected != (data.get(f"{key}_rejected") or {}):
        remember(**{f"{key}_rejected": rejected})
    if len(found) > 1:
        raise Stop(f"ambiguous {workflow} runs {', '.join(str(r['databaseId']) for r in found)} for one {key} dispatch at the same "
                   "head; the run list cannot show their inputs, so none is adopted: preserve all runs for review")
    if not found:
        return None
    selected = found[0]
    if selected.get("headSha") != asked.get("sha"):
        remember(**{f"{key}_dispatch": asked | {"sha": selected.get("headSha")}})  # the head it really took
    remember(**{f"{key}_run_id": selected["databaseId"], f"{key}_run_attempt": selected.get("attempt"),
                f"{key}_adopted": {"run": selected["databaseId"], "sha": selected.get("headSha"), "created": selected.get("createdAt"), "at": now_iso()}})
    return selected


def wait(label: str, done, timeout: float, check=None) -> None:
    """Poll `done()` until true. `check()` may raise Stop for a failure that waiting will not fix."""
    deadline = time.time() + timeout
    while not done():
        if check:
            check()
        if time.time() > deadline:
            raise Stop(f"{label}: timed out")
        hzlib.sleep(POLL)


def step(name: str, done, act, timeout: float, check=None) -> None:
    if done():
        hzlib.say(f"ok   {name} (already)")
        return
    if act:
        act()
    wait(name, done, timeout, check)
    hzlib.say(f"ok   {name}")


def tag_watch(tag: str, pr: int | None = None) -> Callable[[], None]:
    """The check of the `tag` step after the release PR merged: its Release tag run must start within 3 min, and one
    that ended without success stops the drive at once (release_lib/tag_deadline.py)."""
    from . import tag_deadline

    watch = tag_deadline.Watch(CORE, pr if pr is not None else lambda: (release_pr(tag) or {}).get("number"), version=tag.removeprefix("v"))

    def check() -> None:
        try:
            watch()
        except tag_deadline.TagRunFailed as error:
            raise Stop(f"{tag}: {error}") from None

    return check


SIGNING_TOLD: set[str] = set()


def approve_signing(tag: str) -> None:
    """While the release waits to be published: approve its signing run when the owner's conditions all hold."""
    release_signing.approve_waiting(tag, CORE, hzlib.gh, hzlib.ghj, hzlib.say, SIGNING_TOLD, core_facts.ci_file)


def publish_watch(tag: str) -> Callable[[], None]:
    """The check of the `release published` step: approve the signing run, and stop at once when the Release tag run of the
    tag ended without publishing (the step waited out its two hours, holding the tail lock its recovery needs)."""
    from . import recovery_preflight, republish, tag_deadline

    read_at = 0.0

    def check() -> None:
        nonlocal read_at
        approve_signing(tag)
        if time.time() - read_at < tag_deadline.READ_EVERY:
            return
        read_at = time.time()
        commit = tag_commit(tag)
        rows = tag_deadline.runs_of(CORE, commit) if commit else None
        if not rows or any(row.get("status") in tag_deadline.GOING for row in rows):
            return  # unreadable or still going: the step's own timeout holds
        if any(row.get("conclusion") == "success" for row in rows):
            return  # the release may just not be readable yet
        failed = sorted((row for row in rows if row.get("conclusion") in recovery_preflight.RERUNNABLE), key=lambda row: int(row.get("id") or 0))
        if not failed or release_published(tag):
            return
        newest = failed[-1]
        raise Stop(f"{tag} is tagged but not published: Release tag run {newest.get('id')} ended {newest.get('conclusion')} "
                   f"({newest.get('html_url')}). Next: sm why {newest.get('id')}; {republish.next_step(This(), tag.removeprefix('v'), failed)}")

    return check


def release_published(tag: str) -> bool:
    return hzlib.gh("api", f"repos/{CORE}/releases/tags/{tag}", "--jq", ".draft")[1].strip() == "false"


AT_TAGGED: Callable[[str], None] | None = None
"""Set by the caller of `main`: called with the version once its tag exists on the release's merge commit, before the
signed release is published (the driver starts the TestFlight archive and upload of the tag's commit beside signing).
It must return at once and never raise."""
AT_PUBLISHED: Callable[[str], None] | None = None
"""Set by the caller of `main`: called with the version once its signed GitHub release is published, before PyPI,
compose and acceptance (the TestFlight step confirms its build from then on). It must return at once and never raise."""


def hook_allowed() -> bool:
    """A TestFlight hook fires while the verdict is open, or for an accepted release (a resume: the step only verifies
    its build). Never for a release already found NOT ACCEPTED, absorbed or rejected: a resume must not upload its first build."""
    receipt = state()
    return not (receipt.get("finished") and receipt.get("accepted") is not True)


def call_hook(hook: Callable[[str], None] | None, version: str, where: str) -> None:
    """A TestFlight hook never stops the release (the tag hook runs before the merge freeze lifts): any error is said."""
    try:
        if hook is not None and hook_allowed():
            hook(version)
    except Exception as exc:  # the release goes on; the iOS step is retried after publish or ACCEPTED
        hzlib.say(f"ios: the TestFlight step was not started {where} ({type(exc).__name__}: {str(exc)[:200]}); the release goes on")


def at_tagged(version: str) -> None:
    call_hook(AT_TAGGED, version, "at the tag")


def at_published(version: str) -> None:
    call_hook(AT_PUBLISHED, version, "at the publish")


def release_producer_ready(tag: str) -> bool:
    """Wait for the actual manifest producer before requesting PyPI; public verification still authorizes upload."""
    if not release_snapshot.VERSION.fullmatch(tag.removeprefix("v")) or not tag.startswith("v"):
        raise Stop("release producer requires a canonical final version tag")
    ref = hzlib.ghj("api", f"repos/{CORE}/git/ref/tags/{tag}", default=None)
    if not isinstance(ref, dict) or ref.get("ref") != f"refs/tags/{tag}" or not isinstance(ref.get("object"), dict):
        raise Stop("cannot resolve the exact release producer tag")
    source = ref["object"]
    if (source.get("type") == "tag" and isinstance(source.get("sha"), str)
            and release_snapshot.COMMIT.fullmatch(source["sha"])):
        annotated = hzlib.ghj("api", f"repos/{CORE}/git/tags/{source['sha']}", default=None)
        source = annotated.get("object") if isinstance(annotated, dict) else None
    if (not isinstance(source, dict) or source.get("type") != "commit"
            or not isinstance(source.get("sha"), str) or not release_snapshot.COMMIT.fullmatch(source["sha"])):
        raise Stop("release producer tag does not resolve to an exact commit")
    commit = source["sha"]
    code, workflow = hzlib.gh("api", f"repos/{CORE}/contents/.github/workflows/pypi.yml?ref={commit}",
                              "-H", "Accept: application/vnd.github.raw+json")
    if code or not workflow or len(workflow) > 128 * 1024:
        raise Stop("cannot read the exact tagged PyPI publisher")
    if hashlib.sha256(workflow.encode()).hexdigest() in LEGACY_PYPI_WORKFLOWS:
        return True
    release = hzlib.ghj("api", f"repos/{CORE}/releases/tags/{tag}", default=None)
    if (not isinstance(release, dict) or release.get("tag_name") != tag or release.get("draft") is not False
            or not isinstance(release.get("prerelease"), bool) or not isinstance(release.get("assets"), list)):
        raise Stop("release producer requires the genuine published final release")
    assets = [asset for asset in release["assets"] if isinstance(asset, dict) and asset.get("name") == "artifact-manifest.json"]
    if not assets:
        return False
    if (len(assets) != 1 or type(assets[0].get("id")) is not int or assets[0]["id"] <= 0
            or assets[0].get("browser_download_url") != f"https://github.com/{CORE}/releases/download/{tag}/artifact-manifest.json"):
        raise Stop("release producer manifest asset identity is invalid")
    code, content = hzlib.gh("api", f"repos/{CORE}/releases/assets/{assets[0]['id']}",
                             "-H", "Accept: application/octet-stream")
    if (code or len(content.encode()) > MAX_PRODUCER_MANIFEST
            or assets[0].get("digest") != "sha256:" + hashlib.sha256(content.encode()).hexdigest()):
        raise Stop("release producer manifest bytes differ from the published asset")
    try:
        manifest = json.loads(content)
    except (ValueError, UnicodeError) as exc:
        raise Stop("release producer manifest is malformed") from exc
    producer = manifest.get("producer") if isinstance(manifest, dict) else None
    if (not isinstance(manifest, dict) or type(manifest.get("schema")) is not int or manifest["schema"] != 1
            or manifest.get("project") != "heinzel" or manifest.get("version") != tag[1:]
            or manifest.get("commit") != commit or not isinstance(producer, dict)
            or type(producer.get("run_id")) is not int or producer["run_id"] <= 0
            or type(producer.get("attempt")) is not int or producer["attempt"] <= 0):
        raise Stop("release producer manifest identity is invalid")
    source_ref = producer.get("source_ref")
    caller = ".github/workflows/release-tag.yml" if source_ref == "refs/heads/main" else ".github/workflows/publish.yml"
    if (not isinstance(source_ref, str) or source_ref not in {"refs/heads/main", f"refs/tags/{tag}"}
            or producer.get("workflow") != caller):
        raise Stop("release producer caller workflow or ref is invalid")
    run = hzlib.ghj("api", f"repos/{CORE}/actions/runs/{producer['run_id']}", default=None)
    if (not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] != producer["run_id"]
            or type(run.get("run_attempt")) is not int or run["run_attempt"] != producer["attempt"]
            or not isinstance(run.get("repository"), dict) or run["repository"].get("full_name") != CORE
            or run.get("head_sha") != commit or run.get("path") != caller
            or run.get("head_branch") != source_ref.removeprefix("refs/heads/").removeprefix("refs/tags/")
            or run.get("event") not in ({"push", "workflow_dispatch"} if source_ref == "refs/heads/main" else {"push"})):
        raise Stop("release producer run identity differs from the exact manifest producer")
    if run.get("status") == "completed":
        if run.get("conclusion") != "success":
            raise Stop(f"release producer run {producer['run_id']} ended {run.get('conclusion')}")
        return True
    if run.get("status") not in {"queued", "in_progress", "requested", "waiting", "pending"} or run.get("conclusion") is not None:
        raise Stop("release producer run status is malformed")
    return False


def has_tag(repo: str, tag: str) -> bool:
    """True or False only on a clear answer; any other gh failure stops: no tag is never assumed from an error."""
    code, out = hzlib.gh("api", f"repos/{repo}/git/ref/tags/{tag}")
    if code == 0:
        return True
    try:
        body = json.loads(out)
    except ValueError:
        body = None
    if isinstance(body, dict) and (body.get("status") == "404" or body.get("message") == "Not Found"):
        return False
    raise Stop(f"cannot tell whether {tag} exists (gh exited {code}); not acting as if there is no tag")


def used_through(published: tuple[int, ...]) -> tuple[int, ...]:
    """The newest version already used up: a tagged, never published and absorbed one is never cut again either."""
    skipped = [tuple(vkey(v).release) for v, data in tail_receipts()
               if not versions.is_rc(v) and data.get("never_published") and data.get("absorbed_by")]  # an rc never uses up its final
    return max([published, *skipped])


def next_version(request: str) -> tuple[str, str]:
    """-> (X.Y.Z, bump kind for release.sh); for a release candidate X.Y.ZrcN -> (X.Y.ZrcN, X.Y.ZrcN): release.sh takes
    the exact version, and only an rc of the next patch or minor after the latest final release is valid."""
    code, out = newest_core_tag()
    current = tuple(int(p) for p in out.strip().lstrip("v").split("."))
    if code != 0 or len(current) != 3:
        raise Stop("cannot read the latest core release")
    if request == "patch":
        pending = state().get("version")
        if pending and not state().get("finished"):
            return pending, pending if versions.is_rc(pending) else "patch"
        current = used_through(current)
        return ".".join(map(str, (*current[:2], current[2] + 1))), "patch"
    current = used_through(current)
    if versions.is_rc(request):
        if tuple(vkey(request).release) not in ((current[0], current[1], current[2] + 1), (current[0], current[1] + 1, 0)):
            raise Stop(f"{request} is no release candidate of the next patch or minor after {'.'.join(map(str, current))}")
        return request, request
    wanted = tuple(int(p) for p in request.split("."))
    kinds = {(current[0], current[1], current[2] + 1): "patch", (current[0], current[1] + 1, 0): "minor", (current[0] + 1, 0, 0): "major"}
    if wanted == current:  # resuming after the tag exists
        return request, "patch"
    if wanted not in kinds:
        raise Stop(f"{request} is not the next patch, minor or major after {'.'.join(map(str, current))}")
    return request, kinds[wanted]


def release_pr(tag: str) -> dict | None:
    """The release PR of the tag: the OPEN one, else the MERGED one; a CLOSED PR (of a dropped candidate) is no release
    PR. More than one open PR on the branch is ambiguous and refuses: nothing is guessed from gh's order."""
    found = hzlib.ghj("pr", "list", "-R", CORE, "--head", f"release/{tag}", "--state", "all", "--json", "number,state,isCrossRepository", default=[]) or []
    found = [pr for pr in found if not pr.get("isCrossRepository")]  # a fork's PR with the same branch name is no release PR of ours
    opened = [pr for pr in found if pr.get("state") == "OPEN"]
    if len(opened) > 1:
        raise Stop(f"more than one open release PR for {tag} ({', '.join('#' + str(pr.get('number')) for pr in opened)}): close all but one")
    if opened:
        return dict(opened[0])
    return next((pr for pr in found if pr.get("state") == "MERGED"), None)


def open_release_pr(tag: str, bump: str, intro: str) -> None:
    if release_pr(tag):
        return
    intro = intro or wire.draft_intro(CORE)  # as the release train and the hosted chain draft it
    if not intro:
        raise Stop(f"no release PR for {tag} yet: pass --intro \"what changed for users\"")
    work = wire.release_dir()  # moved: the release checkout comes from the settings of the native command
    checked_head = prepare_release_pr(work, tag, bump, intro)
    publish_release_pr(work, tag, checked_head)


RELEASE_PR_SCOPE = frozenset({
    "CHANGELOG.md",
    "agent-skills/.claude-plugin/plugin.json",
    "copier.yml",
    "pyproject.toml",
    "scripts/acceptance/run_acceptance.py",
    "uv.lock",
})
RELEASE_PR_UNIT_TARGETS = " ".join((
    "tests/unit/release_summary_test.py",
    "tests/unit/release_version_test.py",
    "tests/unit/changelog_history_test.py",
    "tests/unit/release_notes_test.py",
    "tests/unit/acceptance_test.py::test_installed_metadata_selects_the_canonical_foreground_command",
    "tests/unit/acceptance_test.py::test_unrecognized_or_wrong_installed_version_never_starts_foreground",
    "tests/unit/acceptance_test.py::test_missing_installed_metadata_never_starts_foreground",
))
RELEASE_PR_PUSH_ENV = {
    "MAKEFLAGS": "WEB_TESTS= MANAGED_CHECK=",
    "FAST_TYPES": '"&mypy=uv run mypy" "&pyright=uv run pyright"',
    "PYTEST_XDIST_AUTO_NUM_WORKERS": "2",
    "UNIT_TARGETS": RELEASE_PR_UNIT_TARGETS,
}


PRECUT: dict[str, tuple[str, str]] = {}  # tag -> (head, base) of the branch this process cut with main still open
SHA = re.compile(r"[0-9a-f]{40}")


def cut_record(tag: str) -> Path:
    """Which local release branch a cut of `tag` created (branch, base, head): its own file, never a receipt key (the
    pause and drop paths pin the receipt's exact key set)."""
    return statedir.path("release-cuts") / f"{tag}.json"


def read_cut(tag: str) -> dict[str, Any]:
    try:
        data = json.loads(cut_record(tag).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_cut(tag: str, **fields: Any) -> None:
    target = cut_record(tag)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}")
    try:
        temporary.write_text(json.dumps(read_cut(tag) | fields), encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise Stop(f"cannot record the release cut of {tag}; branch preserved, nothing pushed") from exc


def set_aside_stopped_cut(work: str, tag: str, sha: str) -> bool:
    """A local release branch that an earlier, stopped cut of this release created (its recorded base or head) and that
    origin does not have (the caller checked) is kept under a dated name, so the next cut does not stop at "release
    branch already exists". False, with nothing changed, when that is not proved; a pushed branch is never touched."""
    branch = f"release/{tag}"
    cut = read_cut(tag)
    pending = state()
    if (cut.get("branch") != branch or not SHA.fullmatch(sha) or sha not in (cut.get("head"), cut.get("base"))
            or (pending.get("version") == tag.removeprefix("v") and pending.get("release_pr_opened"))):
        return False
    kept = f"{branch}-stopped-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    current = git_run(work, "rev-parse", "--abbrev-ref", "HEAD")
    if current.returncode != 0:
        return False
    if current.stdout.strip() == branch and git_run(work, "switch", "-q", "main").returncode != 0:
        return False
    if git_run(work, "update-ref", f"refs/heads/{kept}", sha, "0" * 40).returncode != 0:
        return False  # create only: an existing ref of that name is never overwritten
    if git_run(work, "update-ref", "-d", f"refs/heads/{branch}", sha).returncode != 0:
        raise Stop(f"{branch} moved off {sha[:12]} while it was set aside as {kept}; both are preserved, nothing pushed")
    hzlib.say(f"note: the unpushed local {branch} at {sha[:12]}, left by a stopped cut of this release, is kept as {kept}; "
              "cutting again from main")
    return True


def audit_release_notes(work: str) -> None:
    absent = release_notes_audit.audit(work, "origin/main")
    if absent:
        raise Stop("release notes drop combine members " + ", ".join("#" + n for n in absent)
                   + ": fix the combine PR body lines (Combines #N type: title), then cut again; branch preserved, nothing pushed")


def precut_release_pr(tag: str, bump: str, intro: str) -> None:
    """Before the merge freeze: cut the release branch on main's current tip and run every check of the cut that needs
    no frozen main (no remote release branch, release.sh, release-PR scope, the combine notes audit). A failure stops
    with main open. After the freeze, `prepare_release_pr` reuses the branch when main has not moved, else cuts again."""
    if has_tag(CORE, tag) or release_pr(tag):
        return
    intro = intro or wire.draft_intro(CORE)
    if not intro:
        raise Stop(f"no release PR for {tag} yet: pass --intro \"what changed for users\"")
    head = cut_release_branch(wire.release_dir(), tag, bump, intro)
    base = str(read_cut(tag).get("base") or "")
    PRECUT[tag] = (head, base)
    hzlib.say(f"ok   release branch checked before the freeze (scope, notes audit) on main {base[:8]}")


def reuse_precut(work: str, tag: str) -> str:
    """The head this process cut before the freeze, when origin/main is still its base; "" to cut again."""
    head, base = PRECUT.pop(tag, ("", ""))
    if not head:
        return ""
    if git_run(work, "fetch", "-q", "origin", "main").returncode != 0:
        return ""
    tip = git_run(work, "rev-parse", "--verify", "refs/remotes/origin/main")
    if tip.returncode != 0 or tip.stdout.strip() != base:
        hzlib.say(f"note: main moved past {base[:8]} after the pre-freeze cut; cutting again on the frozen tip")
        return ""
    if verify_release_pr_scope(work, tag) != head:
        return ""
    audit_release_notes(work)
    hzlib.say(f"ok   release branch from before the freeze reused at {head[:8]} (main unchanged)")
    return head


def prepare_release_pr(work: str, tag: str, bump: str, intro: str) -> str:
    """Prepare the release branch locally; the caller verifies its diff before any push."""
    head = reuse_precut(work, tag) or cut_release_branch(work, tag, bump, intro)
    from . import exact_queue

    exact_queue.record_source_producer(head, tag.removeprefix("v"))
    return head


def cut_release_branch(work: str, tag: str, bump: str, intro: str) -> str:
    """Run release.sh from main onto a new local release branch and check it (scope, notes audit); nothing is pushed."""
    status = wire.run(["git", "-C", work, "status", "--porcelain"], capture_output=True, text=True, check=False)
    if status.returncode != 0 or status.stdout.strip():
        raise Stop("release checkout is dirty or unreadable; preserving it without switching branches")
    branch = f"release/{tag}"
    local = wire.run(["git", "-C", work, "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                           capture_output=True, text=True, check=False)
    if local.returncode not in (0, 1):
        raise Stop("cannot verify the existing local release branch; preserving checkout")
    remote = github(work, "cannot verify the existing release branch; preserving local and remote state", "ls-remote", "--heads", "origin", branch)
    if remote.strip() or (local.returncode == 0 and not set_aside_stopped_cut(work, tag, local.stdout.strip())):
        raise Stop(
            f"release branch {branch} already exists; it was preserved. Inspect exact heads with "
            f"`git -C {work} rev-parse refs/heads/{branch}` and `git -C {work} ls-remote origin refs/heads/{branch}`. "
            "Review the local diff against origin/main. If the remote branch is absent and the exact local head is "
            f"approved, from {work} resume with `{' '.join(wire.gate())} git push --quiet "
            f"origin <reviewed-sha>:refs/heads/{branch}` and the RELEASE_PR_PUSH_ENV selectors. Verify the remote "
            "full SHA equals the reviewed head before PR creation; preserve any existing remote branch."
        )
    update_main(work)
    base = git_run(work, "rev-parse", "--verify", "HEAD").stdout.strip()
    # Recorded before release.sh creates the branch: a stop anywhere below leaves a branch the next cut can prove is its
    # own (at this base, or at the head recorded below) and set aside instead of stopping.
    record_cut(tag, branch=branch, base=base if SHA.fullmatch(base) else "", head="")
    done = run_release_script(work, bump, intro)
    if done.returncode != 0:
        tail = (done.stderr or "").strip().splitlines()[-10:]
        hzlib.say("release.sh preparation failed; stderr tail:")
        for line in tail:
            hzlib.say("  " + line)
        # release.sh ends with 75 when it cannot read the remote, before it changes anything. So does the run lock in front of it, and
        # a lock file that a git left is still there later: only the script's own words about a silent GitHub mean "later".
        said = next((line for line in tail if line.startswith("error: git fetch failed, asked ")), "")
        if done.returncode == NoAnswer.code and said:
            words = said.partition(" times: ")[2]  # alone, as ssh said them: some count only at the start of a line
            silent = fetching.unanswered(["git", "fetch"], fetching.Fetched(done.returncode, "", words))
            raise (NoAnswer if silent else Stop)(f"release.sh preparation failed; nothing was cut: {said.removeprefix('error: ')}")
        raise Stop("release.sh preparation failed; local branch and files were preserved")
    output_tag = next((line.strip() for line in reversed(done.stdout.splitlines()) if line.strip()), "")
    if output_tag != tag:
        raise Stop(f"release.sh prepared {output_tag or 'no version'}, expected {tag}; branch left untouched")
    made = git_run(work, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()
    if SHA.fullmatch(made):
        record_cut(tag, head=made)
    head = verify_release_pr_scope(work, tag)
    audit_release_notes(work)
    return head


def verify_release_pr_scope(work: str, tag: str) -> str:
    """Fail closed unless the generated release diff matches the reviewed release-only check scope."""
    expected_branch = f"release/{tag}"
    branch = wire.run(["git", "-C", work, "rev-parse", "--abbrev-ref", "HEAD"],
                            capture_output=True, text=True, check=False)
    if branch.returncode != 0 or branch.stdout.strip() != expected_branch:
        raise Stop(f"release checkout is not on {expected_branch}; preserving it without push")
    status = wire.run(["git", "-C", work, "status", "--porcelain"], capture_output=True, text=True, check=False)
    if status.returncode != 0 or status.stdout.strip():
        raise Stop("prepared release branch is dirty or unreadable; preserving it without push")
    refs = {}
    for ref in ("refs/heads/main", "refs/remotes/origin/main", "HEAD"):
        result = wire.run(["git", "-C", work, "rev-parse", "--verify", ref], capture_output=True, text=True, check=False)
        if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", result.stdout.strip()):
            raise Stop(f"cannot verify release base/head {ref}; preserving branch without push")
        refs[ref] = result.stdout.strip()
    base, head = refs["refs/remotes/origin/main"], refs["HEAD"]
    if refs["refs/heads/main"] != base:
        raise Stop("release checkout main differs from origin/main; preserve branch and refresh by review")
    ancestry = wire.run(["git", "-C", work, "rev-list", "--parents", "-n", "1", head],
                              capture_output=True, text=True, check=False)
    commits = ancestry.stdout.split()
    if ancestry.returncode != 0 or commits != [head, base]:
        raise Stop("release HEAD is not one commit directly on the captured main base; preserving branch without push")
    changed = wire.run(["git", "-C", work, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", base, head, "--"],
                             capture_output=True, text=True, check=False)
    if changed.returncode != 0:
        raise Stop("cannot enumerate release diff; preserving branch without push")
    records = changed.stdout.split("\0")
    if records[-1] or len(records) % 2 != 1:
        raise Stop("cannot parse release diff file modes/types; preserving branch without push")
    paths = set()
    for index in range(0, len(records) - 1, 2):
        match = re.fullmatch(r":(100644|100755) \1 [0-9a-f]{40} [0-9a-f]{40} M", records[index])
        if not match:
            raise Stop("release diff includes file mode/type changes or additions/deletions; preserving branch without push")
        paths.add(records[index + 1])
    unknown = sorted(paths - RELEASE_PR_SCOPE)
    if not paths or unknown:
        detail = ", ".join(unknown) if unknown else "empty diff"
        raise Stop(f"release diff is outside the reviewed release-only scope ({detail}); preserving branch without push")
    version = tag.removeprefix("v")
    if "pyproject.toml" not in paths or "uv.lock" not in paths:
        raise Stop("release diff does not contain the expected version and root lock updates; preserving branch")
    old_version = _verify_release_lock(work, base, head, version)
    _verify_release_generated_files(work, base, head, old_version, version)
    return head


def _git_show_text(work: str, spec: str) -> str:
    result = wire.run(["git", "-C", work, "show", spec], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise Stop(f"cannot read release input {spec}; preserving branch without push")
    return result.stdout


def _verify_release_lock(work: str, base: str, head: str, version: str) -> str:
    """Permit only the root heinzel version bump in uv.lock; dependency churn needs a reviewed scope."""
    try:
        old = tomllib.loads(_git_show_text(work, f"{base}:uv.lock"))
        new = tomllib.loads(_git_show_text(work, f"{head}:uv.lock"))
        old_project = tomllib.loads(_git_show_text(work, f"{base}:pyproject.toml"))
        new_project = tomllib.loads(_git_show_text(work, f"{head}:pyproject.toml"))
    except tomllib.TOMLDecodeError as exc:
        raise Stop(f"release lock/version metadata is invalid; preserving branch: {exc}") from exc
    old_root = [package for package in old.get("package", []) if package.get("name") == "heinzel"]
    new_root = [package for package in new.get("package", []) if package.get("name") == "heinzel"]
    if (len(old_root) != 1 or len(new_root) != 1 or old_root[0].get("version") == version
            or new_root[0].get("version") != version):
        raise Stop("uv.lock does not identify exactly one expected Core version bump; preserving branch")
    old_project_data, new_project_data = old_project.get("project", {}), new_project.get("project", {})
    old_bump = old_project.get("tool", {}).get("bumpversion", {}).get("current_version")
    new_bump = new_project.get("tool", {}).get("bumpversion", {}).get("current_version")
    old_version = old_root[0].get("version")
    if (not isinstance(old_version, str) or not EXACT_VERSION.fullmatch(old_version)  # main reads X.Y.ZrcN after an rc
            or old_project_data.get("name") != "heinzel" or old_project_data.get("version") != old_version
            or old_bump != old_version):
        raise Stop("main root lock/project/bumpversion versions disagree; preserving branch")
    if (new_project_data.get("name") != "heinzel" or new_project_data.get("version") != version
            or new_bump != version):
        raise Stop("pyproject.toml project/bumpversion versions do not identify the expected Core release; preserving branch")
    old_project_normalized, new_project_normalized = old_project.copy(), new_project.copy()
    old_project_normalized["project"] = dict(old_project_data)
    new_project_normalized["project"] = dict(new_project_data)
    old_project_normalized["project"].pop("version", None)
    new_project_normalized["project"].pop("version", None)
    if "tool" in old_project_normalized or "tool" in new_project_normalized:
        old_tool = old_project_normalized.setdefault("tool", {})
        new_tool = new_project_normalized.setdefault("tool", {})
        old_bump = dict(old_tool.get("bumpversion", {}))
        new_bump = dict(new_tool.get("bumpversion", {}))
        old_bump.pop("current_version", None)
        new_bump.pop("current_version", None)
        old_tool["bumpversion"] = old_bump
        new_tool["bumpversion"] = new_bump
    if old_project_normalized != new_project_normalized:
        raise Stop("pyproject.toml includes changes beyond the release version fields; preserving branch")
    old_normalized, new_normalized = old.copy(), new.copy()
    old_normalized["package"] = [dict(package) for package in old.get("package", [])]
    new_normalized["package"] = [dict(package) for package in new.get("package", [])]
    old_index = old["package"].index(old_root[0])
    new_index = new["package"].index(new_root[0])
    old_normalized["package"][old_index].pop("version", None)
    new_normalized["package"][new_index].pop("version", None)
    if old_normalized != new_normalized:
        raise Stop("uv.lock includes dependency churn beyond the root Core version bump; preserving branch")
    return old_version


def _foreground_ast(source: str) -> tuple[ast.Module, ast.Dict]:
    try:
        module = ast.parse(source)
    except SyntaxError as exc:
        raise Stop(f"acceptance harness is invalid; preserving branch: {exc}") from exc
    for node in module.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "FOREGROUND_UI"
                                                for target in node.targets) and isinstance(node.value, ast.Dict):
            return module, node.value
    raise Stop("acceptance foreground policy is missing or has an unsupported shape; preserving branch")


COPIER_DEFAULT = re.compile(r'heinzel_version:\n  type: str\n  default: "([0-9]+\.[0-9]+\.[0-9]+)" # bumped by the release process\n  when: false')


def _verify_release_generated_files(work: str, base: str, head: str, old_version: str, version: str) -> None:
    """Allow only known version-derived edits in release-generated metadata and acceptance policy."""
    try:
        old_plugin = json.loads(_git_show_text(work, f"{base}:agent-skills/.claude-plugin/plugin.json"))
        new_plugin = json.loads(_git_show_text(work, f"{head}:agent-skills/.claude-plugin/plugin.json"))
    except (json.JSONDecodeError, TypeError) as exc:
        raise Stop(f"plugin metadata is invalid; preserving branch: {exc}") from exc
    if not isinstance(old_plugin, dict) or not isinstance(new_plugin, dict):
        raise Stop("plugin metadata is not a JSON object; preserving branch")
    if old_plugin.get("version") != old_version or new_plugin.get("version") != version:
        raise Stop("plugin metadata versions do not match the release bump; preserving branch")
    old_plugin.pop("version")
    new_plugin.pop("version")
    if old_plugin != new_plugin:
        raise Stop("plugin metadata changed beyond its version field; preserving branch")

    old_copier = _git_show_text(work, f"{base}:copier.yml")
    new_copier = _git_show_text(work, f"{head}:copier.yml")
    # New plugin templates name the last FINAL release: an rc leaves the default alone, the next final bumps it.
    copier_from = old_version
    if versions.is_rc(old_version):
        found = COPIER_DEFAULT.findall(old_copier)
        if len(found) != 1:
            raise Stop("copier.yml has no single final Heinzel version default; preserving branch")
        copier_from = found[0]
    copier_to = copier_from if versions.is_rc(version) else version
    old_setting = (f'heinzel_version:\n  type: str\n  default: "{copier_from}" # bumped by the release process\n'
                   "  when: false")
    new_setting = (f'heinzel_version:\n  type: str\n  default: "{copier_to}" # bumped by the release process\n'
                   "  when: false")
    if old_copier.count(old_setting) != 1 or old_copier.replace(old_setting, new_setting, 1) != new_copier:
        raise Stop("copier.yml changed beyond the known Heinzel version default; preserving branch")

    old_acceptance = _git_show_text(work, f"{base}:scripts/acceptance/run_acceptance.py")
    new_acceptance = _git_show_text(work, f"{head}:scripts/acceptance/run_acceptance.py")
    old_module, old_policy = _foreground_ast(old_acceptance)
    new_module, new_policy = _foreground_ast(new_acceptance)
    def explicit_rows(policy: ast.Dict, target: str) -> list[int]:
        return [index for index, key in enumerate(policy.keys)
                if isinstance(key, ast.Constant) and key.value == target]

    supported = ast.dump(ast.parse('("ui", "serve")', mode="eval").body)
    prior_rows = explicit_rows(old_policy, old_version)
    old_rows = explicit_rows(old_policy, version)
    new_rows = explicit_rows(new_policy, version)
    if len(prior_rows) != 1 or ast.dump(old_policy.values[prior_rows[0]]) != supported:
        raise Stop("acceptance foreground policy has no supported explicit prior version row; preserving branch")
    if len(new_rows) != 1 or ast.dump(new_policy.values[new_rows[0]]) != supported:
        raise Stop("acceptance foreground policy needs exactly one supported explicit release row; preserving branch")
    if old_rows:
        if len(old_rows) != 1 or ast.dump(old_policy.values[old_rows[0]]) != supported:
            raise Stop("acceptance foreground row is not the existing release policy; preserving branch")
    else:
        # Compare the complete module after removing only the verified new literal row.
        # Existing unpack/comprehension nodes remain intact and are never evaluated.
        del new_policy.keys[new_rows[0]]
        del new_policy.values[new_rows[0]]
    if ast.dump(old_module) != ast.dump(new_module):
        raise Stop("acceptance harness changed beyond the known foreground version row; preserving branch")


def _verify_checked_release_head(work: str, branch: str, checked_head: str) -> None:
    if not isinstance(checked_head, str) or not re.fullmatch(r"[0-9a-f]{40}", checked_head):
        raise Stop("checked release head is missing or invalid; preserving branch")
    for args, expected in ((["rev-parse", "--abbrev-ref", "HEAD"], branch),
                           (["rev-parse", "--verify", "HEAD"], checked_head),
                           (["status", "--porcelain"], "")):
        result = wire.run(["git", "-C", work, *args], capture_output=True, text=True, check=False)
        if result.returncode != 0 or result.stdout.strip() != expected:
            raise Stop("checked release head/branch changed or checkout is dirty; preserving branch without PR creation")


def publish_release_pr(work: str, tag: str, checked_head: str, *, recovery_guard: Callable[[bool], None] | None = None, recovery_base: str = "") -> int:
    """Push through the ordinary hook with the reviewed release-only selectors, then open its PR."""
    branch = f"release/{tag}"
    gate = wire.gate()  # moved: the run lock is `sm gate run --`, no script is started
    env = child_environment() | RELEASE_PR_PUSH_ENV
    _verify_checked_release_head(work, branch, checked_head)
    # Changelog screenshots: pin images to the checked release commit (the tag does not exist yet) once core's
    # release_notes.py accepts --ref; an older script is called as before.
    script = Path(work) / "scripts" / "release_notes.py"
    try:
        takes_ref = "--ref" in script.read_text(encoding="utf-8", errors="replace")
    except OSError:  # no readable script here: call it as before; its run below reports a real absence
        takes_ref = False
    ref = ["--ref", checked_head] if re.fullmatch(r"[0-9a-f]{40}", checked_head) and takes_ref else []
    notes = wire.run(["uv", "run", "--frozen", "--no-sync", "--no-build", "python",
                            "scripts/release_notes.py", tag, *ref], cwd=work, env=env,
                           capture_output=True, text=True, check=False)
    if notes.returncode != 0:
        raise Stop(f"release notes could not be prepared; branch preserved without push: {(notes.stderr or '').strip()[-300:]}")
    if not notes.stdout.strip():
        raise Stop("release notes are empty; branch preserved without push")
    with tempfile.TemporaryDirectory(prefix="sm-release-pr-") as directory:
        body = Path(directory) / "notes.md"
        body.write_text(release_pr_body.release_pr_body(notes.stdout, CORE, tag), encoding="utf-8")
        _verify_checked_release_head(work, branch, checked_head)
        destination = f"refs/heads/{branch}"
        if github(work, "remote release branch cannot be checked; nothing is pushed", "ls-remote", "--heads", "origin", destination).strip():
            raise Stop("remote release branch exists; preserving it without push")
        lease = []
        if recovery_guard:
            recovery_guard(False)
            # Empty expected object: create only. A concurrent creator retains its branch.
            lease = [f"--force-with-lease={destination}:"]
        pushed = pushing.push([*gate, "git", "push", "--quiet", *lease, "origin", f"{checked_head}:{destination}"],
                              run=pushing.completed(wire.run), where=work, sha=checked_head, ref=destination, before="", env=env)
        if pushed.rc != 0:
            raise Stop(f"release branch push failed; preserving branch without deletion: {pushed.lost or pushed.err.strip()[-300:]}")
        _verify_checked_release_head(work, branch, checked_head)
        remote = git_run(work, "ls-remote", "--heads", "origin", destination)
        if remote.returncode != 0:
            raise Stop(f"remote release branch is pushed but cannot be read back; preserving branch without PR creation: {remote.stderr.strip()[-300:]}")
        if remote.stdout.splitlines() != [f"{checked_head}\t{destination}"]:
            raise Stop("remote release branch does not match the checked release head; preserving branch without PR creation")
        if recovery_guard:
            recovery_guard(True)
        try:
            created = wire.run(["gh", "pr", "create", *(["-R", CORE] if recovery_guard else []), "--base", "main", "--head", branch,
                                "--title", f"chore(release): {tag}", "--body-file", str(body)],
                               cwd=work, env=env, capture_output=True, text=True, check=False, timeout=hzlib.GH_WRITE_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Stop(f"release PR creation timed out after {hzlib.GH_WRITE_TIMEOUT}s; whether the PR exists is unknown, "
                       "the pushed branch is preserved: check the open PRs before a resume") from None
        if created.returncode != 0:
            raise Stop(f"release PR creation failed; pushed branch is preserved: {(created.stderr or '').strip()[-300:]}")
    url = re.fullmatch(rf"https://github\.com/{re.escape(CORE)}/pull/([1-9][0-9]*)", created.stdout.strip(), re.IGNORECASE)
    if url is None:
        raise Stop("cannot prove the created release PR number; the branch and any PR are preserved")
    if recovery_guard:
        return verify_opened_release_pr(tag, checked_head, int(url[1]), expected_base=recovery_base)
    return record_opened_release_pr(tag, checked_head, int(url[1]))


RELEASE_PR_TITLE = "chore(release): {tag}"


def verify_opened_release_pr(tag: str, head: str, number: int, *, expected_base: str = "") -> int:
    """Verify the new PR and its disabled auto-merge before any receipt is written."""
    fields = "number,state,title,baseRefName,headRefName,headRefOid,isCrossRepository,autoMergeRequest,body"
    opened = hzlib.ghj("pr", "view", str(number), "-R", CORE,
                       "--json", fields + (",baseRefOid,isDraft" if expected_base else ""),
                       default=None)
    title = RELEASE_PR_TITLE.format(tag=tag)
    if (not isinstance(opened, dict) or opened.get("state") != "OPEN" or opened.get("title") != title
            or (expected_base and (opened.get("baseRefOid") != expected_base or opened.get("isDraft") is not False))
            or opened.get("baseRefName") != "main" or opened.get("headRefName") != f"release/{tag}"
            or opened.get("isCrossRepository") is not False or opened.get("headRefOid") != head
            or "autoMergeRequest" not in opened or opened["autoMergeRequest"] is not None
            or not str(opened.get("body") or "").strip()
            or type(opened.get("number")) is not int or opened["number"] != number):
        raise Stop(f"the opened release PR for {tag} is not the checked one; it is preserved for inspection")
    return number


def record_opened_release_pr(tag: str, head: str, number: int) -> int:
    """Pin the PR just created, without waiting for candidate CI."""
    verify_opened_release_pr(tag, head, number)
    version = tag.removeprefix("v")
    pending = state()
    if not pending or pending.get("version") == version:
        prior = recorded_release_pr(pending)
        if prior is not None and (prior, pending["release_pr_opened"]["head"]) != (number, head):
            raise Stop("release receipt already pins a different PR or head; preserving it")
        if prior is None:
            remember(version=version, release_pr_opened={"pr": number, "head": head, "at": now_iso()})
    return number


def open_reviewed_release_pr(version: str, reviewed_head: str, dry_run: bool) -> int:
    """`sm release pr`: push the reviewed, already prepared release branch and open its PR; never merge it.

    The branch is the one `scripts/release.sh` prepared in the release checkout (resume refuses to touch an existing
    branch and preserves it). Everything resume checks before its own push is checked again: no tag, no open or merged
    release PR (a CLOSED PR of a dropped candidate is ignored), the receipt is this release or none, the checkout is on release/vX.Y.Z, clean, exactly one commit on
    origin/main with only the reviewed release-only changes and the version, and its head is exactly the reviewed SHA.
    The push runs under the run lock with the release-only hook selectors; the PR is checked after creation."""
    tag = f"v{version}"
    if not re.fullmatch(r"[0-9a-f]{40}", reviewed_head or ""):
        raise Stop("--reviewed-head must be the full 40-character SHA of the reviewed release commit")
    if has_tag(CORE, tag):
        raise Stop(f"{tag} is already tagged; there is no release PR to open")
    found = release_pr(tag)
    if found:
        raise Stop(f"release PR #{found.get('number')} for {tag} already exists ({found.get('state')}); nothing pushed")
    pending = state()
    if pending.get("version") not in (None, version) and not pending.get("finished"):
        raise Stop(f"the receipt belongs to the unfinished release {pending.get('version')}; preserving it, nothing pushed")
    work = wire.release_dir()  # moved: the release checkout comes from the settings of the native command
    head = verify_release_pr_scope(work, tag)
    if head != reviewed_head:
        raise Stop(f"release head {head} is not the reviewed head {reviewed_head}; branch preserved, nothing pushed")
    audit_release_notes(work)
    title = RELEASE_PR_TITLE.format(tag=tag)
    if dry_run:
        hzlib.say(f"DRY RUN: checks passed. Would push {head} to refs/heads/release/{tag} under `{' '.join(wire.gate())}` with the "
                  f"release-only hook selectors and open \"{title}\" against main (never auto-merged). Nothing was pushed.")
        return 0
    number = publish_release_pr(work, tag, head)
    hzlib.say(f"OPENED release PR #{number} \"{title}\" at {head}; not merged: `sm release resume {version} --intro ...` merges it")
    return 0


def run_release_script(work: str, bump: str, intro: str):
    gate = wire.gate()  # moved: the run lock is `sm gate run --`, no script is started
    argv = [*gate, "bash", "scripts/release.sh", bump]
    return wire.run(argv, cwd=work, env=child_environment(INTRO=intro), capture_output=True, text=True, check=False)


def waiver_path() -> Path:
    """Sidecar, never a receipt field (pause, prepare-only and rejection require exact receipt key sets)."""
    return global_receipt().with_name("release-waiver.json")


def record_waiver(version: str, spec: str, quote: str) -> None:
    """Owner waiver request for one KNOWN-flake candidate job; release_candidate_policy decides against live evidence."""
    job, sep, bead = spec.rpartition("=")
    if not sep or not job.strip() or not release_candidate_policy.BEAD.fullmatch(bead.strip()) or len(quote.strip()) < 10:
        raise Stop('--waive-job needs "JOB NAME=bead" and --owner-quote with the owner\'s own words')
    data = {"version": version, "job": job.strip(), "bead": bead.strip(), "owner_quote": quote.strip(), "at": now_iso()}
    waiver_path().write_text(json.dumps(data))
    hzlib.say(f"owner waiver requested for {version}: {data['job']}={data['bead']} (checked against live evidence at merge)")


def pending_waiver(version: str) -> dict | None:
    try:
        data = json.loads(waiver_path().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != version:
        return None
    return {key: data.get(key) for key in ("job", "bead", "owner_quote")}


def main_moved_refusal(number: int, tag: str) -> str | None:
    """The release PR is one commit on the main base the candidate ran on; its squash merge carries everything that
    reached main since (0.9.53 shipped #886 unproven). Returns the refusal text when main's tip is not that base, or
    when either side cannot be read exactly (fail closed); None when main has not moved."""
    pr_head = hzlib.gh("api", f"repos/{CORE}/pulls/{number}", "--jq", ".head.sha")[1].strip()
    code, parents = hzlib.gh("api", f"repos/{CORE}/commits/{pr_head}", "--jq", ".parents[].sha") if pr_head else (1, "")
    base = parents.split()
    tip_code, tip = hzlib.gh("api", f"repos/{CORE}/commits/main", "--jq", ".sha")
    tip = tip.strip()
    sha = re.compile(r"[0-9a-f]{40}")
    if code != 0 or tip_code != 0 or len(base) != 1 or not sha.fullmatch(base[0]) or not sha.fullmatch(tip):
        return f"main moved check refused: cannot read the candidate base of PR #{number} or main's tip exactly; nothing was merged"
    if base[0] == tip:
        return None
    return (f"main moved since the candidate base: PR #{number} ({pr_head[:9]}) was proven on {base[0][:9]}, main is now {tip[:9]}; "
            "its squash merge would carry unproven commits into the release (0.9.53 shipped #886 this way). Nothing was merged. "
            f"Recovery: `sm release resume {tag.removeprefix('v')} --drop-candidate --reason TEXT --close-pr`, then cut again so the "
            "candidate runs on the new base (keep main frozen until the merge)")


OVERRIDE: dict[str, str] | None = None  # the operator's --override GATE --reason R of this call (main sets and clears it)
OVERRIDE_SETTLE = 6 * 3600  # seconds the checks of the release PR may take to settle under --override settle-timeout
_APPLIED: set[str] = set()


def override_on(gate: str) -> bool:
    return OVERRIDE is not None and OVERRIDE["gate"] == gate


def apply_override(gate: str, **identities: Any) -> None:
    """Record that the operator's override skipped `gate` for exactly these identities: one line in the audit log, the
    same record in the receipt (`overrides`), and one printed line. Written before the skipped gate's action; an audit
    log that cannot be written stops (the gate then holds)."""
    assert OVERRIDE is not None
    record = overrides.entry(overrides.RELEASE, gate, OVERRIDE["reason"], **identities)
    mark = json.dumps([gate, identities], sort_keys=True)
    if mark in _APPLIED:
        return
    try:
        overrides.audit(record)
    except OSError as exc:
        raise Stop(f"--override {gate} refused: the audit log cannot be written; the gate holds") from exc
    remember(overrides=[*state().get("overrides", []), record])
    _APPLIED.add(mark)
    hzlib.say(f"OVERRIDE {gate} by the operator ({', '.join(f'{k} {v}' for k, v in identities.items())}): {OVERRIDE['reason']}")


def rerun_memo_path() -> Path:
    """Sidecar, never a receipt field: the one rerun sm asked for, by candidate head (a resume reads it before any rerun)."""
    return global_receipt().with_name("release-rerun.json")


def rerun_requested(head: str) -> dict | None:
    try:
        data = json.loads(rerun_memo_path().read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("head") == head else None


def merge_release_pr(tag: str, composite_run: int | None = None) -> None:
    pr = release_pr(tag)
    if not pr:
        raise Stop(f"no release PR for {tag}")
    disarm_core_auto_merge()  # once more right before the merge: a queue tick may have armed a PR after the cut's disarm
    waiver = None if composite_run else pending_waiver(tag.removeprefix("v"))
    def full_candidate_guard() -> bool:
        if (moved := main_moved_refusal(pr["number"], tag)):
            hzlib.say(moved)
            return False
        try:
            evidence = (release_candidate_capacity.consume(ReleaseAdapter(), composite_run, pr["number"])
                        if composite_run else release_candidate_policy.verify_pr(pr["number"], waiver)
                        if not (waiver and override_on("waiver-attempt")) else
                        release_candidate_policy.verify_pr(pr["number"], waiver, any_attempt=True))
        except release_candidate_capacity.InvalidCapacity as exc:
            hzlib.say(f"full candidate refused: {release_candidate_capacity.safe_refusal(exc)}")
            return False
        except release_candidate_policy.release_candidate.CandidateError as exc:
            hzlib.say(f"full candidate refused: {exc}")
            return False
        except Exception as exc:  # Fail-closed boundary: malformed remote evidence can never authorize merging.
            hzlib.say(f"full candidate refused: invalid evidence ({type(exc).__name__})")
            return False
        try:  # Core's candidate runs no macOS E2E: main's lanes on the base prove it (base_lanes)
            waiting = base_lanes_waiting(pr["number"])
        except Exception as exc:  # Fail-closed boundary, as above: a red or unreadable lane never authorizes merging.
            hzlib.say(f"full candidate refused: {exc}")
            return False
        if waiting:
            hzlib.say(f"full candidate refused: {waiting}")
            return False
        if composite_run:
            release_candidate_capacity.persist(ReleaseAdapter(), candidate_composite=evidence)
        else:
            w = evidence.get("owner_waiver")
            if w and w.get("run_attempt") != 2:  # only the operator's override reads a later attempt as the rerun: record it first
                apply_override("waiver-attempt", version=tag.removeprefix("v"), pr=pr["number"], head=evidence.get("head"),
                               run=w["run_id"], attempt=w["run_attempt"])
            remember(candidate_ci=evidence)
            if w:
                hzlib.say(f"owner waiver applied: {w['job']}=KNOWN({w['bead']}), attempt-{w.get('run_attempt', 2)} rerun green (run {w['run_id']})")
        return True

    deadline = time.time() + OVERRIDE_SETTLE
    while True:
        merged, detail = hzlib.load("merge_train").train(
            CORE, str(pr["number"]), ignore_freeze=True, pre_merge_guard=full_candidate_guard,
        )
        if merged or (release_pr(tag) or {}).get("state") == "MERGED":
            return
        if detail.startswith("checks did not settle"):
            # Still running is no failure: nothing is rerun and nothing changed, so the same command only waits on.
            if override_on("settle-timeout") and time.time() < deadline:
                apply_override("settle-timeout", version=tag.removeprefix("v"), pr=pr["number"])
                continue
            raise Stop(f"release PR #{pr['number']} is not merged yet: its checks are still running ({detail.split(';')[0]}). Nothing "
                       "was changed and nothing is rerun: the same command waits on (to wait up to 6 hours in one call: --override "
                       "settle-timeout --reason TEXT)")
        if composite_run or not rerun_failed_candidate(tag, pr["number"]):
            raise Stop(f"release PR #{pr['number']} not merged: {detail}")


CANDIDATE_ATTEMPTS = 3  # the attempts Core's publisher accepts (scripts/release_candidate.py MAX_ATTEMPTS)
RERUN_STARTS = 20  # polls to see a requested rerun leave `completed`


def rerun_failed_candidate(tag: str, number: int) -> bool:
    """Rerun the failed jobs of the release PR's one candidate run ONCE: at attempt 1, and only when sm has not asked for a
    rerun of this candidate head before (the memo is written before the request, so a resume never reruns again; 0.9.77:
    two resumes took run 48109946724 to attempt 3). A rerun counts as evidence (owner 12-02); a second one is the
    operator's recorded decision (`--override first-attempt`). False: no single completed failed run, nothing blocking
    failed, a rerun already happened, or no attempt left."""
    pr = hzlib.ghj("pr", "view", str(number), "-R", CORE, "--json", "headRefOid", default={})
    head = pr.get("headRefOid") if isinstance(pr, dict) else None
    if not head:
        return False
    found = (hzlib.ghj("api", f"repos/{CORE}/actions/workflows/{core_facts.ci_file()}/runs?head_sha={head}&event=pull_request",
                       default={}) or {}).get("workflow_runs") or []
    if len(found) != 1:
        return False
    run = found[0]
    attempt = run.get("run_attempt")
    if run.get("status") != "completed" or run.get("conclusion") not in {"failure", "cancelled"}:
        return False
    if type(attempt) is not int or attempt >= CANDIDATE_ATTEMPTS:
        return False
    before = rerun_requested(head)
    again = attempt > 1 or before is not None
    if again and not override_on("first-attempt"):
        hzlib.say(f"candidate run {run['id']} failed at attempt {attempt} and a rerun already happened"
                  + (f" (requested at {before.get('at')})" if before else "") + ": it is not rerun again. Read every failure; "
                  f"then fix forward and `sm release resume {tag.removeprefix('v')} --recut --reason TEXT`, or, for an "
                  "infrastructure-only failure, one more rerun: --override first-attempt --reason TEXT")
        return False
    jobs = (hzlib.ghj("api", f"repos/{CORE}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100", default={}) or {}).get("jobs") or []
    ignored = {core_facts.aggregate(), release_candidate.BROWSER_JOURNEY}  # neither blocks by itself
    failed = sorted(str(job.get("name")) for job in jobs
                    if job.get("conclusion") in {"failure", "cancelled", "timed_out"} and job.get("name") not in ignored)
    if not failed:
        return False
    if again:
        apply_override("first-attempt", version=tag.removeprefix("v"), pr=number, head=head, run=run["id"], attempt=attempt)
    try:  # the durable intent first: a resume that cannot read the run yet still knows a rerun was asked for
        rerun_memo_path().write_text(json.dumps({"head": head, "run": run["id"], "attempt": attempt, "at": now_iso()}))
    except OSError as exc:
        raise Stop("cannot record the candidate rerun; nothing was rerun") from exc
    hzlib.say(f"candidate attempt {attempt} of {CANDIDATE_ATTEMPTS} failed ({', '.join(failed)}): rerunning the failed jobs once")
    hzlib.gh("api", "--method", "POST", f"repos/{CORE}/actions/runs/{run['id']}/rerun-failed-jobs")
    for _ in range(RERUN_STARTS):  # a refused request (Core's own rerun came first) shows up here as a newer attempt too
        now = hzlib.ghj("api", f"repos/{CORE}/actions/runs/{run['id']}", default={}) or {}
        if now.get("status") != "completed" or (now.get("run_attempt") or 0) > attempt:
            return True
        hzlib.sleep(POLL)
    return False


PRICE_SOURCE = "src/heinzel/modules/heinzel/_priced_model.py"
PRICE_UNTIL = re.compile(r"^FRESH_UNTIL = datetime\((\d{4}), (\d{1,2}), (\d{1,2}), (\d{1,2}), (\d{1,2}), tzinfo=UTC\)", re.MULTILINE)


def require_fresh_prices() -> None:
    """Stop before the freeze when Core's price review window on main is over. An unreadable table passes here:
    scripts/release.sh stays the gate."""
    code, text = hzlib.gh("api", f"repos/{CORE}/contents/{PRICE_SOURCE}?ref=main", "-H", "Accept: application/vnd.github.raw+json")
    found = PRICE_UNTIL.search(text) if code == 0 else None
    if not found:
        return
    year, month, day, hour, minute = (int(part) for part in found.groups())
    until = datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
    if datetime.now(timezone.utc) >= until:
        raise Stop(f"Core's AI price review window ended {until:%Y-%m-%d %H:%M} UTC: refresh {PRICE_SOURCE} on main first")


def runner_lost_text(run_id: int) -> str:
    """For a red main run of the tip: when every failed job of its latest attempt lost its self-hosted runner
    (runner_lost.py), the cause with each runner and time, and what happened: at attempt 1 the failed jobs are rerun ONCE
    now (no --force, bead iu93k); a later attempt is never rerun. '' when that is not proven (the ordinary STOPPED)."""
    def read(path: str) -> Any:
        return hzlib.ghj("api", path, default=None)

    run = read(f"repos/{CORE}/actions/runs/{run_id}")
    if not isinstance(run, dict) or run.get("id") != run_id or run.get("status") != "completed" or type(run.get("run_attempt")) is not int:
        return ""
    attempt = run["run_attempt"]
    found = runner_lost.run_lost(runner_lost.attempt_jobs(CORE, run_id, attempt, read) or [], CORE, read, core_facts.aggregate())
    if not found:
        return ""
    cause = runner_lost.summary(found)
    if attempt != runner_lost.ONCE:
        return (f"{cause}; lost again at attempt {attempt}: never rerun a second time. Check the runner host (sm self runners), "
                "then rerun by hand (sm ci one rerun RUN --force)")
    code, _ = hzlib.gh("api", "--method", "POST", f"repos/{CORE}/actions/runs/{run_id}/rerun-failed-jobs")
    done = (f"the rerun of its failed jobs was started (attempt {attempt + 1}, once per run)" if code == 0
            else f"the rerun request failed (exit {code}); the queue reruns it once (sm queue why)")
    line = f"sm release: main run {run_id} {cause}; {done}"
    hzlib.note(line)
    try:  # beside the queue's own infra reruns; the queue state is the queue's (GitHub's attempt number is the shared bound)
        overrides.audit(overrides.entry("sm release", "infra-rerun", line, repo=CORE, run=run_id, head=run.get("head_sha"), attempt=attempt))
    except OSError as error:
        hzlib.say(f"infra-rerun audit log not written: {error!r}")
    return f"{cause}; {done}. Run the same command again once it is green"


def main_tip_sha() -> str:
    return hzlib.gh("api", f"repos/{CORE}/commits/main", "--jq", ".sha")[1].strip()


def main_tip_green(tip: str | None = None) -> bool:
    tip = main_tip_sha() if tip is None else tip
    # The dispatched macOS lane (main_lanes) is no proof for main's push run: judge the push runs, refuse a red lane at the tip.
    push, lanes = main_lanes.split_runs(hzlib.resolve_main_runs(runs(CORE, core_facts.ci_file(), branch="main")) or [])
    latest = push[:3]
    if any(r["status"] != "completed" for r in latest):
        return False
    red_lane = next((r for r in lanes if r["headSha"] == tip and r["status"] == "completed" and r["conclusion"] != "success"), None)
    if red_lane and not (red_lane["conclusion"] == "failure" and hzlib.only_never_started_macos_jobs_failed(CORE, red_lane["databaseId"])):
        lost = runner_lost_text(red_lane["databaseId"]) if red_lane["conclusion"] == "failure" else ""
        raise Stop(f"main tip {tip[:8]} macOS lane is {red_lane['conclusion']} (run {red_lane['databaseId']}); "
                   + (lost or "fix main first"))
    if latest and latest[0]["headSha"] == tip and latest[0]["conclusion"] == "failure":
        if hzlib.only_never_started_macos_jobs_failed(CORE, latest[0]["databaseId"]):
            return True  # macOS cells GitHub never gave a runner: nothing ran, nothing hidden
        raise Stop(f"main tip {tip[:8]} is red (run {latest[0]['databaseId']}); " + (runner_lost_text(latest[0]["databaseId"]) or "fix main first"))
    return bool(latest) and latest[0]["headSha"] == tip and latest[0]["conclusion"] == "success"


def green_tip() -> str | None:
    """Main's tip when its push runs (main_tip_green) and its Linux push and macOS lane (base_lanes) are green on
    exactly that commit, or its release candidate proved the same tree (main_tip.by_candidate), else None (wait). A red
    lane stops. Only the cut starts on a candidate: the release PR still merges on its base's own lanes (base_lanes_green)."""
    tip = main_tip_sha()
    if not main_tip_green(tip):
        return tip if candidate_proves(tip) else None
    try:
        waiting = base_lanes.check(tip, core_api)
    except base_lanes.Red as error:
        raise Stop(f"main tip {tip[:8]}: {error}") from error
    if waiting:
        if candidate_proves(tip):
            return tip
        hzlib.say(f"wait {waiting}")
        return None
    return tip


def candidate_proves(tip: str) -> bool:
    """The release candidate of the same tree proves TIP and none of main's own runs there ended without success."""
    try:
        at_tip = base_lanes.rows(tip, core_api)
    except base_lanes.Red:
        return False
    found = main_tip.by_candidate(main_tip.TipVerdict(main_tip.NONE, "main's own runs are not complete", tip), at_tip, core_api, core_facts.at)
    if found.state == main_tip.GREEN:
        hzlib.say(f"ok   {found.line()}")
    return found.state == main_tip.GREEN


def freeze_on_green_tip(take: Callable[[], None], lift: Callable[[], bool | None], timeout: float) -> str:
    """RELEASE CANDIDATES ONLY (bead zpp4m): wait with main OPEN until its tip is green including the macOS lane, then
    take the freeze and read the tip again. A tip that moved in between is never cut: the freeze is lifted and the wait
    starts over on the new tip. A move during the wait needs nothing, as every poll reads the tip afresh. Returns the
    frozen green tip. A final keeps the old order: freeze first, then `main tip green`."""
    deadline = time.time() + timeout
    seen: dict[str, str | None] = {}

    def done() -> bool:
        seen["tip"] = green_tip()
        return bool(seen["tip"])

    while True:
        wait("main tip green incl. macOS lane (main open)", done, max(deadline - time.time(), 0.0))
        tip = str(seen["tip"])
        take()
        try:
            moved = main_tip_sha() != tip
        except BaseException:
            lift()  # nothing is cut yet: an unreadable tip or an interrupt leaves main open (lift removes only ours)
            raise
        if not moved:
            hzlib.say(f"ok   main tip {tip[:8]} green incl. macOS lane; freeze taken on it")
            return tip
        lift()
        if time.time() > deadline:
            raise Stop("main tip green incl. macOS lane (main open): timed out; main kept moving before the freeze held")
        hzlib.say(f"main moved past {tip[:8]} before the freeze held; freeze lifted, waiting for the new tip")


def base_lanes_green(tag: str) -> bool:
    """Main's Linux and macOS lanes are green on the open release PR's base (base_lanes); False while they run."""
    pr = release_pr(tag)
    if not pr or pr.get("state") != "OPEN":
        return bool(pr)  # merged: the merge step judges it; absent: the open step comes first
    try:
        waiting = base_lanes_waiting(pr["number"])
    except base_lanes.Red as error:
        raise Stop(f"release PR #{pr['number']} must not merge: {error}") from error
    if waiting:
        hzlib.say(f"wait {waiting}")
    return waiting is None


def core_api(path: str) -> Any:
    """One REST read of the Core repository; None when it fails (callers refuse on None)."""
    return hzlib.ghj("api", f"repos/{CORE}/{path}", default=None)


def base_lanes_waiting(number: int) -> str | None:
    """base_lanes.check on release PR `number`'s base, the one parent of its head.

    Raises:
        base_lanes.Red: A red, ambiguous or unreadable lane, or no single parent.
    """
    head = str((core_api(f"pulls/{number}") or {}).get("head", {}).get("sha", ""))
    return base_lanes.check(base_lanes.base_of(head, core_api), core_api)


def main_candidate_gate(version: str) -> bool:
    """TRAIN PATH ONLY (`--candidate-gate`, passed by hz-train): the release candidate, a full green CI run plus
    acceptance on both OSes, is the gate, so main's tip need not be finished or green. Refuses an UNKNOWN failing job on
    main's newest completed run (hzlib.main_release_gate). A pass is remembered per version, so a resume after hz-train
    cancelled the redundant unstarted main tip run does not re-judge. The memo is a sidecar file, never a receipt field
    (pause, prepare-only and rejection require exact receipt key sets). The default path keeps main_tip_green()."""
    memo = global_receipt().with_name("release-main-gate.json")
    try:
        passed = json.loads(memo.read_text())
    except (OSError, ValueError):
        passed = {}
    if isinstance(passed, dict) and passed.get("version") == version:
        return True
    gate = hzlib.main_release_gate(hzlib.gh("api", f"repos/{CORE}/commits/main", "--jq", ".sha")[1].strip())
    if gate["verdict"] != "ok":
        # A completed, exact-source candidate is stronger evidence than an older main failure.
        # Do not memoize this route: every resume must reverify the current PR head, and the
        # merge guard independently verifies it again immediately before merging.
        pr = release_pr(f"v{version}")
        if pr and pr.get("state") == "OPEN":
            try:
                evidence = release_candidate_policy.verify_pr(pr["number"])
            except Exception:  # Unavailable or malformed evidence must never open the gate.
                pass
            else:
                hzlib.say(f"main gate (train path): exact candidate verified (run {evidence['run_id']})")
                return True
        lost = runner_lost_text(gate["run"]) if type(gate.get("run")) is int else ""
        raise Stop(f"main gate (train path) refused: {gate['why']}" + (f"; {lost}" if lost else ""))
    memo.write_text(json.dumps({"version": version, "kind": gate["kind"], "why": gate["why"], "run": gate["run"], "at": now_iso()}))
    hzlib.say(f"main gate (train path, candidate is the gate): {gate['why']}")
    return True


def settled_head(read: Callable[[], str]) -> str:
    """The head READ twice in a row gives, so a main that is moving right now is not dispatched on its old head. Bounded:
    after three reads that all differ the last one stands, and the read after the dispatch covers the rest."""
    sha = read()
    for _ in range(2):
        again = read()
        if again == sha:
            break
        sha = again
    return sha


def ref_head(repo: str, ref: str) -> str:
    code, sha = hzlib.gh("api", f"repos/{repo}/commits/{ref}", "--jq", ".sha")
    sha = sha.strip()
    return sha if code == 0 and re.fullmatch(r"[0-9a-f]{40}", sha) else ""


def dispatch(repo: str, workflow: str, ref: str, key: str, **inputs) -> None:
    if state().get(f"{key}_marker"):  # a marked dispatch (acceptance) is bound by its marker and commit
        remember(**{key: now_iso(-5)})
    else:
        # An unmarked dispatch is bound to exactly what was asked: the head SHA of the ref, the workflow, the event and
        # the inputs (as data: the run list cannot show them, so two runs that could be this one are refused, never
        # guessed). The adopted run's ID is kept; a new dispatch drops the previous adoption.
        sha = settled_head(lambda: ref_head(repo, ref))
        if not sha:
            raise Stop(f"cannot resolve {ref} of {workflow} to an exact commit before dispatching it")
        remember(**{key: now_iso(-5), f"{key}_run_id": None, f"{key}_run_attempt": None,
                    f"{key}_dispatch": {"repo": repo, "workflow": workflow, "ref": ref, "sha": sha, "event": "workflow_dispatch",
                                        "inputs": {name: str(value) for name, value in inputs.items()}}})
    args = ["workflow", "run", workflow, "-R", repo, "--ref", ref]
    for name, value in inputs.items():
        args += ["-f", f"{name}={value}"]
    if hzlib.gh(*args)[0] != 0:
        raise Stop(f"dispatching {workflow} failed")
    if not state().get(f"{key}_marker"):
        asked = state()[f"{key}_dispatch"]
        after = ref_head(repo, ref)
        if after and after != asked["sha"]:  # the ref moved around the dispatch: GitHub took one of these two heads
            remember(**{f"{key}_dispatch": asked | {"sha_after": after}})


HOSTED_TAIL = "release-tail.yml"
"""Core's hosted release tail (ADR 0172): started by Release tag after Publish, it runs PyPI, compose and acceptance."""


def hosted_tail_owns(tag: str) -> bool:
    """True when Core at `tag` has its hosted release tail: then that tail, never this driver, dispatches PyPI, compose
    and acceptance (two PyPI publishers for one version, 0.9.59). Fails closed: an unreadable answer stops."""
    code, out = hzlib.gh("api", f"repos/{CORE}/contents/.github/workflows/{HOSTED_TAIL}?ref={tag}", "--jq", ".type")
    if code == 0 and out.strip() == "file":
        return True
    if code != 0 and re.search(r'"status"\s*:\s*"404"|Not Found', out or ""):
        return False
    raise Stop(f"cannot tell whether Core's hosted release tail owns {tag} (contents API exit {code}); nothing dispatched")


def hosted_tail_run(version: str) -> dict[str, Any] | None:
    """The newest run of Core's hosted tail for exactly `version` (its run name: "Release tail vX.Y.Z")."""
    rows = [row for row in runs(CORE, HOSTED_TAIL) if row.get("displayTitle") == f"Release tail v{version}"]
    return max(rows, key=lambda row: str(row.get("createdAt") or "")) if rows else None


def hosted_marker(tag: str) -> dict[str, Any] | None:
    """The acceptance.json the hosted tail wrote on the release, else None."""
    code, out = hzlib.gh("release", "download", tag, "-R", CORE, "-p", ACCEPTANCE_ASSET, "-O", "-")
    try:
        marker = json.loads(out) if code == 0 else None
    except ValueError:
        return None
    return marker if isinstance(marker, dict) and marker.get("version") == tag.removeprefix("v") else None


def tail_again(version: str) -> str:
    """How a hosted tail that ended without acceptance is run again: whole, by hand. Core's tail dispatches itself again
    after a failure only until a version has 3 tail runs; a hand dispatch has no such cap."""
    return (f"gh workflow run {HOSTED_TAIL} -R {CORE} --ref main -f version={version}, then sm release resume {version} "
            "(the tail starts itself again only up to 3 runs per version; this hand dispatch is not capped)")


def require_rc_prerelease(version: str) -> None:
    """A release candidate must be a published pre-release and not Latest, else the stable channel may offer it: stop.
    A final is not checked here (its promotion is `promote_release`'s)."""
    if not versions.is_rc(version):
        return
    tag = f"v{version}"
    release = published_release(CORE, tag)
    code, out = hzlib.gh("api", f"repos/{CORE}/releases/latest", "--jq", ".tag_name")
    fix = f"gh release edit {tag} --prerelease --latest=false -R {CORE}"
    if release is None or release.get("prerelease") is not True:
        raise Stop(f"{tag} is a release candidate but not a published pre-release; the stable channel may offer it: {fix}, then rerun sm release resume {version}")
    if code != 0 or not out.strip():
        raise Stop(f"cannot read which release is Latest, so {tag} is not proven to stay off the stable channel; rerun sm release resume {version}")
    if out.strip() == tag:
        raise Stop(f"{tag} is a release candidate but GitHub marks it Latest; the stable channel offers it: {fix}, then rerun sm release resume {version}")
    hzlib.say(f"ok   {tag}: release candidate, a pre-release and not Latest")


def follow_hosted_tail(version: str, tag: str, timeout: float, release_hold: Callable[[], None] = lambda: None,
                       replace_run: int | None = None) -> int:
    """Past the handoff with a hosted tail: read its run and verdict and wait; dispatch nothing (no PyPI, compose or
    acceptance run of this driver). A tail that failed without a verdict stops: dispatch Release tail again after the fix.
    --replace-acceptance-run names an acceptance run of this driver, and there is none here: it is refused, never ignored."""
    if replace_run is not None:
        raise Stop(f"--replace-acceptance-run {replace_run} does not apply to {tag}: Core's hosted release tail owns its acceptance, so this "
                   f"driver has no acceptance run to replace and dispatched nothing. Run the whole tail again: {tail_again(version)}")
    hzlib.say(f"ok   Core's hosted release tail owns PyPI, compose and acceptance of {tag}; the driver only waits for it")
    if not state().get("hosted_tail"):
        remember(hosted_tail=True)

    def finished() -> bool:
        run = hosted_tail_run(version)
        return bool(run and run.get("status") == "completed")

    wait(f"hosted release tail of {tag}", finished, timeout)
    run = hosted_tail_run(version) or {}
    marker = hosted_marker(tag)
    if marker is None or type(marker.get("accepted")) is not bool:
        raise Stop(f"the hosted release tail run {run.get('databaseId')} of {tag} ended {run.get('conclusion')} without a verdict on the "
                   f"release; nothing was dispatched here: fix the cause, then dispatch Release tail again (sm why {version}): {tail_again(version)}")
    release_hold()
    require_rc_prerelease(version)  # the hosted tail never promotes an rc; prove nothing made it final or Latest
    good = marker["accepted"] is True
    remember(finished=True, accepted=good, hosted_tail_run=run.get("databaseId"), acceptance_run=marker.get("acceptance_run"))
    hzlib.say(f"{'ACCEPTED' if good else 'NOT ACCEPTED'} {version} (hosted tail run {run.get('databaseId')})")
    return 0 if good else 1


def pypi_dispatch(name: str, version: str, tag: str, timeout: float) -> None:
    """Start the PyPI upload once the release producer is ready; waiting for PyPI is `pypi_step`'s."""
    label = f"PyPI {name} {version}"
    if ours(CORE, "pypi.yml", "pypi"):
        return
    deadline = time.time() + timeout
    wait("release producer", lambda: release_producer_ready(tag), max(0, deadline - time.time()))
    if time.time() > deadline:
        raise Stop(f"{label}: timed out before dispatch")
    dispatch(CORE, "pypi.yml", tag, "pypi")


def pypi_step(name: str, version: str, tag: str, timeout: float) -> None:
    label = f"PyPI {name} {version}"
    if pypi_has(name, version):
        hzlib.say(f"ok   {label} (already)")
        return
    deadline = time.time() + timeout
    pypi_dispatch(name, version, tag, timeout)

    def check() -> None:
        run = ours(CORE, "pypi.yml", "pypi")
        if run and run["status"] == "completed" and run["conclusion"] != "success" and not pypi_has(name, version):
            raise Stop(f"the PyPI run {run['databaseId']} ended {run['conclusion']}: sm ci watch {run['databaseId']}")

    wait(label, lambda: pypi_has(name, version), max(0, deadline - time.time()), check)
    hzlib.say(f"ok   {label}")


def compose_beside_pypi(version: str, tag: str, timeout: float) -> None:
    """Start PyPI and any held-Core composition. The explicit selector requires exact-version PyPI metadata.

    The release tail runs `pypi_step` before waiting for the final app or starting explicit composition.
    """
    if not pypi_has("heinzel", version):
        pypi_dispatch("heinzel", version, tag, timeout)
    compose_step(version, timeout, wait_for=False)


def compose_busy() -> bool:
    return any(r["status"] != "completed" for r in runs(PLUGINS, "compose.yml"))


def published_release(repo: str, tag: str) -> dict | None:
    """The exact published (non-draft) release `tag` in `repo`, else None."""
    release = hzlib.ghj("api", f"repos/{repo}/releases/tags/{tag}", default=None)
    if not isinstance(release, dict) or release.get("tag_name") != tag or release.get("draft") is not False:
        return None
    return release


def compose_step(version: str, timeout: float, *, wait_for: bool = True) -> None:
    """Wait for the FINAL app-vX: acceptance checks the collection's latest app, which a held app is not.

    A held core (core ADR 0114) is composed only by an input-less compose run (plugins `select_held`, the app is
    published as a pre-release) and finalized by the next input-less run (`held_to_finalize`, once PyPI has the core);
    an explicit version would compose nothing for a held core. A final core keeps the explicit dispatch.
    """
    app = f"app-v{version}"
    app_held = versions.is_rc(version)  # a release candidate's app is published as a pre-release and never finalized

    def dependency_call(function, *args):
        try:
            return function(*args, remember)
        except compose_dependency.EVIDENCE_ERRORS as exc:
            raise Stop(f"compose dependency recovery: {exc}") from exc

    def released() -> bool:
        if intent := state().get("compose_dependency"):
            app_release = published_release(PLUGINS, app)
            return bool(app_release and app_release.get("prerelease") is app_held and dependency_call(compose_dependency.recovered, intent))
        guard = state().get("compose_replacement_guard")
        if guard:
            run = ours(PLUGINS, "compose.yml", "compose")
            if (not run or run.get("headSha") != guard.get("reviewed_head") or type(run.get("databaseId")) is not int
                    or run["databaseId"] <= 0 or run["databaseId"] == guard.get("failed_run") or run.get("attempt") != 1
                    or (guard.get("replacement_run") is not None and run["databaseId"] != guard["replacement_run"])):
                raise Stop("reviewed compose replacement is pending or its identity changed; reconcile before continuing")
            if guard.get("replacement_run") is None or (state().get("compose_adopted") or {}).get("run") != run["databaseId"]:
                remember(compose_replacement_guard=guard | {"replacement_run": run["databaseId"]},
                         compose_adopted={"run": run["databaseId"], "sha": run["headSha"],
                                          "created": run.get("createdAt"), "at": now_iso()})
            if run.get("status") != "completed" or run.get("conclusion") != "success":
                return False
        return bool((r := published_release(PLUGINS, app)) and r.get("prerelease") is app_held)

    def held() -> bool:
        core = published_release(CORE, f"v{version}")
        if core is None or not isinstance(core.get("prerelease"), bool):
            raise Stop(f"v{version} is no published core release")
        return core["prerelease"]

    def dispatch_compose(held_core: bool) -> None:
        if held_core:
            dispatch(PLUGINS, "compose.yml", "main", "compose")
            return
        _, out = hzlib.gh("release", "view", f"v{version}", "-R", CORE, "--json", "assets", "--jq", ".assets[].url")
        wheel = next((u for u in out.split() if u.endswith(".whl")), "")
        if not wheel:
            raise Stop(f"v{version} has no wheel asset")
        dispatch(PLUGINS, "compose.yml", "main", "compose", version=version, core_wheel=wheel)

    def act() -> None:
        if state().get("compose_replacement_guard") or state().get("compose_dependency"):
            return  # released() verified or refused the one bound replacement; never dispatch it again.
        if original := ours(PLUGINS, "compose.yml", "compose"):
            if not wait_for and original.get("status") == "completed" and original.get("conclusion") == "failure":
                dependency_call(compose_dependency.begin, state(), version, original)
            return
        held_core = held()
        if not wait_for and not held_core:
            return  # explicit selection validates the wheel against PyPI; the tail must run pypi_step first
        wait("compose queue", lambda: not compose_busy(), timeout)
        dispatch_compose(held_core)
        if not wait_for:
            hzlib.say(f"go   compose {app} (held Core, beside PyPI)")

    def check() -> None:
        for key in ("compose", "compose_finalize"):
            if key == "compose" and state().get("compose_dependency"):
                continue  # released() tracks the marked recovery and reports any terminal failure.
            run = ours(PLUGINS, "compose.yml", key) if state().get(key) else None
            if run and run["status"] == "completed" and run["conclusion"] != "success" and not released():
                if key == "compose" and state().get("compose_replacement_guard"):
                    raise Stop(f"reviewed compose replacement {run['databaseId']} ended {run['conclusion']}; no further dispatch")
                if key == "compose" and dependency_call(compose_dependency.begin, state(), version, run):
                    return
                if key == "compose" and (fix := compose_fix_landed(run)):
                    if compose_busy():
                        return  # the fresh compose waits for the queue, like the first one
                    # The failed run stays the record of the failure; the fresh run is bound by the new dispatch time.
                    remember(compose_replaced=[*state().get("compose_replaced", []), fix | {"at": now_iso()}])
                    hzlib.say(f"compose run {run['databaseId']} ended {run['conclusion']}; plugins main moved and published "
                              f"{', '.join(f'{d} {o} -> {n}' for d, (o, n) in sorted(fix['plugins'].items()))}: dispatching a fresh compose")
                    dispatch_compose(held())
                    return
                raise Stop(f"compose run {run['databaseId']} ended {run['conclusion']}: sm ci watch {run['databaseId']} -R {PLUGINS}")
        if (intent := state().get("compose_dependency")) and not dependency_call(compose_dependency.recovered, intent):
            return
        run = ours(PLUGINS, "compose.yml", "compose")
        if (not app_held and run and run["status"] == "completed" and not state().get("compose_finalize") and not compose_busy()
                and (r := published_release(PLUGINS, app)) and r.get("prerelease") is True):
            dispatch(PLUGINS, "compose.yml", "main", "compose_finalize")  # once; the schedule also finalizes

    if not wait_for:
        if not released():
            act()
        return
    step(f"compose {app}", released, act, timeout, check)


PLUGIN_PYPROJECT = re.compile(r"plugins/(heinzel-[a-z0-9-]+)/pyproject\.toml")


def plugin_version(dist: str, ref: str) -> str | None:
    """The version of plugin `dist` at `ref` of the plugins repository, else None (absent or unreadable)."""
    code, out = hzlib.gh("api", f"repos/{PLUGINS}/contents/plugins/{dist}/pyproject.toml?ref={ref}", "--jq", ".content")
    if code != 0:
        return None
    try:
        version = tomllib.loads(base64.b64decode(out).decode())["project"]["version"]
    except (ValueError, KeyError, TypeError):
        return None
    return version if isinstance(version, str) else None


def compose_fix_landed(run: dict) -> dict | None:
    """The checked route past a failed compose run: plugins main moved past the run's head AND at least one plugin
    whose version changed on main since then is published on PyPI (the fix the failed compose lacked, as in 0.9.40:
    relock #88 plus plugin releases; manual run 43443233990). Returns the receipt entry, else None (stop as before).
    One fresh compose per failed run: a failed run that was already replaced is never replaced again."""
    run_id, head = run.get("databaseId"), run.get("headSha") or ""
    if not release_snapshot.COMMIT.fullmatch(head) or any(e.get("failed_run") == run_id for e in state().get("compose_replaced", [])):
        return None
    code, main_head = hzlib.gh("api", f"repos/{PLUGINS}/commits/main", "--jq", ".sha")
    main_head = main_head.strip()
    if code != 0 or not release_snapshot.COMMIT.fullmatch(main_head) or main_head == head:
        return None
    compare = hzlib.ghj("api", f"repos/{PLUGINS}/compare/{head}...{main_head}", default=None)
    if not isinstance(compare, dict) or compare.get("status") != "ahead":
        return None
    changed = {}
    for item in compare.get("files") or []:
        found = PLUGIN_PYPROJECT.fullmatch(str(item.get("filename", "")) if isinstance(item, dict) else "")
        if not found:
            continue
        dist = found[1]
        old, new = plugin_version(dist, head), plugin_version(dist, main_head)
        if new and new != old and pypi_has(dist, new):
            changed[dist] = [old, new]
    if not changed:
        return None
    return {"failed_run": run_id, "failed_conclusion": run.get("conclusion"), "failed_head": head, "main": main_head, "plugins": changed}


def acceptance_identity(version: str, snapshot: dict | None, ref: str | None = None) -> dict:
    """Separate immutable release bytes from the explicitly selected harness commit."""
    captured = snapshot if snapshot is not None else release_snapshot.capture(version)
    previous = state().get("snapshot")
    if previous is not None and previous != captured:
        raise Stop("release snapshot changed; original artifacts must be preserved")
    if ref is not None and ref != "main":
        raise Stop("corrected acceptance harness must resolve protected main")
    selected = ref or (captured["tag"] if snapshot is not None else "main")
    code, commit = hzlib.gh("api", f"repos/{CORE}/commits/{selected}", "--jq", ".sha")
    commit = commit.strip()
    if code or not release_snapshot.COMMIT.fullmatch(commit):
        raise Stop("cannot resolve acceptance harness commit")
    if not release_snapshot.workflow_supports_snapshot(commit):
        raise Stop("acceptance harness cannot enforce the release snapshot")
    return {"version": version, "app_version": version, "snapshot": captured,
            "ref": selected, "commit": commit}


def rerun_rejection(replace_run: int, identity: dict, reason: str | None) -> dict | None:
    """Return the exact completed rejection of the bound attempt N when the same run was later rerun, else None.

    Only an explicit --replace-acceptance-run reaches this. None (latest attempt is not higher than N, or the receipt
    does not bind exactly this run) leaves every existing guard in force; any other mismatch stops. A later attempt
    of the same run is never adopted or credited: the replacement verdict must come from a fresh dispatch.
    """
    data = state()
    attempt, marker, commit = data.get("acceptance_run_attempt"), data.get("acceptance_marker"), data.get("acceptance_commit")
    if (data.get("acceptance_run_id") != replace_run or type(attempt) is not int or attempt < 1
            or not marker or commit != identity.get("commit")):
        return None
    latest = hzlib.ghj("api", f"repos/{CORE}/actions/runs/{replace_run}", default=None)
    if not isinstance(latest, dict) or type(latest.get("run_attempt")) is not int or latest["run_attempt"] <= attempt:
        return None

    def same_run(run) -> bool:
        return (isinstance(run, dict) and run.get("id") == replace_run
                and run.get("path") == ".github/workflows/acceptance.yml" and run.get("head_sha") == commit
                and str(run.get("display_title", "")).split()[-1:] == [marker])

    if not same_run(latest):
        raise Stop("persisted workflow run identity changed")
    original = hzlib.ghj("api", f"repos/{CORE}/actions/runs/{replace_run}/attempts/{attempt}", default=None)
    if not same_run(original) or original.get("run_attempt") != attempt:
        raise Stop("rerun replacement requires the exact bound original attempt")
    if original.get("status") != "completed" or original.get("conclusion") in (None, "", "success"):
        raise Stop("rerun replacement requires a completed non-success original attempt")
    if not isinstance(reason, str) or not reason.strip():
        raise Stop("rerun replacement requires --replace-reason")
    listed = hzlib.ghj("api", f"repos/{CORE}/actions/runs/{replace_run}/attempts/{attempt}/jobs?per_page=100", default=None)
    jobs = listed.get("jobs") if isinstance(listed, dict) else None
    if (not isinstance(jobs, list) or not jobs
            or any(not isinstance(job, dict) or job.get("run_attempt") != attempt for job in jobs)):
        raise Stop("rerun replacement cannot read the original attempt's jobs")
    return {
        "run_id": replace_run, "run_attempt": attempt, "head_sha": original["head_sha"],
        "display_title": original["display_title"], "status": original["status"],
        "conclusion": original["conclusion"], "html_url": original.get("html_url"),
        "jobs": [{key: job.get(key) for key in ("id", "name", "status", "conclusion", "html_url")} for job in jobs],
        "latest_attempt_seen": latest["run_attempt"], "later_attempts_credited": False,
        "note": "later attempts of this run are not adopted; the verdict must come from a fresh dispatch",
        "reason": reason.strip(),
    }


def acceptance_step(version: str, timeout: float, snapshot: dict | None = None,
                    harness_ref: str | None = None, replace_run: int | None = None,
                    replace_reason: str | None = None) -> int:
    """Every path uses the same persisted marker and resolved harness identity."""
    data = state()
    identity = data.get("acceptance_identity")
    if identity is not None:
        if identity.get("version") != version or (snapshot is not None and identity.get("snapshot") != snapshot):
            raise Stop("acceptance release identity changed")
        if harness_ref is not None and harness_ref != identity.get("ref") and replace_run is None:
            raise Stop("changing harness requires explicit rejected-run replacement")
    if replace_run is not None and any(
        attempt.get("acceptance_run_id") == replace_run for attempt in data.get("acceptance_attempts", [])
    ):
        if not identity or harness_ref != identity.get("ref"):
            raise Stop("replacement resume identity changed")
        replace_run = None
    if replace_run is not None and identity is None:
        # Upgrade only an already marked, pinned tagged attempt, never the unsafe timestamp-only path.
        original = data.get("snapshot")
        if (not isinstance(original, dict) or not data.get("acceptance_marker")
                or data.get("acceptance_run_id") != replace_run
                or data.get("acceptance_commit") != original.get("commit")
                or original.get("version") != version):
            raise Stop("legacy replacement requires the original marked snapshot and exact recorded run")
        identity = {"version": version, "app_version": version, "snapshot": original,
                    "ref": original["tag"], "commit": original["commit"]}
        # Persist a structural migration without altering or discarding any original attempt fields.
        original_run = hzlib.ghj("api", f"repos/{CORE}/actions/runs/{replace_run}", default=None)
        if not isinstance(original_run, dict) or original_run.get("run_attempt") != 1:
            raise Stop("legacy replacement requires the original run attempt")
        remember(acceptance_identity=identity, acceptance_run_attempt=1)
    if replace_run is not None:
        # The same run was rerun after attempt N: archive N's exact rejection, credit no later attempt, dispatch fresh.
        rerun = rerun_rejection(replace_run, identity, replace_reason) if identity else None
        if rerun is None:
            old = ours(CORE, "acceptance.yml", "acceptance") if identity else None
            if not old or old["databaseId"] != replace_run or old["status"] != "completed":
                raise Stop("replacement requires the exact completed original run")
            good, lines = verdict(replace_run)
            if good:
                raise Stop("an accepted run cannot be replaced")
        else:
            lines = [f"attempt {rerun['run_attempt']}: {rerun['conclusion']}"] + [
                f"  job: {job['name']}: {job['conclusion']}" for job in rerun["jobs"]]
        if harness_ref is None:
            raise Stop("replacement requires an explicit corrected harness ref")
        replacement = acceptance_identity(version, identity["snapshot"], harness_ref)
        if replacement["commit"] == identity["commit"]:
            raise Stop("replacement requires a different corrected harness commit")
        history = data.get("acceptance_attempts", [])
        archive = {key: value for key, value in state().items() if key.startswith("acceptance") and key != "acceptance_attempts"}
        archive["verdict"] = lines
        if rerun is not None:
            archive["rerun_rejection"] = rerun
        remember(finished=False, acceptance_run=None, acceptance_attempts=history + [archive], acceptance_identity=replacement,
                 acceptance=None, acceptance_marker=None, acceptance_commit=None,
                 acceptance_run_id=None, acceptance_run_attempt=None, acceptance_requested=False)
        identity = replacement
    if identity is None:
        # Never silently adopt the legacy timestamp-only attempt or overwrite its rejection.
        if any(data.get(key) for key in ("acceptance", "acceptance_requested", "acceptance_run")):
            raise Stop("legacy acceptance has no bound identity; preserve it for explicit recovery")
        identity = acceptance_identity(version, snapshot, harness_ref)
        remember(acceptance_identity=identity, snapshot=identity["snapshot"], acceptance_snapshot_mode=snapshot is not None)
    if state().get("acceptance_commit") not in (None, identity["commit"]):
        raise Stop("acceptance marker belongs to a different harness commit")

    def act() -> None:
        if ours(CORE, "acceptance.yml", "acceptance") or state().get("acceptance_requested"):
            return
        marker = "release-" + uuid.uuid4().hex
        remember(acceptance_marker=marker, acceptance_commit=identity["commit"], acceptance_requested=True)
        pinned = identity["snapshot"]
        dispatch(CORE, "acceptance.yml", identity["ref"], "acceptance", expected_version=version,
                 expected_app_version=identity["app_version"], expected_wheel_sha256=pinned["wheel_sha256"],
                 expected_profile_sha256=pinned["profile_sha256"], release_attempt=marker)

    def done() -> bool:
        run = ours(CORE, "acceptance.yml", "acceptance")
        if run and snapshot is not None:
            release_snapshot_freeze()
        return bool(run and run["status"] == "completed")

    step("acceptance", done, act, timeout)
    return ours(CORE, "acceptance.yml", "acceptance")["databaseId"]


def acceptance_receipt_matches(result: dict[str, Any], run_id: int, attempt: int | None, identity: dict[str, Any], os_name: str) -> bool:
    """Require an accepted public result bound to the specific release, platform and workflow attempt."""
    ci, published = result["ci"], result["published"]
    return (result["verdict"] in ACCEPTED and result.get("public_path_proof") is True
            and ci.get("repository") == CORE and ci.get("sha") == identity["commit"]
            and ci.get("run_id") == str(run_id) and ci.get("runner_os") == os_name
            and str(ci.get("run_attempt")) in {str(n) for n in range(1, (attempt or 0) + 1)}  # a rerun keeps passed receipts
            and ci.get("event") == "workflow_dispatch"
            and published.get("expect_version") == identity["version"]
            and published.get("expect_app_version") == identity["app_version"]
            and published.get("core_wheel_sha256") == identity["snapshot"]["wheel_sha256"]
            and published.get("profile_sha256") == identity["snapshot"]["profile_sha256"])


def acceptance_receipts(run_id: int, identity: dict) -> bool:
    """Read both uploaded receipts from this run, never a local or different run's result."""
    with tempfile.TemporaryDirectory(prefix="sm-acceptance-receipts-") as directory:
        code, _ = hzlib.gh("run", "download", str(run_id), "-R", CORE,
                           "--pattern", "acceptance-result-*", "--dir", directory)
        if code:
            return False
        files = list(Path(directory).glob("*/result.json"))
        if {path.parent.name for path in files} != {"acceptance-result-Linux", "acceptance-result-macOS"} or len(files) != 2:
            return False
        for path in files:
            try:
                result = json.loads(path.read_text())
                os_name = "Linux" if path.parent.name.endswith("Linux") else "macOS"
                if not acceptance_receipt_matches(result, run_id, state().get("acceptance_run_attempt"), identity, os_name):
                    return False
            except (OSError, ValueError, KeyError, TypeError):
                return False
        return True


def pinned_snapshot(version: str) -> dict:
    """Fail closed on a changed resume identity or an older workflow that cannot enforce the snapshot."""
    try:
        snapshot = release_snapshot.capture(version)
    except (release_snapshot.InvalidSnapshot, OSError, ValueError) as exc:
        raise Stop(f"release snapshot: {exc}") from exc
    if not release_snapshot.workflow_supports_snapshot(snapshot["commit"]):
        raise Stop("tagged acceptance workflow cannot enforce a release snapshot; resume without --snapshot-acceptance")
    previous = state().get("snapshot")
    if previous is not None and previous != snapshot:
        raise Stop("release snapshot changed since the previous attempt; operator review required")
    remember(snapshot=snapshot)
    return snapshot


def verdict(run_id: int) -> tuple[bool, list[str]]:
    """Acceptance requires a successful workflow and exactly one passing verdict from each required OS."""
    identity = state().get("acceptance_identity")
    if not identity or state().get("acceptance_run_id") != run_id or not state().get("acceptance_marker"):
        return False, ["acceptance has no exact bound run identity"]
    bound = ours(CORE, "acceptance.yml", "acceptance")
    if not bound or bound["databaseId"] != run_id:
        return False, ["acceptance run identity cannot be verified"]
    expected = {"Acceptance (ubuntu-24.04)", "Acceptance (macos-latest)"}
    info = hzlib.ghj("run", "view", str(run_id), "-R", CORE, "--json", "status,conclusion,jobs", default={}) or {}
    jobs = info.get("jobs", [])
    required_jobs = [job for job in jobs if job.get("name") in expected]
    successful_jobs = (len(required_jobs) == len(expected)
                       and {job.get("name") for job in required_jobs} == expected
                       and all(job.get("conclusion") == "success" for job in required_jobs))
    good = info.get("status") == "completed" and info.get("conclusion") == "success" and successful_jobs
    _, log = hzlib.gh("run", "view", str(run_id), "-R", CORE, "--log")
    lines = []
    counts = {name: 0 for name in expected}
    for raw in log.splitlines():
        match = VERDICT.match(raw)
        if not match or match["job"] not in expected:
            continue
        try:
            result = json.loads(match["json"])
        except ValueError:
            continue
        counts[match["job"]] += 1
        ok = result.get("verdict") in ACCEPTED
        good &= ok
        lines.append(f"{match['job'].replace('Acceptance ', '')}: {result.get('verdict')}" + ("" if ok else f" ({result.get('why', '')})"))
        for key in ("failed_cases", "failures", "failed"):
            lines += [f"  case: {c}" for c in result.get(key, []) if isinstance(c, str)]
    if any(count != 1 for count in counts.values()):
        good = False
        lines.append("each required OS must provide exactly one acceptance verdict")
    if info.get("status") != "completed" or info.get("conclusion") != "success" or not successful_jobs:
        lines.append("workflow and both required OS jobs must complete successfully")
    if good and not acceptance_receipts(run_id, identity):
        good = False
        lines.append("both acceptance receipts must prove the exact release and harness identity")
    if not good:
        lines += [f"  test: {t}" for t in hzlib.failing_tests(CORE, run_id)]
    return good, lines


def snapshot_hold_path() -> Path:
    token = state().get("freeze_token")
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        raise Stop("release hold identity is missing or invalid")
    return hzlib.release_holds() / token


def owned_hold_exists(version: str) -> bool:
    """Reject substituted directories/files or a hold belonging to a different release."""
    root, hold = hzlib.release_holds(), snapshot_hold_path()
    if root.is_symlink():
        raise Stop("release hold directory must not be a symlink")
    try:
        metadata = hold.lstat()
        if not stat.S_ISREG(metadata.st_mode) or hold.read_text() != version:
            raise Stop("release hold is not a regular file owned by this version")
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise Stop("cannot verify release hold ownership") from exc
    return True


def disarm_core_auto_merge() -> None:
    """8i4oi with auto-merge: after the freeze is taken and before the cut goes on, no Core PR may still have GitHub
    auto-merge on, or it would merge onto the candidate's base. Synchronous here, not on the queue's next tick."""
    from ..queue_lib import auto_arm

    if remaining := auto_arm.disarm_all(CORE):
        raise Stop("auto-merge is still on for Core PR(s) " + ", ".join(remaining) + " after the freeze; nothing proceeds "
                   "until it is off (gh pr merge N --disable-auto), then run the same release command again")


def acquire_snapshot_freeze(version: str) -> None:
    """Use a unique owned hold; incident and other release holds have different names."""
    root = hzlib.release_holds()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink():
        raise Stop("release hold directory must not be a symlink")
    if not state().get("freeze_token"):
        remember(freeze_token=uuid.uuid4().hex)
    hold = snapshot_hold_path()
    if not owned_hold_exists(version):
        try:
            with hold.open("x") as stream:
                stream.write(version)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise Stop("cannot exclusively create the release hold") from exc
    # Persist directory entries as well as file contents. A retry must repeat this barrier even when a
    # previous failed fsync left the hold visible; readiness may only be restored after durable acquisition.
    try:
        for parent in (root, root.parent):
            directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except OSError as exc:
        raise Stop("cannot durably acquire the release hold; readiness remains unchanged") from exc


def hold_events(data: dict) -> list[dict]:
    events = data.get("hold_events", [])
    if not isinstance(events, list) or any(
        not isinstance(event, dict) or event.get("action") not in ("pause-request", "pause", "resume")
        or event.get("version") != data.get("version") or event.get("token") != data.get("freeze_token")
        or not isinstance(event.get("at"), str) for event in events
    ):
        raise Stop("release hold history is invalid")
    return events


def pretag_identity(version: str, *, allow_missing_pr: bool = False) -> dict:
    """A successful typed response must prove absence; transport failures are never absence."""
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/heinzel/{version}/json", timeout=20):
            raise Stop("pause requires the version to be absent from PyPI")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise Stop("cannot prove the version is absent from PyPI") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise Stop("cannot prove the version is absent from PyPI") from exc
    owner, name = CORE.split("/", 1)
    tag, head = f"v{version}", f"release/v{version}"
    query = """query($owner:String!,$name:String!,$tag:String!,$head:String!,$ref:String!,$branch:String!){
      repository(owner:$owner,name:$name){ref(qualifiedName:$ref){name}
      branch:ref(qualifiedName:$branch){name}
      release(tagName:$tag){tagName}
      pullRequests(first:2,headRefName:$head,states:[OPEN,CLOSED,MERGED]){
        nodes{number state headRefName baseRefName headRefOid isDraft autoMergeRequest{enabledAt}}}}}"""
    code, output = hzlib.gh("api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}",
                             "-f", f"name={name}", "-f", f"tag={tag}", "-f", f"head={head}",
                             "-f", f"ref=refs/tags/{tag}", "-f", f"branch=refs/heads/{head}")
    try:
        result = json.loads(output)
        repo = result["data"]["repository"]
        if code or result.get("errors") or not isinstance(repo, dict):
            raise ValueError
        if "ref" not in repo or "release" not in repo or repo["ref"] is not None or repo["release"] is not None:
            raise Stop("pause requires an absent release tag and GitHub release")
        prs = repo["pullRequests"]["nodes"]
        if allow_missing_pr and prs == []:
            if "branch" not in repo or repo["branch"] is not None:
                raise Stop("cannot pause before a release PR while the release branch exists or is unknown")
            return {"pr": None, "head": None, "draft": True}
        if not isinstance(prs, list) or len(prs) != 1:
            raise ValueError
        pr = prs[0]
        if (pr["state"] != "OPEN" or pr["headRefName"] != head or pr["baseRefName"] != "main"
                or pr["autoMergeRequest"] is not None):
            raise Stop("pause requires one open release PR into main without auto-merge")
        if (type(pr["number"]) is not int or pr["number"] <= 0 or type(pr["isDraft"]) is not bool
                or not re.fullmatch(r"[a-f0-9]{40}", pr["headRefOid"])):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise Stop("cannot prove the release is safely before publication") from exc
    return {"pr": pr["number"], "head": pr["headRefOid"], "draft": pr["isDraft"]}


def pause_request(events: list[dict]) -> dict | None:
    """Keep the original readiness through partial pause attempts and ambiguous API failures."""
    for event in reversed(events):
        if event["action"] == "resume":
            return None
        if event["action"] == "pause-request":
            if {"pr", "head", "was_ready"} <= event.keys() and event["pr"] is None and event["head"] is None:
                if event["was_ready"] is False:
                    return event
                raise Stop("pause request identity is invalid")
            if (type(event.get("was_ready")) is not bool or type(event.get("pr")) is not int
                    or event["pr"] <= 0 or not isinstance(event.get("head"), str)
                    or not re.fullmatch(r"[a-f0-9]{40}", event["head"])):
                raise Stop("pause request identity is invalid")
            return event
    return None


def same_pause_pr(identity: dict, request: dict) -> bool:
    return identity["pr"] == request["pr"] and identity["head"] == request["head"]


def pin_owned_hold(version: str) -> tuple[int, tuple[int, int]]:
    """Pin the directory and inode; never follow a replacement directory or hold symlink."""
    directory = None
    try:
        directory = os.open(hzlib.release_holds(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptor = os.open(snapshot_hold_path().name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor) as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or stream.read() != version:
                raise Stop("release hold ownership changed before pause")
        return directory, (metadata.st_dev, metadata.st_ino)
    except (OSError, Stop) as exc:
        if directory is not None:
            os.close(directory)
        raise Stop("cannot pin owned release hold for pause") from exc


def verify_pinned_hold(directory: int, identity: tuple[int, int]) -> None:
    """Reject an observed substitution of the hold directory or file."""
    root = hzlib.release_holds().lstat()
    pinned = os.fstat(directory)
    held = os.stat(snapshot_hold_path().name, dir_fd=directory, follow_symlinks=False)
    if ((root.st_dev, root.st_ino) != (pinned.st_dev, pinned.st_ino)
            or not stat.S_ISDIR(root.st_mode) or (held.st_dev, held.st_ino) != identity):
        raise Stop("release hold directory or file was replaced; hold retained")


def unlink_pinned_hold(directory: int, identity: tuple[int, int]) -> None:
    """Delete from the pinned directory only after rejecting observed inode substitution."""
    try:
        verify_pinned_hold(directory, identity)
        os.unlink(snapshot_hold_path().name, dir_fd=directory)
        os.fsync(directory)
    except OSError as exc:
        raise Stop("cannot remove pinned release hold; pause evidence retained for retry") from exc


def refuse_tag_on_main(version: str, action: str) -> None:
    if release_flow.is_tag_on_main(version):
        raise Stop(f"{action} is for the release-PR flow; {version} is tag-on-green-main and holds no merge freeze. "
                   "Before its bump PR merges: close the bump PR and clear the train; after: fix forward on main, then "
                   f"sm release resume {version} --refresh")


def has_only_pretag_core_state(data: dict) -> bool:
    """Plugin dispatch timestamps share this receipt without advancing the core release."""
    for key in data.keys() - {"version", "freeze_token", "finished", "hold_events", "overrides"}:
        value = data[key]
        if not re.fullmatch(r"plugin-heinzel-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9]+\.[0-9]+\.[0-9]+", key):
            return False
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
            return False
        try:
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return False
    return True


def pause_release(version: str) -> int:
    """Remove only the owned hold once the release is absent or its PR is draft."""
    refuse_tag_on_main(version, "--pause")
    data = state()
    if not EXACT_VERSION.fullmatch(version) or data.get("version") != version:
        raise Stop("pause requires the exact unfinished receipt version X.Y.Z or X.Y.ZrcN")
    if data.get("finished") or not has_only_pretag_core_state(data):
        raise Stop("pause is restricted to a pre-publication release receipt"
                   + ("" if data.get("finished") or not isinstance(data.get("release_pr_opened"), dict) else
                      f"; this release has its release PR open. To hold it, withdraw it: sm release resume {version} "
                      "--withdraw --reason TEXT (closes the PR, deletes its branch, lifts the freeze; a later resume cuts again)"))
    events = hold_events(data)
    if "freeze_token" not in data and not events:
        return pause_sentinel_freeze(version)
    exists = owned_hold_exists(version)
    if not exists and (not events or events[-1]["action"] != "pause"):
        raise Stop("owned release hold is missing without a recorded pause")
    if exists:
        directory, identity = pin_owned_hold(version)
        try:
            return complete_pause(version, data, events, exists, directory, identity)
        finally:
            os.close(directory)
    return complete_pause(version, data, events, exists)


def pause_sentinel_freeze(version: str) -> int:
    """A default-path driver that stopped before its release PR leaves only the freeze sentinel it touched: no hold
    identity, no pull request, no branch. Remove that sentinel alone, and only when it is provably this release's: an
    empty regular file made after the receipt (the driver writes the receipt, then touches the sentinel; it never
    touches one that already exists, so an incident freeze is older, or carries text). The receipt stays as it is: the
    original release command touches the sentinel again."""
    sentinel, receipt = paths()
    try:
        held = sentinel.lstat()
    except FileNotFoundError:
        held = None
    except OSError as exc:
        raise Stop("cannot read the merge freeze; nothing was changed") from exc
    if held is not None:
        try:
            started = receipt.lstat()
        except OSError as exc:
            raise Stop("cannot read the release receipt; the merge freeze stays") from exc
        if not stat.S_ISREG(held.st_mode) or held.st_size != 0 or held.st_mtime_ns < started.st_mtime_ns:
            raise Stop(f"the merge freeze is not provably the one {version}'s driver set (an incident freeze is "
                       "older than the receipt, or is not an empty file); it stays")
    if pretag_identity(version, allow_missing_pr=True)["pr"] is not None:
        raise Stop(f"release {version} has a release PR and no hold of its own; --pause cannot hold it. Withdraw it: "
                   f"sm release resume {version} --withdraw --reason TEXT")
    if held is None:
        hzlib.say(f"PAUSED {version} (already); no release PR, branch or tag exists and no merge freeze of it remains")
        say_local_branch_removed(version)
        return 0
    try:
        current = sentinel.lstat()
        if (current.st_ino, current.st_dev, current.st_mtime_ns, current.st_size) != (held.st_ino, held.st_dev, held.st_mtime_ns, held.st_size):
            raise Stop("the merge freeze changed while pausing; it stays")
        sentinel.unlink()
        fsync_dir(sentinel.parent)
    except OSError as exc:
        raise Stop("cannot remove the merge freeze; retry the same command") from exc
    hzlib.say(f"PAUSED {version}; no release PR, branch or tag exists and only the merge freeze its driver set was "
              "removed. Resume with the original release command.")
    say_local_branch_removed(version)
    if hzlib.merge_frozen():
        hzlib.say("note: other merge holds remain; they were not touched")
    return 0


def complete_pause(version: str, data: dict, events: list[dict], exists: bool,
                   directory: int | None = None, held_identity: tuple[int, int] | None = None) -> int:
    identity = pretag_identity(version, allow_missing_pr=True)
    request = pause_request(events)
    if request is None:
        request = {"action": "pause-request", "version": version, "token": data["freeze_token"],
                   "at": now_iso(), "pr": identity["pr"], "head": identity["head"], "was_ready": not identity["draft"]}
        remember(hold_events=events + [request])
    elif not same_pause_pr(identity, request):
        raise Stop("release PR identity changed since pause was requested; hold retained")
    if not exists:
        if not identity["draft"]:
            raise Stop("paused release PR is no longer draft; coordinator ownership was violated")
        hzlib.say(f"PAUSED {version} (already); owned hold remains removed")
        if identity["pr"] is None:
            say_local_branch_removed(version)
        return 0
    if not identity["draft"]:
        if hzlib.gh("pr", "ready", str(identity["pr"]), "-R", CORE, "--undo")[0] != 0:
            raise Stop("cannot confirm release PR was made draft; hold retained, retry to reconcile")
    verified = pretag_identity(version, allow_missing_pr=request["pr"] is None)
    if not same_pause_pr(verified, request) or not verified["draft"]:
        raise Stop("release PR was not held draft at the requested identity; hold retained")
    # With a PR, draft is the merge interlock. Without one, both its branch and PR must be absent.
    event = {"action": "pause", "version": version, "token": data["freeze_token"], "at": now_iso(), **verified}
    remember(hold_events=hold_events(state()) + [event])
    if not owned_hold_exists(version):
        raise Stop("release hold disappeared while pausing")
    unlink_pinned_hold(directory, held_identity)
    detail = "release branch and PR are absent" if verified["pr"] is None else "release PR is draft"
    hzlib.say(f"PAUSED {version}; {detail} and only its owned hold was removed. Resume with the original release command.")
    if verified["pr"] is None:
        say_local_branch_removed(version)
    return 0


def resume_paused_hold() -> None:
    data = state()
    events = hold_events(data)
    if events and events[-1]["action"] in ("pause-request", "pause"):
        # Reacquire before any remote read or readiness mutation, even after a partially completed pause.
        acquire_snapshot_freeze(data["version"])
        disarm_core_auto_merge()
        request = pause_request(events)
        if request is None:
            raise Stop("paused release has no durable pause request")
        identity = pretag_identity(data["version"], allow_missing_pr=request["pr"] is None)
        if not same_pause_pr(identity, request):
            raise Stop("release PR identity changed since pause; hold reacquired")
        if request["was_ready"] and identity["draft"]:
            if hzlib.gh("pr", "ready", str(identity["pr"]), "-R", CORE)[0] != 0:
                raise Stop("cannot confirm release PR readiness; hold retained, retry to reconcile")
            verified = pretag_identity(data["version"])
            if not same_pause_pr(verified, request) or verified["draft"]:
                raise Stop("release PR readiness or identity changed; hold retained")
        elif not request["was_ready"] and not identity["draft"]:
            raise Stop("originally draft release PR was made ready externally; hold retained")
        event = {"action": "resume", "version": data["version"], "token": data["freeze_token"], "at": now_iso()}
        write_state(data | {"hold_events": events + [event]})


def dropped_dir() -> Path:
    return statedir.path("release-dropped")


DROP_QUERY = """query($owner:String!,$name:String!,$tag:String!,$head:String!,$ref:String!,$branch:String!){
  repository(owner:$owner,name:$name){ref(qualifiedName:$ref){name}
  branch:ref(qualifiedName:$branch){name}
  release(tagName:$tag){tagName}
  pullRequests(first:20,headRefName:$head,states:[OPEN,CLOSED,MERGED]){
    nodes{number state headRefName isCrossRepository}}}}"""

ADOPT_DROP_QUERY = DROP_QUERY.replace(
    "branch:ref(qualifiedName:$branch){name}", "branch:ref(qualifiedName:$branch){name target{oid}}",
).replace("isCrossRepository}", "isCrossRepository headRefOid baseRefName autoMergeRequest{enabledAt}}"
          ).replace("name:$name){ref", "name:$name){id ref", 1)

DELETE_DROP_REF = """mutation($repository:ID!,$ref:GitRefname!,$before:GitObjectID!){
  updateRefs(input:{repositoryId:$repository,refUpdates:[{
    name:$ref,beforeOid:$before,afterOid:"0000000000000000000000000000000000000000",force:false
  }]}){clientMutationId}}
"""


def drop_active_runs(head: str) -> list[int]:
    """Workflow runs on the release branch that have not completed. A candidate that still runs is never dropped:
    its remaining jobs can still fail and its runs would outlive the hold. Unknown refuses."""
    found = []
    for status in ("queued", "in_progress", "waiting", "requested", "pending"):
        code, output = hzlib.gh("api", f"repos/{CORE}/actions/runs?branch={head}&status={status}&per_page=100")
        try:
            page = json.loads(output)
            runs = page["workflow_runs"]
            if code or type(page["total_count"]) is not int or not isinstance(runs, list) or page["total_count"] != len(runs) or any(
                    type(run["id"]) is not int or run["head_branch"] != head or run["status"] == "completed" for run in runs):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise Stop(f"drop refused: cannot prove that no candidate run on {head} is still active") from exc
        found += [run["id"] for run in runs]
    return sorted(set(found))


def drop_identity(version: str, expected: tuple[int, str] | None = None, *, recorded: bool = False, discover: bool = False) -> dict:
    """Prove nothing of the version is published; report the release PRs and branch. Unknown is never absent."""
    verify_drop_unpublished_on_pypi(version)
    head = f"release/v{version}"
    exact = expected is not None or discover
    repo, prs = read_drop_github_state(version, exact)
    if expected is not None:
        require_exact_drop_candidate(prs, repo["branch"], head, expected, recorded=recorded)
    running = drop_active_runs(head)
    if running:
        raise Stop(f"drop refused: candidate run {running[0]} on {head} is still active ({len(running)} in all); read every "
                   f"failure first, then wait for it or cancel it (gh run cancel {running[0]} -R {CORE})")
    identity: dict[str, Any] = {"open": sorted(pr["number"] for pr in prs if pr["state"] == "OPEN"),
                               "closed": sorted(pr["number"] for pr in prs if pr["state"] == "CLOSED"),
                               "branch": repo["branch"] is not None}
    if exact:
        identity["repository_id"] = repo.get("id")
    if discover and repo["branch"] is not None:
        identity["pin"] = observed_drop_pin(prs, repo["branch"], head)
    return identity


def verify_drop_unpublished_on_pypi(version: str) -> None:
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/heinzel/{version}/json", timeout=20):
            raise Stop(f"drop refused: heinzel {version} is on PyPI")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise Stop(f"drop refused: cannot prove {version} is absent from PyPI (HTTP {exc.code})") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise Stop(f"drop refused: cannot prove {version} is absent from PyPI") from exc


def read_drop_github_state(version: str, exact: bool) -> tuple[dict, list[dict]]:
    owner, name = CORE.split("/", 1)
    tag, head = f"v{version}", f"release/v{version}"
    query = ADOPT_DROP_QUERY if exact else DROP_QUERY
    code, output = hzlib.gh("api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}",
                             "-f", f"name={name}", "-f", f"tag={tag}", "-f", f"head={head}",
                             "-f", f"ref=refs/tags/{tag}", "-f", f"branch=refs/heads/{head}")
    try:
        result = json.loads(output)
        repo = result["data"]["repository"]
        if code or result.get("errors") or not isinstance(repo, dict) or not {"ref", "branch", "release"} <= repo.keys():
            raise ValueError
        prs = repo["pullRequests"]["nodes"]
        if not isinstance(prs, list) or len(prs) >= 20 or any(
                type(pr["number"]) is not int or pr["number"] <= 0 or pr["headRefName"] != head
                or pr["state"] not in ("OPEN", "CLOSED", "MERGED") for pr in prs):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise Stop("drop refused: cannot prove the release state on GitHub (tag, release, PR, branch)") from exc
    if exact and any(type(pr.get("isCrossRepository")) is not bool for pr in prs):
        raise Stop("drop refused: cannot prove release PR repository ownership")
    prs = [pr for pr in prs if not pr.get("isCrossRepository")]  # a fork's PR of the same branch name is no release PR of ours
    if repo["ref"] is not None:
        raise Stop(f"drop refused: tag {tag} exists on the remote")
    if repo["release"] is not None:
        raise Stop(f"drop refused: GitHub release {tag} exists")
    merged = [pr["number"] for pr in prs if pr["state"] == "MERGED"]
    if merged:
        raise Stop(f"drop refused: release PR #{merged[0]} is merged")
    return repo, prs


def observed_drop_pin(prs: list[dict], branch: Any, name: str) -> tuple[int, str]:
    """Bind a legacy cleanup to the unique eligible PR of the branch observed in this proof."""
    target = branch.get("target") if isinstance(branch, dict) else None
    sha = target.get("oid") if isinstance(target, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Stop(f"drop refused: cannot prove the exact head of {name}")
    matches = [pr for pr in prs if pr.get("headRefOid") == sha]
    open_matches = [pr for pr in matches if pr["state"] == "OPEN"]
    selected = open_matches or matches
    if len(selected) != 1:
        raise Stop(f"drop refused: cannot identify one release PR for {name} at {sha}")
    pinned = selected[0]["number"], sha
    require_exact_drop_candidate(prs, branch, name, pinned, recorded=True)
    return pinned


def require_exact_drop_candidate(prs: list[dict], branch: Any, name: str, expected: tuple[int, str], *, recorded: bool) -> None:
    number, sha = expected
    matches = [pr for pr in prs if pr["number"] == number]
    if len(matches) != 1:
        raise Stop(f"drop refused: cannot prove exact release PR #{number}")
    pr = matches[0]
    if (pr.get("baseRefName") != "main" or pr.get("headRefOid") != sha or "autoMergeRequest" not in pr
            or pr["autoMergeRequest"] is not None or (pr["state"] != "OPEN" and not recorded)
            or any(other["state"] == "OPEN" and other["number"] != number for other in prs)):
        raise Stop(f"drop refused: #{number} is not the exact eligible release PR at {sha}")
    if branch is None and recorded:
        if pr["state"] == "CLOSED":
            return
        raise Stop(f"drop refused: {name} is absent but release PR #{number} is still open; the hold is retained")
    if (not isinstance(branch, dict) or branch.get("name") != name or not isinstance(branch.get("target"), dict)
            or branch["target"].get("oid") != sha):
        raise Stop(f"drop refused: {name} does not point to the exact candidate {sha}")


def recorded_release_pr(data: dict[str, Any]) -> int | None:
    """The PR number `sm release pr` recorded (release_pr_opened), or None. A malformed record refuses: it is never
    read as no PR. Whether the PR is unmerged, and that no tag or PyPI release exists, drop_identity proves on GitHub."""
    opened = data.get("release_pr_opened")
    if opened is None:
        return None
    if (not isinstance(opened, dict) or set(opened) != {"pr", "head", "at"} or type(opened["pr"]) is not int
            or opened["pr"] <= 0 or not isinstance(opened["head"], str) or not re.fullmatch(r"[0-9a-f]{40}", opened["head"])
            or not isinstance(opened["at"], str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", opened["at"])):
        raise Stop("drop refused: the receipt's release_pr_opened record is malformed; preserving it for review")
    return opened["pr"]


def drop_unmet(version: str, identity: dict) -> str | None:
    if identity["open"]:
        return f"release PR #{identity['open'][0]} is open"
    if identity["branch"]:
        return f"remote branch release/v{version} exists"
    return None


def archive_dropped(version: str, stamp: str) -> Path:
    """Move the receipt (never copy and delete by content) into the dropped archive under a new name."""
    receipt, root = global_receipt(), dropped_dir()
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = root / f"v{version}-{stamp}.json"
        try:
            os.link(receipt, target)
        except FileExistsError:
            target = root / f"v{version}-{stamp}-{uuid.uuid4().hex[:8]}.json"
            os.link(receipt, target)
        fsync_dir(root)
        waiver = waiver_path()
        if pending_waiver(version) is not None:
            os.replace(waiver, target.with_suffix(".waiver.json"))
        memo = receipt.with_name("release-main-gate.json")  # a recut of this version judges main again
        try:
            remembered = json.loads(memo.read_text())
        except (OSError, ValueError):
            remembered = None
        if isinstance(remembered, dict) and remembered.get("version") == version:
            os.replace(memo, target.with_suffix(".main-gate.json"))
        receipt.unlink()
        fsync_dir(receipt.parent)
    except OSError as exc:
        raise Stop("cannot archive the dropped receipt; run the same drop command again") from exc
    return target


def drop_candidate(version: str, reason: str, close_pr: bool, *, adopt_pr: int | None = None, adopt_head: str | None = None,
                   bind_owned_candidate: str | None = None, clean_local: bool = False) -> int:
    """Drop a provably unpublished candidate: release only its own hold and archive its receipt."""
    reason = (reason or "").strip()
    if not EXACT_VERSION.fullmatch(version or "") or len(reason) < 10:
        raise Stop("drop refused: it needs an exact version X.Y.Z and --reason with at least 10 characters")
    refuse_tag_on_main(version, "--drop-candidate")
    if RECEIPT_OVERRIDE is not None or tail_receipt(version).exists():
        raise Stop(f"drop refused: {version} is past its tag (it has a tail receipt); reject or absorb it instead")
    data = state()
    expected = drop_adoption_identity(close_pr, adopt_pr, adopt_head)
    if bind_owned_candidate is not None and (not close_pr or expected is not None):
        raise Stop("drop refused: --bind-owned-candidate requires --close-pr without adoption options")
    recorded = validate_drop_receipt(version, data, expected)
    reviewed = reviewed_drop_mode(data)
    opened = recorded_release_pr(data)
    reviewed_identity = reviewed_drop_identity(version, data, opened) if reviewed else None
    events = hold_events(data)
    validate_drop_adoption(version, data, opened, expected)
    owned = data.get("freeze_token") is not None
    exists = owned and owned_hold_exists(version)
    if owned and not exists and recorded is None and (not events or events[-1]["action"] != "pause"):
        raise Stop("drop refused: the owned release hold is missing without a recorded pause")
    hold_pin = pin_owned_hold(version) if exists else None
    try:
        if bind_owned_candidate is not None:
            reviewed_identity = bind_unpinned_drop(version, data, bind_owned_candidate, hold_pin, reviewed_identity)
            data = state()
            opened = reviewed_identity[0]
        evidence, proven_head = prove_drop(version, data, opened, expected, reviewed, reviewed_identity, close_pr)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        record = {"version": version, "token": data.get("freeze_token"), "reason": reason, "at": now_iso(),
                  "hold": "owned" if exists else "paused" if owned else "none", "evidence": evidence}
        record = persist_drop(version, record, recorded, hold_pin)
    finally:
        if hold_pin is not None:
            os.close(hold_pin[0])
    # Withdraw and recut have their own checkout transitions. Only standalone drop owns this cleanup.
    return report_dropped(version, stamp, record, reviewed, proven_head if clean_local else None)


def candidate_first_attempt_failed(head: str) -> int:
    """The one candidate CI run of `head`, when its latest attempt completed as a failure; anything else refuses."""
    from ..queue_lib import core_policy, release_candidate

    get = release_candidate_policy._api
    try:
        policy = core_policy.at_commit_api(get, head)
        data = get(f"{policy.workflow_runs}?head_sha={head}&per_page=100")
        rows = [row for row in data.get("workflow_runs", []) if row.get("head_sha") == head]
        if len(rows) != 1 or type(rows[0].get("id")) is not int:
            raise Stop(f"recut refused: {len(rows)} candidate runs on {head[:12]}, not exactly one")
        latest = get(f"actions/runs/{rows[0]['id']}")
    except release_candidate.CandidateError as exc:
        raise Stop(f"recut refused: the candidate run of {head[:12]} is unreadable: {exc}") from exc
    if latest.get("status") != "completed" or latest.get("conclusion") != "failure":
        raise Stop(f"recut refused: the latest attempt of candidate run {rows[0]['id']} is {latest.get('status')}/"
                   f"{latest.get('conclusion')}, not a failure; nothing to recut (a green candidate publishes with a plain "
                   "resume; to take it back anyway: --withdraw --reason TEXT, then resume)")
    return int(rows[0]["id"])


def git_run(work: str, *args: str) -> subprocess.CompletedProcess[str]:
    """One git command in the canonical release clone. One that only reads from GitHub is asked again when it gives no answer."""
    argv = ["git", "-C", work, *args]
    if args[0] in ("fetch", "ls-remote"):
        read = fetching.fetch(argv, run=pushing.completed(wire.run), timeout=300)
        return subprocess.CompletedProcess(argv, read.rc, read.out, read.lost or read.err)
    done: subprocess.CompletedProcess[str] = wire.run(argv, capture_output=True, text=True, check=False)
    return done


def github(work: str, fault: str, *args: str) -> str:
    """The output of a git command that reads from GitHub; a Stop with FAULT when it fails."""
    done = git_run(work, *args)
    if done.returncode:
        why = done.stderr.strip()
        raise (NoAnswer if why.startswith(fetching.NOT_ANSWERED) else Stop)(f"{fault}: {why[-300:]}")
    return done.stdout


def update_main(work: str) -> None:
    """Bring main of the release checkout to GitHub's, and the tags that came since: what `git pull --ff-only` does, but the
    read has a limit and is asked again."""
    for args in (("switch", "-q", "main"), ("fetch", "-q", "origin"), ("merge", "--ff-only", "-q", "refs/remotes/origin/main")):
        github(work, f"release checkout preparation failed (git {args[0]}); nothing was cut", *args)


def git_ref(work: str, *args: str) -> str:
    done = git_run(work, *args)
    if done.returncode not in (0, 1, 2):
        raise Stop(f"recut refused: git {args[0]} failed in the canonical release clone")
    return done.stdout.strip() if done.returncode == 0 else ""


def remove_local_release_branch(version: str, head: str | None = None) -> str:
    """Delete the canonical clone's local release branch of a cut that is paused or withdrawn, so that the next cut does
    not stop at "release branch already exists". Only when the remote has no such branch, the clone is clean and the
    branch is at `head` (None: the head read here); deleted at that exact head, never forced. Returns the sentence for
    the result; "" when there is no such branch. It never raises: the pause or withdrawal it follows is already done."""
    branch, work = f"release/v{version}", wire.release_dir()
    if not Path(work).is_dir():
        return ""
    local = git_run(work, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    if local.returncode == 1:
        return ""
    sha = local.stdout.strip()
    kept = f"the local {branch} in the release checkout was kept"
    if local.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return f"{kept}: its head cannot be read"
    if head is not None and sha != head:
        return f"{kept}: it is at {sha[:12]}, not the recorded head {head[:12]}"
    remote = git_run(work, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    if remote.returncode != 0 or remote.stdout.strip():
        return f"{kept}: the remote branch exists or cannot be checked"
    status = git_run(work, "status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        return f"{kept} at {sha}: the checkout is dirty or unreadable"
    current = git_run(work, "rev-parse", "--abbrev-ref", "HEAD")
    if current.returncode != 0:
        return f"{kept} at {sha}: the checked-out branch cannot be read"
    if current.stdout.strip() == branch and git_run(work, "switch", "-q", "main").returncode != 0:
        return f"{kept} at {sha}: the checkout cannot leave it for main"
    if git_run(work, "update-ref", "-d", f"refs/heads/{branch}", sha).returncode != 0:
        return f"{kept}: it moved off {sha[:12]} while it was being removed"
    return f"the local-only {branch} was deleted at {sha} (no remote branch); the next cut starts from main"


def say_local_branch_removed(version: str, head: str | None = None) -> None:
    if detail := remove_local_release_branch(version, head):
        hzlib.say("  " + detail)  # a detail line of the result above


WITHDRAW_SETTLE = 300  # seconds for the cancelled candidate runs to complete


def withdraw_candidate(version: str) -> tuple[int | None, str | None, list[dict], dict]:
    """What a withdrawal acts on, proven before any change: (PR number, candidate head, the release PRs, the receipt).
    Number and head are None for a cut that never pushed."""
    tag, branch = f"v{version}", f"release/v{version}"
    if RECEIPT_OVERRIDE is not None or tail_receipt(version).exists():
        raise Stop(f"withdraw refused: {tag} is past its tag (it has a tail receipt); reject or absorb it instead")
    data = state()
    if data.get("version") != version or data.get("finished"):
        raise Stop(f"withdraw refused: the release receipt is for {data.get('version') or 'no release'}"
                   f"{' (finished)' if data.get('finished') else ''}, not the unfinished {version}")
    reviewed_drop_mode(data)  # a receipt that records a step after the tag refuses
    number = recorded_release_pr(data)
    verify_drop_unpublished_on_pypi(version)
    repo, prs = read_drop_github_state(version, True)  # refuses on a tag, a GitHub release or a merged release PR
    if number is None:
        if repo["branch"] is None:
            if any(pr["state"] == "OPEN" for pr in prs):
                raise Stop(f"withdraw refused: a release PR of {branch} is open but the branch is absent")
            return None, None, prs, data
        number, head = observed_drop_pin(prs, repo["branch"], branch)
    else:
        head = data["release_pr_opened"]["head"]
        require_exact_drop_candidate(prs, repo["branch"], branch, (number, head), recorded=True)
    return number, head, prs, data


def withdraw_release(version: str, reason: str) -> int:
    """`sm release resume V --withdraw --reason R`: take back an unpublished, untagged release, also after its release PR
    opened and while its candidate runs, so that a later resume cuts again from main.

    Proven before any change, from typed replies: no tag, no GitHub release, PyPI answers 404, no merged release PR;
    the receipt is this unfinished release and records no step after the tag; the PR, the remote branch and the local
    branch of the release checkout are at the recorded candidate head (or already gone, on a retry); the checkout is
    clean. Then: the reason as a PR comment, the candidate's runs cancelled, the PR closed, the drop (the owned hold, the
    remote branch at its exact head, the receipt archived with the reason), the release's merge freeze of the default
    path, and the local branch at its exact head. Every step is checked first: the same command continues."""
    reason = (reason or "").strip()
    if not EXACT_VERSION.fullmatch(version or "") or len(reason) < 10:
        raise Stop("withdraw refused: it needs an exact version X.Y.Z and --reason with at least 10 characters")
    refuse_tag_on_main(version, "--withdraw")
    branch = f"release/v{version}"
    number, head, prs, data = withdraw_candidate(version)
    work = wire.release_dir()
    local = git_ref(work, "rev-parse", "--verify", "-q", f"refs/heads/{branch}") if Path(work).is_dir() else ""
    if head is not None and local not in ("", head):
        raise Stop(f"withdraw refused: the local {branch} ({local[:12]}) is not at the recorded candidate head {head[:12]}")
    if local and git_ref(work, "status", "--porcelain"):
        raise Stop("withdraw refused: the release checkout is dirty")
    sentinel = paths()[0]
    shared = "freeze_token" not in data  # the default path: the driver touched the shared sentinel and lifts it itself
    if number is not None and any(pr["number"] == number and pr["state"] == "OPEN" for pr in prs):
        comment = f"Withdrawn before publication ({branch} at {head}, no tag, nothing published): {reason}"
        if hzlib.gh("pr", "comment", str(number), "-R", CORE, "--body", comment)[0] != 0:
            raise Stop(f"withdraw refused: commenting the reason on release PR #{number} failed; nothing changed")
        cancelled = drop_active_runs(branch)
        for run_id in cancelled:
            hzlib.gh("run", "cancel", str(run_id), "-R", CORE)  # one that just completed refuses: the wait below judges
        if cancelled:
            wait(f"candidate runs of {branch} cancelled", lambda: not drop_active_runs(branch), WITHDRAW_SETTLE)
            hzlib.say(f"ok   cancelled {len(cancelled)} candidate run(s) of {branch}")
        if hzlib.gh("pr", "close", str(number), "-R", CORE)[0] != 0:
            raise Stop(f"withdraw: closing release PR #{number} failed after its reason comment; run the same command again")
    drop_candidate(version, f"withdraw: {reason}", number is not None)
    if shared:
        try:
            held = sentinel.lstat()
            if stat.S_ISREG(held.st_mode) and held.st_size == 0:
                sentinel.unlink()
                fsync_dir(sentinel.parent)
            else:
                hzlib.say("note: the merge freeze is not an empty file (an incident freeze); it stays")
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise Stop("withdraw: dropped, but the merge freeze cannot be removed; remove it with the queue's freeze command") from exc
    hzlib.say(f"WITHDRAWN {version}: " + (f"release PR #{number} closed and {branch} deleted at {head}" if number is not None
                                         else "it had no release PR or remote branch")
              + "; nothing was tagged or published. A fresh `sm release resume " + version + "` cuts again from main.")
    say_local_branch_removed(version, head)
    if hzlib.merge_frozen():
        hzlib.say("note: other merge holds remain (incident sentinel or another release's hold); they were not touched")
    return 0


def recut_candidate(version: str, reason: str, intro: str, timeout: float, snapshot_acceptance: bool, reviewed_queue: bool,
                    candidate_gate: bool) -> int:
    """`sm release drive V --recut --reason R`: drop an unpublished, untagged candidate whose first attempt failed and
    cut again from main's gated tip.

    Checked before any change: no tag, GitHub release or PyPI release; the receipt is this unfinished release and pins
    its PR and head; the PR is open at that head; the remote and the local branch of the canonical clone are at that
    head; the candidate's first attempt failed. Then: the reason as a PR comment, the PR closed, the drop (only the
    owned hold, the remote branch at its exact head, the receipt archived), the local branch deleted at its exact head,
    and a fresh cut (main gate, release PR) at the same version."""
    reason = (reason or "").strip()
    if not EXACT_VERSION.fullmatch(version or "") or len(reason) < 10:
        raise Stop("recut refused: it needs an exact version X.Y.Z and --reason with at least 10 characters")
    refuse_tag_on_main(version, "--recut")
    tag, branch = f"v{version}", f"release/v{version}"
    if RECEIPT_OVERRIDE is not None or tail_receipt(version).exists() or has_tag(CORE, tag):
        raise Stop(f"recut refused: {tag} is tagged or past its tag; a published candidate is never recut")
    if hzlib.ghj("api", f"repos/{CORE}/releases/tags/{tag}", default=None) is not None:
        raise Stop(f"recut refused: a GitHub release {tag} exists")
    if pypi_has("heinzel", version):
        raise Stop(f"recut refused: heinzel {version} is on PyPI")
    data = state()
    if data.get("version") != version or data.get("finished"):
        raise Stop(f"recut refused: the release receipt is for {data.get('version') or 'no release'}"
                   f"{' (finished)' if data.get('finished') else ''}, not the unfinished {version}")
    number = recorded_release_pr(data)
    if number is None:
        raise Stop("recut refused: the receipt pins no release PR and head (release_pr_opened)")
    head = data["release_pr_opened"]["head"]
    pr = hzlib.ghj("pr", "view", str(number), "-R", CORE, "--json", "number,state,headRefOid,headRefName,isCrossRepository,body", default=None)
    if (not isinstance(pr, dict) or pr.get("state") != "OPEN" or pr.get("headRefOid") != head or pr.get("headRefName") != branch
            or pr.get("isCrossRepository") is not False):
        raise Stop(f"recut refused: release PR #{number} is not open at the recorded candidate head {head[:12]}")
    work = wire.release_dir()
    remote = git_ref(work, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    local = git_ref(work, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    if remote != f"{head}\trefs/heads/{branch}" or local != head:
        raise Stop(f"recut refused: the remote ({remote.split()[0][:12] if remote else 'absent'}) and local "
                   f"({local[:12] or 'absent'}) {branch} must both be at the recorded candidate head {head[:12]}")
    if git_ref(work, "status", "--porcelain"):
        raise Stop("recut refused: the canonical release clone is dirty")
    run_id = candidate_first_attempt_failed(head)
    intro = intro.strip() or str(pr.get("body") or "").split("\n### ", 1)[0].strip()
    if not intro or intro.startswith("### "):
        raise Stop("recut refused: the old release PR has no intro to reuse; pass --intro")
    comment = f"Recut of {tag}: candidate run {run_id} failed on its first attempt at {head}. {reason}"
    if hzlib.gh("pr", "comment", str(number), "-R", CORE, "--body", comment)[0] != 0:
        raise Stop(f"recut refused: commenting the reason on release PR #{number} failed; nothing changed")
    if hzlib.gh("pr", "close", str(number), "-R", CORE)[0] != 0:
        raise Stop(f"recut: closing release PR #{number} failed after its reason comment; run the same command again")
    drop_candidate(version, f"recut: {reason}", True)
    on_branch = git_ref(work, "rev-parse", "--abbrev-ref", "HEAD") == branch
    if on_branch and git_run(work, "switch", "-q", "main").returncode:
        raise Stop(f"recut: dropped, but the canonical clone cannot leave {branch}; switch it to main, delete {branch}, "
                   f"then sm release drive {version} --intro ...")
    deleted = git_run(work, "update-ref", "-d", f"refs/heads/{branch}", head)
    if deleted.returncode:
        raise Stop(f"recut: dropped, but the local {branch} moved off {head[:12]}; it is preserved for review")
    hzlib.say(f"ok   recut {tag}: PR #{number} closed, remote and local {branch} deleted at {head[:12]}; cutting again from main")
    try:
        return release_core(version, intro, timeout, snapshot_acceptance, candidate_gate=candidate_gate, reviewed_queue=reviewed_queue)
    except Stop as stop:
        raise Stop(f"{stop} (the old candidate is dropped; continue with `sm release drive {version}` and the same --intro)") from None


def bind_unpinned_drop(version: str, data: dict, binding: str, hold_pin: tuple[int, tuple[int, int]] | None,
                       reviewed_identity: tuple[int, str] | None) -> tuple[int, str]:
    """Bind the legacy automatic-open receipt before the normal guarded drop can delete anything."""
    from . import exact_queue

    match = re.fullmatch(r"([1-9][0-9]{0,9}),([0-9a-f]{40}),([0-9a-f]{40}),([0-9a-f]{40}),([0-9a-f]{32})", binding)
    if match is None:
        raise Stop("drop refused: --bind-owned-candidate needs PR,HEAD,BASE,TREE,HOLD with full identities")
    number = int(match[1])
    head, base, tree, token = match.groups()[1:]
    if (set(data) != {"version", "merge_route", "freeze_token"} or data.get("merge_route") != exact_queue.MODE
            or data.get("freeze_token") != token or hold_pin is None or reviewed_identity is not None
            or pending_waiver(version) is not None):
        raise Stop("drop refused: binding needs the exact active, unpinned reviewed hold with no waiver")
    identity = drop_identity(version, (number, head))
    verify_unpinned_release_source(version, number, head, base, tree, identity.get("repository_id"))
    try:
        verify_pinned_hold(*hold_pin)
    except OSError as exc:
        raise Stop("drop refused: the release hold changed while verifying ownership") from exc
    if state() != data or not owned_hold_exists(version):
        raise Stop("drop refused: the release receipt or owned hold changed while verifying ownership")
    remember(release_pr_opened={"pr": number, "head": head, "at": now_iso()})
    hzlib.say(f"Pinned legacy release PR #{number} at {head}; if cleanup stops, retry without --bind-owned-candidate.")
    return number, head


def verify_unpinned_release_source(version: str, number: int, head: str, base: str, tree: str, repository: str | None) -> None:
    pull = hzlib.ghj("api", f"repos/{CORE}/pulls/{number}", default=None)
    commit = hzlib.ghj("api", f"repos/{CORE}/commits/{head}", default=None)
    tag = f"v{version}"
    try:
        if (not isinstance(repository, str) or not repository or type(pull["number"]) is not int or pull["number"] != number
                or pull["state"] != "open" or pull["merged"] is not False or pull["auto_merge"] is not None
                or pull["title"] != RELEASE_PR_TITLE.format(tag=tag)
                or any((pull[side]["ref"], pull[side]["sha"], pull[side]["repo"]["full_name"], pull[side]["repo"]["node_id"])
                       != (ref, sha, CORE, repository) for side, ref, sha in (("head", f"release/{tag}", head), ("base", "main", base)))
                or commit["sha"] != head or [parent["sha"] for parent in commit["parents"]] != [base]
                or commit["commit"]["tree"]["sha"] != tree):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise Stop("drop refused: central release PR, repository, base or candidate tree differs") from exc
    work = wire.release_dir()
    if verify_release_pr_scope(work, tag) != head:
        raise Stop("drop refused: the canonical release checkout does not contain the exact generated candidate")


def persist_drop(version: str, record: dict, recorded: dict | None, hold_pin: tuple[int, tuple[int, int]] | None) -> dict:
    if recorded is None:
        remember(drop=record)  # durable intent before the hold goes: a retry may then find the hold absent
    else:
        record = recorded
    if hold_pin is not None:
        if not owned_hold_exists(version):
            raise Stop("drop refused: the release hold disappeared while dropping")
        unlink_pinned_hold(*hold_pin)
    return record


def drop_adoption_identity(close_pr: bool, adopt_pr: int | None, adopt_head: str | None) -> tuple[int, str] | None:
    if adopt_pr is None and adopt_head is None:
        return None
    if not close_pr or adopt_pr is None or adopt_pr <= 0 or not adopt_head or not re.fullmatch(r"[0-9a-f]{40}", adopt_head):
        raise Stop("drop refused: adoption requires --close-pr, an exact PR number, and a full head SHA")
    return adopt_pr, adopt_head


def validate_drop_receipt(version: str, data: dict, expected: tuple[int, str] | None) -> dict | None:
    if data.get("version") != version and not (expected is not None and not data):
        raise Stop(f"drop refused: the release receipt is for {data.get('version') or 'no release'}, not {version}")
    if data.get("finished"):
        raise Stop(f"drop refused: release {version} is finished")
    recorded = data.get("drop")
    if recorded is not None and (not isinstance(recorded, dict) or recorded.get("version") != version
                                 or recorded.get("token") != data.get("freeze_token")):
        raise Stop("drop refused: the receipt holds a drop record of another identity; preserving it for review")
    adoption = data.get("drop_adoption")
    if adoption is not None and (adoption is not True or expected is None):
        raise Stop("drop refused: retry the recorded adoption with the same --adopt-pr and --adopt-head")
    return recorded


def reviewed_drop_mode(data: dict) -> bool:
    from . import exact_queue

    pretag = {key: value for key, value in data.items() if key not in ("drop", "drop_attempt", "release_pr_opened", "drop_adoption")}
    reviewed = pretag.get("merge_route") == exact_queue.MODE
    token = pretag.get("freeze_token")
    if reviewed:
        if not isinstance(token, str) or not exact_queue.TOKEN.fullmatch(token):
            raise Stop("drop refused: reviewed release receipt has no valid owned hold token")
        pretag.pop("merge_route")
    if not has_only_pretag_core_state(pretag):
        raise Stop("drop refused: the receipt records steps after the tag (PyPI, compose or acceptance)")
    return reviewed


def reviewed_drop_identity(version: str, data: dict, opened: int | None) -> tuple[int, str] | None:
    from . import exact_queue

    token = data["freeze_token"]
    reviewed_identity = None
    try:
        candidate = exact_queue.read_candidate(version, token)
    except exact_queue.ExactReleaseError as exc:
        raise Stop(str(exc)) from exc
    if opened is not None:
        reviewed_identity = opened, data["release_pr_opened"]["head"]
    if candidate:
        if reviewed_identity and reviewed_identity != (candidate.pr, candidate.head):
            raise Stop("drop refused: recorded PR and reviewed candidate identities disagree")
        reviewed_identity = candidate.pr, candidate.head
    return reviewed_identity


def validate_drop_adoption(version: str, data: dict, opened: int | None, expected: tuple[int, str] | None) -> None:
    if expected is None:
        return
    if hzlib.merge_frozen() or pending_waiver(version) is not None:
        raise Stop("drop refused: adoption requires no release hold, incident hold, or waiver")
    if data and (data.get("drop_adoption") is not True or (opened, (data.get("release_pr_opened") or {}).get("head")) != expected):
        raise Stop("drop refused: adoption would overwrite another release identity")


def close_drop_candidate(version: str, identity: dict, pinned: tuple[int, str] | None) -> tuple[dict, list[int], bool]:
    if pinned is None or not identity["branch"]:
        raise Stop("drop refused: remote cleanup needs the exact recorded release PR and branch head")
    repository = identity.get("repository_id")
    if not isinstance(repository, str) or not repository:
        raise Stop("drop refused: cannot prove the release branch's repository identity")
    number, sha = pinned
    remember(drop_attempt={"pr": number, "head": sha})  # pin retries before the remote mutation
    delete_drop_ref(repository, f"refs/heads/release/v{version}", sha)
    # GitHub owns PR state after deletion. A separate close would act on any replacement PR head.
    after = drop_identity(version, pinned, recorded=True)
    if unmet := drop_unmet(version, after):
        raise Stop(f"drop refused: {unmet} after --close-pr; nothing was dropped")
    return after, identity["open"], True


def delete_drop_ref(repository: str, ref: str, sha: str) -> None:
    code, output = hzlib.gh("api", "graphql", "-f", f"query={DELETE_DROP_REF}", "-f", f"repository={repository}",
                            "-f", f"ref={ref}", "-f", f"before={sha}")
    try:
        result = json.loads(output)
        if code or result.get("errors") or not isinstance(result["data"]["updateRefs"], dict):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise Stop("drop refused: GitHub did not confirm conditional deletion of the exact release branch; retry to reconcile") from exc


def prove_drop(version: str, data: dict, opened: int | None, expected: tuple[int, str] | None,
               reviewed: bool, reviewed_identity: tuple[int, str] | None, close_pr: bool) -> tuple[dict, str | None]:
    recorded_pin = (opened, data["release_pr_opened"]["head"]) if opened is not None else None
    pinned = drop_attempt_pin(data, expected or reviewed_identity or recorded_pin)
    discover = close_pr and not reviewed and pinned is None
    if pinned is not None:
        identity = drop_identity(version, pinned, recorded=bool(data))
    elif discover:
        identity = drop_identity(version, discover=True)
    else:
        identity = drop_identity(version)
    unmet = drop_unmet(version, identity)
    if reviewed and reviewed_identity is None and unmet:
        raise Stop("drop refused: the reviewed receipt cannot identify the release PR or branch")
    if data.get("drop") is not None and unmet:
        raise Stop(f"drop refused: {unmet} after the drop was recorded; preserving the receipt for review")
    if expected is not None and not data:
        opened, sha = expected
        remember(version=version, drop_adoption=True, release_pr_opened={"pr": opened, "head": sha, "at": now_iso()})
    if opened is not None and opened not in identity["open"] + identity["closed"]:
        raise Stop(f"drop refused: the receipt names release PR #{opened}, which GitHub does not show as an "
                   f"unmerged PR of release/v{version}; nothing was dropped")
    if unmet and not close_pr:
        raise Stop(f"drop refused: {unmet}; close the PR and delete the branch, or pass --close-pr")
    pinned = pinned or identity.get("pin")
    identity, closed_now, branch_deleted = close_drop_candidate(version, identity, pinned) if unmet else (identity, [], False)
    evidence = {"tag": False, "github_release": False, "pypi": 404, "merged_pr": False, "closed_prs": identity["closed"],
                "closed_by_drop": closed_now, "branch": False, "branch_deleted_by_drop": branch_deleted}
    if opened is not None:
        evidence["recorded_pr"] = opened
    return evidence, pinned[1] if pinned else None


def drop_attempt_pin(data: dict, expected: tuple[int, str] | None) -> tuple[int, str] | None:
    attempt = data.get("drop_attempt")
    if attempt is None:
        return expected
    if (not isinstance(attempt, dict) or set(attempt) != {"pr", "head"} or type(attempt["pr"]) is not int or attempt["pr"] <= 0
            or not isinstance(attempt["head"], str) or not re.fullmatch(r"[0-9a-f]{40}", attempt["head"])):
        raise Stop("drop refused: the recorded branch deletion attempt is malformed")
    pinned = attempt["pr"], attempt["head"]
    if expected is not None and pinned != expected:
        raise Stop("drop refused: the recorded branch deletion attempt belongs to a different candidate")
    return pinned


def report_dropped(version: str, stamp: str, record: dict, reviewed: bool, head: str | None) -> int:
    target = archive_dropped(version, stamp)
    hold = {"owned": "its owned hold was removed", "paused": "its owned hold was already removed by --pause",
            "none": "it owned no hold"}.get(record.get("hold"), "its owned hold is removed")
    resume = f"sm release resume {version}"
    if reviewed:
        resume += " --snapshot-acceptance --reviewed-queue"
    detail = remove_local_release_branch(version, head) if head else ""
    next_step = "Inspect the retained branch before cutting again." if "was kept" in detail else f"A fresh `{resume}` starts clean."
    hzlib.say(f"DROPPED {version}: {hold}; receipt archived at {target}. No workflow run was cancelled. "
              f"{next_step}")
    if detail:
        hzlib.say("  " + detail)
    if hzlib.merge_frozen():
        hzlib.say("note: other merge holds remain (incident sentinel or another release's hold); they were not touched")
    return 0


def release_snapshot_freeze() -> None:
    """Remove this release's hold; a verified tagged adoption may never have owned one."""
    data = state()
    if "freeze_token" not in data:
        version = data.get("version")
        if data.get("hold_events", []) != []:
            raise Stop("release hold history is invalid without an owned hold")
        if not isinstance(version, str) or EXACT_VERSION.fullmatch(version) is None or not has_tag(CORE, f"v{version}"):
            raise Stop("release hold identity is missing or invalid")
        hzlib.say("ok   tagged adoption has no release-owned hold; other holds remain untouched")
        return
    snapshot_hold_path().unlink(missing_ok=True)


def prepare_release(version: str) -> int:
    """Resume only the paused, owned pre-tag hold and exact PR readiness; perform no release step."""
    refuse_tag_on_main(version, "--prepare-only")
    data = state()
    if (not EXACT_VERSION.fullmatch(version) or data.get("version") != version
            or data.get("finished") or not has_only_pretag_core_state(data)):
        raise Stop("prepare-only requires the exact unfinished pre-publication receipt version")
    events = hold_events(data)
    request = next((event for event in reversed(events) if event["action"] == "pause-request"), None)
    if (request is None or request.get("was_ready") is not True or type(request.get("pr")) is not int
            or request["pr"] <= 0 or not isinstance(request.get("head"), str)
            or not re.fullmatch(r"[a-f0-9]{40}", request["head"])):
        raise Stop("prepare-only requires a recorded pause of the previously ready exact release PR")
    # The existing resume operation reacquires the same owned hold before its first remote read.
    resume_paused_hold()
    if not owned_hold_exists(version):
        raise Stop("prepare-only requires the release-owned hold to remain present")
    identity = pretag_identity(version)
    if not same_pause_pr(identity, request) or identity["draft"]:
        raise Stop("prepare-only release PR identity or readiness changed; hold retained")
    events = hold_events(state())
    audit = {"action": "resume", "mode": "prepare-only", "version": version, "token": data["freeze_token"],
             "at": now_iso(), "pr": identity["pr"], "head": identity["head"]}
    if not events or any(events[-1].get(key) != audit[key] for key in audit if key != "at"):
        remember(hold_events=events + [audit])
    hzlib.say(f"PREPARED {version}; owned hold retained, PR #{identity['pr']} ready at {identity['head'][:8]}. "
              "No main check, merge, dispatch or publication performed.")
    return 0


def lift_unpushed_rc_freeze(tag: str, lift: Callable[[], bool]) -> None:
    """A release candidate that stops after taking its freeze lifts it again, unless a release branch, PR or tag of
    `tag` is on GitHub (or that cannot be ruled out): then the freeze stays, as the candidate's base must not move.
    `lift` removes only what this run took (its own sentinel or its owned hold) and returns whether it removed a hold;
    another hold stays, and the note then says so."""
    branch = git_run(wire.release_dir(), "ls-remote", "--heads", "origin", f"refs/heads/release/{tag}")
    try:
        # A PR list gh cannot read rules nothing out: strict call, not release_pr's lenient `default=[]` read.
        code, _ = hzlib.gh("pr", "list", "-R", CORE, "--head", f"release/{tag}", "--state", "all", "--json", "number")
        pushed = (branch.returncode != 0 or bool(branch.stdout.strip()) or has_tag(CORE, tag) or code != 0
                  or bool(release_pr(tag)))
    except Stop:
        pushed = True
    if pushed:
        hzlib.say(f"note: merge freeze kept: release/{tag}, its PR or its tag is on GitHub (or cannot be ruled out), "
                  "so the candidate's base must not move; resume or drop the candidate")
        return
    try:
        lifted = lift()
    except Stop as error:
        hzlib.say(f"note: the release candidate stopped before anything was pushed, but its freeze could not be lifted: {error}")
        return
    if not lifted:
        hzlib.say(f"note: merge freeze was not taken by this run and stays ({tag} stopped before any release branch or "
                  "tag was pushed): another hold owns it")
        return
    hzlib.say(f"note: merge freeze lifted: {tag} stopped before any release branch or tag was pushed; main is open again")


def freeze_to_release_pr(version: str, tag: str, bump: str, intro: str, timeout: float, owned_hold: bool, freeze: Path,
                         reviewed_queue: bool, candidate_gate: bool, rc_lift: list[Callable[[], bool]]) -> None:
    """From the merge freeze to the open release PR. A release candidate's `take` puts its `lift` into `rc_lift`, so
    that the caller can lift that freeze when the drive stops before anything is pushed."""
    from . import exact_queue

    # The freeze covers only cut -> tag (research/pipelined-release-train-2026-11-07.md): a resume past the tag never
    # freezes main again, because PyPI, compose and acceptance are pinned to the tag, not to main.
    if has_tag(CORE, tag):
        hzlib.say("ok   freeze (not needed: tag exists, main stays open)")
    elif (versions.is_rc(version) and not reviewed_queue and not candidate_gate
          and not (owned_hold and state().get("freeze_token") and owned_hold_exists(version))):
        # Bead zpp4m, release candidates only: main stays open while its tip's lanes run (rc3 waited 12 min frozen).
        first_cut = not freeze.exists() and not state().get("freeze_token")
        if first_cut:
            require_fresh_prices()  # stop at once on an expired table; take() checks again after a long wait
        took: list[bool] = []

        hint = first_cut

        def take() -> None:
            nonlocal hint
            if first_cut:
                require_fresh_prices()
            if hint:
                hint = False  # a moving tip must not hold back the queue on every retry
                wire.hint_release()
            if owned_hold:
                acquire_snapshot_freeze(version)
            else:
                try:
                    freeze.open("x").close()  # exclusive: a sentinel another agent created is never taken as ours
                    took.append(True)
                except FileExistsError:
                    pass
            if not rc_lift:
                rc_lift.append(lift)
            disarm_core_auto_merge()

        def lift() -> bool:
            """Remove what this run took; True only when a hold was really removed."""
            if owned_hold:
                had = snapshot_hold_path().exists()
                release_snapshot_freeze()
                return had
            if took:
                freeze.unlink(missing_ok=True)  # only the sentinel this cut created; another hold stays
                took.clear()
                return True
            return False

        freeze_on_green_tip(take, lift, timeout)
        hzlib.say("ok   freeze (release-owned)" if owned_hold else "ok   freeze")
    else:
        if not freeze.exists() and not state().get("freeze_token"):
            require_fresh_prices()  # a first cut: an expired table stops it with main still open
        if owned_hold:
            acquire_snapshot_freeze(version)
            hzlib.say("ok   freeze (release-owned)")
        else:
            step("freeze", freeze.exists, lambda: freeze.touch(), 60)
        disarm_core_auto_merge()  # 8i4oi: before the gate reads main, no Core PR can still merge by itself
    if reviewed_queue:
        # A previously verified merge resumes at the hosted tag check.
        try:
            candidate = exact_queue.read_candidate(version, str(state().get("freeze_token") or ""))
            merged = candidate and (existing := release_pr(tag)) and existing["state"] == "MERGED"
            ready = merged or exact_queue.base_ready(candidate.base if candidate else None)
        except exact_queue.ExactReleaseError as error:
            raise Stop(str(error)) from error
        if not ready:
            raise Stop("both original main CI lanes must pass on the current base before the release PR")
    elif candidate_gate:
        step("main gate (train path)", lambda: has_tag(CORE, tag) or main_candidate_gate(version), None, timeout)
    else:
        step("main tip green", lambda: has_tag(CORE, tag) or main_tip_green(), None, timeout)
    # Open first so the candidate CI runs while the previous release's tail is judged; the merge publishes.
    step("release PR open", lambda: has_tag(CORE, tag) or bool(release_pr(tag)), lambda: open_release_pr(tag, bump, intro), timeout)


def release_core(
    request: str, intro: str, timeout: float, snapshot_acceptance: bool = False, harness_ref: str | None = None,
    replace_run: int | None = None, composite_run: int | None = None, candidate_gate: bool = False,
    wait_previous: float | None = None, refresh: bool = False, replace_reason: str | None = None,
    reviewed_queue: bool = False,
) -> int:
    from . import exact_queue

    prior = state()
    if prior.get("merge_route") == exact_queue.MODE and request in (prior.get("version"), "patch"):
        reviewed_queue = True  # a restart can never fall back to the legacy direct merge
        snapshot_acceptance = True
    flow = pick_flow(request, composite_run)
    if reviewed_queue and (flow != release_flow.RELEASE_PR or not snapshot_acceptance or composite_run or candidate_gate or refresh):
        raise Stop("reviewed queue needs the owned release-PR freeze and original first-attempt evidence")
    if flow == release_flow.TAG_ON_MAIN:
        return release_core_on_main(request, intro, timeout, snapshot_acceptance, harness_ref, replace_run,
                                    candidate_gate, wait_previous, refresh, replace_reason)
    if refresh:
        raise Stop("--refresh is only for a tag-on-green-main release (flag HZ_RELEASE_TAG_ON_MAIN at its start)")
    freeze, _ = paths()
    previous = state()
    events = hold_events(previous)
    if (events and events[-1]["action"] in ("pause-request", "pause")
            and request not in ("patch", previous.get("version"))):
        raise Stop("resume requires the paused receipt version or patch")
    resume_paused_hold()
    version, bump = next_version(request)
    rejection_guard(version)
    if RECEIPT_OVERRIDE is None and state().get("finished") and state().get("version") != version:
        migrate_legacy_receipt()  # never overwrite a finished legacy receipt: it is N's verdict for N+1's wait
    guard_tails(version)
    tag = f"v{version}"
    previous = state()
    if previous.get("version") and previous["version"] != version and not previous.get("finished"):
        raise Stop(f"release {previous['version']} is unfinished; finish it before starting {version}")
    if (previous.get("version") == version and previous.get("acceptance_identity")
            and previous.get("acceptance_snapshot_mode", True) != snapshot_acceptance):
        raise Stop("acceptance resume must preserve the original snapshot hold mode")
    if previous.get("version") == version and previous.get("snapshot") and previous.get("acceptance_snapshot_mode", True) and not snapshot_acceptance:
        raise Stop("this release uses a snapshot; resume with --snapshot-acceptance")
    if previous.get("version") != version:
        write_state({"version": version})
    if reviewed_queue:
        if pending_waiver(version):
            raise Stop("reviewed release queue refuses a candidate waiver")
        if state().get("merge_route") not in (None, exact_queue.MODE):
            raise Stop("this release receipt has an unrecognized merge route")
        if not state().get("merge_route"):
            if has_tag(CORE, tag) or ((existing := release_pr(tag)) and existing["state"] == "MERGED"):
                raise Stop("existing release tag or merge has no reviewed queue authorization")
            remember(merge_route=exact_queue.MODE)
    hzlib.say(f"release {tag}")
    # Every check of the cut that needs no frozen main runs here, with main open (RC17 on 20 Dec: the notes audit
    # stopped after release.sh with main frozen for over an hour).
    precut_release_pr(tag, bump, intro)
    # An unsupported tagged workflow can resume on the default path. Keep its existing owned hold until default
    # acceptance finishes; do not switch to or remove a shared incident sentinel while that hold is active.
    owned_hold = snapshot_acceptance or bool(state().get("freeze_token"))
    rc_lift: list[Callable[[], bool]] = []  # set once a release candidate's freeze is taken by this run
    try:
        freeze_to_release_pr(version, tag, bump, intro, timeout, owned_hold, freeze, reviewed_queue, candidate_gate,
                             rc_lift)
    except Stop:
        if rc_lift:
            lift_unpushed_rc_freeze(tag, rc_lift[0])
        raise
    announce, check_previous = previous_gate(version)
    step("previous release accepted", lambda: has_tag(CORE, tag) or previous_ok(version), announce,
         timeout if wait_previous is None else wait_previous, check_previous)
    if reviewed_queue:
        exact_queue_release(version, tag, timeout)
    else:
        # The candidate runs no macOS E2E; Core's publish admission needs main's green lanes on its base (base_lanes).
        step("base lanes green", lambda: has_tag(CORE, tag) or base_lanes_green(tag), None, timeout)
        step("release PR merged", lambda: has_tag(CORE, tag) or bool((p := release_pr(tag)) and p["state"] == "MERGED"), lambda: merge_release_pr(tag, composite_run) if composite_run else merge_release_pr(tag), timeout)
        step("tag", lambda: has_tag(CORE, tag), None, timeout, tag_watch(tag))
    at_tagged(version)
    lift_freeze_at_tag(owned_hold, freeze)  # at_tagged: both branches have the tag (the exact queue proved it is the reviewed merge)
    # The tag exists before its release does; pypi.yml reads the published release, so dispatching on the tag alone races.
    step("release published", lambda: release_published(tag), None, timeout, publish_watch(tag))
    require_rc_prerelease(version)
    at_published(version)
    if hosted_tail_owns(tag):
        def release_hold() -> None:
            if owned_hold:
                release_snapshot_freeze()
            elif RECEIPT_OVERRIDE is None:
                freeze.unlink(missing_ok=True)
        return follow_hosted_tail(version, tag, timeout, release_hold, replace_run)
    compose_beside_pypi(version, tag, timeout)
    pypi_step("heinzel", version, tag, timeout)
    compose_step(version, timeout)
    snapshot = pinned_snapshot(version) if snapshot_acceptance else None
    run_id = acceptance_step(version, timeout, snapshot, harness_ref, replace_run, replace_reason)
    # Past the handoff the shared sentinel may belong to the next candidate (N+1): the tail never touches it.
    if owned_hold:
        release_snapshot_freeze()
    elif RECEIPT_OVERRIDE is None:
        freeze.unlink(missing_ok=True)
    hzlib.say("ok   release hold removed; other merge holds remain" if hzlib.merge_frozen() else "ok   unfreeze")
    good, lines = verdict(run_id)
    publish_acceptance(version, run_id, good)  # before `finished`, so a failed upload is retried on resume
    if good:
        promote_release(version)
    remember(finished=True, acceptance_run=run_id, accepted=good, **({} if good else {"verdict": lines}))  # the hold names the cause
    hzlib.say(f"{'ACCEPTED' if good else 'NOT ACCEPTED'} {version} (run {run_id})")
    for line in lines:
        hzlib.say("  " + line)
    return 0 if good else 1

def exact_queue_release(version: str, tag: str, timeout: float) -> None:
    """Publish only after the active queue has merged the exact independently reviewed source."""
    import importlib

    from steuermaschine.engine import Refuse
    from steuermaschine.native import NativeCommand, call

    from . import exact_queue

    pr = release_pr(tag)
    if not pr:
        raise Stop(f"no release PR for {tag}")
    try:
        if pr["state"] == "OPEN":
            candidate = exact_queue.prepare(version, str(state().get("freeze_token", "")), pr["number"])
            try:
                exact_queue.approve_required(candidate)
            except Refuse as error:
                raise Stop(f"release PR #{candidate.pr} head {candidate.head} base {candidate.base} tree {candidate.tree}, "
                           f"first-attempt CI run {candidate.run}. {error} Review with: {candidate.review_command()}") from error
            # Keep the queue commands as their own review units, as daemon queue does for main-proof.
            registry = importlib.import_module("steuermaschine_heinzel.native")
            commands = {cmd.path: cmd for cmd in registry.commands() if isinstance(cmd, NativeCommand)}
            rows = call(commands["queue list"], active=True).entries
            if not any(row.repo == CORE and row.pr == str(candidate.pr) and row.status == "queued"
                       and row.reviewed_head == candidate.head for row in rows):
                result = call(commands["queue add"], pr=[str(candidate.pr)], reviewed=f"exact candidate verdict {candidate.digest}",
                              reviewed_head=candidate.head)
                if result.exit:
                    raise Stop(f"the active queue refused release PR #{candidate.pr}: {' '.join(result.errors or result.lines)}")
            step("release PR merged", lambda: bool((p := release_pr(tag)) and p["state"] == "MERGED"), None, timeout)
        else:
            candidate = exact_queue.read_candidate(version, str(state().get("freeze_token") or ""))
            if not candidate or candidate.pr != pr["number"]:
                raise Stop("merged release PR has no exact candidate authorization")
        exact_queue.approve_required(candidate)
        merged = exact_queue.merged_commit(candidate)

        def hosted_tag_ready() -> bool:
            if not has_tag(CORE, tag):
                return False
            if tag_commit(tag) != merged:
                raise Stop(f"{tag} exists but does not point at the reviewed merge {merged}; preserve it for review")
            return True

        step("tag", hosted_tag_ready, None, timeout, tag_watch(tag, candidate.pr))
    except (exact_queue.ExactReleaseError, release_candidate_policy.release_candidate.CandidateError, Refuse) as error:
        raise Stop(str(error)) from error


# ---------------------------------------------------------------- tag-on-green-main (core ADR 0144, flag)

BUMP_RUN_LISTING = "actions/workflows/{workflow}/runs?head_sha={sha}&event=push&per_page=100"  # workflow: Core's policy


def pick_flow(request: str, composite_run: int | None) -> str:
    """The flow is pinned per version at its first start (release_flow); a version already in a receipt, past its tag
    or resumed with candidate composite evidence stays on the release-PR flow."""
    data = state()
    try:
        # The pin wins over everything (review 2026-11-08 CHANGE 2): read it before the hold/pause shortcut.
        early = request if request != "patch" else data.get("version")
        pinned = release_flow.flow_of(early) if isinstance(early, str) and EXACT_VERSION.fullmatch(early) else None
    except release_flow.FlowError as exc:
        raise Stop(str(exc)) from exc
    if pinned:
        return pinned
    if data.get("freeze_token") or data.get("hold_events"):
        return release_flow.RELEASE_PR  # an owned hold or a pause exists only in the release-PR flow; no network first
    version = next_version(request)[0] if request == "patch" else request
    if not EXACT_VERSION.fullmatch(version or ""):
        raise Stop("an exact version X.Y.Z is required")
    try:
        pinned = release_flow.flow_of(version)
        if pinned:
            return pinned
        started = (data.get("version") == version or RECEIPT_OVERRIDE is not None or composite_run is not None
                   or has_tag(CORE, f"v{version}"))
        return release_flow.choose(version, started)
    except release_flow.FlowError as exc:
        raise Stop(str(exc)) from exc


def flow_data(version: str) -> dict:
    try:
        data = release_flow.read(version)
    except release_flow.FlowError as exc:
        raise Stop(str(exc)) from exc
    if not data or data["flow"] != release_flow.TAG_ON_MAIN:
        raise Stop(f"release {version} is not a tag-on-green-main release")
    return data


def save_bump(version: str, bump: dict) -> None:
    data = flow_data(version)
    bumps = list(data.get("bumps") or [])
    if bumps and bumps[-1].get("branch") == bump.get("branch"):
        bumps[-1] = bump
    else:
        bumps.append(bump)
    release_flow.update(version, bumps=bumps)


def bump_prs(tag: str) -> list[dict]:
    """bump/vX and its refresh branches bump/vX-refresh-<sha>; nothing else."""
    rows = hzlib.ghj("pr", "list", "-R", CORE, "--state", "all", "-L", "50", "--search", f"head:bump/{tag}",
                     "--json", "number,state,headRefName,title,mergeCommit", default=None)
    if not isinstance(rows, list):
        raise Stop("cannot list bump PRs")
    pattern = re.compile(rf"bump/{re.escape(tag)}(-refresh-[0-9a-f]{{12}})?")
    return [r for r in rows if isinstance(r, dict) and pattern.fullmatch(str(r.get("headRefName", "")))]


def bump_pr(tag: str, branch: str) -> dict | None:
    return next((r for r in bump_prs(tag) if r["headRefName"] == branch), None)


def refused_stop(version: str, bump: dict) -> Stop:
    return Stop(f"candidate of bump commit {str(bump.get('sha'))[:9]} refused: {bump.get('why')}; "
                f"fix forward on main, then sm release resume {version} --refresh")


def open_bump_pr(version: str, bump_kind: str, intro: str, refresh: bool) -> None:
    tag = f"v{version}"
    data = flow_data(version)
    current = release_flow.current_bump(data)
    if current and current.get("verdict") != "refused":
        return
    if current and not refresh:
        raise refused_stop(version, current)
    if refresh and not current:
        raise Stop(f"--refresh needs a refused candidate of {version} first")
    known = {b.get("branch") for b in data.get("bumps") or []}
    pending = [r for r in bump_prs(tag) if r["headRefName"] not in known and r.get("state") != "CLOSED"]
    if (refresh and pending and pending[0]["headRefName"].startswith(f"bump/{tag}-refresh-")) or (not refresh and pending):
        save_bump(version, {"branch": pending[0]["headRefName"], "pr": pending[0]["number"]})  # resume after release.sh
        return
    raise Stop("tag-on-green-main bump PR creation is blocked until its --open-pr push is release-scoped")


def checkout_branch(work: str) -> str:
    """release.sh leaves the release checkout on the branch it pushed."""
    return wire.run(["git", "-C", work, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True,
                          check=False).stdout.strip()


def bump_runs(sha: str) -> list[dict] | None:
    listing = hzlib.ghj("api", f"repos/{CORE}/" + BUMP_RUN_LISTING.format(workflow=core_facts.ci_file(), sha=sha), default=None)
    rows = listing.get("workflow_runs") if isinstance(listing, dict) else None
    return rows if isinstance(rows, list) else None


def dispatch_tag_workflow(sha: str) -> bool:
    return hzlib.gh("workflow", "run", "release-tag.yml", "-R", CORE, "--ref", "main", "-f", f"sha={sha}")[0] == 0


def ship(pr: int) -> tuple[int, str]:
    """hz-ship: diff-guard, then the queue merges it like any lean PR (it respects incident holds)."""
    done = wire.run(wire.ship(pr), capture_output=True,  # moved: `sm head ship PR`, no script is started
                          text=True, check=False)
    return done.returncode, (done.stdout + done.stderr).strip()


def bump_merged(version: str) -> bool:
    current = release_flow.current_bump(flow_data(version)) or {}
    if current.get("sha"):
        return True
    found = bump_pr(f"v{version}", current.get("branch", ""))
    if not found:
        raise Stop(f"bump PR {current.get('branch')} disappeared")
    if found.get("state") == "CLOSED":
        raise Stop(f"bump PR #{found['number']} was closed unmerged: reopen it or clear the release")
    sha = (found.get("mergeCommit") or {}).get("oid", "")
    if found.get("state") != "MERGED" or not release_candidate_policy.release_candidate.SHA.fullmatch(sha or ""):
        return False
    save_bump(version, current | {"sha": sha})
    hzlib.say(f"     bump commit {sha[:9]} on main (#{found['number']})")
    return True


def queue_bump(version: str) -> None:
    current = release_flow.current_bump(flow_data(version)) or {}
    if current.get("queued"):
        return
    code, out = ship(current["pr"])
    if code != 0:
        raise Stop(f"sm head ship {current['pr']} did not queue the bump PR (exit {code}): {out.splitlines()[-1] if out else '?'}")
    save_bump(version, current | {"queued": True})


def candidate_verified(version: str) -> bool:
    """Wait until the bump commit's main push run is complete, then judge it once with the reviewed policy."""
    current = release_flow.current_bump(flow_data(version)) or {}
    if current.get("verdict") == "ok":
        return True
    if current.get("verdict") == "refused":
        raise refused_stop(version, current)
    sha = current.get("sha", "")
    rows = bump_runs(sha)
    if not rows or any(r.get("status") != "completed" for r in rows):
        return False  # not created yet, queued or running: the main run of the bump commit is the candidate
    try:
        evidence = release_candidate_policy.verify_commit(sha, pending_waiver(version))
    except Exception as exc:  # Fail-closed boundary: malformed or red evidence never tags.
        why = str(exc) if isinstance(exc, release_candidate_policy.release_candidate.CandidateError) else f"invalid evidence ({type(exc).__name__})"
        save_bump(version, current | {"verdict": "refused", "why": why})
        raise refused_stop(version, current | {"why": why}) from exc
    remember(candidate_ci=evidence)
    save_bump(version, current | {"verdict": "ok", "run": evidence.get("run_id")})
    if evidence.get("owner_waiver"):
        w = evidence["owner_waiver"]
        hzlib.say(f"owner waiver applied: {w['job']}=KNOWN({w['bead']}), attempt-2 rerun green (run {w['run_id']})")
    hzlib.say(f"     candidate run {evidence.get('run_id')} of {sha[:9]}: first attempt, {evidence.get('job_count')} jobs green")
    return True


def tag_commit(tag: str) -> str:
    code, out = hzlib.gh("api", f"repos/{CORE}/commits/{tag}", "--jq", ".sha")
    return out.strip() if code == 0 else ""


def tagged_at_bump(version: str) -> bool:
    tag = f"v{version}"
    if not has_tag(CORE, tag):
        return False
    current = release_flow.current_bump(flow_data(version)) or {}
    if current.get("verdict") != "ok" or not current.get("sha"):
        raise Stop(f"{tag} exists without a verified bump commit of this release; preserve it for review")
    if tag_commit(tag) != current["sha"]:
        raise Stop(f"{tag} exists but does not point at the verified bump commit {current['sha'][:9]}; preserve it for review")
    return True


def dispatch_tag(version: str) -> None:
    data = flow_data(version)
    current = release_flow.current_bump(data) or {}
    if current.get("verdict") != "ok" or not current.get("sha"):
        raise Stop("the tag needs a verified candidate")  # never reached: the step order guarantees it
    if data.get("tag_dispatched_at") and data.get("tag_sha") == current["sha"]:
        return
    stamp = now_iso(-5)
    if not dispatch_tag_workflow(current["sha"]):
        raise Stop("dispatching release-tag.yml failed")
    release_flow.update(version, tag_dispatched_at=stamp, tag_sha=current["sha"])


def tag_check(version: str) -> None:
    since = flow_data(version).get("tag_dispatched_at")
    if not since:
        return
    for run in runs(CORE, "release-tag.yml", event="workflow_dispatch"):
        if run["createdAt"] >= since and run["status"] == "completed" and run["conclusion"] != "success" \
                and not has_tag(CORE, f"v{version}"):
            raise Stop(f"release-tag run {run['databaseId']} ended {run['conclusion']}: sm ci watch {run['databaseId']}")


def release_core_on_main(request: str, intro: str, timeout: float, snapshot_acceptance: bool, harness_ref: str | None,
                         replace_run: int | None, candidate_gate: bool, wait_previous: float | None,
                         refresh: bool, replace_reason: str | None = None) -> int:
    version, bump_kind = next_version(request)
    rejection_guard(version)
    if RECEIPT_OVERRIDE is None and state().get("finished") and state().get("version") != version:
        migrate_legacy_receipt()
    guard_tails(version)
    tag = f"v{version}"
    previous = state()
    if previous.get("version") and previous["version"] != version and not previous.get("finished"):
        raise Stop(f"release {previous['version']} is unfinished; finish it before starting {version}")
    if previous.get("version") == version and previous.get("snapshot") and previous.get("acceptance_snapshot_mode", True) and not snapshot_acceptance:
        raise Stop("this release uses a snapshot; resume with --snapshot-acceptance")
    if previous.get("version") != version:
        write_state({"version": version})
    hzlib.say(f"release {tag} (tag-on-green-main)")
    hzlib.say("ok   no freeze (tag-on-green-main: main stays open)")
    tagged = lambda: tagged_at_bump(version)  # noqa: E731
    if candidate_gate:
        step("main gate (train path)", lambda: tagged() or main_candidate_gate(version), None, timeout)
    else:
        step("main tip green", lambda: tagged() or main_tip_green(), None, timeout)
    step("bump PR open", lambda: tagged() or ((b := release_flow.current_bump(flow_data(version))) is not None
                                             and b.get("verdict") != "refused"),
         lambda: open_bump_pr(version, bump_kind, intro, refresh), timeout)
    step("bump PR merged", lambda: tagged() or bump_merged(version), lambda: queue_bump(version), timeout)
    step("candidate verified", lambda: tagged() or candidate_verified(version), None, timeout)
    # Before the tag (review 2026-11-08 CHANGE 1): publish.yml holds the tag as a pre-release, promoted after ACCEPTED
    # (core ADR 0114); N+1 is tagged only after N is ACCEPTED or absorbed. Main is never held by it.
    announce, check_previous = previous_gate(version)
    step("previous release accepted", lambda: tagged() or previous_ok(version), announce,
         timeout if wait_previous is None else wait_previous, check_previous)
    step("tag", tagged, lambda: dispatch_tag(version), timeout, lambda: tag_check(version))
    at_tagged(version)
    hand_off_tail()
    step("release published", lambda: release_published(tag), None, timeout, lambda: approve_signing(tag))
    require_rc_prerelease(version)
    at_published(version)
    if hosted_tail_owns(tag):
        return follow_hosted_tail(version, tag, timeout, replace_run=replace_run)
    compose_beside_pypi(version, tag, timeout)
    pypi_step("heinzel", version, tag, timeout)
    compose_step(version, timeout)
    snapshot = pinned_snapshot(version) if snapshot_acceptance else None
    run_id = acceptance_step(version, timeout, snapshot, harness_ref, replace_run, replace_reason)
    good, lines = verdict(run_id)
    publish_acceptance(version, run_id, good)
    if good:
        promote_release(version)
    remember(finished=True, acceptance_run=run_id, accepted=good, **({} if good else {"verdict": lines}))  # the hold names the cause
    hzlib.say(f"{'ACCEPTED' if good else 'NOT ACCEPTED'} {version} (run {run_id})")
    for line in lines:
        hzlib.say("  " + line)
    return 0 if good else 1



ACCEPTANCE_ASSET = "acceptance.json"
"""The public verdict marker on the GitHub release; core auto-update installs only a release whose marker says accepted."""


def newest_final_tag() -> str | None:
    """The newest published FINAL vX.Y.Z (held pre-releases, drafts, Dev builds, app-v excluded); Stop when unreadable."""
    code, out = hzlib.gh("release", "list", "-R", CORE, "--exclude-drafts", "--exclude-pre-releases", "-L", "30", "--json", "tagName", "--jq", ".[].tagName")
    if code != 0:
        raise Stop("promote: cannot read the published final releases")
    tags = [t for t in out.split() if t.startswith("v") and FINAL_VERSION.fullmatch(t[1:])]
    return max(tags, key=lambda t: vkey(t[1:])) if tags else None


def cut_from(tag: str) -> str:
    """Where TAG was cut (`stage.origin`), or why that cannot be read."""
    def read(path: str) -> Any:
        code, out = hzlib.gh("api", f"repos/{CORE}/{path}")
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if code == 0 and data is not None:
            return data
        if isinstance(data, dict) and str(data.get("status")) == "404":
            return None
        raise release_stage.Unread(f"{path} cannot be read (gh exit {code})")

    try:
        return release_stage.origin(read, tag) or "no such tag"
    except release_stage.Unclear as error:
        return str(error)


def promote_release(version: str) -> None:
    """Make an ACCEPTED vX.Y.Z final and latest (core ADR 0114: Publish holds it as a pre-release); idempotent.

    Called only after this version's own ACCEPTED verdict. Promotes exactly the bytes acceptance pinned, never an
    absorbed release (it stays a pre-release; the absorbing release is promoted on its own verdict) and never
    behind a newer final release, so `latest` cannot move backwards."""
    tag = f"v{version}"
    if not EXACT_VERSION.fullmatch(version or ""):
        raise Stop(f"promote: {version!r} is no exact version")
    data = state()
    if data.get("version") != version:
        raise Stop(f"promote: the release receipt is not {version}'s")
    if data.get("absorbed_by"):
        raise Stop(f"promote: {version} is absorbed by {data['absorbed_by']}; it stays held")
    hold = lambda: hzlib.ghj("api", f"repos/{CORE}/releases/tags/{tag}", default=None)  # noqa: E731
    before = hold()
    if not isinstance(before, dict) or before.get("tag_name") != tag or before.get("draft") is not False:
        raise Stop(f"promote: {tag} is no published release; the stable channel keeps it held")
    if versions.is_rc(version):  # a release candidate is never final and never Latest: Beta and Dev take it, Stable never
        if before.get("prerelease") is not True:
            raise Stop(f"promote: {tag} is a release candidate but not a pre-release; the stable channel may offer it: "
                       f"make it a pre-release (gh release edit {tag} --prerelease --latest=false -R {CORE}), then rerun sm release resume {version}")
        hzlib.say(f"ok   promote {tag}: release candidate; it stays a pre-release, never Latest")
        return
    if before.get("prerelease") is False:
        # Core's Publish creates a final release that is not Latest (the updater offers releases/latest): the
        # accepted release becomes Latest here, never behind a newer one.
        def latest_tag() -> str:
            got, out = hzlib.gh("api", f"repos/{CORE}/releases/latest", "--jq", ".tag_name")
            return out.strip() if got == 0 else ""

        latest = latest_tag()
        if latest == tag:
            hzlib.say(f"ok   promote {tag}: already final and Latest")
            return
        if latest.startswith("v") and FINAL_VERSION.fullmatch(latest[1:]) and vkey(latest[1:]) > vkey(version):
            hzlib.say(f"ok   promote {tag}: final; {latest} is newer and stays Latest")
            return
        code, _ = hzlib.gh("release", "edit", tag, "--latest", "-R", CORE)
        if code != 0 or latest_tag() != tag:
            raise Stop(f"promote: {tag} is final but not Latest (gh exit {code}); rerun sm release resume {version} to retry")
        remember(promoted_at=now_iso())
        hzlib.say(f"ok   promote {tag}: final and Latest; the stable channel offers it now")
        return
    pinned = (data.get("acceptance_identity") or {}).get("snapshot") or data.get("snapshot")
    if not isinstance(pinned, dict) or pinned.get("tag") != tag or pinned.get("version") != version:
        raise Stop(f"promote: {tag} has no pinned acceptance snapshot")
    try:
        wheel = release_snapshot.core_wheel_digest(before, version)
    except release_snapshot.InvalidSnapshot as exc:
        raise Stop(f"promote: {tag}: {exc}") from exc
    if wheel != pinned.get("wheel_sha256"):
        raise Stop(f"promote: {tag} wheel differs from the accepted snapshot")
    newest = newest_final_tag()
    if newest is not None and vkey(newest[1:]) >= vkey(version):
        raise Stop(f"promote: {newest} is already final; {tag} stays held so latest never moves backwards")
    if (cut := cut_from(tag)) != release_stage.MAIN:  # its files are signed as a candidate's: only Core's promotion makes it Stable
        raise Stop(f"promote: {tag} was not cut on main ({cut}): it stays a pre-release, and only Core's promote.yml may make it Stable")
    hzlib.say(f"run  promote {tag}: gh release edit --prerelease=false --latest")
    code, _ = hzlib.gh("release", "edit", tag, "--prerelease=false", "--latest", "-R", CORE)
    after = hold()
    if (code != 0 or not isinstance(after, dict) or after.get("tag_name") != tag or after.get("draft") is not False
            or after.get("prerelease") is not False):
        raise Stop(f"promote: {tag} is still a pre-release (gh exit {code}); rerun sm release resume {version} to retry")
    remember(promoted_at=now_iso())
    hzlib.say(f"ok   promote {tag}: final and latest; the stable channel offers it now")


def publish_acceptance(version: str, run_id: int, good: bool) -> None:
    """Upload the verdict as release asset `acceptance.json` (replacing any earlier one) and read it back."""
    tag = f"v{version}"
    marker = {"schema": 1, "project": "heinzel", "version": version, "accepted": bool(good),
              "acceptance_run": run_id, "at": now_iso()}
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / ACCEPTANCE_ASSET
        path.write_text(json.dumps(marker) + "\n")
        code, _ = hzlib.gh("release", "upload", tag, str(path), "--clobber", "-R", CORE)
    names = hzlib.ghj("api", f"repos/{CORE}/releases/tags/{tag}", "--jq", "[.assets[].name]", default=None)
    if code != 0 or not isinstance(names, list) or ACCEPTANCE_ASSET not in names:
        raise Stop(f"cannot publish the acceptance marker on {tag}; auto-update holds {version} until it exists")
    hzlib.say(f"ok   acceptance marker on {tag}: {'accepted' if good else 'not accepted'}")


def lift_freeze_at_tag(owned_hold: bool, freeze: Path) -> None:
    """Right after the tag: remove only this release's own hold (or the release sentinel), so main merges resume
    while PyPI, compose and acceptance run against the tag. Incident holds stay; idempotent on resume. A tail resume
    (already handed off) touches no freeze: the shared sentinel may then belong to the next candidate."""
    if RECEIPT_OVERRIDE is not None:
        hzlib.say("ok   merge freeze lifted at tag (already; tail receipt)")
        return
    if owned_hold:
        release_snapshot_freeze()
    else:
        freeze.unlink(missing_ok=True)
    if not state().get("freeze_lifted_at"):
        remember(freeze_lifted_at=now_iso())
    hzlib.say("ok   merge freeze lifted at tag; other merge holds remain" if hzlib.merge_frozen()
              else "ok   merge freeze lifted at tag (main open for the tail)")
    hand_off_tail()


PLUGIN_TAG = re.compile(r"\sRELEASE_TAG: (\S+)\s*$", re.MULTILINE)
UNBOUND = ("the plugin release was dispatched but GitHub named no run ID for it; no run is adopted. Look at the release "
           "runs; when none releases this plugin version and none is active: sm release plugin NAME --redispatch")


def plugin_tag_commit(tag: str) -> str | None:
    """The commit an existing plugin tag names, None when the tag does not exist; an unreadable answer stops (never a guess)."""
    code, out = hzlib.gh("api", f"repos/{PLUGINS}/git/matching-refs/tags/{tag}", "--jq", f'[.[] | select(.ref == "refs/tags/{tag}")] | length')
    if code != 0 or not out.strip().isdigit():
        raise Stop(f"cannot read whether the tag {tag} exists in {PLUGINS}; nothing was dispatched")
    if out.strip() == "0":
        return None
    code, sha = hzlib.gh("api", f"repos/{PLUGINS}/commits/{tag}", "--jq", ".sha")
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha.strip()):
        raise Stop(f"cannot resolve the tag {tag} of {PLUGINS} to a commit; nothing was dispatched")
    return sha.strip()


def refuse_moved_tag(key: str, dist: str, main_sha: str) -> None:
    """Stop a dispatch that could only fail: it builds main's head, and publish() refuses a tag at another commit."""
    tag = f"{dist}/v{key.removeprefix(f'plugin-{dist}-')}"
    if (tagged := plugin_tag_commit(tag)) and tagged != main_sha:
        old = state().get(f"{key}_run_id")
        raise Stop(f"{tag} exists at {tagged[:9]} but main is at {main_sha[:9]}: a new dispatch would build main and publish() would refuse "
                   f"({tag} does not point at the built commit); nothing was dispatched. Upload from the tagged commit instead: rerun the "
                   f"failed jobs of the original run" + (f" (gh run rerun {old} --failed -R {PLUGINS}), while its artifact is retained" if old else ""))


PLUGIN_RESUME_POLLS = 20  # polls (3 s apart) to see a requested rerun leave `completed`


def resume_original_run(key: str, dist: str, version: str, run: dict[str, Any] | None) -> bool:
    """A release run that failed after its tag exists (PyPI outage, 403) is resumed, never rebuilt: --redispatch would build
    main's head, which publish() refuses once main is past the tag. The failed jobs of the ORIGINAL run are rerun; its publish
    job reuses that run's attested artifact of the tagged commit. False: no tag, or the tag is main's head (a plain dispatch
    builds the tagged commit). Stops, naming the fix, when the original run cannot serve (other commit, no run, artifact gone)."""
    tag = f"{dist}/v{version}"
    if not (tagged := plugin_tag_commit(tag)):
        return False
    code, main = hzlib.gh("api", f"repos/{PLUGINS}/commits/main", "--jq", ".sha")
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", main.strip()):
        raise Stop("cannot resolve main of release.yml to an exact commit before dispatching it")
    if tagged == main.strip():
        return False
    run = run or {}
    run_id = run.get("databaseId")
    if type(run_id) is not int or run_id <= 0 or run.get("headSha") != tagged:
        raise Stop(f"{tag} exists at {tagged[:9]} but main is at {main.strip()[:9]} and no recorded release run built {tagged[:9]}: a new "
                   f"dispatch would build main and publish() would refuse; nothing was dispatched. Rerun the failed jobs of the run that "
                   f"built the tag: gh run list -R {PLUGINS} --workflow release.yml, then gh run rerun RUN --failed -R {PLUGINS}")
    attempt: int = run["attempt"] if type(run.get("attempt")) is int else 1
    code, out = hzlib.gh("run", "rerun", str(run_id), "--failed", "-R", PLUGINS)
    if code != 0:
        raise Stop(f"{tag} exists at {tagged[:9]} (main is at {main.strip()[:9]}): rerunning the failed jobs of run {run_id} was refused "
                   f"({out.strip()[:200]}); its artifact may have expired. Nothing was dispatched; the tagged commit needs a fresh "
                   f"attested build: ask the coordinator")
    remember(**{f"{key}_resumed": {"run": run_id, "attempt": attempt, "tag": tag, "at": now_iso()}})
    for _ in range(PLUGIN_RESUME_POLLS):  # the next poll must not read the old completed state as the verdict
        now = hzlib.ghj("api", f"repos/{PLUGINS}/actions/runs/{run_id}", default=None)
        if isinstance(now, dict) and (now.get("status") != "completed" or int(now.get("run_attempt") or 1) > attempt):
            break
        hzlib.sleep(3)
    hzlib.say(f"{tag} exists at {tagged[:9]} (main is at {main.strip()[:9]}): resumed the original run {run_id} (failed jobs rerun, "
              f"attempt {attempt + 1}); nothing was dispatched or rebuilt")
    return True


def plugin_dispatch(key: str, dist: str) -> None:
    """Dispatch one plugin release and bind it to exactly the run GitHub created for it (bead heinzel-management-ovvg).

    The dispatch pins API version 2026-03-10, whose reply names the new run's ID (`workflow_run_id`; that version drops
    `return_run_details`); a resume follows only that ID. The run list
    cannot show a run's inputs, and every plugin release runs on the same main head, so a reply without an ID stops:
    no run is guessed (not the newest of any plugin, not one by time and head)."""
    code, sha = hzlib.gh("api", f"repos/{PLUGINS}/commits/main", "--jq", ".sha")
    sha = sha.strip()
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Stop("cannot resolve main of release.yml to an exact commit before dispatching it")
    refuse_moved_tag(key, dist, sha)
    inputs = {"plugin": dist, "publish": "true", "registry": "pypi"}
    remember(**{key: now_iso(-5), f"{key}_run_id": None, f"{key}_run_attempt": None,
                f"{key}_dispatch": {"repo": PLUGINS, "workflow": "release.yml", "ref": "main", "sha": sha, "event": "workflow_dispatch",
                                    "inputs": inputs}})
    code, out = hzlib.gh("api", "-X", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10",
                         f"repos/{PLUGINS}/actions/workflows/release.yml/dispatches", "-f", "ref=main",
                         *(arg for name, value in inputs.items() for arg in ("-f", f"inputs[{name}]={value}")))
    if code != 0:
        raise Stop("dispatching release.yml failed")
    try:
        reply = json.loads(out) if out.strip() else {}
    except ValueError:
        reply = {}
    run_id = reply.get("workflow_run_id") if isinstance(reply, dict) else None
    if type(run_id) is not int or run_id <= 0:
        raise Stop(UNBOUND)
    # GitHub named the run it created: bind to it, at the head it really took
    asked = state()[f"{key}_dispatch"]
    run = hzlib.ghj("api", f"repos/{PLUGINS}/actions/runs/{run_id}", default=None)
    if isinstance(run, dict) and run.get("id") == run_id and isinstance(run.get("head_sha"), str):
        asked = asked | {"sha": run["head_sha"]}  # main may have moved between resolving it and the dispatch
    remember(**{f"{key}_run_id": run_id, f"{key}_dispatch": asked})


def plugin_run(key: str) -> dict | None:
    """The run of this plugin release's own dispatch, by its recorded ID; never a run of another dispatch."""
    data = state()
    asked = data.get(f"{key}_dispatch")
    if not isinstance(asked, dict):
        return None
    if data.get(f"{key}_run_id") is None:
        raise Stop(UNBOUND)
    return bound_run(PLUGINS, "release.yml", key, data.get(key), asked, data)


def unbound_release_run(dist: str, version: str) -> dict[str, Any]:
    """The old run of a dispatch whose run ID was never recorded (bead zbu9): it cannot be told apart from the other release
    runs, so any active release.yml run of the plugins repo may be it and counts as its run; an unreadable list refuses."""
    runs = hzlib.ghj("run", "list", "-R", PLUGINS, "--workflow", "release.yml", "--limit", "30", "--json", "databaseId,status", default=None)
    if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs):
        raise Stop(f"--redispatch refused: no run ID is recorded for {dist} {version} and the release runs of {PLUGINS} are unreadable; "
                   f"look: gh run list -R {PLUGINS} --workflow release.yml")
    active = next((r for r in runs if r.get("status") != "completed"), None)
    return {"databaseId": active.get("databaseId"), "status": str(active.get("status"))} if active else {"databaseId": None, "status": "completed"}


LOG_TRIES, LOG_BACKOFF = 5, (5, 10, 20, 25)  # about 60 s in all while GitHub does not serve a finished job's log yet
LOG_NOT_YET = re.compile(r"log[^\n]*(not found|not available|unavailable)|still in progress|will be available|HTTP 404|\b404\b", re.IGNORECASE)


def plugin_job_log(job_id: object) -> tuple[int, str]:
    """The job log; retried a few times only while GitHub does not serve it yet (blank log, or a not-found/not-available reply).
    Any other error, and a log that stays unavailable, is returned as the last try gave it."""
    code, log = 1, ""
    for attempt in range(LOG_TRIES):
        code, log = hzlib.gh("run", "view", "-R", PLUGINS, "--job", str(job_id), "--log")
        not_yet = not log.strip() if code == 0 else bool(LOG_NOT_YET.search(log or ""))
        if not not_yet or attempt == LOG_TRIES - 1:
            break
        hzlib.sleep(LOG_BACKOFF[attempt])
    return code, log


def plugin_run_tag(run_id: int) -> str | None:
    """The RELEASE_TAG the run's publish job released (its step environment in the job log), else None."""
    jobs = hzlib.ghj("api", f"repos/{PLUGINS}/actions/runs/{run_id}/jobs", default=None)
    tags = set()
    for job in (jobs or {}).get("jobs", []) if isinstance(jobs, dict) else []:
        if isinstance(job, dict) and job.get("name") in ("publish", "github-publish") and job.get("conclusion") == "success":
            code, log = plugin_job_log(job.get("id"))
            tags |= set(PLUGIN_TAG.findall(log)) if code == 0 else set()
    return tags.pop() if len(tags) == 1 else None


def tagged_release_run(tag: str) -> int | None:
    """A recent completed release.yml run whose publish job released exactly TAG, newest first; None when none shows it."""
    runs = hzlib.ghj("run", "list", "-R", PLUGINS, "--workflow", "release.yml", "--limit", "30", "--json", "databaseId,status", default=None)
    for run in runs if isinstance(runs, list) else []:
        run_id = run.get("databaseId") if isinstance(run, dict) else None
        if type(run_id) is int and run_id > 0 and run.get("status") == "completed" and plugin_run_tag(run_id) == tag:
            return run_id
    return None


def forget_plugin_run(key: str, dist: str, version: str) -> int:
    """Clear the recorded run of a release that is on PyPI: the way on when no run proves it released this version.
    Refused while PyPI does not have the version, so it never opens the way to a second upload."""
    if not pypi_has(dist, version):
        raise Stop(f"--forget-run refused: {dist} {version} is not on PyPI; the recorded run stays")
    data = state()
    run_id = data.get(f"{key}_run_id")
    if run_id is None and not data.get(f"{key}_dispatch"):
        raise Stop(f"--forget-run refused: no run is recorded for {dist} {version}")
    remember(**{f"{key}_run_id": None, f"{key}_dispatch": None, f"{key}_forgotten": {"run": run_id, "at": now_iso()}})
    hzlib.say(f"FORGOT the recorded release run {run_id} of {dist} {version}; nothing was dispatched")
    return 0


class StatusOnly(Exception):
    """The plugin is not on PyPI and nothing may be dispatched: the message is the status, printed with exit 0."""


def release_plugin(name: str, timeout: float, redispatch: bool = False, forget_run: bool = False) -> int:
    """Plugin stamps live in their own receipt: the core receipt (and its handoff, verify and the next cut) never sees them.
    The receipt binds the release to its dispatched run's ID; `--redispatch` is the only way to a second dispatch."""
    global RECEIPT_OVERRIDE
    if plugin_keys(read_json_object(global_receipt()) or {}):
        raise Stop("the release receipt still holds plugin stamps from an older sm; run `sm release repair-receipt --apply` first")
    RECEIPT_OVERRIDE = plugin_receipt()
    dist = name if name.startswith("heinzel-") else f"heinzel-{name}"
    code, out = hzlib.gh("api", f"repos/{PLUGINS}/contents/plugins/{dist}/pyproject.toml?ref=main", "--jq", ".content")
    if code != 0:
        raise Stop(f"{dist} not found in heinzel-plugins main")
    version = tomllib.loads(base64.b64decode(out).decode())["project"]["version"]
    # The dispatch key names the version: a receipt of an earlier release of this plugin must not count as this one.
    key, tag = f"plugin-{dist}-{version}", f"{dist}/v{version}"
    again = f"sm release plugin {name} --redispatch"
    if forget_run:
        return forget_plugin_run(key, dist, version)

    def act() -> None:
        data = state()
        if isinstance(data.get(f"{key}_dispatch"), dict):
            if not redispatch:
                return  # follow the recorded run
            run = plugin_run(key) if data.get(f"{key}_run_id") is not None else unbound_release_run(dist, version)
            if not run or run["status"] != "completed":
                raise Stop(f"--redispatch refused: the recorded release run of {dist} {version} is not completed"
                           + (f": sm ci watch {run['databaseId']} -R {PLUGINS}" if run else ""))
            if resume_original_run(key, dist, version, run):
                return  # follow the same run: its rerun publishes the original artifact
            remember(**{f"{key}_replaced": [*(data.get(f"{key}_replaced") or []), {"run": run["databaseId"], "conclusion": run.get("conclusion"), "at": now_iso()}]})
        elif data.get(key) and not redispatch:
            raise Stop(f"the plugin receipt holds only a dispatch time for {dist} {version} (an older sm) and no run of its own; "
                       f"no other run is adopted. Look at the release runs; if none releases {tag}: {again}")
        elif data.get(key):  # a time-only stamp and --redispatch: its run is unknown, so no release run may be active
            if (run := unbound_release_run(dist, version))["status"] != "completed":
                raise Stop(f"--redispatch refused: the recorded release run of {dist} {version} is not completed: sm ci watch {run['databaseId']} -R {PLUGINS}")
        elif not redispatch:  # owner 2026-11-22: CI publishes a plugin when its bump merges; this command only reads
            raise StatusOnly(f"NOT RELEASED: {dist} {version} is not on PyPI yet: the plugins CI publishes it after the green main run of its bump "
                             f"(workflow Release bumped plugins): gh run list -R {PLUGINS} --workflow release.yml. "
                             f"Only when that run failed and the cause is fixed: {again}")
        plugin_dispatch(key, dist)

    succeeded_at: list[float] = []  # when the run was first seen ended success without the version on PyPI

    def check() -> None:
        run = plugin_run(key)
        if run and run["status"] == "completed" and not pypi_has(dist, version):
            if run["conclusion"] == "success":
                succeeded_at[:1] = succeeded_at[:1] or [time.time()]
                if time.time() - succeeded_at[0] < PYPI_PROPAGATION:
                    return  # PyPI propagation: keep polling within the bounded window
                raise Stop(f"the release run {run['databaseId']} ended success but {dist} {version} is not on PyPI after "
                           f"{PYPI_PROPAGATION // 60} minutes: sm ci watch {run['databaseId']} -R {PLUGINS}")
            raise Stop(f"the release run {run['databaseId']} ended {run['conclusion']} without {dist} {version} on PyPI: "
                       f"sm ci watch {run['databaseId']} -R {PLUGINS}; after the fix: {again}")

    try:
        step(f"PyPI {dist} {version}", lambda: pypi_has(dist, version), act, timeout, check)
    except StatusOnly as status:  # read-only status, not a stop: exit 0
        hzlib.say(str(status))
        return 0
    run_id = state().get(f"{key}_run_id")
    if run_id is not None:  # the version is on PyPI; success names this run only when it released exactly this tag
        released = plugin_run_tag(run_id) if type(run_id) is int and run_id > 0 else None
        if released != tag:
            if (found := tagged_release_run(tag)) is None:
                raise Stop(f"{dist} {version} is on PyPI but the recorded release run {run_id} released {released or 'no readable RELEASE_TAG'}, "
                           f"not {tag}, and no recent release run shows {tag}: check what is published (sm release verify --package {dist} {version} "
                           f"--surface pypi), then clear the recorded run: sm release plugin {name} --forget-run")
            remember(**{f"{key}_run_id": found, f"{key}_adopted": {"was": run_id, "at": now_iso()}})
            hzlib.say(f"the recorded run {run_id} did not release {tag}; recorded run {found}, which did")
            run_id = found
    hzlib.say(f"RELEASED {dist} {version}, verified on PyPI" + (f" (run {run_id}, {tag})" if run_id is not None else ""))
    return 0


class ReleaseAdapter:
    """Use the existing coordinator's receipt writer and pinned hold operations."""

    def __getattr__(self, name):
        return globals()[name]


def capacity_guidance(version: str, mode: str, args: Any) -> str:
    """What `--candidate-capacity` still needs, each identity with its value as it stands now (read only), and the whole
    command. The digest and the token stay arguments: they bind the request to the receipt the operator read."""
    receipt = global_receipt()
    try:
        raw = receipt.read_bytes()
        data = json.loads(raw)
        digest = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError):
        data, digest = {}, ""
    if not isinstance(data, dict) or data.get("version") != version:
        return (f"candidate capacity needs the unfinished release receipt of {version}; the receipt is for "
                f"{data.get('version') if isinstance(data, dict) and data.get('version') else 'no release'}")
    token = data.get("freeze_token") if isinstance(data.get("freeze_token"), str) else ""
    run = args.candidate_run
    found = ""
    if not run:
        try:
            number = (release_pr(f"v{version}") or {}).get("number")
            head = (hzlib.ghj("pr", "view", str(number), "-R", CORE, "--json", "headRefOid", default={}) or {}).get("headRefOid") if number else None
            rows = ((hzlib.ghj("api", f"repos/{CORE}/actions/workflows/{core_facts.ci_file()}/runs?head_sha={head}&event=pull_request",
                               default={}) or {}).get("workflow_runs") or []) if head else []
            if len(rows) == 1 and type(rows[0].get("id")) is int:
                run = rows[0]["id"]
                found = f"release PR #{number} at {str(head)[:12]}, attempt {rows[0].get('run_attempt')}, {rows[0].get('status')}/{rows[0].get('conclusion')}"
        except Exception:  # noqa: BLE001 - guidance only: an unreadable run is named as unknown
            run = None
    lines = [f"candidate capacity {mode} needs these exact identities; for {version} they are now:",
             f"  --candidate-run {run or 'RUN'}" + (f"   ({found})" if found else "" if args.candidate_run else "   (not found: the one CI run of the release PR's head; gh run list --branch release/v" + version + ")"),
             f"  --expected-receipt-sha256 {digest}   (the receipt as it is now; it changes with every step)",
             f"  --expected-freeze-token {token or 'TOKEN'}" + ("" if token else "   (none: this release owns no hold; candidate capacity needs a release started with --snapshot-acceptance)")]
    if mode == "request":
        lines.append(f"  --expected-audit-sha256 {args.expected_audit_sha256 or 'SHA'}   (the digest `--candidate-capacity prepare` printed; review that audit first)")
    command = (f"sm release resume {version} --candidate-capacity {mode} --candidate-run {run or 'RUN'} --expected-receipt-sha256 {digest} "
               f"--expected-freeze-token {token or 'TOKEN'}" + (f" --expected-audit-sha256 {args.expected_audit_sha256 or 'SHA'}" if mode == "request" else ""))
    return "\n".join([*lines, f"then: {command}"])


def rejection_guard(version: str | None) -> None:
    try:
        release_rejection.guard(version)
    except (release_rejection.InvalidRejection, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Stop(f"release rejection history blocks dispatch: {exc}") from exc


def reject_release(args) -> int:
    try:
        return release_rejection.reject(ReleaseAdapter(), args)
    except (release_rejection.InvalidRejection, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Stop(f"release rejection not finalized: {exc}") from exc


class This:
    """This module as an object for a sibling (a fresh copy is not in sys.modules); every read sees the current globals."""

    def __getattr__(self, name: str) -> Any:
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(name) from None


def main(argv: list[str], *, before_actions: Callable[[], None] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The release steps of AGENTS.md section 6, resumable.")
    parser.add_argument("version", nargs="?", help="X.Y.Z or patch")
    parser.add_argument("--plugin")
    parser.add_argument("--redispatch", action="store_true", help="with --plugin: dispatch again after the recorded run completed without the release")
    parser.add_argument("--forget-run", action="store_true", help="with --plugin: clear the recorded run of a release that is on PyPI")
    parser.add_argument("--repair-receipt", action="store_true", help="move plugin stamps out of the core release receipt (dry run unless --apply)")
    parser.add_argument("--apply", action="store_true", help="with --repair-receipt: write the repair (a backup copy first)")
    parser.add_argument("--candidate-capacity", choices=("prepare", "request"), help="explicit infrastructure-only candidate audit/request; no release actions")
    parser.add_argument("--candidate-run", type=int)
    parser.add_argument("--expected-audit-sha256")
    parser.add_argument("--use-candidate-composite", type=int, help="explicitly verify audited original+replacement execution; never first-attempt proof")
    parser.add_argument("--reject-release", action="store_true", help="close the exact reviewed published failure as REJECTED, never accepted")
    parser.add_argument("--failed-compose-run", type=int)
    parser.add_argument("--failed-compose-attempt", type=int)
    parser.add_argument("--expected-receipt-sha256")
    parser.add_argument("--expected-freeze-token")
    parser.add_argument("--expected-compose-head")
    parser.add_argument("--expected-core-source")
    parser.add_argument("--reason")
    parser.add_argument("--absorb", metavar="X.Y.Z", help="record that the next release absorbs this finished NOT ACCEPTED "
                        "release (fix forward); needs --reason naming the fix PR or an independent review line")
    parser.add_argument("--wait-previous", type=int, help="minutes to wait for the previous release's verdict (default --timeout)")
    parser.add_argument("--pause", action="store_true", help="pause an exact pre-tag core release and remove only its owned hold")
    parser.add_argument("--prepare-only", action="store_true", help="resume the paused exact release hold/readiness only, then exit")
    parser.add_argument("--drop-candidate", action="store_true", help="drop an exact candidate that is provably before publication "
                        "(no tag, no GitHub release, PyPI 404, release PR closed or absent, branch absent, no active run): remove only its "
                        "owned hold and archive the receipt under release-dropped/ in the state directory; needs --reason; cancels no run")
    parser.add_argument("--adopt-pr", type=int)
    parser.add_argument("--adopt-head")
    parser.add_argument("--bind-owned-candidate")
    parser.add_argument("--close-pr", action="store_true", help="with --drop-candidate: conditionally delete the exact release branch "
                        "and verify that its PR is closed")
    parser.add_argument("--reviewed-queue", action="store_true", help="use the active queue after independent candidate review; Core CI creates the tag")
    parser.add_argument("--snapshot-acceptance", action="store_true", help="allow core merges during acceptance of pinned release bytes")
    parser.add_argument("--acceptance-ref", help="explicit corrected acceptance harness ref")
    parser.add_argument("--replace-acceptance-run", type=int, help="preserve and replace this exact completed rejected attempt")
    parser.add_argument("--replace-reason", help="written infra-only reason; required when the rejected run was rerun after "
                        "its bound attempt (that attempt is archived, later attempts are never credited)")
    parser.add_argument("--candidate-gate", action="store_true", help="train path only (sm release train): replace the main-tip-green precondition by "
                        "hzlib.main_release_gate: main's newest completed run may be unfinished or red by KNOWN failures, never UNKNOWN; "
                        "the candidate's full CI and acceptance stay the gate")
    parser.add_argument("--waive-job", help='owner waiver: "JOB NAME=bead" for one in-date KNOWN flaky candidate job that '
                        "passed on the attempt-2 rerun of only failed jobs; needs --owner-quote; refused otherwise")
    parser.add_argument("--owner-quote", help="the owner's own words authorizing --waive-job")
    parser.add_argument("--refresh", action="store_true", help="tag-on-green-main only: after a refused candidate and its fix "
                        "forward, cut `chore(release): vX (refresh)` at the same version; its main run is the next candidate")
    parser.add_argument("--recut", action="store_true", help="drop the unpublished candidate whose first attempt failed "
                        "(its heads verified first) and cut again from main's gated tip; needs --reason")
    parser.add_argument("--replace-tag", action="store_true", help="replace the unpublished tag of a failed publication after a "
                        "fresh first-attempt candidate passed (owner authorization 28 Nov 2026); needs --reason")
    parser.add_argument("--republish", action="store_true", help="release candidate: rerun the failed Publish jobs of the run that made "
                        "its tag, when nothing of it is published; needs --reason")
    parser.add_argument("--withdraw", action="store_true", help="take back an unpublished, untagged release, also after its "
                        "release PR opened: PR closed, branches deleted at the recorded head, freeze lifted; needs --reason")
    parser.add_argument("--override", metavar="GATE", help="operator: skip one named gate in this call, recorded in the receipt and the "
                        "audit log with --reason; gates: " + ", ".join(overrides.gates_of(overrides.RELEASE))
                        + "; never publication integrity")
    parser.add_argument("--open-pr", action="store_true", help="push the reviewed prepared release branch and open its PR; never merges")
    parser.add_argument("--reviewed-head", help="with --open-pr: the full SHA of the reviewed release commit")
    parser.add_argument("--dry-run", action="store_true", help="with --open-pr: check everything, push nothing")
    parser.add_argument("--intro", default="")
    parser.add_argument("--timeout", type=int, default=120, help="minutes per step")
    args = parser.parse_args(argv)
    if args.open_pr:
        allowed = {"--open-pr", "--reviewed-head", "--dry-run"}
        if (any(item.startswith("--") and item.split("=", 1)[0] not in allowed for item in argv)
                or not args.version or not EXACT_VERSION.fullmatch(args.version) or not args.reviewed_head):
            parser.error("--open-pr needs an exact core version X.Y.Z and --reviewed-head SHA, and takes only --dry-run besides")
    elif args.reviewed_head or args.dry_run:
        parser.error("--reviewed-head and --dry-run require --open-pr")
    if args.version == "migrate-legacy" and len(argv) != 1:
        parser.error("migrate-legacy takes no options")
    if args.absorb:
        if any(item.startswith("--") and item.split("=", 1)[0] not in ("--absorb", "--reason") for item in argv) or args.version:
            parser.error("--absorb X.Y.Z takes only --reason")
        if not args.reason:
            parser.error("--absorb needs --reason")
    elif args.repair_receipt and (args.version or args.plugin):
        parser.error("--repair-receipt takes only --apply")
    elif args.apply and not args.repair_receipt:
        parser.error("--apply goes with --repair-receipt")
    elif not args.repair_receipt and bool(args.version) == bool(args.plugin):
        parser.error("give a version or --plugin NAME")
    if args.redispatch and not args.plugin:
        parser.error("--redispatch goes with --plugin")
    if args.forget_run and (not args.plugin or args.redispatch):
        parser.error("--forget-run goes with --plugin, without --redispatch")
    if args.plugin and args.snapshot_acceptance:
        parser.error("--snapshot-acceptance is only for core releases")
    if args.pause and (args.plugin or args.snapshot_acceptance or args.intro or args.version == "patch"):
        parser.error("--pause requires an exact core version and no release action options")
    if args.prepare_only and (args.plugin or args.pause or args.snapshot_acceptance or args.intro or args.version == "patch"):
        parser.error("--prepare-only requires an exact core version and no release action options")
    if (args.acceptance_ref or args.replace_acceptance_run) and (args.plugin or args.pause or args.prepare_only):
        parser.error("acceptance identity options require a core release")
    if args.replace_reason is not None and not args.replace_acceptance_run:
        parser.error("--replace-reason requires --replace-acceptance-run")
    rejection_fields = (args.failed_compose_run, args.failed_compose_attempt, args.expected_receipt_sha256,
                        args.expected_freeze_token, args.expected_compose_head, args.expected_core_source, args.reason)
    if args.reject_release:
        allowed = {"--reject-release", "--failed-compose-run", "--failed-compose-attempt", "--expected-receipt-sha256",
                   "--expected-freeze-token", "--expected-compose-head", "--expected-core-source", "--reason"}
        if any(item.startswith("--") and item.split("=", 1)[0] not in allowed for item in argv):
            parser.error("--reject-release accepts only its exact identity options")
        if (any(field is None for field in rejection_fields) or args.plugin or args.pause or args.prepare_only or args.snapshot_acceptance
                or args.acceptance_ref or args.replace_acceptance_run or args.intro or args.version == "patch"
                or "--timeout" in argv or any(item.startswith("--timeout=") for item in argv)):
            parser.error("--reject-release requires exact identities and no other release action options")
    elif (any(field is not None for field in rejection_fields) and not args.candidate_capacity and not args.absorb
          and not args.drop_candidate and not args.recut and not args.withdraw and not args.override and not args.replace_tag and not args.republish):
        parser.error("rejection identity options require --reject-release")
    if args.drop_candidate:
        allowed = {"--drop-candidate", "--reason", "--close-pr", "--adopt-pr", "--adopt-head", "--bind-owned-candidate"}
        if (any(item.startswith("--") and item.split("=", 1)[0] not in allowed for item in argv)
                or not args.version or not EXACT_VERSION.fullmatch(args.version) or not args.reason):
            parser.error("--drop-candidate needs an exact core version X.Y.Z and --reason")
    elif args.close_pr or args.adopt_pr is not None or args.adopt_head is not None or args.bind_owned_candidate is not None:
        parser.error("--close-pr and candidate adoption require --drop-candidate")
    if args.recut:
        allowed = {"--recut", "--reason", "--intro", "--timeout", "--snapshot-acceptance", "--reviewed-queue", "--candidate-gate"}
        if (any(item.startswith("--") and item.split("=", 1)[0] not in allowed for item in argv)
                or not args.version or not EXACT_VERSION.fullmatch(args.version) or not args.reason or args.drop_candidate):
            parser.error("--recut needs an exact core version X.Y.Z and --reason, and no other release action")
    if args.replace_tag:
        allowed = {"--replace-tag", "--reason", "--timeout", "--snapshot-acceptance", "--candidate-gate"}
        if (any(item.startswith("--") and item.split("=", 1)[0] not in allowed for item in argv)
                or not args.version or not EXACT_VERSION.fullmatch(args.version) or not args.reason):
            parser.error("--replace-tag needs an exact core version X.Y.Z and --reason, and no other release action")
    if args.republish:
        allowed = {"--republish", "--reason", "--timeout", "--snapshot-acceptance", "--candidate-gate"}
        if (any(item.startswith("--") and item.split("=", 1)[0] not in allowed for item in argv)
                or not args.version or not versions.is_rc(args.version) or not args.reason):
            parser.error("--republish needs an exact release candidate X.Y.ZrcN and --reason, and no other release action")
    if args.withdraw and (any(item.startswith("--") and item.split("=", 1)[0] not in ("--withdraw", "--reason") for item in argv)
                          or not args.version or not EXACT_VERSION.fullmatch(args.version) or not args.reason):
        parser.error("--withdraw needs an exact core version X.Y.Z and --reason, and no other release action")
    if args.override is not None:
        if (args.plugin or args.version in (None, "patch", "migrate-legacy") or args.pause or args.prepare_only or args.reject_release
                or args.drop_candidate or args.recut or args.withdraw or args.replace_tag or args.republish or args.absorb or args.candidate_capacity or args.open_pr
                or args.repair_receipt or args.refresh):
            parser.error("--override goes with resuming an exact core version X.Y.Z, and no other release action")
        if why := overrides.problem(overrides.RELEASE, args.override, args.reason):
            parser.error(why)
    if args.candidate_capacity:
        allowed = {"--candidate-capacity", "--candidate-run", "--expected-receipt-sha256", "--expected-freeze-token", "--expected-audit-sha256"}
        if any(item.startswith("--") and item.split("=", 1)[0] not in allowed for item in argv) or args.plugin or args.version in (None, "patch"):
            parser.error("candidate capacity takes an exact version X.Y.Z and only: " + ", ".join(sorted(allowed)))
        if (not args.candidate_run or not args.expected_receipt_sha256 or not args.expected_freeze_token
                or (args.candidate_capacity == "request" and not args.expected_audit_sha256)):
            parser.error(capacity_guidance(args.version, args.candidate_capacity, args))
    elif args.candidate_run is not None or args.expected_audit_sha256 is not None:
        parser.error("candidate audit identity requires --candidate-capacity")
    if args.reviewed_queue and (args.plugin or args.pause or args.prepare_only or args.reject_release or args.drop_candidate
                                or args.candidate_capacity or args.version in (None, "patch")
                                or not args.snapshot_acceptance or args.waive_job or args.use_candidate_composite):
        parser.error("--reviewed-queue needs an exact Core release and --snapshot-acceptance")
    if args.candidate_gate and (args.plugin or args.pause or args.prepare_only or args.reject_release
                                or args.candidate_capacity or args.version == "patch"):
        parser.error("--candidate-gate is only for an exact core release run by sm release train")
    if args.refresh and (args.plugin or args.version in (None, "patch") or args.pause or args.prepare_only
                         or args.reject_release or args.candidate_capacity or args.use_candidate_composite is not None):
        parser.error("--refresh needs an exact core version and no other release action")
    if args.use_candidate_composite is not None and (args.use_candidate_composite <= 0 or args.version == "patch"
            or args.plugin or args.pause or args.prepare_only or args.reject_release or args.candidate_capacity):
        parser.error("composite evidence requires an exact normal core release resume")
    if before_actions is not None:
        before_actions()
    global RECEIPT_OVERRIDE, OVERRIDE
    OVERRIDE = {"gate": args.override, "reason": args.reason.strip()} if args.override is not None else None
    _APPLIED.clear()
    try:
        # Core and plugin commands share the receipt. They must share the lock before reading or writing any state.
        # A tail command routes BEFORE the global lock: N+1 holds that lock pre-tag (incl. its wait for N's verdict),
        # so N's tail must never wait on it. Race-safe: hand_off_tail takes vN.lock before os.replace.
        named = args.absorb or args.version
        try:
            if args.repair_receipt:
                acquire_global_lock()
                return repair_receipt(args.apply)
            if args.version == "migrate-legacy":
                acquire_global_lock()
                moved = migrate_legacy_receipt()
                hzlib.say(f"MIGRATED {moved}" if moved else "nothing to migrate: no finished global receipt")
                return 0
            if named and EXACT_VERSION.fullmatch(named) and tail_receipt(named).exists():
                route_to_tail(named)  # past its tag: its own receipt and lock; the next candidate may start
            else:
                acquire_global_lock()
                if args.absorb and state().get("version") == args.absorb and state().get("finished"):
                    migrate_legacy_receipt()  # absorbing a finished legacy receipt: hand it off first
                    route_to_tail(args.absorb)
            current = state()  # reject corruption before any network request or publication action
            if args.drop_candidate:
                if args.bind_owned_candidate is not None and (args.adopt_pr is not None or args.adopt_head is not None):
                    raise Stop("drop refused: --bind-owned-candidate cannot be combined with adoption options")
                return drop_candidate(args.version, args.reason, args.close_pr, adopt_pr=args.adopt_pr, adopt_head=args.adopt_head,
                                      bind_owned_candidate=args.bind_owned_candidate, clean_local=True)
            if args.withdraw:  # before the unfinished-drop refusal: a withdrawal that stopped in its drop continues here
                return withdraw_release(args.version, args.reason)
            if any(current.get(field) is not None for field in ("drop", "drop_attempt", "drop_adoption")):
                dropping = current.get("version")
                raise Stop(f"a drop of {dropping} is recorded but unfinished; finish it first with "
                           f"`sm release drop {dropping} --reason ...`")
            if args.recut:
                rejection_guard(args.version)
                return recut_candidate(args.version, args.reason, args.intro, args.timeout * 60, args.snapshot_acceptance,
                                       args.reviewed_queue, args.candidate_gate)
            if args.replace_tag:
                from . import replace_tag

                rejection_guard(args.version)
                return replace_tag.run(This(), args.version, args.reason, args.timeout * 60, args.candidate_gate, args.snapshot_acceptance)
            if args.republish:
                from . import republish

                rejection_guard(args.version)
                return republish.run(This(), args.version, args.reason, args.timeout * 60, args.candidate_gate, args.snapshot_acceptance)
            if args.open_pr:  # a rejected release is never re-opened as a PR: the rejection history refuses first
                rejection_guard(args.version)
                return open_reviewed_release_pr(args.version, args.reviewed_head, args.dry_run)
            if args.absorb:
                return absorb_release(args.absorb, args.reason)
            if args.reject_release:
                return reject_release(args)
            rejection_guard(args.version)
            if args.candidate_capacity:
                try:
                    return release_candidate_capacity.action(ReleaseAdapter(), args)
                except (release_candidate_capacity.InvalidCapacity, KeyError, TypeError, ValueError, OSError) as exc:
                    raise Stop(f"candidate capacity refused: {exc}") from exc
            if args.prepare_only:
                return prepare_release(args.version)
            if args.pause:
                return pause_release(args.version)
            if args.plugin:
                return release_plugin(args.plugin, args.timeout * 60, args.redispatch, args.forget_run)
            if args.waive_job or args.owner_quote:
                if not (args.waive_job and args.owner_quote) or args.version in (None, "patch") or args.use_candidate_composite:
                    raise Stop("--waive-job and --owner-quote go together, with an exact version and no candidate composite")
                record_waiver(args.version, args.waive_job, args.owner_quote)
            wait_previous = None if args.wait_previous is None else args.wait_previous * 60
            if args.use_candidate_composite is not None:
                return release_core(
                    args.version, args.intro, args.timeout * 60, args.snapshot_acceptance, args.acceptance_ref,
                    args.replace_acceptance_run, args.use_candidate_composite, candidate_gate=args.candidate_gate,
                    wait_previous=wait_previous, replace_reason=args.replace_reason,
                )
            return release_core(
                args.version, args.intro, args.timeout * 60, args.snapshot_acceptance, args.acceptance_ref,
                args.replace_acceptance_run, candidate_gate=args.candidate_gate, wait_previous=wait_previous,
                refresh=args.refresh, replace_reason=args.replace_reason, reviewed_queue=args.reviewed_queue,
            )
        finally:
            free_global_lock()
            free_tail_lock()
            RECEIPT_OVERRIDE = None
            OVERRIDE = None
    except Stop as stop:
        if args.reject_release:
            print(f"STOPPED: {stop}. Retry the identical rejection command to reconcile; combined app not accepted.", file=sys.stderr)
        elif args.drop_candidate:
            print(f"STOPPED: {stop}. Resolve exactly that and run the same drop command again; "
                  "no other hold or receipt was touched.", file=sys.stderr)
        else:
            print(f"STOPPED: {stop}. Run the same command again to continue; freeze state is preserved.", file=sys.stderr)
        # Never "later" while main is frozen: 75 writes no gap note and no ALERT, and the next run of the timer would wait for that freeze.
        return 1 if hzlib.merge_frozen() else stop.code

