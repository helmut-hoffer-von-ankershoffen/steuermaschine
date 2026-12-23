"""The merge rule for a Core PR, computed by sm alone (no plan registry, no reader of Core's).

A Core PR merges only when all of these hold for the exact PINNED head:
1. the status checks main's ruleset requires (read from GitHub, `rules/branches/main`) are green on it; an unreadable or empty ruleset refuses;
2. main's tip is an ancestor of the head: the tree CI tested is the tree the squash produces, so a head BEHIND main is
   updated and tested again, never merged. One exception (`_bumped`): main gained only pure rc bumps since the PR's merge
   base (bump_gain, the classifier of focused release candidates), and the PR touches no release file and merges cleanly.
   A PR test that hardcodes the old version still turns main red then; no release carries it, the next cut needs main's own runs;
3. when the head changes a protected path against main (`native/protected.py`: `.github/`, the release, publish, PyPI and
   acceptance scripts, the gate scripts, Makefile, uv.lock, the coverage and pytest config, quarantine.toml, conftest.py,
   Core's own execution inputs), a protected-review verdict exists, recorded by a different agent
   of exactly those files' content (the digest `sm head admit` stops at, `sm review verdict --head`), at exactly the pinned head: a new head needs a new verdict;
4. when the head's local check left the whole suite to PR CI, it changes none of Core's full PR execution inputs: Core
   rejects such a run as evidence without a reviewed full-PR record, which sm does not write (`unprovable_inputs`).

`queue add` evaluates only rule 4 (`queue_gap`), so it never reports "queued" for a head that cannot merge; the merge-time guard decides the rest. Fail closed: any unreadable fact is a
refusal that names it.
"""
# mypy: disable-error-code="no-untyped-call"
from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any

from . import bump_gain, hzlib

SETTING = "queue_core_repo"  # kept: the setting still exists, nothing reads a Core checkout for this rule any more
PREFIX = "merge rule"
FULL_PR_MARK = "Core accepts that PR run as evidence only with a reviewed full-PR record, which sm does not write"
_core: list[Path] = []
_checked: dict[str, str] = {}  # PR -> the main tip `gap` last passed it against


def configure(core_repo: Path | str | None) -> None:
    """Remember the configured Core checkout (setting `queue_core_repo`); the rule itself reads GitHub, not the checkout."""
    _core.clear()
    if core_repo:
        _core.append(Path(core_repo).expanduser())


def core_repo() -> Path | None:
    return _core[0] if _core else None


def _raw(path: str, ref: str) -> tuple[str | None, bool]:
    """(text, absent) of one file of Core at REF: the text when it is there, absent=True on GitHub's not-found, else (None, False)."""
    code, out = hzlib.gh("api", "-H", "Accept: application/vnd.github.raw", f"repos/{hzlib.CORE}/contents/{path}?ref={ref}")
    if code == 0:
        return out, False
    return None, '"status":"404"' in out.replace(" ", "") or "Not Found" in out


def _snapshot(pr: str, head: str, main: str, bases: tuple[str, ...] = ()) -> int:
    """The number of changed files of the open PR at HEAD on MAIN. GitHub keeps the base of the last push in a PR, so one
    judged over a bump (BASES: its merge base and the bumps) may name any of those."""
    data = hzlib.ghj("api", f"repos/{hzlib.CORE}/pulls/{pr}", default={})
    count = data.get("changed_files")
    if ((data.get("state"), data.get("head", {}).get("sha"), data.get("base", {}).get("ref")) != ("open", head, "main")
            or data.get("base", {}).get("sha") not in (main, *bases)):
        raise ValueError("the PR head or base changed during file collection")
    if type(count) is not int or count < 1:
        raise ValueError("empty or unreadable PR file inventory")
    return count


def _changed(pr: str, count: int) -> dict[str, str]:
    pages = hzlib.ghj("api", "--paginate", "--slurp", f"repos/{hzlib.CORE}/pulls/{pr}/files?per_page=100", default=None)
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise ValueError("unreadable PR file inventory")
    rows = [row for page in pages for row in page]
    if len(rows) != count:
        raise ValueError("incomplete PR file inventory")
    found: dict[str, str] = {}
    renamed_from: set[str] = set()
    for row in rows:
        name, blob, status = row["filename"], row["sha"], row["status"]
        if not isinstance(name, str) or not name or name in found or not re.fullmatch(r"[a-f0-9]{40}", blob):
            raise ValueError("invalid or duplicate PR file")
        if status not in {"added", "modified", "removed", "renamed", "changed", "copied"}:
            raise ValueError("unrecognized PR file status")
        if status == "renamed":
            old = row.get("previous_filename")
            if not isinstance(old, str) or not old or old == name or old in renamed_from:
                raise ValueError("missing or duplicate rename source")
            renamed_from.add(old)
        found[name] = "removed" if status == "removed" else blob
    for old in renamed_from:
        found.setdefault(old, "removed")
    return found


def main_tip() -> str:
    """The SHA of refs/heads/main of Core, "" when unreadable."""
    ref = hzlib.ghj("api", f"repos/{hzlib.CORE}/git/ref/heads/main", default={}) or {}
    return str((ref.get("object") or {}).get("sha") or "") if isinstance(ref, dict) else ""


def forget(pr: str) -> None:
    _checked.pop(str(pr), None)


def moved(pr: str) -> str:
    """Right before a merge: '' when `gap` did not pass PR since `forget`, or main is still the tip it checked; else the
    refusal. The ruleset does not require an up-to-date branch, so GitHub would merge onto the new main untested."""
    seen = _checked.pop(str(pr), "")
    if not seen or (now := main_tip()) == seen:
        return ""
    return (f"{PREFIX}: main moved from {seen[:8]} to {now[:8] or 'unreadable'} after #{pr} was checked: "
            "nothing merged; the next tick checks again")


def required_checks() -> set[str] | None:
    """The status checks main's ruleset requires (what GitHub enforces), or None
    when the ruleset cannot be read or requires none: the rule then refuses."""
    rules = hzlib.ghj("api", f"repos/{hzlib.CORE}/rules/branches/main")
    if not isinstance(rules, list):
        return None
    try:
        found = {c["context"] for rule in rules if rule.get("type") == "required_status_checks" for c in rule["parameters"]["required_status_checks"]}
    except (KeyError, TypeError, AttributeError):
        return None
    return found or None


_unreviewed: dict[str, str] = {}  # PR -> the protected digest its last `gap` refused for lack of any verdict
RECORD = "sm review verdict {digest} --approve --reviewer NAME --model M --head {head}"


def register_review(pr: str) -> str:
    """Make the protected digest the last `gap` of PR asked a verdict for reviewable, and return it ('' when none).
    Without this `sm review verdict` answers that no run waits for the digest: with review optional, no ship step
    registers it. The queue calls this when it records the refusal; the read-only `sm why` never does."""
    digest = _unreviewed.get(str(pr), "")
    if digest:
        native = importlib.import_module("steuermaschine.native")
        verdicts = importlib.import_module("steuermaschine.verdicts")
        verdicts.register(native.runtime().providers.store, digest, "queue merge rule")
    return digest


def _verdict(head: str, blobs: dict[str, str], scope: str, pr: str = "") -> str:
    """'' when a different agent approved exactly the content of these protected files, else the refusal text."""
    from steuermaschine.engine import Refuse

    protected = importlib.import_module("steuermaschine_heinzel.native.protected")
    digest, _record = protected.record(blobs)
    paths = sorted(blobs)
    try:
        native = importlib.import_module("steuermaschine.native")
        verdicts = importlib.import_module("steuermaschine.verdicts")
        go = importlib.import_module("steuermaschine.go")
        store = native.runtime().providers.store
        _unreviewed.pop(str(pr), None)
        verdicts.require_independent(store, digest, go.run_states(store), RECORD.format(digest=digest, head=head), head=head, scope=scope)
    except Refuse as refused:
        way = ""
        if refused.message.startswith("no verdict is recorded") and pr:
            _unreviewed[str(pr)] = digest
            way = (f"; a reviewer who is not the queue's agent records one with {RECORD.format(digest=digest, head=head)} "
                   "(in the reviewer's own session, STEUERMASCHINE_AGENT=NAME; the queue registers the digest when it records this refusal)")
        return f"{refused.message}: changed protected paths {', '.join(paths[:6])}{way}"
    except Exception as error:  # noqa: BLE001 - fail closed: no readable store, no verdict
        return f"cannot read the protected-review verdicts ({error}): changed protected paths {', '.join(paths[:6])}"
    return ""


def release_scope(pr: str, base: str) -> str:
    return f"release-{pr}-{base}"


def changed_blobs(pr: str, head: str, main: str) -> dict[str, str]:
    """Every file the PR changes at HEAD against MAIN with its blob ("removed" for one that is gone). Raises ValueError."""
    count = _snapshot(pr, head, main)
    changed = _changed(pr, count)
    if _snapshot(pr, head, main) != count:
        raise ValueError("PR file inventory changed during collection")
    return changed


def protected_blobs(pr: str, head: str, main: str) -> dict[str, str]:
    return _protected(pr, head, main)[0]


def _protected(pr: str, head: str, main: str, bases: tuple[str, ...] = ()) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """(protected blobs, every changed file, Core's execution inputs) of the PR at HEAD against MAIN."""
    count = _snapshot(pr, head, main, bases)
    changed = _changed(pr, count)
    protected = importlib.import_module("steuermaschine_heinzel.native.protected")
    plan, absent = _raw("scripts/focused_plan.py", main)
    if plan is None and not absent:
        raise ValueError(f"cannot read Core's scripts/focused_plan.py at main {main[:8]}: its protected files are unknown")
    inputs = protected.execution_inputs(plan)
    found = protected.matches(list(changed), inputs)
    if "pyproject.toml" in changed and protected.pyproject_weakens(_raw("pyproject.toml", main)[0], _raw("pyproject.toml", head)[0]):
        found.add("pyproject.toml")
    if _snapshot(pr, head, main, bases) != count:
        raise ValueError("PR file inventory changed during collection")
    return {name: changed[name] for name in found}, changed, inputs


def read_changes(pr: str, head: str, main: str) -> tuple[dict[str, str], set[str]]:
    """(every file the PR changes at HEAD against MAIN, Core's execution inputs). Raises ValueError."""
    return _protected(pr, head, main)[1:]


def obligated(head: str) -> bool:
    """HEAD's local check left the whole suite to PR CI (full_pr.required). An unreadable receipt reads as False here
    only: the arm and the merge train read it again and refuse on it, so nothing merges on this answer."""
    from . import full_pr

    try:
        return bool(full_pr.required(head))
    except Exception:  # noqa: BLE001 - see the docstring: the merge paths fail closed on the same read
        return False


def unprovable_inputs(head: str, changed: dict[str, str], main: str, plan_inputs: set[str]) -> list[str]:
    """The files of Core's full PR execution inputs that HEAD changes, when its local check left the whole suite to PR
    CI (full_pr.required). Core then accepts the PR run as evidence only with a reviewed full-PR record in its focused
    registry, which sm does not write, so no operator authorization makes such a head mergeable. [] otherwise."""
    if not obligated(head):
        return []
    gate, absent = _raw("scripts/focused_gate.py", main)
    if gate is None and not absent:
        raise ValueError(f"Core's scripts/focused_gate.py at main {main[:8]} is unreadable: its full PR execution inputs are unknown")
    protected = importlib.import_module("steuermaschine_heinzel.native.protected")
    return sorted(set(changed) & protected.full_execution_inputs(gate, plan_inputs))


def unprovable_text(pr: str, head: str, paths: list[str]) -> str:
    """One line: why the queue refuses a head whose full PR evidence Core rejects, and what clears it."""
    return (f"#{pr} ({head[:8]}) changes {', '.join(paths)}, an execution input of Core's full PR check, and its local "
            f"check left the whole suite to PR CI: {FULL_PR_MARK} (--authorize-guard does not cover it); "
            "drop that change from the PR, or the maintainer decides on a reviewed full-PR record")


def queue_gap(pr: str, head: str) -> str:
    """At `queue add`: '' unless HEAD is known never to merge because Core rejects its full PR evidence
    (`unprovable_inputs`); unreadable facts of an obligated head are named, never read as clear."""
    if not obligated(head):
        return ""
    try:
        pull = hzlib.ghj("api", f"repos/{hzlib.CORE}/pulls/{pr}", default={}) or {}
        base = ((pull.get("base") or {}).get("sha") or "") if isinstance(pull, dict) else ""
        if len(base) != 40:
            raise ValueError("the PR base is unreadable")
        _blobs, changed, inputs = _protected(pr, head, base)
        paths = unprovable_inputs(head, changed, base, inputs)
    except Exception as error:  # noqa: BLE001 - fail closed: an obligated head with unreadable facts is not queued
        return f"#{pr} ({head[:8]}) left the whole suite to PR CI, and whether Core accepts that evidence is unknown: {error}"
    return unprovable_text(pr, head, paths) if paths else ""


def covered(blobs: dict[str, str], authorized_blobs: dict[str, str] | None) -> bool:
    """Every protected file of BLOBS (path: blob) is byte-identical to one an operator authorization covers."""
    return bool(blobs) and isinstance(authorized_blobs, dict) and all(authorized_blobs.get(path) == blob for path, blob in blobs.items())


BUMPED: dict[str, str] = {}  # PR -> the evidence its last `gap` passed on, when main had gained only release bumps


def _bumped(pr: str, head: str, main: str, compare: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    """(evidence, bases) when the diverged HEAD's checks still count: main gained only pure rc bumps (bump_gain), and the PR
    changes no release file and merges without conflict.

    Raises:
        ValueError: They do not count, or it cannot be read.
    """
    from . import core_facts, full_pr

    def get(path: str) -> Any:
        return hzlib.ghj("api", f"repos/{hzlib.CORE}/{path}", default=None)

    evidence, bases = bump_gain.gained(get, compare, main, core_facts.safe(main))
    if full_pr.required(head):
        raise ValueError("its local check left the whole suite to PR CI, whose proof is bound to main's tip")
    if hit := bump_gain.touched(_changed(pr, _snapshot(pr, head, main, bases))):
        raise ValueError(f"{evidence}, and the PR changes {', '.join(hit)} too")
    pull = get(f"pulls/{pr}")
    if not isinstance(pull, dict) or (pull.get("head") or {}).get("sha") != head or pull.get("mergeable") is False:
        raise ValueError(f"{evidence}, and the PR conflicts with main or is unreadable")
    if pull.get("mergeable") is not True:  # GitHub computes it on the first read after main moved: "cannot" waits one tick
        raise ValueError(f"{evidence}, and GitHub cannot say yet whether the PR merges without conflict")
    return evidence, bases


def gap(pr: str, head: str = "", *, authorized_base: str = "", authorized_blobs: dict[str, str] | None = None,
        bumps: bool = True) -> str:
    """'' when the merge rule holds for the pinned head of PR, else the refusal reason (always starting with PREFIX).
    Protected changes need a verdict or a revalidated operator authorization for this head and base; a batch PR's need
    AUTHORIZED_BLOBS: its members' authorized protected files, matched path and blob (`batch_queue.covered_blobs`).
    A PR that edits the workflows can add a job with a required check's name, so green checks alone are insufficient.
    A pass remembers the main tip it compared; `moved` reads main again before the merge.
    A review or authorization is given for the exact head, which a bump of main leaves alone: an authorization whose base
    (AUTHORIZED_BASE) is the PR's merge base or one of the bumps still holds. Only a head whose full PR proof is bound to
    main's tip stays diverged over a bump (`_bumped`). BUMPS False: the authorization itself could not be confirmed, so a
    diverged head is updated and its own diff read again (`sm pr update`)."""
    forget(pr)
    BUMPED.pop(str(pr), None)
    bases: tuple[str, ...] = ()
    try:
        info = hzlib.ghj("pr", "view", pr, "-R", hzlib.CORE, "--json", "headRefOid,statusCheckRollup", default={}) or {}
        current = info.get("headRefOid", "") if isinstance(info, dict) else ""
        head = head or current
        main = main_tip()
        if len(head) != 40 or len(main) != 40:
            return f"{PREFIX}: cannot check #{pr}: its head or main is unreadable"
        if current != head:
            return f"{PREFIX}: #{pr} is at {current[:8] or '?'}, not the pinned head {head[:8]}: ship it again"
        required = required_checks()
        if required is None:
            return f"{PREFIX}: cannot read the required status checks of main's ruleset (unreadable or none): nothing is merged on a guess"
        rollup = hzlib.latest_checks(info.get("statusCheckRollup") or [])
        green = {c.get("name") or c.get("context") for c in rollup if c.get("conclusion") == "SUCCESS" or c.get("state") == "SUCCESS"}
        if missing := sorted(required - green):
            return f"{PREFIX}: #{pr} ({head[:8]}): required checks not green: {', '.join(missing)}"
        compare = hzlib.ghj("api", f"repos/{hzlib.CORE}/compare/{main}...{head}", default={}) or {}
        if compare.get("status") not in ("ahead", "identical"):
            why = ""
            try:
                if not bumps:
                    raise ValueError("its operator authorization changed or is unreadable")
                BUMPED[str(pr)], bases = _bumped(pr, head, main, compare)
            except Exception as error:  # noqa: BLE001 - fail closed: not proven to be bumps alone, so it stays diverged
                why = f"; its checks do not carry over: {error}"
            if not bases:
                return (f"{PREFIX}: #{pr} ({head[:8]}) is {compare.get('status') or 'unreadable'} against main {main[:8]}: "
                        f"update the branch and let CI test it again{why}")
        blobs, changed, inputs = _protected(pr, head, main, bases)
        if paths := unprovable_inputs(head, changed, main, inputs):
            return f"{PREFIX}: {unprovable_text(pr, head, paths)}"
    except Exception as error:  # noqa: BLE001 - fail closed: every error is a named refusal
        return f"{PREFIX}: cannot check #{pr}: {error}"
    authorized = (authorized_base in (main, *bases) or covered(blobs, authorized_blobs)) and not hzlib.requires_independent_review(hzlib.CORE)
    if blobs and not authorized and (reason := _verdict(head, blobs, release_scope(pr, main), str(pr))):
        way = "" if hzlib.requires_independent_review(hzlib.CORE) else "; a batch PR is never authorized itself: its members go alone" if authorized_blobs else (
            f"; no review is required here: sm queue add {pr} --expected-head {head} --authorize-guard REASON "
            "(a PR queued with --fixes-main or a main-failure lane keeps those options and adds --authorize-guard REASON: its lane head is the pin)")
        return f"{PREFIX}: #{pr} ({head[:8]}): {reason}{way}"
    _checked[str(pr)] = main
    return ""
