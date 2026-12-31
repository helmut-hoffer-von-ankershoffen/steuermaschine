"""`sm check`: the cheap checks of exactly what one Core head changes, before any review or push, and the receipt.

The checks are `check_lib/cheap.py`; what belongs to a changed path comes from Core at the commit (its selector, as
`sm head select` reads it, its hook and its standards list). This module is the command layer: the options, the result model,
the binding to this call's providers, and the one write: a green run on a clean tree writes the check receipt of the
commit (`steuermaschine.verdicts.record_check`), which `sm review verdict --approve` asks for when a digest binds
that commit.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from shlex import join, quote
from typing import Any, Literal

import typer
from pydantic import BaseModel, Field

from steuermaschine import INTERNAL, USAGE, background, verdicts
from steuermaschine.config import child_environment, environment, user_config
from steuermaschine.engine import Refuse, Wait
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime, writers_paused
from steuermaschine.preflight import SKIP, PreflightReport, Step

from .. import state as statedir
from . import affected, gallery_sync, lock, startload, suite
from . import preflight as _preflight
from .affected_lib import select
from .check_lib import budget, cheap, parts, patient, remote, required, slots, sm_repo
from .check_lib import suite as evidence
from .lock_lib.machine import machine
from .preflight_lib import head
from .startload import start_load

SUMMARY_KIND = "heinzel.check.summary"  # state store: the last report per head, green or not, keyed by the commit
HOOK_SCRIPT = "scripts/scoped_checks.py"  # Core's pre-push check, which `--push-hook` runs here or on the validation host


class CheckSettings(BaseModel):
    """Where `sm check` and Core's pre-push checks run, a mixin of the plugin's table."""

    validate_host: str | None = Field(None, description="The ssh host (an alias with key login) that `sm check` and Core's pre-push checks run on: "
                                                         "the exact tree of the worktree goes there and the output streams back. None: this machine. "
                                                         "An unreachable host runs the checks here and says so; --local always runs here.")
    validate_setup: str = Field("make install", description="The command that installs a worktree's dependencies on the validation host, run there "
                                                            "when a lock or build file changed.")
    validate_workers: int | None = Field(None, ge=1, description="At most this many pytest-xdist workers (`-n auto`) on the validation host; "
                                                                 "none: half the host's cores. Everything there runs at background priority.")
    validate_priority: Literal["utility", "background"] = Field("utility", description="How politely runs on the validation host are scheduled, "
                                                                "always with nice 10: utility (taskpolicy -c utility: below the host's interactive work, all "
                                                                "cores) or background (taskpolicy -b: efficiency cores and throttled I/O, much slower).")
    check_low_priority: Literal["auto", "on", "off"] = Field("auto", description="Whether the commands a local `sm check` starts (lint, types, "
                                                              "web, installs; never pytest, which gets at most 4 workers while a runner VM works) "
                                                              "run under `taskpolicy -c utility`, below runner VMs: auto = only where "
                                                              "tart is installed (/opt/homebrew/bin, /usr/local/bin, PATH) or the gh-vm-runner folder "
                                                              "exists; never on hosted runners or in VM guests. No taskpolicy: they run as is. Cost: "
                                                              "under saturation the VMs get about 3.5 times the CPU per process, so these run about 3 "
                                                              "times slower on a busy host; the budget then names the clamp (exit 75, not a failure).")
    validate_wheels: Path | None = Field(None, description="The folder of the sm wheels installed on the validation host to run `sm check` there; "
                                                           "none: the wheels of the stable release this sm runs from.")


def tests_counts(steps: list[Any]) -> dict[str, int]:
    """How many of the selected test files ran here (the receipt says it, `sm review verdict --approve` prints it)."""
    data: dict[str, Any] = next((s.data for s in steps if s.name == "tests" and "tests_selected" in s.data), {})
    return {"tests_ran": int(data["tests_ran"]), "tests_selected": int(data["tests_selected"])} if data else {}


def tests_left_out(steps: list[Any]) -> dict[str, list[str]]:
    """The selected test files that did not fit the time, every one by name: the receipt keeps them, the lines above only the first."""
    return next(({"tests_left_out": list(s.data["left_out"])} for s in steps if s.name == "tests" and s.data.get("left_out")), {})


class HeadCheck(PreflightReport):
    """The cheap checks of one head. `receipt` is True when this commit now has its check receipt."""

    command: str = "sm check"
    generated_at: str = ""
    worktree: str = ""
    head: str = ""
    branch: str = ""
    base: str = ""  # the commit the head is compared with: its merge-base with the base ref
    selector: str = ""
    changed: int = 0
    receipt: bool = False
    receipt_note: str = ""
    deferred: str = ""  # why part of the run, or all of it, is left to CI ("": nothing is)
    ci_must_run: list[str] = []  # what PR CI must run because it did not run here
    requires_full_pr: bool = False  # an exact selection left tests out: the receipt says PR CI must run them all
    host: str = ""  # the validation host the checks ran on ("": this machine)
    tree: str = ""  # the tree object of the worktree the host checked (validated there; "": checked here)
    host_priority: str = ""  # how the run was scheduled there
    host_workers: int = 0  # the cap of pytest-xdist's workers there
    ran: list[list[str]] = []  # the hook's commands that passed, word for word
    test_files: list[str] = []  # the Python test files that ran whole and passed
    taken_over: list[str] = []  # the commands that did not run again: they passed in an earlier check of the same commit
    since: float = 0.0  # when the oldest of them passed

    def render(self) -> list[str]:
        out = [*super().render()]
        if self.host:
            out.append(f"ran on {self.host} ({self.host_priority}, at most {self.host_workers} test workers): tree {self.tree} of this worktree "
                       f"(log paths above are on {self.host})")
        if self.deferred or self.ci_must_run:
            out.append(f"deferred to CI: {self.deferred or 'part of the run'}; CI must run: {', '.join(self.ci_must_run) or 'nothing more'}")
        return [*out, f"receipt: {self.receipt_note}"]


def rerun_hint(wt: object) -> str:
    """How a check that the run lock refuses as a repeat is run once more: named in the lock's refusal."""
    return f'sm check {wt} --rerun-flaky "REASON" (then sm ship again; once per tree, the reason is recorded)'


def bound(rt: Any, wt: Path, base: str, allow_full: bool = False, full: bool = False, rerun_flaky: str = "") -> cheap.Ctx:
    """The context of one run: the shared wiring, with the merge-base as the base (what the head itself changes)."""
    inner = _preflight.bound(rt, wt, allow_full or full, full, None if full else cheap.FAST_SECONDS, rerun_flaky=rerun_flaky, rerun_hint=rerun_hint(wt))
    c = cheap.Ctx(full=full, wt=wt, standards=inner.standards, sh=inner.sh, gate=inner.gate)
    c.sha = c.git("rev-parse", "HEAD")[1].strip()
    rc, merge_base = c.git("merge-base", base, "HEAD")
    if rc != 0 or not c.sha or not merge_base.strip():
        raise Refuse(f"{wt} has no merge-base with {base}: is it a git worktree with that ref?", f"git -C {wt} fetch origin", code=USAGE)
    c.base_sha = merge_base.strip().split()[0]
    head.bind(c.base_sha)
    branch = c.git("rev-parse", "--abbrev-ref", "HEAD")[1].strip()
    c.branch = "" if branch == "HEAD" else branch
    return c


def paused(gate: _preflight.Shell) -> _preflight.Shell:
    """GATE without the writers' lock while a command queues and runs, as in the suite: neither writes state (native.writers_paused)."""

    def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        with writers_paused():
            return gate(cmd, cwd=cwd, env=env)

    return run


SPAWN = background.spawn_detached  # a test replaces it


def discard(root: str) -> None:
    """Delete ROOT without making the caller wait: six workers' test homes took minutes. ROOT is renamed at once (it is gone for
    everybody, and a next check never meets it), a detached `rm` at low priority removes the files; when that cannot start, they go here."""
    gone = f"{root}.gone"
    try:
        os.rename(root, gone)
    except OSError:
        gone = root
    try:
        SPAWN(["nice", "-n", "19", "rm", "-rf", "--", gone], child_environment(), "", Path(os.devnull))
    except OSError:
        shutil.rmtree(gone, ignore_errors=True)


@contextmanager
def isolated_gate(gate: _preflight.Shell) -> Iterator[_preflight.Shell]:
    """Give this check and all its gated children a private pytest cleanup namespace, and a hosted runner's git
    configuration: none global (cheap.HOSTED_GIT), so a test that needs an identity fails here as in CI. The namespace is
    deleted in the background afterwards: the receipt does not wait for it."""
    parent = child_environment().get("PYTEST_DEBUG_TEMPROOT") or None
    root = tempfile.mkdtemp(prefix="sm-check-", dir=parent)

    def run(cmd: Sequence[object], cwd: object = None, env: dict[str, str] | None = None) -> tuple[int, str]:
        return gate(cmd, cwd=cwd, env={**(env or {}), **cheap.HOSTED_GIT, "PYTEST_DEBUG_TEMPROOT": root})

    try:
        yield run
    finally:
        discard(root)


def extra_tests(sel: Path | None) -> tuple[list[str], list[str]]:
    if sel is None:
        return [], []
    try:
        data = json.loads(sel.expanduser().read_text())
        python = data.get("python", [])
        vitest = data.get("vitest", [])
        if not all(isinstance(paths, list) and all(isinstance(path, str) and path for path in paths)
                   for paths in (python, vitest)):
            raise ValueError("python and vitest must be lists of test paths")
        if any("::" in path for path in python):
            raise ValueError("the Python selection takes test files, not individual pytest node IDs")
        if any(any(character.isspace() for character in path) for path in vitest):
            raise ValueError("Vitest paths cannot contain whitespace")
    except (OSError, ValueError, AttributeError) as why:
        raise Refuse(f"unreadable selection {sel}: {why}", "sm check --help", code=USAGE) from None
    return list(dict.fromkeys(python)), list(dict.fromkeys(vitest))


def plugins_check(rt: Any, wt: Path) -> HeadCheck:
    """A heinzel-plugins worktree: regenerate every stale screenshot gallery (gallery_sync.py); its hooks run the rest."""
    commands = rt.providers.commands
    step = Step("gallery")
    items = gallery_sync.stale(commands, wt)
    if not items:
        step.detail = "every screenshot gallery is fresh (its UI inputs did not change)"
    elif why := gallery_sync.docker_missing(commands):
        step.detail = "SKIP " + "; ".join(gallery_sync.skipped_lines(why, items))
    else:
        lines, failures = gallery_sync.regenerate(rt, wt, items)
        for message, command in failures:
            step.fail(message, command)
        step.detail = "; ".join(lines) + ("; sm ship takes the regenerated gallery into the head commit" if lines else "")
    sha = gallery_sync.head(commands, wt)
    branch = str(commands.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], timeout=30).out).strip()
    report = HeadCheck.of(f"sm check {sha[:9]} ({branch or 'detached'}) in the plugins repository", [step], [], [],
                          worktree=str(wt), head=sha, branch=branch)
    report.receipt_note = "none: a plugins head has no check receipt; its commit and push hooks run the owning checks"
    return report


def sm_check(rt: Any, wt: Path, base: str) -> HeadCheck:
    """A steuermaschine worktree: the repository's own hosted static gate (bin/check --hosted-static) and the touched
    tests, through the run lock, as on a hosted runner (check_lib/sm_repo.py). No receipt: sm's CI and hooks gate it."""
    commands = rt.providers.commands

    def git(*args: str) -> tuple[int, str]:
        done = commands.run(["git", *args], cwd=str(wt), timeout=30)
        return int(done.rc), str(done.out)

    sha = git("rev-parse", "HEAD")[1].strip()
    rc, merge_base = git("merge-base", base, "HEAD")
    if rc != 0 or not sha or not merge_base.strip():
        raise Refuse(f"{wt} has no merge-base with {base}: is it a git worktree with that ref?", f"git -C {wt} fetch origin", code=USAGE)
    found = merge_base.strip().split()[0]
    changed = [p for p in git("diff", "--name-only", "--diff-filter=d", found, "HEAD")[1].splitlines() if p.strip()]
    branch = git("rev-parse", "--abbrev-ref", "HEAD")[1].strip()
    tree, dirty = sm_repo.step_tree(git, base, changed)
    with isolated_gate(_preflight.gated(False, False, cheap.FAST_SECONDS)) as gate:
        steps = [tree, sm_repo.step_static(gate, wt), sm_repo.step_tests(gate, wt, changed)]
    steps.append(sm_repo.step_bound(git, sha, dirty))
    report = HeadCheck.of(f"sm check {sha[:9]} ({branch or 'detached'}) in the steuermaschine repository vs {base} {found[:9]}", steps, [], [],
                          worktree=str(wt), head=sha, branch="" if branch == "HEAD" else branch, base=found, changed=len(changed),
                          generated_at=datetime.fromtimestamp(rt.providers.clock.now()).astimezone().isoformat(timespec="seconds"))
    report.receipt_note = "none: a steuermaschine head has no check receipt; its pre-push hook and hosted CI (whole suite, coverage) gate it"
    return report


class PushCheck(Model):
    """Core's pre-push check of one worktree, and where it ran."""

    worktree: str
    host: str = ""  # "": this machine
    tree: str = ""
    priority: str = ""
    workers: int = 0
    code: int = 0
    note: str = ""

    @property
    def exit_code(self) -> int:
        return self.code

    def render(self) -> list[str]:
        where = f"on {self.host} ({self.priority}, at most {self.workers} test workers), tree {self.tree}" if self.host else "on this machine"
        return [f"pre-push check {'passed' if self.code == 0 else f'failed (exit {self.code})'} {where}" + (f": {self.note}" if self.note else "")]


def validation_host(rt: Any, wt: Path) -> remote.Host | None:
    """The configured validation host for `wt`, reachable; None (and a line saying why) runs here."""
    name = rt.settings.get("validate_host") if rt.settings else None
    if not name:
        return None
    repo, folder = remote.names(rt.providers.commands, wt)
    host = remote.Host(str(name), rt.providers.commands, repo, folder, say=rt.say)
    try:
        host.reachable()
    except remote.Unreachable as why:
        rt.say(f"sm check runs on this machine: the validation host {name} is unreachable: {why}")
        return None
    return host


def priority_of(rt: Any) -> str:
    return str(rt.settings.get("validate_priority") or "utility")


def workers_of(status: dict[str, str]) -> int:
    value = status.get("workers", "")
    return int(value) if value.isdigit() else 0


def sm_wheels(rt: Any) -> list[Path]:
    folder = rt.settings.get("validate_wheels") if rt.settings else None
    if not folder:
        pinned = environment().steuermaschine_pinned
        folder = Path(pinned) / "wheels" if pinned else None
    wheels = sorted(Path(folder).expanduser().glob("*.whl")) if folder else []
    if not wheels:
        raise remote.Unreachable("no wheels of this sm to install there (a stable install has them; else set validate_wheels)")
    return wheels


def _sent(rt: Any, host: remote.Host, wt: Path, base_ref: str) -> remote.Tree:
    tree = remote.snapshot(rt.providers.commands, wt, base_ref)
    remote.send(host, wt, tree, base_ref)
    return tree


def _branch(rt: Any, wt: Path) -> str:
    out = str(rt.providers.commands.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], timeout=30).out).strip()
    return out if out and out != "HEAD" else "sm-validate"


def remote_check(rt: Any, wt: Path, host: remote.Host, ref: str, forwarded: list[str], sel: Path | None) -> HeadCheck | None:
    """`sm check` of the exact tree of `wt` on `host`, by the same sm; its report, or None when it has to run here."""
    try:
        config = user_config()
        folder = remote.install_sm(host, sm_wheels(rt), config.read_bytes() if config.is_file() else b"")
        tree = _sent(rt, host, wt, ref)
    except remote.Unreachable as why:
        rt.say(f"sm check runs on this machine: {why}")
        return None
    files = {f"{host.worktree}.sel.json": sel.expanduser().read_bytes()} if sel else {}
    args = [*forwarded, *(["--sel", f"$HOME/{host.base_dir}/{host.worktree}.sel.json"] if sel else [])]
    quoted = " ".join(f'"{a}"' if a.startswith("$HOME/") else quote(a) for a in args)
    command = (f'STEUERMASCHINE_HOME="$HOME/{remote.ROOT}/.state" STEUERMASCHINE_USER_CONFIG="$HOME/{folder}/user-config.toml" '
               f'"$HOME/{folder}/venv/bin/steuermaschine" check "$PWD" --local --format json {quoted} > "$HOME/{host.dir}.report"')
    rt.say(f"sm check runs on {host.name}: tree {tree.tree[:12]} of {wt}")
    rc = host.stream(remote.script(host, tree, _branch(rt, wt), command, setup=str(rt.settings.get("validate_setup") or "make install"), files=files,
                                     workers=rt.settings.get("validate_workers"), priority=priority_of(rt)))
    status, (text,) = remote.outcome(host, f"{host.dir}.report")
    if "error" in status:
        raise Refuse(f"sm check on {host.name} did not run: {status['error']}", f"sm check {wt} --local", code=INTERNAL)
    if status.get("tree") != tree.tree:
        rt.say(f"sm check runs on this machine: {host.name} lost the run (exit {rc}) before it checked the tree")
        return None
    try:
        data = json.loads(text)
    except ValueError:
        raise Refuse(f"sm check on {host.name} exited {rc} without a report (its output is above)", f"sm check {wt} --local", code=rc or INTERNAL) from None
    if rc in (0, 1) and "steps" in data:
        report = HeadCheck.model_validate(data)
        report.worktree, report.host, report.tree, report.receipt, report.receipt_note = str(wt), host.name, tree.tree, False, ""
        report.host_priority, report.host_workers = status.get("priority", ""), workers_of(status)
        return report
    message = f"on {host.name}: {data.get('error') or 'exit ' + str(rc)}"
    if rc == 75:
        raise Wait(message, f"the same run on {host.name}", next_cmd=str(data.get("hint") or ""))
    raise Refuse(message, str(data.get("hint") or ""), code=rc or INTERNAL)


SCOPE_KEYS = ("HZ_LOCAL_TEST_SCOPE", "HZ_LOCAL_TEST_SCOPE_SHA256", "HZ_LOCAL_MIXED_SCOPE", "HZ_LOCAL_MIXED_SCOPE_SHA256")
FORWARDED = ("WEB_TEST_FILES", "HZ_GATE_MAX_WAIT")


def own_suites_only(c: cheap.Ctx) -> str:
    """Why the head needs no full suite: Core's hook says that every changed path is a document or a web file, or it is a
    plugin's; `sm check` runs the steps of those. '' when a path is code, and when the hook does not answer."""
    changed = c.changed()
    facts, why = cheap.hook_facts(c, changed, [])
    own = {*(facts.get("web_files") or []), *(facts.get("doc_files") or [])}
    if why or not changed or any(path not in own and not path.startswith("plugins/") for path in changed):
        return ""
    return f"only documents, web or plugin files changed ({len(changed)}): their own steps in sm check cover them"


@dataclass(frozen=True)
class Proven:
    """What need not run again in the pre-push check of one push."""

    head: str = ""
    ran: list[list[str]] = field(default_factory=list)  # the hook's commands that `sm check` ran green, word for word
    files: list[str] = field(default_factory=list)  # the Python test files it ran whole and green
    targets: list[str] = field(default_factory=list)  # the make targets without which the PR's CI is never green (check_lib/required.py)

    @property
    def note(self) -> str:
        there = f"; the steps of `make {' '.join(self.targets)}` are left to the PR's CI, which requires them" if self.targets else ""
        return f"the check of {self.head[:12]} ran {len(self.ran)} of the hook's commands green within the hour{there}"


RAN_KIND = "heinzel.check.ran"  # state: what the newest green check of a commit ran, when, and with which tools
RAN_SECONDS = 3600.0  # an ignored file, a tool or the machine changes without a trace in the commit


RAN_RULES = 1  # raised when a record of RAN_KIND means something else than before


def tools(rt: Any) -> list[str]:
    """What a record of commands depends on beside the commit: how it was written, and the uv that ran them. Not the release of
    sm: the record names Core's own commands word for word, and `sm ship` takes the receipt written beside it from any release.
    With the release in it, a switch between a check and its push made the hook repeat all of it (23 Dec 2026, six minutes)."""
    done = rt.providers.commands.run(["uv", "--version"], timeout=30)
    return [f"rules {RAN_RULES}", str(done.out).strip() if done.rc == 0 else "?"]


def proven_here(rt: Any, wt: Path, base: str) -> Proven:
    """What the newest green check proves for a push of sm itself: of exactly this commit, measured from exactly this merge-base,
    with nothing uncommitted, at most RAN_SECONDS ago and by the same tools. A push by hand (no `SM_PUSH_OF`) proves nothing:
    no PR and no CI run may follow it."""
    def git(*args: str) -> str:
        done = rt.providers.commands.run(["git", "-C", str(wt), *args], timeout=60)
        return str(done.out).strip() if done.rc == 0 else "?"

    at = git("rev-parse", "HEAD")
    found = rt.providers.store.load(RAN_KIND, at) or {}
    ran, files, age = found.get("ran"), found.get("test_files"), rt.providers.clock.now() - float(found.get("at") or 0)
    if (environment().sm_push_of != at or not isinstance(ran, list) or not isinstance(files, list) or not ran or not 0 <= age <= RAN_SECONDS
            or found.get("tools") != tools(rt) or git("status", "--porcelain") or found.get("base") != git("merge-base", base, "HEAD")
            or verdicts.check_receipt(rt.providers.store, at)[0] is None):
        return Proven(at)
    from .queue_lib import core_facts
    from .queue_lib.release_candidate import CandidateError

    try:
        workflow, aggregate = core_facts.ci_path(), core_facts.aggregate()
    except CandidateError:
        targets = []
    else:
        targets = required.targets(bound(rt, wt, base).sh, wt, workflow, aggregate)
    return Proven(at, [[str(word) for word in argv] for argv in ran if isinstance(argv, list)], [str(name) for name in files], targets)


def covered_push(rt: Any, wt: Path, argv: list[str], env: dict[str, str], base: str) -> tuple[int, str] | None:
    """Core's pre-push script without what is proven for this very state (`proven_here`, and the unit and integration tests the
    suite receipt of its tree covers). Core's script still decides what is due, and runs everything else. None (the whole
    script then runs) without a receipt or for a reviewed local scope."""
    if any(key in env for key in SCOPE_KEYS):
        return None
    found = suite.receipt(rt.providers.store, rt.providers.commands, wt, [str(word) for word in suite.setting(rt, "suite_command")])
    proven = proven_here(rt, wt, base)
    if found is None and (not proven.ran or (rt.settings.get("validate_host") and not proven.targets)):
        return None  # with a validation host the long rest runs there, and there in full
    notes = [*([f"the suite receipt of tree {str(found['tree'])[:12]} covers the unit and integration tests"] if found else []),
             *([proven.note] if proven.ran else [])]
    note = f"{'; '.join(notes)}; every other step ran"
    rt.say(f"the pre-push check does not repeat what is proven: {note}")
    facts = {"suite": found is not None, "left_to_ci": list((found or {}).get("left_to_ci") or []), "ran": proven.ran, "files": proven.files, "targets": proven.targets}
    with tempfile.TemporaryDirectory(prefix="sm-push-") as folder:
        script = Path(folder) / "covered_push.py"
        script.write_text(evidence.COVERED_PUSH, encoding="utf-8")
        place = argv.index(HOOK_SCRIPT)
        covered = [*argv[:place], str(script), json.dumps(facts), *argv[place:]]
        return int(rt.providers.commands.passthrough(covered, cwd=str(wt), env={**env, remote.DELEGATED: "1"})), note


def push_check(rt: Any, wt: Path, base: str, local: bool) -> PushCheck:
    """Core's pre-push script for `wt`: on the validation host when there is one, else here; the same script, the same exit
    code. With a receipt for this state it runs here, without what the receipt proves (`covered_push`)."""
    env = child_environment()
    argv = ["uv", "run", "--no-project", "--script", HOOK_SCRIPT, "push", "--base", base]
    if (done := covered_push(rt, wt, argv, env, base)) is not None:
        return PushCheck(worktree=str(wt), code=done[0], note=done[1])
    scoped = [key for key in SCOPE_KEYS if key in env]
    host = None if local or scoped else validation_host(rt, wt)
    if scoped and not local:
        rt.say(f"the pre-push check runs on this machine: {', '.join(scoped)} name files here")
    if host is not None:
        try:
            tree = _sent(rt, host, wt, base)
        except remote.Unreachable as why:
            rt.say(f"the pre-push check runs on this machine: {why}")
        else:
            extra = [f"{key}={quote(env[key])}" for key in FORWARDED if key in env]
            command = f"env {remote.DELEGATED}=1 {' '.join(extra)} {join(argv)}"
            rt.say(f"the pre-push check runs on {host.name}: tree {tree.tree[:12]} of {wt}")
            rc = host.stream(remote.script(host, tree, _branch(rt, wt), command, setup=str(rt.settings.get("validate_setup") or "make install"),
                                         workers=rt.settings.get("validate_workers"), priority=priority_of(rt)))
            status, _ = remote.outcome(host)
            if "error" in status:
                raise Refuse(f"the pre-push check on {host.name} did not run: {status['error']}", "sm check --push-hook --local", code=INTERNAL)
            if status.get("tree") == tree.tree and "rc" in status:
                return PushCheck(worktree=str(wt), host=host.name, tree=tree.tree, priority=status.get("priority", ""), workers=workers_of(status),
                                 code=int(status["rc"]))
            rt.say(f"the pre-push check runs on this machine: {host.name} lost the run (exit {rc})")
    rc = rt.providers.commands.passthrough(argv, cwd=str(wt), env={**env, remote.DELEGATED: "1"})
    return PushCheck(worktree=str(wt), code=int(rc))


@native("check", writes=True, help=H(
    "The fast checks of exactly what a Core change changes, in one pass: READY and a receipt for the commit, or every failure with its fix.",
    "Use before you ask for a review and before any push, on your committed head; again after every new commit.",
    "writes the check receipt of the commit on this machine when every check is green (written once per commit; "
    "`sm review verdict --approve` needs it); runs local checks through the run lock; with a validation host, sends the "
    "worktree's tree to it and writes only under ~/sm-validate there.",
    "sm check ~/Code/heinzel-chat-composer",
    "sm ship WORKTREE --live (it runs this check again on the same head and pushes)",
    "Checks, in this order, the cheap deterministic ones first; every one runs, so one pass names every finding:\n"
    "  tree        clean tree, and the head has commits of its own over the base\n"
    "  ruff        format, lint and spelling of the changed Python files\n"
    "  hook        Core's scripts/scoped_checks.py answered for the changed paths: which are web files and documents, their\n"
    "              steps and the early guards. A hook that is missing or fails is a failure, never a pass\n"
    "  guards      the hook's early guards: Core's cheap consistency tests of a changed path (the lane cost table for an\n"
    "              integration file, the command hints, the CI tests), as Core's pre-push hook runs them first\n"
    "  parity      what PR CI fails on that the hook leaves out, each when a path it reads changed: the lockfile\n"
    "              (uv lock --check), the template (scripts/sync_template.py --check), the import contracts (lint-imports)\n"
    "  standards   the repository-wide standards and hygiene tests (Core's scripts/preflight_standards.txt, else the setting)\n"
    "  docs        when documents, ADRs or the site's tooling changed: the hook's own document steps\n"
    "  types       the push hook's type checks (read from Core's scripts/scoped_checks.py) over the changed Python files\n"
    "              only, unless only web, desktop, plugins or documents changed\n"
    "  web         when web files changed: the hook's own web steps (lint, generated client, types) and the Vitest files\n"
    "              the selector names\n"
    "  tests       the tests Core's selector names for the changed paths, the docs style test for a document among them\n"
    "  bound       HEAD and the tree did not change while the checks ran\n"
    "Every command runs without a global git configuration (GIT_CONFIG_GLOBAL=/dev/null), as on a hosted runner: a test\n"
    "that needs a git identity fails here, not in CI.\n"
    "Which test belongs to which path is never listed here: Core's selector, hook and standards list at the commit say it.\n"
    "The head is compared with its merge-base with the base. When the selector selects the full set, Core's\n"
    "scripts/related_tests.py names the unit and integration tests closest to the change, and what they do not cover; when it\n"
    "cannot, the whole unit suite is left to PR CI (a\n"
    "warning says so; --allow-full, the coordinator's call, runs it here through the heavy lane); when it fails, the run fails.\n"
    "Everything here is fast: each command runs in a fast slot of the run lock (one per check slot of the machine, never exclusive)\n"
    "and is stopped after 150 s. Selected integration files run in small batches. PR CI runs the whole suites.\n"
    "Coverage and the whole-project type checks never run here: owner decision 2026-11-21, fast local checks and CI is the\n"
    "gate (PR CI enforces 90 % coverage and whole-project mypy/pyright before merge). Types run over the changed\n"
    "files only. Every step runs, fails or is deferred to CI by name: no slot (75) or a timeout (124) of a command, types included, fails.\n"
    "A src/ change with no selected test fails. The receipt lists the steps that ran and says coverage and whole-project\n"
    "types are CI-enforced.\n"
    "Slot pool: at most max(4, min(cores // 2, memory GB // 5)) checks run at once on a machine (9 on 18 cores and 48 GB, never\n"
    "under 4; a shared pool of file locks), at background priority. A run waits in line, first come first served, for a slot and\n"
    "for a 1-minute load at or under max(30, 2 * cores), up to 540 s; it gives its slot back while a command queues in the run\n"
    "lock, and that queue counts against the 540 s, not against the budget (--no-wait: no waiting at all). Then, a\n"
    "or once the 120 s wall budget of the whole run (600 s when the load is over the number of cores) spent with nothing\n"
    "failed: exit 75, never READY, never a receipt: run the same command again. A failure found before the budget ended still\n"
    "fails (exit 1). The selected tests run closest first, as many as take 5 minutes by Core's recorded costs, on top of that\n"
    "budget. What does not fit (and a change nothing narrows) is left to CI: the receipt then names every file left out and\n"
    "stores deferred: true and ci_must_run, and `sm check`, `sm ship` and `sm review verdict --approve` print \"deferred to CI: ...\".\n"
    "A type check stopped at its own limit (124) or without a slot (75) still fails.\n"
    "The hook's whole-suite Vitest step (no test file named) runs in the heavy lane, alone under the load bars, never in a fast slot.\n"
    "--extended gives the same focused work a 600 s wall budget from the start. It keeps each command limit and leaves whole-suite\n"
    "selection to the existing rules. It cannot be combined with --allow-full.\n"
    "E2E lanes never run here. --sel FILE adds Python and Vitest files. When Core selects all of Vitest, "
    "named Vitest files run locally and hosted CI must run the complete suite.\n"
    "Use --vitest-exact or --pytest-exact to run only the named files in that local test selection. "
    "The hook and standards checks still run. Omitted automatic selections require a full hosted PR run before merge.\n"
    "The receipt is bound to the commit and names the base it was measured from: any new commit needs a new run, and\n"
    "an approval needs the receipt's base to be the base the reviewed packet builds the head on. A run with --skip or\n"
    "with another --base than the setting preflight_base, a red run and a dirty tree write none.\n"
    "A worktree of steuermaschine itself: its own hosted static gate (bin/check --hosted-static) and the test files the\n"
    "head touches or that own a changed module, as on a hosted runner (GIT_CONFIG_GLOBAL=/dev/null TZ=UTC); no receipt.\n"
    "A worktree of the plugins repository: the gallery check only. Every screenshot gallery whose UI inputs changed (the\n"
    "repository's own `screenshots-check --all`) is regenerated with the frozen capture of `sm plugin gallery`;\n"
    "deterministic, no agent. `sm ship` then takes exactly the regenerated files into the head commit.\n"
    "A command that failed on this exact tree is not run again (the run lock refuses the repeat until the tree changes).\n"
    "--rerun-flaky REASON is the one exception: when a test command failed only because the machine was loaded (a test stopped\n"
    "by its own timeout, a crashed test worker), it runs once more on the same tree. Once per command and tree, only after a\n"
    "failure of class test; the reason (8 characters or more) goes to the gate history and into the receipt. A real failure\n"
    "fails again and is then fixed in the tree. `sm ship` has no such option: get the receipt here, then ship again. sm does the\n"
    "same once by itself when every failed test went over its time limit or lost its worker, at a load over one per core: it waits\n"
    "for three quarters of that load and runs those tests again; they are named, in the receipt and in the ledger of flaky tests. One\n"
    "failure for another reason, and nothing runs again. With a suite receipt for this tree no test the suite ran runs again.\n"
    "A check that ran out of its budget goes on where it stopped: test and type commands that passed for this commit do not run\n"
    "again for 35 minutes, unless the base, the tools, what is installed, a variable the tests read or a file changed. The\n"
    "receipt names them and since when. --fresh runs everything.\n"
    "Checks of Core worktrees run one after another on a machine (a check waits up to 30 minutes for its turn).\n"
    "Validation host (the setting validate_host, an ssh alias with key login): the run happens there. The worktree as it is\n"
    "(HEAD plus uncommitted files) goes there as a git pack, its tree hash is checked there before anything runs, the same sm\n"
    "(the release's wheels) runs the same checks, and the output streams back. The receipt is written here and records the\n"
    "host, the tree, the priority (validate_priority, with nice 10) and the cap of test workers (validate_workers, default half\n"
    "the host's cores). An unreachable host runs the checks here and says so; --local always runs here.\n"
    "--push-hook runs Core's pre-push script (scripts/scoped_checks.py push) the same way, with its exit code; Core's hook\n"
    "hands over to it when the clone opts in (git config hz.pushCheck sm). Reviewed local scopes always run here.\n"
    "With a suite receipt for the same tree it leaves out the unit and integration tests the receipt covers. For a push of sm\n"
    "itself (sm ship) after a green check of exactly this commit and merge-base, at most an hour ago and with the same sm and\n"
    "uv, it also leaves out the commands and test files that check ran, compared word for word, and the steps that the PR's\n"
    "CI runs in a job without which it is never green (whole-repository types, format, contracts; never a look for secrets or\n"
    "confidential terms), read from the head's own CI file. Core's script still says what is due, and everything else runs.\n"
    "Without such a check, in doubt, or for a push by hand nothing of this is left out.\n"
    "--suite runs only the full unit and integration suite (setting suite_command), always on this machine, and writes its\n"
    "receipt for the git tree: `sm ship` pushes a code change only with it, and a second worktree or a rebase with the same tree\n"
    "reuses it. One suite at a time, in the heavy lane. A failed test runs once more, alone: if it passes, the suite counts and\n"
    "the test goes to the ledger of flaky tests and to its issue; if not, the head is refused, and so is a test that needed this\n"
    "in two full runs of the branch in a row (it depends on the order), unless another branch saw it in the last 14 days. Only\n"
    "PATH, HOME, TMPDIR, the language and the user reach the run,\n"
    "and the worktree's environment must be the one uv.lock names. The same tree is not tried again without --rerun-flaky REASON. Documents, web and plugin files alone need no suite.\n"
    "Exit 0 READY, 1 NOT READY, 2 usage, 70 the host could not prepare the tree, 75 wait."))
def check(worktree: Path | None = typer.Argument(None, metavar="WORKTREE", help="Core worktree whose HEAD is the head to check (default: the current directory)."),
          base: str | None = typer.Option(None, "--base", metavar="REV", help="The ref the head branched from (default: the setting preflight_base)."),
          sel: Path | None = typer.Option(None, "--sel", metavar="FILE", help='Named local tests: JSON {"python": [files], "vitest": [files]}.'),
          vitest_exact: bool = typer.Option(False, "--vitest-exact", help="Run only the Vitest files in --sel locally. Omitted tests require full hosted PR CI."),
          pytest_exact: bool = typer.Option(False, "--pytest-exact", help="Run only the Python files in --sel for the selected-test step. Omitted tests require full hosted PR CI."),
          skip: list[str] | None = typer.Option(None, "--skip", metavar="NAME", help="Leave one check out (repeatable); named in the verdict, and no receipt is written."),
          extended: bool = typer.Option(False, "--extended", help="Give the focused checks up to 600 seconds in total, with their usual command limits."),
          allow_full: bool = typer.Option(False, "--allow-full", help="Let the run lock run the whole unit suite when nothing narrows the change (the coordinator's call; logged)."),
          rerun_flaky: str = typer.Option("", "--rerun-flaky", metavar="REASON", help="Run once more, on the same tree, the test commands whose last run there failed "
                                          "only because the machine was loaded; the reason goes to the gate history and the receipt."),
          no_wait: bool = typer.Option(False, "--no-wait", help="Do not wait for a check slot, the load or the run lock: exit 75 at once."),
          fresh: bool = typer.Option(False, "--fresh", help="Run everything, also what passed in a check of this commit less than 35 minutes ago."),
          local: bool = typer.Option(False, "--local", help="Run on this machine, not on the validation host (the setting validate_host)."),
          push_hook: bool = typer.Option(False, "--push-hook", help="Run Core's pre-push check (scripts/scoped_checks.py push) of the current worktree, "
                                                                     "on the validation host when there is one; what Core's pre-push hook calls."),
          suite_: bool = typer.Option(False, "--suite", help="Run only the full unit and integration suite and write its receipt for this tree (what `sm ship` asks for)."),
          full: bool = typer.Option(False, "--full", hidden=True, help="A full local run: the whole unit suite when nothing narrows the change, "
                                                                      "through the heavy lane (load bar, exclusive push lane); logged.")) -> HeadCheck | PushCheck | suite.SuiteCheck:
    rt, usage = runtime(), "sm check --help"
    providers: Any = rt.providers
    if extended and (allow_full or full):
        raise Refuse("--extended applies to focused checks; use it separately from --allow-full or --full", usage, code=USAGE)
    if pytest_exact and (allow_full or full):
        raise Refuse("--pytest-exact cannot be combined with --allow-full or --full", usage, code=USAGE)
    reason = lock.force_reason(rerun_flaky, usage, "--rerun-flaky")
    wt = _preflight.core_worktree(worktree or Path.cwd(), usage)
    if push_hook:
        if sel or skip or vitest_exact or pytest_exact or extended or allow_full or full or rerun_flaky or fresh:
            raise Refuse("--push-hook takes only --base and --local: the hook's own script decides what runs", usage, code=USAGE)
        return push_check(rt, wt, base or str(_preflight.setting(rt, "preflight_base")), local)
    if suite_ is True:  # a direct call leaves the option unset
        if sel or skip or vitest_exact or pytest_exact or extended or allow_full or full or no_wait or fresh:
            raise Refuse("--suite takes only --base and --rerun-flaky: the setting suite_command decides what runs", usage, code=USAGE)
        return suite.run(rt, wt, own_suites_only(bound(rt, wt, base or str(_preflight.setting(rt, "preflight_base")))), reason)
    skipped = list(skip or [])
    registry = cheap.checks()
    if unknown := registry.unknown(skipped):
        raise Refuse(f"--skip takes one of {', '.join(cheap.STEPS)}; unknown: {', '.join(unknown)}", usage, code=USAGE)
    target = (worktree or Path.cwd()).expanduser().resolve()
    if (target / ".git").exists() and gallery_sync.is_plugins(gallery_sync.origin_repo(providers.commands, target)):
        if extended:
            raise Refuse("--extended applies to Core checks", usage, code=USAGE)
        if vitest_exact:
            raise Refuse("--vitest-exact applies to Core checks", usage, code=USAGE)
        if pytest_exact:
            raise Refuse("--pytest-exact applies to Core checks", usage, code=USAGE)
        if fresh:
            raise Refuse("--fresh applies to Core checks", usage, code=USAGE)
        return plugins_check(rt, target)
    if (target / ".git").exists() and sm_repo.is_sm(gallery_sync.origin_repo(providers.commands, target)):
        if sel or skip or vitest_exact or pytest_exact or extended or allow_full or full or rerun_flaky or fresh:
            raise Refuse("a steuermaschine worktree takes only --base: its own static gate and the touched tests run", usage, code=USAGE)
        return sm_check(rt, target, base or str(_preflight.setting(rt, "preflight_base")))
    # The one start of every process a Core check runs here: lint, types, web, installs and git below the runner VMs, pytest
    # beside them with fewer workers while they work (slots.Clamped).
    # Only here, where the budget turns the clamp's slowdown into exit 75: the push hook (Core's hard 120 s / 300 s
    # limits) and the plugins check (no budget) stay unclamped. Replaced for the rest of this command only.
    mode = str(rt.settings.get("check_low_priority") or "auto")
    prefix = slots.clamp(mode)
    providers.commands = slots.Clamped.of(providers.commands, prefix)
    rt.say(slots.state(prefix, mode))
    default = str(_preflight.setting(rt, "preflight_base"))
    ref = base or default
    extra, web_tests = extra_tests(sel)
    if vitest_exact and not web_tests:
        raise Refuse("--vitest-exact requires --sel with a nonempty vitest list", usage, code=USAGE)
    if pytest_exact and not extra:
        raise Refuse("--pytest-exact requires --sel with a nonempty python list", usage, code=USAGE)
    host = None if local else validation_host(rt, wt)
    if host is not None:
        forwarded = [*(["--base", base] if base else []), *(["--vitest-exact"] if vitest_exact else []), *(["--pytest-exact"] if pytest_exact else []),
                     *(arg for name in skipped for arg in ("--skip", name)), *(["--extended"] if extended else []), *(["--allow-full"] if allow_full else []),
                     *(["--full"] if full else []), *(["--no-wait"] if no_wait else []), *(["--fresh"] if fresh else []), *(["--rerun-flaky", rerun_flaky] if rerun_flaky else [])]
        done = remote_check(rt, wt, host, ref, forwarded, sel)
        if done is not None:
            return settle(rt, done, ref, default, reason)
    c = bound(rt, wt, ref, allow_full, full or allow_full, reason)
    hint, repeats = rerun_hint(wt), list[str]()  # why sm itself ran a test command again
    clock = providers.clock

    def nap(seconds: float) -> None:
        with writers_paused():  # a check may wait half an hour: the live sm can be switched meanwhile
            clock.sleep(seconds)

    answered: list[str] = []  # what a suite receipt answered instead of a run

    def by_receipt(text: str) -> None:
        answered.append(text)
        rt.say(text)

    repeated: list[tuple[Any, ...]] = []  # written down after the steps: the writers' lock is given back while a command runs

    def note(cmd: Any, cwd: Any, env: Any, why: str, failures: Any, load: float) -> None:
        repeats.append(why)
        if cmd is not None:
            _preflight.passed_on_repeat(cmd, cwd, {**(env or {}), **cheap.HOSTED_GIT}, why)
        suite.record_flaky(rt, wt, c.sha, suite.state_of(providers.commands, wt)[1], {"failures": [f.__dict__ for f in failures], "load": load, "where": "sm check"})

    with slots.pool(lock.policy(rt.settings, providers.commands, clock).directory, "check", rt.say, sleep=nap, clock=clock.now,
                    load=lambda: start_load(rt.settings, providers.commands), demote=lambda: slots.lower_priority(providers.commands),
                    wait=0.0 if no_wait else slots.LINE_SECONDS, at_once=slots.AT_ONCE) as grant:
        if lease := grant.lease:
            if not (full or allow_full):  # the local run is a signal with a wall budget (check_lib/budget.py); --full is the coordinator's call
                seconds = budget.EXTENDED_SECONDS if extended or reason else budget.BUDGET_SECONDS  # a rerun is allowed once: it must reach a verdict
                c.budget = budget.Budget(clock.now, seconds=seconds, note=slots.SLOW if prefix else "", busy=busy, say=rt.say)
                lease.queued_for = c.budget.credit
                spent = c.budget

                def through(why: str, heavy: bool = False) -> Any:
                    return budget.gated(spent, lambda seconds: _preflight.gated(False, heavy, seconds, rerun_flaky=why, rerun_hint=hint, lease=lease),
                                        cheap.HEAVY_SECONDS if heavy else cheap.FAST_SECONDS)

                c.heavy = through(reason, heavy=True)
                c.gate = patient.repeated(through(reason), patient.Repeat(
                    through, lambda: start_load(rt.settings, providers.commands), machine().cores,
                    statedir.path("check-reports"), clock.now, nap, rt.say,
                    spent.credit, lambda *row: repeated.append(row), hint))
            if (found := suite.receipt(providers.store, providers.commands, wt, [str(word) for word in suite.setting(rt, "suite_command")])) is not None:
                c.gate = patient.covered(c.gate, found, wt, by_receipt)
            try:
                selection = affected.selection(select.Repo(wt), c.changed())
            except select.RepoError as why:
                raise Refuse(f"the selector of {wt} cannot be read: {why}", f"sm head select --repo {wt} --base {ref}", code=USAGE) from None
            c.plan = cheap.plan(c, selection, extra, web_tests=web_tests, vitest_exact=vitest_exact, pytest_exact=pytest_exact)
            if "guards" not in skipped and "docs" not in skipped:
                cheap.share_docs_guards(c.plan)
            whole = full or allow_full or bool(reason) or bool({"tree", "bound"} & set(skipped))  # asked for again, or nobody looks whether it is about the commit
            again = parts.Parts(providers.store, clock.now, rt.say, c.sha, {"base": c.base_sha, "worktree": str(wt), "tools": tools(rt)},
                                lambda: parts.around(wt, child_environment(), c.git),
                                on=lambda: not whole and not c.dirty, repeats=lambda: len(repeated) + len(answered), fresh=fresh)
            with isolated_gate(c.gate) as inner:
                c.gate = cheap.noting(c, again.kept(paused(inner)))
                c.heavy = cheap.noting(c, again.kept(paused(c.heavy))) if c.heavy is not None else None
                try:
                    steps, left_out, not_run = registry.run(c, set(skipped), say=rt.say)
                    if any(s.name == "bound" and not s.failures for s in steps):  # commit and tree stayed what they were
                        again.save()
                finally:
                    for row in repeated:
                        note(*row)
        else:  # no slot, or a loaded machine: nothing ran, so nothing is READY: exit 75, the same command again later
            raise Wait(f"sm check ran nothing: {grant.deferred}", "a free check slot and a quieter machine; run the same command again")
    if grant.lease and grant.lease.gave_up and not [s for s in steps if s.failures]:
        raise Wait(f"sm check waited its whole time: {c.deferred}", "a free run lock slot; run the same command again")
    if c.deferred and not [s for s in steps if s.failures]:  # the budget ran out and nothing failed: part of the run did not happen, so it is not READY
        retry = join(["sm", "check", str(wt), "--extended", *(["--base", base] if base else []),
                      *(["--sel", str(sel.expanduser().resolve())] if sel else []),
                      *(["--vitest-exact"] if vitest_exact else []),
                      *(["--pytest-exact"] if pytest_exact else []),
                      *(arg for name in skipped for arg in ("--skip", name))])
        recovery = (
            "Run the same command again, the extended budget is already in use: it goes on from here: what passed for this commit does not run again for 35 minutes."
            if extended or (c.budget and c.budget.seconds >= budget.EXTENDED_SECONDS)
            else "The suggested command gives the same focused checks more time and goes on from here: what passed for this commit does not run again for 35 minutes."
        )
        if not skipped and ref == default:
            recovery += (" Once READY with a receipt, rerun your original sm head admit command "
                         "to adopt that receipt if admission was in progress")
        else:
            recovery += " An admission receipt requires the default base and every check."
        raise Wait(
            f"sm check ran out of its local budget with nothing failed: {c.deferred}; {ran_and_not(steps, c.ci)}. {recovery}",
            "a quieter machine for the ordinary retry", next_cmd=retry,
        )
    if c.unrun and not [s for s in steps if s.failures]:  # zero tests ran: never a receipt
        raise Wait(f"sm check ran no test: {c.unrun}", "run the owning tests by name (sm check --sel FILE), or sm check --full when the coordinator allows it")
    report = HeadCheck.of(f"sm check {c.sha[:9]} ({c.branch or 'detached'}) vs {ref} {c.base_sha[:9]}", steps, left_out, not_run, worktree=str(wt), head=c.sha,
                          branch=c.branch, base=c.base_sha, selector=c.plan.selector, changed=len(c.plan.changed), deferred=c.deferred, ci_must_run=c.ci,
                          requires_full_pr=c.plan.web_deferred or c.plan.python_deferred, ran=c.ran, test_files=sorted(c.test_files), since=again.oldest, taken_over=sorted(again.used),
                          generated_at=datetime.fromtimestamp(providers.clock.now()).astimezone().isoformat(timespec="seconds"))
    return settle(rt, report, ref, default, "; ".join([*([reason] if reason else []), *repeats]))


def busy() -> str:
    """The machine's load in words when more wants to run than it has cores for, or ''. The plain load: whoever makes it, a step waits."""
    load, cores = startload.raw_load(), machine().cores
    return f"load {load:.0f} on {cores} cores" if cores and load > cores else ""


def ran_and_not(steps: Sequence[Any], unrun: Sequence[str]) -> str:
    """What a run the budget cut short did and did not do, by name: the cheap checks run first, so a loaded machine still
    says which of them are green (bead m1l9u)."""
    green = [s.name for s in steps if s.status != SKIP and not s.failures]
    return f"green before the budget ended: {', '.join(green) or 'nothing'}; not run: {', '.join(unrun) or 'nothing'}"


def hosted(report: HeadCheck) -> dict[str, Any]:
    """What a receipt records of the validation host: which, the tree it checked, and how it ran there."""
    return {"host": report.host, "tree": report.tree, "host_priority": report.host_priority, "host_workers": report.host_workers}


def settle(rt: Any, report: HeadCheck, ref: str, default: str, reason: str) -> HeadCheck:
    """The receipt of a report, wherever its checks ran: written on this machine for a green, complete run from the default base."""
    providers: Any = rt.providers
    if not report.ready:
        report.receipt_note = "none: fix every numbered failure in one commit, then run sm check again"
    elif report.skipped:
        report.receipt_note = f"none: {', '.join(report.skipped)} left out by --skip; a receipt needs every check"
    elif ref != default:  # checks measured from another base cover a part of the head: no proof of the head
        report.receipt_note = f"none: measured from --base {ref}, not from {default} (the setting preflight_base); run sm check without --base for the receipt"
    else:
        if report.requires_full_pr:
            retry = f"run sm check {quote(report.worktree)} with the default selection (omit --sel, --pytest-exact and --vitest-exact)"
            try:
                paths = required.full_input_changes(providers.commands, report.worktree, default, report.base, report.head)
            except ValueError as exc:
                raise Refuse(f"cannot verify full PR evidence for this selection: {exc}", retry) from None
            if paths:
                raise Refuse(f"this selection requires full PR evidence but changes its execution inputs: {', '.join(paths)}", retry)
        state = verdicts.record_check(providers.store, report.head, {"worktree": report.worktree, "branch": report.branch, "base": report.base, "at": providers.clock.now(),
                                                                     "command": report.command, "deferred": bool(report.ci_must_run), "ci_must_run": list(report.ci_must_run),
                                                                     **({"rerun_flaky": reason} if reason else {}), "requires_full_pr": report.requires_full_pr,
                                                                     **(hosted(report) if report.host else {}), **tests_counts(report.steps), **tests_left_out(report.steps),
                                                                     **({"taken_over": report.taken_over, "since": report.since} if report.taken_over else {}),
                                                                     "checks": [{"name": s.name, "status": s.status, "detail": s.detail} for s in report.steps]})
        report.receipt = state in ("written", "kept")
        if report.receipt:  # beside the receipt, which is written once per commit: the newest check counts, for an hour
            providers.store.save(RAN_KIND, report.head, {"at": report.since or providers.clock.now(), "base": report.base, "tools": tools(rt), "ran": report.ran, "test_files": report.test_files})
        kept_base = str((verdicts.check_receipt(providers.store, report.head)[0] or {}).get("base") or "") if state == "kept" else report.base
        measured = (f"measured from {kept_base[:12]}" if kept_base == report.base else
                    f"measured from {kept_base[:12] or 'an unrecorded base'}, not from this run's {report.base[:12]}")
        report.receipt_note = (f"{verdicts.CHECKS} {report.head} ({'written' if state == 'written' else 'this commit already had one'}), {measured}: "
                               "an approval of this exact commit on that base can be recorded. Steps run: " + ", ".join(s.name for s in report.steps if s.status != SKIP)
                               + "; coverage and whole-project types did not run here: PR CI enforces them"
                               + (f"; checked on {report.host}" if report.host else "")
                               + (f"; {verdicts.taken_over_note(report.model_dump())}" if report.taken_over else "")
                               + (f"; deferred to CI: {', '.join(report.ci_must_run)}" if report.ci_must_run else "") if report.receipt else f"none that counts: {state}")
    providers.store.save(SUMMARY_KIND, report.head, report.model_dump(mode="json"))
    return report
