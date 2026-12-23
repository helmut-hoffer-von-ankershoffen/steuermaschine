"""The full local unit and integration suite of one Core tree, and its receipt: `sm check --suite`, and in `sm ship` only
where it is needed or asked for.

A pull request that gets Core's full CI run needs no suite here before: that run is the proof, on every merge. On 21 and 22
Dec 2026 a suite before each of 58 pushes would have found 7 of 23 red runs early, for 10 minutes each, one at a time. CI
narrows a small change to the tests it can affect, though; for such a head the suite runs here before the push
(`full_ci_run` asks Core's own selector). `sm ship --suite local` runs it by choice. One suite runs at a time on a machine (a lock
of its own, which names its holder), in the heavy lane of the run lock, and none starts while a release needs this
machine's cores (`release_at_work`). What the evidence is: `check_lib/suite.py`.

The run gets only a short list of the caller's variables (`environment`), and starts only when the worktree's environment,
seen with the same variables, is the one its lockfile names.

A failed test is run again alone, once. Passes it, the suite counts and the sighting goes to the ledger
(`flakes_lib/ledger.py`) and to the test's one bead; fails it again, the head is refused. A test that needs this in two
full runs of one branch in a row is no flake: it depends on the order or on what this change does to it, and is
refused; unless the ledger saw it on another branch in the last days, for then the fault is not this branch's. Neither the suite nor the second
run is repeated on the same tree afterwards, except by `--rerun-flaky REASON` (once, recorded).

The writers' lock is held only while a suite writes (its start, its receipt, the ledger): it is given back while the tests
run and while the suite waits. So the live sm may be switched under a running suite. Its receipt is kept by tree and
command, which the new version reads too; with another suite command there it finds none and says that it runs one.
"""

from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from steuermaschine import USAGE, WAITING
from steuermaschine.config import child_environment
from steuermaschine.engine import Refuse, Wait
from steuermaschine.models import Model
from steuermaschine.native import writers_paused
from steuermaschine.protocols import Busy

from .. import state as statedir
from . import preflight as _preflight
from .check_lib import suite
from .flakes_lib import ledger
from .startload import start_load

LOCK = "heinzel.suite"
POLL_SECONDS = 10.0
ALONE_SECONDS = 150  # one test by itself
ALONE_WAIT = 600  # for a fast slot of the run lock
BEAD = "heinzel.flaky.bead"  # state store: the one bead of a flaky test, by test


class SuiteSettings(BaseModel):
    """The full local suite that `sm ship` asks for, a mixin of the plugin's table."""

    suite_command: list[str] = Field(
        ["uv", "run", "--no-sync", "python", "-m", "pytest", "-q", "-n", "6", "-p", "no:cacheprovider", "tests/unit", "tests/integration",
         "-m", "(unit or integration) and not perf", "--deselect", "tests/integration/e2e_lane_partition_test.py"],
        description="The full unit and integration suite of the core repository, run from the worktree before `sm ship` pushes a code change; it must "
                    "contain the word pytest. Empty: `sm ship` asks for no suite.")
    suite_environment_check: list[str] = Field(["uv", "sync", "--locked", "--check", "--offline", "--inexact"], description="Run in the worktree before the suite: it "
                                               "must succeed, else the environment is not the one the lockfile names and the suite would prove nothing.")
    suite_timeout_seconds: int = Field(1500, ge=60, description="The suite is stopped after this long; it then proves nothing.")
    suite_wait_seconds: int = Field(3600, ge=1, description="How long a suite waits for the one before it and for the heavy lane of the run lock; then exit 75.")


class SuiteCheck(Model):
    """The suite evidence of one tree: a receipt (written now or earlier), or why none is needed."""

    worktree: str
    head: str = ""
    tree: str = ""
    needed: bool = True
    reused: bool = False
    passed: int = 0
    seconds: float = 0.0
    load: float = 0.0
    flaky: list[str] = []
    left_to_ci: list[str] = []
    note: str = ""

    @property
    def exit_code(self) -> int:
        return 0

    def line(self) -> str:
        if not self.needed:
            return f"no suite needed: {self.note}"
        return (f"{self.passed} unit and integration tests passed on tree {self.tree[:12]}" + (" (receipt reused)" if self.reused else f" in {self.seconds:.0f} s")
                + (f"; flaky, passed alone: {', '.join(self.flaky)}" if self.flaky else "")
                + (f"; left to CI: {', '.join(self.left_to_ci)}" if self.left_to_ci else ""))

    def render(self) -> list[str]:
        return [self.line()]


def setting(rt: Any, name: str) -> Any:
    value = rt.settings.get(name) if rt.settings else None
    return SuiteSettings.model_fields[name].default if value is None else value


def _git(commands: Any, wt: Path, *args: str) -> str:
    done = commands.run(["git", "-C", str(wt), *args], timeout=60)
    if done.rc:
        raise Refuse(f"cannot read the tree of {wt}: {(done.err or done.out).strip()[:200]}", f"git -C {wt} status")
    return str(done.out).strip()


def state_of(commands: Any, wt: Path) -> tuple[str, str, str]:
    """(HEAD, its tree, the uncommitted paths)."""
    return _git(commands, wt, "rev-parse", "HEAD"), _git(commands, wt, "rev-parse", "HEAD^{tree}"), _git(commands, wt, "status", "--porcelain")


def receipt(store: Any, commands: Any, wt: Path, command: Sequence[str]) -> dict[str, Any] | None:
    """The suite receipt of exactly what is in WT: none with uncommitted paths, for another command, or when unreadable."""
    if not command:
        return None
    try:
        _head, tree, dirty = state_of(commands, wt)
        found = None if dirty else store.get_receipt(suite.RECEIPT, suite.key(tree, command))
    except (Refuse, OSError, ValueError):
        return None
    return found if isinstance(found, dict) and found.get("tree") == tree else None


def of_receipt(wt: Path, found: dict[str, Any], head: str = "") -> SuiteCheck:
    return SuiteCheck(worktree=str(wt), head=head or str(found.get("head") or ""), tree=str(found["tree"]), reused=True, passed=int(found.get("passed") or 0),
                      seconds=float(found.get("seconds") or 0), load=float(found.get("load") or 0), flaky=list(found.get("flaky") or []),
                      left_to_ci=list(found.get("left_to_ci") or []))


@contextmanager
def one_at_a_time(rt: Any, wait: float, wt: Path) -> Iterator[None]:
    """The machine's one suite slot; while another suite has it, one line says whose it is. Raises Wait after WAIT seconds.
    The suite of a repair that goes first takes none: a suite that it keeps from the heavy lane stands there with the slot in its
    hand, and both would wait for each other. The heavy lane bounds it all the same."""
    from .lock import lock_of

    if lock_of().goes_first(str(wt)):
        yield
        return
    clock, told = rt.providers.clock, ""
    until = clock.now() + wait
    while True:
        try:
            slot = rt.providers.store.lock(LOCK)
            slot.__enter__()
            break
        except Busy as busy:
            who = busy.holder or "another run"
            if clock.now() + POLL_SECONDS > until:
                raise Wait(f"the full suite of {who} is still running", "the suite before this one; run the same command again") from None
            if who != told:
                rt.say(f"suite: waits for the full suite of {who}")
                told = who
            with writers_paused():
                clock.sleep(POLL_SECONDS)
    try:
        yield
    finally:
        slot.__exit__(None, None, None)


def release_at_work(rt: Any) -> str:
    """What of a release needs this machine's cores right now, '' when nothing: the TestFlight step archives (its receipt
    says so; its lock alone does not, it is held through the wait for the publish, the upload and the questions to Apple), or
    a step of a cut or drive (an exclusive run of the run lock) runs or waits. Unreadable says nothing: the run lock
    itself still lets no suite start beside an exclusive run."""
    from .lock import lock_of
    from .rc_timer import lock_held
    from .release_lib import ios

    if lock_held(statedir.path("ios") / "work" / "ios.lock") and (version := ios.archiving(statedir.root(), rt.providers.clock.now())):
        return f"the TestFlight step archives the iPhone app of {version}"
    return str(lock_of().exclusive_claim())


def yield_to_release(rt: Any, wait: float) -> None:
    """Wait until no release step runs or waits here: a suite would raise the load that step waits for. Raises Wait."""
    clock, told = rt.providers.clock, ""
    until = clock.now() + wait
    while busy := release_at_work(rt):
        if clock.now() + POLL_SECONDS > until:
            raise Wait(f"no suite starts beside a release: {busy}", "the release step on this machine; run the same command again")
        if busy != told:
            rt.say(f"suite: waits for the release: {busy}")
            told = busy
        with writers_paused():
            clock.sleep(POLL_SECONDS)


def full_ci_run(rt: Any, wt: Path) -> tuple[bool, str]:
    """(whether the pull request of the head in WT gets Core's full CI run, why): the answer of Core's own selector in this very
    worktree, as its CI asks it. What does not answer is no full run: the suite then runs here, as it always did."""
    done = rt.providers.commands.run(["git", "-C", str(wt), "merge-base", "origin/main", "HEAD"], timeout=60)
    base = str(done.out).strip()
    if done.rc or not base:
        return False, "the commit its change starts at cannot be read"
    asked = rt.providers.commands.run(["uv", "run", "--no-project", "--no-build", "--python", "3.15", "python", "-c", suite.ASK_CI, base],
                                      cwd=str(wt), timeout=300, env=environment())
    try:
        found = json.loads(str(asked.out).strip().splitlines()[-1]) if asked.rc == 0 else {}
        full, why = found["full"], str(found["why"])
    except (ValueError, IndexError, KeyError, TypeError):
        return False, f"Core's selector (scripts/ci_focus.py) does not say what its CI runs: {(asked.err or asked.out).strip()[-160:] or 'no answer'}"
    return full is True, why


def failed_here(rt: Any, wt: Path) -> bool:
    """The suite of exactly this tree ran here and was red."""
    _head, tree, _dirty = state_of(rt.providers.commands, wt)
    row = rt.providers.store.load(suite.FAILED, suite.key(tree, [str(word) for word in setting(rt, "suite_command")]))
    return bool((row or {}).get("failures"))


def leave_to_ci(rt: Any, wt: Path, reason: str) -> str:
    """Record that this commit's suite is left to its pull request's CI. It is no receipt: the push hook runs everything.
    Tests that failed in this tree's suite here are named, in the record and in the line."""
    head, tree, dirty = state_of(rt.providers.commands, wt)
    if dirty:
        raise Refuse(f"{wt} has uncommitted paths: the record is for a commit", f"git -C {wt} status")
    red = rt.providers.store.load(suite.FAILED, suite.key(tree, [str(word) for word in setting(rt, "suite_command")])) or {}
    row = {"tree": tree, "reason": reason, "at": rt.providers.clock.now(), "failed": [str(failure["test"]) for failure in red.get("failures") or []]}
    rt.providers.store.save(suite.LEFT, head, row)
    return f"the full suite is left to CI: {suite.why_left(row)}"


def left_to_ci(store: Any, head: str) -> str:
    """The reason the suite of commit HEAD was left to CI, '' when it was not."""
    return suite.why_left(store.load(suite.LEFT, head))


def _read(report: Path) -> suite.Outcome | None:
    try:
        return suite.read(report)
    except (OSError, ET.ParseError, ValueError):
        return None


def _refused(wt: Path, failures: Sequence[Any], why: str) -> Refuse:
    return Refuse(f"NOT READY: {why}:\n{suite.shown(failures)}",
                  f'fix the tests in one commit, then: sm ship {wt} --live   (only the machine\'s load failed them: sm check {wt} --suite --rerun-flaky "REASON")')


def full_run(rt: Any, wt: Path, command: list[str], name: str, reason: str) -> dict[str, Any]:
    """Run the suite; the record of a run whose every test ended: passed, seconds, load, failures (none: green)."""
    from .check import isolated_gate

    folder = statedir.path("suite")
    folder.mkdir(parents=True, exist_ok=True)
    check = [str(word) for word in setting(rt, "suite_environment_check")]
    with writers_paused():
        synced = rt.providers.commands.run(check, cwd=str(wt), timeout=300, env=environment()) if check else None
    if synced is not None and synced.rc:
        raise Refuse(f"NOT READY: the environment of {wt} is not the one its uv.lock names, so the suite would test other packages: "
                     f"{(synced.err or synced.out).strip()[-300:]}", f"(cd {wt} && uv sync --locked), then sm ship {wt} --live")
    report = folder / f"{name}.xml"
    report.unlink(missing_ok=True)
    clock = rt.providers.clock
    load, began_at = start_load(rt.settings, rt.providers.commands), suite.began(rt.providers.store)
    hint = f'sm check {wt} --suite --rerun-flaky "REASON" (once per tree, the reason is recorded)'
    if began_at is None:
        rt.providers.store.save(suite.BEGAN, "at", {"at": clock.now()})
    rt.say(f"suite: the full unit and integration suite of {wt.name} (about 5 to 8 minutes; the run lock says what it waits for)")
    started = clock.now()
    with isolated_gate(_preflight.gated(False, True, int(setting(rt, "suite_timeout_seconds")), rerun_flaky=reason, rerun_hint=hint,
                                        environ=environment(), max_wait=int(setting(rt, "suite_wait_seconds")))) as gate, \
            writers_paused():  # the tests write nothing of sm's state, and they run for minutes
        rc, output = gate(suite.argv(command, wt, report), cwd=wt)
    if rc == WAITING:
        raise Wait(f"the full suite did not start: {output.strip()[-400:]}", "the heavy lane of the run lock; run the same command again")
    found = _read(report)
    if why := suite.unfinished(rc, output, found):
        raise Refuse(f"NOT READY: the full suite proves nothing: {why}\n{_preflight.head.tail(output)}"
                     + (f"\nfailed before that:\n{suite.shown(found.failures)}" if found and found.failures else ""), f"sm ship {wt} --live")
    assert found is not None  # unfinished() names a missing report
    return {"passed": found.passed, "seconds": round(clock.now() - started, 1), "load": round(load, 1), "at": clock.now(),
            "failures": [f.__dict__ for f in found.failures], "retried": False}


def again_alone(rt: Any, wt: Path, command: list[str], name: str, failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run each failed test by itself, once; the ones that fail again. No slot raises Wait: nothing is decided then."""
    from .check import isolated_gate

    still = []
    report = statedir.path("suite") / f"{name}.alone.xml"
    with isolated_gate(_preflight.gated(False, False, ALONE_SECONDS, max_wait=ALONE_WAIT, environ=environment())) as gate:
        for failure in failures:
            report.unlink(missing_ok=True)
            with writers_paused():
                rc, output = gate(suite.alone(command, failure["test"], report), cwd=wt)
            if rc == WAITING:
                raise Wait(f"the second run of {failure['test']} did not start: {output.strip()[-300:]}", "a fast slot of the run lock; run the same command again")
            found = _read(report)
            if rc or found is None or found.failures or not found.passed:
                again = next((f.message for f in found.failures), "") if found else ""
                still.append({**failure, "message": again or failure.get("message") or output.strip()[-200:]})
    return still


def _call(path: str, **options: Any) -> Any:
    """A native command by its path, through the registry: an import would widen what this module reaches."""
    from steuermaschine.native import call, runtime

    return call(next(c for c in runtime().commands() if getattr(c, "path", "") == path), **options)


def bead_of(rt: Any, row: dict[str, Any], count: int) -> str:
    """The test's one bead: a note on the open one, else a new one. Never stops a ship: a failure is one line."""
    store, test = rt.providers.store, str(row["test"])
    known = str((store.load(BEAD, test) or {}).get("bead") or "")
    where = row.get("where") or "the full suite"
    seen = f"failed in {where}, passed when it ran again: load {row['load']:.0f}, {row['seconds']:.1f} s, tree {row['tree'][:12]}; {row['message'] or 'no message'}"[:600]
    try:
        if known and "CLOSED" not in str(_call("beads tasks show", bead=known).text).partition("\n")[0].upper():
            _call("beads tasks note", bead=known, text=f"seen {count} times in {ledger.DAYS} days; {seen}")
            return known
        title = f"Flaky test {test.removeprefix('tests/')}"  # no `word:` prefix: the tracker refuses one
        added = _call("beads tasks add", title=title if len(title) <= 110 else f"{title[:98]}~{abs(hash_of(test)):x}"[:110], kind="bug", priority="2", size="s", repo="core",
                      area="ci", tag="flaky", sev="minor", by="script", via="ci", source=test,
                      description=f"{test} {seen}", repro=[f"run the full unit and integration suite at a load of {row['load']:.0f}"],
                      expected="The test passes at any load", actual=row["message"] or "it failed once and passed alone")
        store.save(BEAD, test, {"bead": added.bead})
        return str(added.bead)
    except Exception as error:  # the tracker is extra: the ledger has the sighting
        rt.say(f"suite: no bead was written for {test}: {str(error).splitlines()[0][:200] if str(error) else type(error).__name__}")
        return known


def hash_of(text: str) -> int:
    import zlib

    return zlib.crc32(text.encode())


def environment() -> dict[str, str]:
    """The one environment of the lockfile check, the suite and a second run."""
    everything = child_environment()
    return {name: everything[name] for name in suite.ENVIRONMENT if name in everything}


def branch_of(rt: Any, wt: Path) -> str:
    """The branch of WT: its commits are one family of trees. Without a branch, the worktree itself."""
    done = rt.providers.commands.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], timeout=30)
    name = str(done.out).strip() if done.rc == 0 else ""
    return name if name and name != "HEAD" else f"detached:{wt.name}"


def record_flaky(rt: Any, wt: Path, head: str, tree: str, record: dict[str, Any]) -> None:
    path, now = statedir.path(ledger.FILE), rt.providers.clock.now()
    branch = branch_of(rt, wt)
    for failure in record["failures"]:
        row = {"at": now, "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "test": failure["test"], "seconds": float(failure.get("seconds") or 0),
               "message": str(failure.get("message") or ""), "load": float(record["load"]), "tree": tree, "head": head,
               "branch": branch}
        if record.get("where"):
            row["where"] = record["where"]
        count = 1 + sum(1 for seen in ledger.rows(path) if seen["test"] == row["test"] and now - seen["at"] <= ledger.DAYS * 86400)
        ledger.append(path, {**row, "bead": bead_of(rt, row, count)})
        rt.say(f"flaky, recorded: {row['test']} ({count}x in {ledger.DAYS} days)")


def run(rt: Any, wt: Path, own_only: str, reason: str = "") -> SuiteCheck:
    """The suite evidence of the head of WT. OWN_ONLY: why its changed paths need only their own suites ('': they need this one).

    Raises:
        Refuse: A test failed twice, too many failed, the run proves nothing, or the tree is not a clean commit.
        Wait: No slot in time; nothing is decided and the same command continues.
    """
    commands, store = rt.providers.commands, rt.providers.store
    command = [str(word) for word in setting(rt, "suite_command")]
    head, tree, dirty = state_of(commands, wt)
    if not command or own_only:
        return SuiteCheck(worktree=str(wt), head=head, tree=tree, needed=False, note=own_only or "no suite is configured (setting suite_command)")
    if "pytest" not in command:
        raise Refuse("the setting suite_command does not contain the word pytest", "sm self config", code=USAGE)
    if dirty:
        raise Refuse(f"{wt} has uncommitted paths (first: {dirty.splitlines()[0].strip()}): the suite's receipt is for a commit's tree", f"git -C {wt} status")
    name = suite.key(tree, command)
    if found := receipt(store, commands, wt, command):
        return of_receipt(wt, found, head)
    with one_at_a_time(rt, float(setting(rt, "suite_wait_seconds")), wt):
        if found := receipt(store, commands, wt, command):  # the suite this one waited for had the same tree
            return of_receipt(wt, found, head)
        record = store.load(suite.FAILED, name)
        if record and record.get("retried") and not reason:
            raise _refused(wt, record["failures"], f"the full suite already failed on this tree ({len(record['failures'])} test(s)); nothing changed since")
        if not record or record.get("retried"):
            yield_to_release(rt, float(setting(rt, "suite_wait_seconds")))
            record = full_run(rt, wt, command, name, reason)
            if record["failures"]:
                store.save(suite.FAILED, name, record)
        failures = record["failures"]
        if len(failures) > suite.MAX_RETRY:
            store.save(suite.FAILED, name, {**record, "retried": True})
            raise _refused(wt, failures, f"{len(failures)} tests failed in the full suite")
        if failures:
            rt.say(f"suite: {len(failures)} test(s) failed; each runs once more, alone")
            if still := again_alone(rt, wt, command, name, failures):
                store.save(suite.FAILED, name, {**record, "failures": still, "retried": True})
                raise _refused(wt, still, f"{len(still)} test(s) failed in the full suite and again alone")
        family, only_alone = branch_of(rt, wt), [failure["test"] for failure in failures]
        now = rt.providers.clock.now()
        elsewhere = {row["test"] for row in ledger.rows(statedir.path(ledger.FILE)) if row.get("branch") != family and now - row["at"] <= ledger.DAYS * 86400}
        before = set((store.load(suite.LAST, family) or {}).get("tests") or []) - elsewhere
        store.save(suite.LAST, family, {"tests": only_alone, "tree": tree})
        if repeated := [{**failure, "message": f"depends on order: {failure.get('message') or 'no message'}"} for failure in failures if failure["test"] in before]:
            store.save(suite.FAILED, name, {**record, "failures": repeated, "retried": True})
            raise _refused(wt, repeated, f"{len(repeated)} test(s) failed in two full runs of {family} in a row and passed only alone: not flaky, "
                                         "they depend on the order or on another test")
        if state_of(commands, wt) != (head, tree, ""):
            raise Refuse(f"{wt} changed while the suite ran: no receipt", f"git -C {wt} status, then sm ship {wt} --live")
        flaky = only_alone
        row = {"tree": tree, "head": head, "command": command, "at": rt.providers.clock.now(), "passed": record["passed"] + len(flaky), "seconds": record["seconds"],
               "load": record["load"], "flaky": flaky, "left_to_ci": suite.left_out(command, wt),
               "uv_lock": _git(commands, wt, "rev-parse", "HEAD:uv.lock"), **({"rerun_flaky": reason} if reason else {})}
        with suppress(FileExistsError):
            store.put_receipt(suite.RECEIPT, name, row)
        store.save(suite.HEADS, head, {"tree": tree})
        if failures:
            record_flaky(rt, wt, head, tree, record)
            store.delete(suite.FAILED, name)
    return of_receipt(wt, row, head).model_copy(update={"reused": False})
