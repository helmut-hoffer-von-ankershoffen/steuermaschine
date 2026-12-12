"""`sm coordinator status|move`: which Mac drives, and moving it with one command (the coordinator convention).

The record is `driver` and `epoch` in `config/hosts.toml` on `origin/main` of the management checkout; fence.py holds
the rule the writing jobs follow. A move: preflight the target, stop its (idle) jobs, commit and push driver and
epoch+1, stop the jobs on the other Macs, hand the driver's state over (driver_state.py), start the jobs on the target
in its GUI session, verify. A failed preflight changes nothing; running the same move again continues it. A move never
copies a secret: keys and launchd plists are on the standbys beforehand.

Every step on another Mac is `ssh ALIAS SCRIPT`; on this Mac `/bin/sh -c SCRIPT`.
"""

from __future__ import annotations

import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native, runtime

from .. import state as statedir
from . import driver, driver_state, fence

TOOL = "sm"
FOLLOWER = "train"  # this job runs on the release-test Mac when the record names one, so a move leaves it there
STORE_KIND, STORE_KEY = "heinzel.coordinator", "move"
ENV = 'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"; '
DOMAIN = "gui/$(id -u)"
_APP_KEY = '"$HOME/Library/Application Support/gh-vm-runner/github-app.pem"'


class CoordinatorSettings(BaseModel):
    """Settings of `sm coordinator` (mixin of the plugin's settings table)."""

    coordinator_jobs: dict[str, str] = Field(
        default={},
        description="The driver's launchd jobs, name to label (queue, train, air-broker, watchdog): `sm coordinator move` stops them on the other Macs "
                    "and starts them on the target (its plist in ~/Library/LaunchAgents is there beforehand). Without it a move refuses.")
    coordinator_checks: dict[str, str] = Field(
        default={
            "gui": '[ "$(stat -f %Su /dev/console)" = "$(id -un)" ] && launchctl print gui/$(id -u) >/dev/null',
            "tools": 'for t in sm git gh uv jq tart; do command -v "$t" >/dev/null || { echo "missing $t"; exit 1; }; done; '
                     "sm coordinator status --help >/dev/null 2>&1 || { echo 'sm there has no coordinator command: update it'; exit 1; }",
            "github": "gh auth token >/dev/null",
            "records": "git -C {records} ls-remote --exit-code origin refs/heads/main >/dev/null",
            "keys": f"test -r {_APP_KEY} || {{ echo 'the runner App key is missing'; exit 1; }}",
            "signing": "security find-identity -v -p codesigning | grep -q '\"' || { echo 'no code signing identity'; exit 1; }",
        },
        description="`sm coordinator move`: what the target must pass, name to shell script ({records}: the management checkout there). "
                    "Exit 0 passes; a failed one changes nothing.")


class Area(Model):
    name: str
    status: str  # up, degraded, down
    detail: str = ""
    fix: str = ""


class Problem(Model):
    code: str  # not_driver, stale_epoch, unreachable, refused
    message: str
    fix: str = ""


class CoordinatorStatus(Model):
    tool: str = TOOL
    host: str = ""
    driver: str = ""
    epoch: int = 0
    may_act: bool = False
    status: str = "up"  # up, degraded, down
    checked_at: str = ""
    areas: list[Area] = []
    error: Problem | None = None
    exit: int = 0

    def render(self) -> list[str]:
        acts = "may act" if self.may_act else f"may not act: {self.error.message}" if self.error else "may not act"
        lines = [f"COORDINATOR  {self.driver or 'none named'} (epoch {self.epoch}); this Mac {self.host} {acts}; {self.status}"]
        for area in self.areas:
            lines.append(f"  {area.name:12} {area.status:9} {area.detail}" + (f"  fix: {area.fix}" if area.fix else ""))
        return lines

    @property
    def exit_code(self) -> int:
        return self.exit


class Step(Model):
    name: str
    host: str = ""
    status: str  # ok, failed, warning, skipped, planned
    detail: str = ""
    fix: str = ""


class CoordinatorMove(Model):
    tool: str = TOOL
    source: str = ""  # who drove before
    target: str = ""
    epoch: int = 0
    done: bool = False
    steps: list[Step] = []
    error: Problem | None = None
    exit: int = 0

    def render(self) -> list[str]:
        head = "moved" if self.done else "not moved" if self.error else "preview (run with --yes)"
        lines = [f"MOVE  {self.source or '?'} -> {self.target} (epoch {self.epoch}): {head}"]
        for step in self.steps:
            lines.append(f"  {step.status:8} {step.name}" + (f" on {step.host}" if step.host else "") + (f": {step.detail}" if step.detail else "")
                         + (f"  fix: {step.fix}" if step.fix else ""))
        if self.error:
            lines.append(f"{self.error.code}: {self.error.message}" + (f"\n  {self.error.fix}" if self.error.fix else ""))
        return lines

    @property
    def exit_code(self) -> int:
        return self.exit


def _settings() -> dict[str, Any]:
    values = runtime().settings
    values = values.of("heinzel") if hasattr(values, "of") else values
    return values if isinstance(values, dict) else dict(values)


def _jobs() -> dict[str, str]:
    return dict(_settings().get("coordinator_jobs") or {})


def _last(done: Any) -> str:
    return str(((done.err or done.out).strip().splitlines() or [f"exit {done.rc}"])[-1])[:200]


class Mac:
    """One Mac of the record, and how to run a script on it."""

    def __init__(self, host: driver.Host, here: str):
        self.name, self.local, self.alias = host.name, host.name == here, host.ssh or host.name

    def run(self, script: str, timeout: float = 120) -> Any:
        argv = ["/bin/sh", "-c", ENV + script] if self.local else ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.alias, ENV + script]
        return runtime().providers.commands.run(argv, timeout=timeout)


def stop_script(label: str) -> str:
    """Unload LABEL and keep it from loading at the next login; fails when it is still loaded."""
    job = f"{DOMAIN}/{shlex.quote(label)}"
    return (f"launchctl bootout {job} 2>/dev/null; launchctl disable {job}; "
            f"for i in 1 2 3 4 5 6 7 8 9 10; do launchctl print {job} >/dev/null 2>&1 || exit 0; sleep 1; done; echo 'still loaded'; exit 1")


def start_script(label: str) -> str:
    """Load LABEL from its plist into the GUI session and (re)start it, so it is a process from after the move."""
    job = f"{DOMAIN}/{shlex.quote(label)}"
    return (f'launchctl enable {job}; launchctl print {job} >/dev/null 2>&1 || launchctl bootstrap {DOMAIN} "$HOME/Library/LaunchAgents/"{shlex.quote(label)}.plist; '
            f"launchctl kickstart -k {job}")


def print_script(label: str) -> str:
    return f"launchctl print {DOMAIN}/{shlex.quote(label)}"


def healthy(printed: str) -> bool:
    """`launchctl print` of a job that runs, or ran and ended well."""
    state = re.search(r"^\s*state = (.+)$", printed, re.M)
    last = re.search(r"^\s*last exit code = (.+)$", printed, re.M)
    return bool(state and state[1].strip() == "running") or bool(last and last[1].strip() in ("0", "(never exited)"))


# ----------------------------------------------------------------------------- status
def status(epoch: int | None = None) -> CoordinatorStatus:
    rt = runtime()
    local = driver.current()
    now = datetime.fromtimestamp(rt.providers.clock.now()).astimezone().isoformat(timespec="seconds")
    out = CoordinatorStatus(host=local.this or local.hostname, driver=local.driver, epoch=local.epoch, checked_at=now)
    checkout = fence.records()
    if checkout is None or not fence.coordinated(local):
        out.may_act = True
        out.areas = [Area(name="record", status="up", detail="not coordinated: no hosts file names a driver, so nothing is fenced")]
        return out
    try:
        record = fence.fetch(checkout)
    except Refuse as error:
        out.status, out.exit = "down", 3
        out.error = Problem(code="unreachable", message=error.message, fix="sm coordinator status (again, when origin answers)")
        out.areas = [Area(name="record", status="down", detail=error.message, fix=out.error.fix)]
        return out
    found = fence.judge(record, "a writing job", epoch)
    out.host, out.driver, out.epoch, out.may_act = record.this or record.hostname, record.driver, record.epoch, found.allowed
    if not found.allowed:
        out.error = Problem(code=found.code, message=found.message, fix=found.fix)
    out.areas = [Area(name="record", status="up", detail=f"driver {record.driver or 'none'}, epoch {record.epoch}, fetched from origin")]
    mine = bool(record.driver) and record.driver == record.this
    here = Mac(driver.Host(name=out.host), out.host)
    jobs = _jobs()
    if not jobs:
        out.areas.append(Area(name="jobs", status="up", detail="none named (setting coordinator_jobs)"))
    for name, label in jobs.items():
        if name == FOLLOWER and record.release_test and out.host not in record.release_test:
            out.areas.append(Area(name=name, status="up", detail=f"runs on {', '.join(record.release_test)}"))
            continue
        done = here.run(print_script(label), timeout=30)
        wanted = mine or (name == FOLLOWER and out.host in record.release_test)
        if not wanted:
            out.areas.append(Area(name=name, status="up", detail="standby: loaded, fenced" if done.rc == 0 else "standby: stopped"))
        elif done.rc:
            out.areas.append(Area(name=name, status="down", detail=f"{label} is not loaded", fix=f"sm coordinator move {out.host} --yes"))
        else:
            ok = healthy(done.out)
            out.areas.append(Area(name=name, status="up" if ok else "degraded", detail="loaded" if ok else "loaded; its last run failed",
                                  fix="" if ok else print_script(label).replace("$(id -u)", "$UID")))
    if any(a.status != "up" for a in out.areas) or not record.driver:
        out.status, out.exit = "degraded", 3
    return out


# ----------------------------------------------------------------------------- the record
def rewrite(text: str, to: str, epoch: int) -> str:
    """TEXT with `driver` and `epoch` set; everything from the first [[host]] on is left as it is."""
    at = re.search(r"^\[\[host\]\]", text, re.M)
    head, rest = (text[:at.start()], text[at.start():]) if at else (text, "")
    head, found = re.subn(r"^driver\s*=.*$", f'driver = "{to}"', head, flags=re.M)
    if not found:
        head = f'driver = "{to}"\n' + head
    head, found = re.subn(r"^epoch\s*=.*$", f"epoch = {epoch}", head, flags=re.M)
    if not found:
        head = re.sub(r'^(driver = ".*")$', rf"\1\nepoch = {epoch}", head, count=1, flags=re.M)
    return head + rest


def commit_record(checkout: Path, to: str, epoch: int) -> str:
    """Commit driver and epoch on top of origin/main in a worktree of its own and push; the checkout others work in is not
    touched. A push that lost a race is refused and changed nothing: origin takes one writer of an epoch."""
    git = driver_state.git
    tree = statedir.root() / "coordinator-record"

    def must(done: Any, what: str) -> None:
        if done.rc:
            raise Refuse(f"{what}: {_last(done)}", "run the same move again", code=2)

    git("worktree", "remove", "--force", str(tree), cwd=checkout)  # a leftover of an interrupted move; absent is fine
    must(git("worktree", "add", "--quiet", "--detach", str(tree), fence.REF, cwd=checkout), "git worktree add")
    try:
        path = tree / driver.HOSTS_FILE
        before = path.read_text()
        if driver.parse(before, str(path)).epoch >= epoch:  # another move pushed since the preflight: never reuse an epoch
            raise Refuse("the record moved on origin while this move ran", "run the same move again", code=2)
        text = rewrite(before, to, epoch)
        check = driver.parse(text, str(path))
        if (check.driver, check.epoch) != (to, epoch):
            raise Refuse(f"{driver.HOSTS_FILE} could not be rewritten", "edit driver and epoch by hand, commit and push", code=2)
        path.write_text(text)
        must(git("add", driver.HOSTS_FILE, cwd=tree), "git add")
        must(git("commit", "--quiet", "-m", f"chore(coordinator): driver {to}, epoch {epoch}", cwd=tree), "git commit")
        must(git("push", "--quiet", "origin", f"HEAD:refs/heads/{fence.BRANCH}", cwd=tree), "git push")
    finally:
        git("worktree", "remove", "--force", str(tree), cwd=checkout)
    git("pull", "--ff-only", "--quiet", cwd=checkout)  # this Mac's own view (banner, go); the jobs read origin
    return f"driver {to}, epoch {epoch} pushed"


# ----------------------------------------------------------------------------- move
def preflight(mac: Mac, others: list[Mac], checkout: Path, jobs: dict[str, str]) -> list[Step]:
    fix = f"fix it on {mac.name}, then run the same move again"
    done = mac.run("true", timeout=30)
    if done.rc:
        return [Step(name="reachable", host=mac.name, status="failed", detail=_last(done), fix=f"ssh {mac.alias} true")]
    there = str(checkout)
    home = str(Path.home())
    there = '"$HOME"/' + shlex.quote(there[len(home) + 1:]) if there.startswith(home + "/") else shlex.quote(there)
    checks = {name: script.replace("{records}", there) for name, script in dict(_settings().get("coordinator_checks") or {}).items()}
    checks |= {f"job {name}": f'test -f "$HOME/Library/LaunchAgents/"{shlex.quote(label)}.plist || {{ echo "no plist of {label}"; exit 1; }}'
               for name, label in jobs.items()}
    steps = []
    for name, script in checks.items():
        done = mac.run(script)
        hint = fix if mac.local else f"{fix} (the keychain is not readable over ssh: run the move on {mac.name} itself)"
        steps.append(Step(name=f"preflight {name}", host=mac.name, status="failed" if done.rc else "ok",
                          detail=_last(done) if done.rc else "", fix=hint if done.rc else ""))
    for other in others:  # the runner broker reaches its hosts over ssh; a sleeping laptop does not stop a move
        done = mac.run(f"ssh -o BatchMode=yes -o ConnectTimeout=10 {shlex.quote(other.alias)} true", timeout=30)
        steps.append(Step(name=f"preflight ssh {other.name}", host=mac.name, status="warning" if done.rc else "ok", detail=_last(done) if done.rc else ""))
    return steps


def hand_over(mac: Mac, what: str, by: str = "") -> tuple[bool, str]:
    """`sm daemon export-state` or `import-state` on MAC."""
    if mac.local:
        try:
            result = driver_state.export(by=by) if what == "export" else driver_state.import_()
        except Refuse as refusal:
            return False, refusal.message
        return True, "; ".join(result.lines)
    done = mac.run(f"sm daemon {what}-state" + (f" --by {shlex.quote(by)}" if by else ""), timeout=300)
    return done.rc == 0, _last(done) if done.rc or done.out.strip() else ""


def move(to: str, yes: bool, without_state: bool) -> CoordinatorMove:
    out = CoordinatorMove(target=to)

    def stop(code: str, message: str, fix: str, exit_: int) -> CoordinatorMove:
        out.error, out.exit = Problem(code=code, message=message, fix=fix), exit_
        return out

    checkout = fence.records()
    if checkout is None:
        return stop("refused", "the management checkout is not configured: set queue_records_dir", "sm self config", 2)
    try:
        record = fence.fetch(checkout)
    except Refuse as error:
        return stop("unreachable", error.message, "sm coordinator status", 2)
    jobs = _jobs()
    if not jobs:
        return stop("refused", "no jobs to move are named: set coordinator_jobs (name = launchd label)", "sm self config", 2)
    names = [h.name for h in record.hosts]
    if to not in names:
        return stop("refused", f"{to} is not a Mac of {driver.HOSTS_FILE} ({', '.join(names) or 'none listed'})", "sm coordinator status", 2)
    here = record.this
    macs = {h.name: Mac(h, here) for h in record.hosts}
    target, others = macs[to], [m for n, m in macs.items() if n != to]
    same = record.driver == to
    store = runtime().providers.store
    saved = store.load(STORE_KIND, STORE_KEY) or {}
    epoch = record.epoch if same else record.epoch + 1
    resumed = same and saved.get("target") == to and saved.get("epoch") == epoch
    previous = str(saved.get("source") or "") if resumed else "" if same else record.driver
    out.source, out.epoch = previous or record.driver, epoch
    movable = {n: label for n, label in jobs.items() if not (n == FOLLOWER and record.release_test)}

    out.steps = preflight(target, others, checkout, movable)
    failed = [s for s in out.steps if s.status == "failed"]
    if failed:
        return stop("refused", f"the preflight of {to} failed ({', '.join(s.name for s in failed)}): nothing was changed", failed[0].fix, 2)
    if not yes:
        plan = [] if same else [("stop the jobs", to), ("push the record", "")]
        plan += [("stop the jobs", m.name) for m in others]
        plan += [("hand the driver state over", to)] if previous else []
        plan += [(f"start {name}", to) for name in movable] + [("verify", to)]
        out.steps += [Step(name=name, host=host, status="planned") for name, host in plan]
        return out

    imported = bool(resumed and saved.get("imported"))
    if not same:
        for name, label in movable.items():  # idle standby jobs must not act between the push and the state import
            done = target.run(stop_script(label))
            if done.rc:
                return stop("refused", f"{name} on {to} did not stop ({_last(done)}): nothing was pushed", f"ssh {target.alias} {print_script(label)}", 2)
        try:
            detail = commit_record(checkout, to, epoch)
        except Refuse as refusal:
            return stop("refused", f"the record was not pushed: {refusal.message}", f"sm coordinator move {to} --yes", 2)
        out.steps.append(Step(name="push the record", status="ok", detail=detail))
        store.save(STORE_KIND, STORE_KEY, {"target": to, "source": previous, "epoch": epoch, "imported": False})

    reachable = {}
    for mac in others:
        reachable[mac.name] = mac.run("true", timeout=30).rc == 0
        if not reachable[mac.name]:
            out.steps.append(Step(name="stop the jobs", host=mac.name, status="skipped", detail="unreachable; fencing keeps its jobs from writing"))
            continue
        kept = [f"{name}: {_last(done)}" for name, label in movable.items() if (done := mac.run(stop_script(label))).rc]
        out.steps.append(Step(name="stop the jobs", host=mac.name, status="warning" if kept else "ok",
                              detail=f"{'; '.join(kept)} (fencing keeps it from writing)" if kept else ""))

    if previous and not imported:
        old = macs.get(previous)
        if old is None or not reachable.get(previous):
            out.steps.append(Step(name="export the state", host=previous, status="skipped", detail="unreachable: the last export on origin is used"))
        else:
            ok, detail = hand_over(old, "export", by=previous)
            out.steps.append(Step(name="export the state", host=previous, status="ok" if ok else "warning" if without_state else "failed", detail=detail))
            if not ok and not without_state:
                return stop("refused", f"the driver state of {previous} was not exported; the record names {to}, no job runs there yet",
                            f"sm coordinator move {to} --yes (again after the fix; --without-state takes the last export)", 1)
        ok, detail = hand_over(target, "import")
        out.steps.append(Step(name="import the state", host=to, status="ok" if ok else "failed", detail=detail))
        if not ok:
            return stop("refused", f"{to} did not import the driver state; no job runs there yet", f"sm coordinator move {to} --yes", 1)
        store.save(STORE_KIND, STORE_KEY, {"target": to, "source": previous, "epoch": epoch, "imported": True})
    else:
        out.steps.append(Step(name="import the state", host=to, status="skipped", detail="done before" if imported else "the driver does not change here"))

    broken = []
    for name, label in movable.items():
        done = target.run(start_script(label))
        out.steps.append(Step(name=f"start {name}", host=to, status="failed" if done.rc else "ok", detail=_last(done) if done.rc else ""))
        broken += [name] if done.rc else []
    for name, label in movable.items():
        if name in broken:
            continue
        done = target.run(print_script(label), timeout=30)
        if done.rc or not healthy(done.out):
            broken.append(name)
            out.steps.append(Step(name=f"verify {name}", host=to, status="failed", detail=_last(done) if done.rc else "loaded, but its last run failed"))
    done = target.run(f"sm coordinator status --fence --epoch {epoch} --format json")
    out.steps.append(Step(name="verify the record", host=to, status="failed" if done.rc else "ok",
                          detail=_last(done) if done.rc else f"may act at epoch {epoch}"))
    broken += ["record"] if done.rc else []
    if broken:
        return stop("refused", f"moved, but not verified on {to}: {', '.join(broken)}", f"sm coordinator move {to} --yes", 1)
    out.done = True
    return out


@native("coordinator status", help=H(
    "Which Mac drives, at which epoch, whether this Mac may act, and the driver's jobs.",
    "Use before acting as the coordinator, after a move, and in a script before it writes (--fence).",
    "nothing (fetches the record from origin and reads launchctl).",
    "sm coordinator status", "sm coordinator move NAME",
    "A script of the driver passes --fence right before each write, with --epoch E of its own start: exit 2 means do nothing.\n"
    "Exit 3: the record cannot be fetched, or a job of the driver does not run."))
def coordinator_status(
    fence_: bool = typer.Option(False, "--fence", help="Only the question whether this Mac may act: exit 0 yes, 2 no; no jobs are read."),
    epoch: int | None = typer.Option(None, "--epoch", metavar="N", help="The epoch the asking process started with; another one may not act."),
) -> CoordinatorStatus:
    if not fence_:
        return status(epoch)
    found = fence.verdict("this script")
    if found.allowed and epoch is not None and found.record.driver and found.record.epoch != epoch:
        found = fence.judge(found.record, "this script", epoch)
    now = datetime.fromtimestamp(runtime().providers.clock.now()).astimezone().isoformat(timespec="seconds")
    record = found.record
    out = CoordinatorStatus(host=record.this or record.hostname, driver=record.driver, epoch=record.epoch, may_act=found.allowed, checked_at=now,
                            exit=0 if found.allowed else 2)
    if not found.allowed:
        out.error = Problem(code=found.code, message=found.message, fix=found.fix)
    return out


@native("coordinator move", writes=True, writes_if="yes", help=H(
    "Move the coordinator to another Mac: preflight, push driver and epoch+1, hand the state over, move the jobs, verify.",
    "Use when taking over or handing off; without --yes it only runs the preflight and shows the plan.",
    "with --yes: pushes config/hosts.toml to origin/main of the management repository, stops and starts launchd jobs on the Macs "
    "(over ssh), exports and imports the driver state.",
    "sm coordinator move mini --yes", "sm coordinator status",
    "A failed preflight changes nothing (exit 2). The old Mac need not be reachable: fencing keeps its jobs from writing.\n"
    "Running the same move again continues it, also when the record already names the target (it restarts the jobs)."))
def coordinator_move(
    to: str = typer.Argument(..., metavar="NAME", help="The target's name in config/hosts.toml."),
    yes: bool = typer.Option(False, "--yes", help="Do it; without it: preflight and plan only."),
    without_state: bool = typer.Option(False, "--without-state", help="When the old Mac cannot export its state: take the last export on origin."),
) -> CoordinatorMove:
    return move(to, yes, without_state)
