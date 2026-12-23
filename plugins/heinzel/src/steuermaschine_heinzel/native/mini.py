"""mini verify: prove the Mini runs a healthy, accepted Core release (LIVE-OK). Read-only: it asks the installed
product for its version and status, reads two URLs and the release receipts; it never restarts or signals anything.
mini update: when that proof fails, the supported update, a restart of the web and daemon jobs, then the same proof.

`verify(world, minimum)` and `update(world, minimum)` are the importable functions (go --live, release verify --mini
and release resume --live use them).
"""

from __future__ import annotations

import datetime
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, cast

import typer
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, Field

from steuermaschine.config import child_environment, path_with
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import native
from steuermaschine.protocols import Commands

from . import release_stages, updater_hold
from .go import world
from .go_lib import probes
from .mini_lib import gui, serve
from .mini_lib import host as mini_host
from .mini_lib import marker as stale

VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
RC_VERSION = r"[0-9]+\.[0-9]+\.[0-9]+rc[1-9][0-9]*"
CHANNEL = "stable"
"""The update channel of the live Mini (`hz system update --channel stable`). It stays stable: a release candidate is
never offered there, so `sm release drive X.Y.ZrcN` runs without --live and nothing hands an rc to the Mini (bead 9z155)."""
PLUGINS_SHOWN = ("heinzel-google", "heinzel-github", "heinzel-slack")
READ_SECONDS = 12  # one status read or URL
DOCTOR_SECONDS = 90  # the whole doctor runs every check: about 24 s on a Mini at load 20
PROBLEM_SHOWN = 300  # the status problem line in the proof


class MiniSettings(BaseModel):
    mini_port: int = Field(8737, description="The port of the live web service on this machine.")
    mini_remote_url: str | None = Field(None, description="The URL users reach the live service at (over the tailnet); none: LIVE-OK cannot be proven.")
    mini_bin_dir: Path | None = Field(None, description="Where the product's command is installed; put first on PATH for the status reads. Unset: PATH as it is.")
    mini_jobs: list[str] = Field(["io.github.helmut-hoffer-von-ankershoffen.heinzel.web", "io.github.helmut-hoffer-von-ankershoffen.heinzel.daemon"],
                                 description="The launchd jobs `sm mini update` restarts after the update (Core's ui and daemon unit labels).")
    mini_host: str | None = Field(None, description="The ssh host (an alias with key login) the live service runs on when it is not this machine: "
                                                    "`sm mini verify`, `sm mini update` and the other probes of the live service run there, "
                                                    "through the host's own sm. Without it, local proof requires the release-test role in config/hosts.toml.")
    mini_host_sm: str = Field("sm", description="The sm command on mini_host, found on that host's PATH with its ~/.local/bin and "
                                                "/opt/homebrew/bin first; a path starting with `~/` is in that host's home.")
    mini_update_wait_seconds: int = Field(180, description="How long `sm mini update` waits after the restart for the served version to equal the installed one.")
    mini_state_dir: Path | None = Field(None, description="The product's state folder (it holds daemon/mutation-pending.json). Unset: the folder above "
                                                          "mini_update_state's; both unset: `sm mini update` never looks at a stale marker.")
    mini_web_job: str = Field("io.github.helmut-hoffer-von-ankershoffen.heinzel.web",
                              description="The launchd label of the supervised web server; the only job `sm mini update` restarts to clear a stale marker it owns.")
    mini_stale_marker_minutes: int = Field(30, description="How old a mutation marker of the web server must be before `sm mini update` counts it as stale.")
    mini_marker_wait_seconds: int = Field(120, description="How long `sm mini update` waits after that restart for the product's recovery to archive the marker.")


class Unverified(Exception):
    """Required evidence was unavailable or negative."""


class MiniVerify(Model):
    """The proof, as far as it got. `live` only when every line is positive."""

    live: bool = False
    version: str = ""  # the verified version (LIVE-OK X.Y.Z)
    reason: str = ""  # why not, when not live
    target: str = ""
    target_kind: str = ""  # minimum | latest
    target_source: str = ""  # where `latest` came from: GitHub Latest | local receipts
    cli: str = ""
    web_version: str = ""
    web_ok: bool | None = None
    daemon_version: str = ""
    daemon_ok: bool | None = None
    acceptance_run: int | None = None
    local: str = ""  # 200 | unverified
    remote: str = ""  # 200 | unverified
    doctor: str = ""  # healthy | unverified
    plugins: str = ""
    held: str = ""  # the version the Mini's updater holds back for want of an acceptance marker
    problem: str = ""  # the problem the web or daemon status names itself (`hz ui status --json` .problem)
    next: str = ""  # the supported command that problem names
    updated: list[str] = []  # what `sm mini update` did before the proof (empty: nothing was changed)
    warnings: list[str] = []  # extra or stale `ui serve` processes beyond the owned backend; they never change `live`

    def render(self) -> list[str]:
        out = [f"update: {step}" for step in self.updated]
        if self.cli:
            source = f" ({self.target_source})" if self.target_source else ""
            out.append(f"{self.target_kind}={self.target}{source} cli={self.cli}")
        if self.web_ok is not None:
            out.append(f"web={self.web_version} web_ok={self.web_ok} daemon={self.daemon_version} daemon_ok={self.daemon_ok} acceptance_run={self.acceptance_run}")
        if self.doctor:
            out.append(f"local={self.local} tail={self.remote} doctor={self.doctor}")
        if self.live:
            out.append(f"plugins: {self.plugins}")
        out += [f"WARN  {line}" for line in self.warnings]
        out.append(f"LIVE-OK {self.version}" if self.live else f"NOT-LIVE: {self.reason}")
        if not self.live and self.problem:
            out.append(f"PROBLEM  {self.problem}")
        if not self.live and self.next:
            out.append(f"NEXT     {self.next}")
        return out

    @property
    def exit_code(self) -> int:
        return 0 if self.live else 1


def version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def object_data(raw: str, label: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except ValueError:
        raise Unverified(f"{label} returned malformed JSON") from None
    if not isinstance(data, dict):
        raise Unverified(f"{label} did not contain a JSON object")
    return data


def receipt(path: Path) -> dict[str, Any] | None:
    """One release receipt of the scripted era (adopted read-only); a link or an unreadable file is not evidence."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise Unverified(f"{path.name} is not a regular release receipt")
        raw = path.read_text()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise Unverified(f"{path.name} is unreadable") from None
    return object_data(raw, path.name)


PLUGIN_STAMP = re.compile(r"plugin-heinzel-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9]+\.[0-9]+\.[0-9]+(?:_[a-z_]+)?")


def core_receipt(data: dict[str, Any]) -> dict[str, Any]:
    """The core part of the global release receipt. Plugin dispatch stamps (written there by an older `sm release
    plugin`) are not core evidence: a receipt of only those counts as absent, so the proof comes from the tail receipts
    alone, and so does the receipt of a release candidate X.Y.ZrcN. Any other key without an exact version is a broken
    core receipt and stays NOT-LIVE."""
    core = {key: value for key, value in data.items() if not PLUGIN_STAMP.fullmatch(key)}
    if core and re.fullmatch(RC_VERSION, str(core.get("version"))):
        return {}  # a release candidate's receipt is no evidence for the Mini (it never runs an rc): as absent
    if core and not re.fullmatch(VERSION, str(core.get("version"))):
        raise Unverified("global release receipt has no exact version")
    return core


def acceptance_run(data: dict[str, Any]) -> int | None:
    run = data.get("acceptance_run")
    run_id = data.get("acceptance_run_id")
    if (data.get("accepted") is True and data.get("finished") is True and data.get("absorbed_by") is None
            and type(run) is int and run > 0 and (run_id is None or (type(run_id) is int and run_id == run))):
        return run
    return None


def exact_acceptance(version: str, tail_dir: Path, legacy_receipt: dict[str, Any]) -> int | None:
    tail = receipt(tail_dir / f"v{version}.json")
    if tail is not None and tail.get("version") != version:
        raise Unverified(f"v{version}.json does not own v{version}")
    old = legacy_receipt if legacy_receipt.get("version") == version else None
    if tail is not None and old is not None and acceptance_run(tail) != acceptance_run(old):
        raise Unverified(f"conflicting release receipts for v{version}")
    return acceptance_run(tail if tail is not None else old or {})


def latest_acceptance(tail_dir: Path, legacy_receipt: dict[str, Any]) -> str:
    try:
        versions = {path.stem[1:] for path in tail_dir.iterdir() if re.fullmatch(f"v{VERSION}\\.json", path.name)}
    except FileNotFoundError:
        versions = set()
    except OSError:
        raise Unverified("release tail receipts are unreadable") from None
    old = legacy_receipt.get("version")
    if isinstance(old, str) and re.fullmatch(VERSION, old):
        versions.add(old)
    for version in sorted(versions, key=version_key, reverse=True):
        if exact_acceptance(version, tail_dir, legacy_receipt) is not None:
            return version
    raise Unverified("no finished accepted Core release receipt")


def github_latest(w: probes.World) -> str | None:
    """The newest accepted FINAL Core release: GitHub's Latest (never a draft or an rc) whose public acceptance marker
    is positive. None when GitHub does not say, or says something less."""
    try:
        rows = w.gh_json(["release", "list", "-R", release_stages.CORE, "-L", "10", "--json", "tagName,isLatest,isPrerelease,isDraft"])
    except RuntimeError:
        return None
    for row in rows if isinstance(rows, list) else []:
        tag = row.get("tagName") if isinstance(row, dict) else None
        if (isinstance(row, dict) and row.get("isLatest") is True and not row.get("isPrerelease") and not row.get("isDraft")
                and isinstance(tag, str) and re.fullmatch(f"v{VERSION}", tag)):
            return tag[1:] if published_acceptance(w, tag[1:], None) is not None else None
    return None


def newest_accepted(w: probes.World, tails: Path, legacy_receipt: dict[str, Any]) -> tuple[str, str]:
    """(version, where it came from): the newer of GitHub's accepted Latest and the newest local receipt."""
    published = github_latest(w)
    try:
        local: str | None = latest_acceptance(tails, legacy_receipt)
    except Unverified:
        if published is None:
            raise
        local = None
    if published is not None and (local is None or version_key(published) >= version_key(local)):
        return published, "GitHub Latest, accepted"
    assert local is not None
    return local, "local receipts; GitHub Latest unavailable" if published is None else "local receipts"


def satisfies(installed: str, wanted: str) -> bool:
    """PEP 440: the installed version is at least the wanted one."""
    try:
        return Version(installed) >= Version(wanted)
    except InvalidVersion:
        return False


def published_acceptance(w: probes.World, version: str, tail: dict[str, Any] | None) -> int | None:
    """The run named by the release's own positive acceptance marker, for a release whose local receipt was never closed
    (the hosted tail was dispatched again after the release runner stopped). None for anything less than that."""
    if tail is not None and tail.get("absorbed_by") is not None:
        return None
    try:
        asset = w.gh.run(["release", "download", f"v{version}", "-R", release_stages.CORE, "-p", "acceptance.json", "-O", "-"], retry=False)
        marker = object_data(asset.out, "public acceptance marker") if asset.rc == 0 else {}
    except (RuntimeError, Unverified):
        return None
    run = marker.get("acceptance_run")
    if (marker.get("schema") != 1 or marker.get("project") != "heinzel" or marker.get("version") != version
            or marker.get("accepted") is not True or type(run) is not int or run <= 0):
        return None
    return run


# The doctor checks that are about the user's credentials and sign-ins, not about the release: (group, check name,
# status they may have, detail they must match, only in a session without a GUI). Only these may be not up without
# failing the proof; each is a WARN line. Everything else stays as before (fail-closed): any other check down, a
# malformed or self-contradicting report, or a stale daemon tick is not healthy.
# `slack checks down` and `system.credential checks down` mean the whole module's checks did not run: its health
# provider raised (Core's doctor writes one `checks` row then). That is excused only for Core's exact keychain read
# sentence with errSecInteractionNotAllowed (-25308) and only when the doctor itself ran in a session without a GUI
# (an ssh login: SSH_CONNECTION in its environment and `/bin/launchctl managername` exactly Background), where the login keychain
# cannot be unlocked. In the GUI session -25308 means the item's access no longer admits the binary: NOT-LIVE.
def keychain_locked(service: str) -> str:
    """Core's sentence (credential `_service._fail`) for a read of SERVICE/NAME that failed with -25308, whole."""
    return (r"HeinzelError: The keychain \([^\n()]{1,80}(?:\([^\n()]{1,80}\))?\) could not read the credential "
            + service + r"/[a-z0-9_.-]+: KeyringError: [^()\n]*\(-25308, '[^'\n]*'\)\. Unlock the keychain, or set "
            r"\[system\.credential\] backend = \"environment\" and export [A-Z0-9_]+\.")


NOT_ABOUT_THE_RELEASE: tuple[tuple[str, str, str, str, bool], ...] = (
    ("system.credential", "checks", "down", keychain_locked(r"[a-z0-9_.-]+"), True),
    ("slack", "checks", "down", keychain_locked("slack"), True),
    ("ai.access", "ai access", "degraded", r"[^\n]*", False),
    ("system.runner", "claude-code login", "degraded", r"[^\n]*", False),
    ("system.doctor", "process activity", "degraded", r"[^\n]*", False),
)
LAUNCHCTL = "/bin/launchctl"  # the session question: by absolute path, never through PATH
DOCTOR_WARN_SHOWN = 160  # one excused check's detail in its WARN line
STATUSES = ("up", "degraded", "down")  # better to worse; the report's status is the worst of its checks


def excused(group: str, check: dict[str, Any], no_gui: bool) -> bool:
    detail = check.get("detail")
    return any(group == g and check.get("name") == name and check.get("status") == status and (no_gui or not ssh_only)
               and isinstance(detail, str) and re.fullmatch(pattern, detail) is not None
               for g, name, status, pattern, ssh_only in NOT_ABOUT_THE_RELEASE)


def warn_line(group: str, check: dict[str, Any]) -> str:
    detail = one_line(str(check.get("detail")), DOCTOR_WARN_SHOWN)
    if check["name"] == "checks":
        return f"doctor {group}: none of its checks ran (the keychain cannot be read from this session without a GUI): {detail}"
    return f"doctor {group} {check['name']} {check['status']} (a sign-in or load, not the release): {detail}"


def doctor_verdict(report: dict[str, Any], rc: int, no_gui: bool) -> tuple[bool, list[str]]:
    """Healthy, and the WARN lines of the excused checks (NOT_ABOUT_THE_RELEASE) that were not up. RC is the doctor's
    exit code: 1 exactly when the report says down (Core's rule), else the report is not believed."""
    checks = report.get("checks")
    if not isinstance(checks, dict) or report.get("status") not in STATUSES:
        return False, []
    warns: list[str] = []
    seen: list[str] = []
    for group, items in checks.items():
        if not isinstance(items, list):
            return False, []
        for check in items:
            if not isinstance(check, dict) or not isinstance(check.get("name"), str) or check.get("status") not in STATUSES:
                return False, []
            seen.append(check["status"])
            if check["status"] != "up" and excused(group, check, no_gui):
                warns.append(warn_line(group, check))
            elif check["status"] == "down":
                return False, []
    worst = max(seen, key=STATUSES.index, default="up")
    if report["status"] != worst or (rc == 1) != (worst == "down"):
        return False, []  # the report contradicts itself or its exit code
    freshness = [check["status"] for check in checks.get("system.daemon", []) if check["name"] == "last tick"]
    return freshness == ["up"], warns


def fresh_tick(value: object, interval: object, now: float) -> bool:
    if not isinstance(value, str) or type(interval) is not int or interval <= 0:
        return False
    try:
        tick = datetime.datetime.fromisoformat(value)
        if tick.tzinfo is None:
            return False
        age = datetime.datetime.fromtimestamp(now, datetime.UTC) - tick
        # The daemon's own freshness window, and a real observed tick.
        return datetime.timedelta(0) <= age <= datetime.timedelta(minutes=3 * interval)
    except (ValueError, OverflowError):
        return False


def status_problem(status: dict[str, Any]) -> str:
    """The problem a status names itself, on one line, without a home path; empty when it names none."""
    problem = status.get("problem")
    if not isinstance(problem, str):
        return ""
    return one_line(problem, PROBLEM_SHOWN)


def one_line(text: str, limit: int) -> str:
    """TEXT on one line, without a home path, cut at LIMIT."""
    return re.sub(r"(?:/Users|/home)/[^/\s`'\"]+", "~", " ".join(text.split()))[:limit]


def problem_command(problem: str, cli: str) -> str:
    """The product command a problem names in backticks (`hz ui install`), else empty: only that one is supported."""
    found = re.search(rf"`({re.escape(cli)} [a-z][a-z -]*[a-z])`", problem)
    return found.group(1) if found else ""


def observed_version(status: dict[str, Any]) -> str:
    version = status.get("version")
    return version if isinstance(version, str) and re.fullmatch(VERSION, version) else "?"


def product(s: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """The product's command name and the environment it runs in."""
    bin_dir = s.get('mini_bin_dir')
    env = child_environment(PATH=path_with(str(Path(str(bin_dir)).expanduser()))) if bin_dir else child_environment()
    return str(s.get("mini_cli") or "hz"), env


def on_host(w: probes.World, action: str, minimum: str | None) -> MiniVerify:
    """The proof made by the host's own sm (setting mini_host); a host that does not answer is NOT-LIVE, saying so."""
    try:
        return MiniVerify.model_validate(mini_host.proof(w.commands, w.settings, action, minimum))
    except mini_host.HostError as why:
        return MiniVerify(target_kind="minimum" if minimum else "latest", reason=f"the live service's host {mini_host.host_of(w.settings)} gave no proof: {why}")
    except ValueError as why:
        return MiniVerify(target_kind="minimum" if minimum else "latest", reason=f"the proof of {mini_host.host_of(w.settings)} is not a report: {" ".join(str(why).split())[:160]}")


def verify(w: probes.World, minimum: str | None = None) -> MiniVerify:
    """The whole proof. Never raises for missing evidence: the result says how far it got and why it stopped. With the
    setting mini_host, the host's own sm makes it."""
    s = w.settings or {}
    if mini_host.host_of(s):
        return on_host(w, "verify", minimum)
    if why := mini_host.local_refusal(s):
        return MiniVerify(target=minimum or "", target_kind="minimum" if minimum else "latest", reason=why)
    cli_name, env = product(s)
    port = int(s.get("mini_port") or 8737)
    remote = s.get("mini_remote_url")
    out = MiniVerify(target_kind="minimum" if minimum else "latest")
    commands = cast(Commands, w.commands)
    doctor_warnings: list[str] = []

    def ran(*argv: str, timeout: float = READ_SECONDS, report_rc: int = 0) -> Any:
        """The result; an exit code other than 0 is Unverified, except REPORT_RC (the doctor's own "something is down",
        exit 1, still with its full JSON report, judged check by check against that code)."""
        res = commands.run(list(argv), timeout=timeout, env=env)
        if res.rc == 124:
            raise Unverified(f"{' '.join(argv)} timed out after {timeout:g} s")
        if res.rc == 127:
            raise Unverified(f"{' '.join(argv)} unavailable")
        if res.rc and res.rc != report_rc:
            raise Unverified(f"{' '.join(argv)} exited {res.rc}")
        return res

    def command(*argv: str, timeout: float = READ_SECONDS) -> str:
        return str(ran(*argv, timeout=timeout).out)

    def http_code(url: str) -> str:
        return command("curl", "--disable", "--silent", "--noproxy", "*", "--max-time", "8", "--output", os.devnull, "--write-out", "%{http_code}", url).strip()

    try:
        versions = re.findall(rf"^\S+ ({VERSION})$", command(cli_name, "--version"), re.MULTILINE)
        if len(versions) != 1:
            raise Unverified(f"{cli_name} --version did not report one exact Core version")
        cli = versions[0]
        legacy_receipt = core_receipt(receipt(w.state_dir / "release.json") or {})
        tails = w.state_dir / "release"
        if minimum:
            out.target = minimum
        else:
            out.target, out.target_source = newest_accepted(w, tails, legacy_receipt)
        out.cli = cli
        if not satisfies(cli, out.target):
            held = updater_hold.held_version(s)
            if held and version_key(held) > version_key(cli) and version_key(held) >= version_key(out.target):
                out.held = held
                raise Unverified(updater_hold.held_reason(held, cli, receipt(tails / f"v{held}.json")))
            raise Unverified(f"installed v{cli} does not satisfy {out.target_kind} v{out.target}")
        run = exact_acceptance(cli, tails, legacy_receipt)
        if run is None:
            run = published_acceptance(w, cli, receipt(tails / f"v{cli}.json"))
        if run is None:
            raise Unverified(f"v{cli} has no finished positive acceptance verdict")

        web = object_data(command(cli_name, "ui", "status", "--json"), "web status")
        dae = object_data(command(cli_name, "system", "daemon", "status", "--json"), "daemon status")
        out.web_ok = (web.get("installed") is True and web.get("loaded") is True and web.get("ready") is True
                      and type(web.get("port")) is int and web["port"] == port
                      and isinstance(web.get("instance"), str) and bool(re.fullmatch(r"[0-9a-f]{32}", web["instance"]))
                      and web.get("version") == cli)
        out.daemon_ok = (dae.get("installed") is True and dae.get("owned") is True and dae.get("loaded") is True
                         and dae.get("paused") is False and dae.get("version_mismatch") is False
                         and dae.get("version") == cli and dae.get("installed_version") == cli
                         and fresh_tick(dae.get("last_tick"), dae.get("interval_minutes"), w.now()))
        # Only validated versions are shown, never raw status output.
        out.web_version, out.daemon_version, out.acceptance_run = observed_version(web), observed_version(dae), run
        if not out.web_ok or not out.daemon_ok:
            named = [(what, said) for what, ok, data in (("web", out.web_ok, web), ("daemon", out.daemon_ok, dae))
                     if not ok and (said := status_problem(data))]
            out.problem = "; ".join(f"{what}: {said}" for what, said in named)
            out.next = next((found for _, said in named if (found := problem_command(said, cli_name))), "")
            raise Unverified("web or daemon ownership, readiness, or running version is unverified"
                             + (f": {out.problem}" if out.problem else ""))
        local = http_code(f"http://127.0.0.1:{port}/")
        tail = http_code(str(remote)) if remote else ""
        doctor = ran(cli_name, "system", "doctor", "--json", timeout=DOCTOR_SECONDS, report_rc=1)
        healthy, doctor_warnings = doctor_verdict(object_data(doctor.out, "doctor"), doctor.rc, no_gui_session(commands, env))
        out.local, out.remote, out.doctor = ("200" if local == "200" else "unverified"), ("200" if tail == "200" else "unverified"), ("healthy" if healthy else "unverified")
        if not remote:
            raise Unverified("the remote URL is not configured (setting mini_remote_url), so reachability for users is unverified")
        if local != "200" or tail != "200" or not healthy:
            raise Unverified("HTTP reachability or doctor health is unverified")
        try:
            plugins = json.loads(command(cli_name, "system", "plugin", "list", "--json"))
            out.plugins = " ".join(f"{p['distribution'].removeprefix('heinzel-')}={p['version']}/{p.get('source_kind') or '?'}"
                                   for p in plugins if p["distribution"] in PLUGINS_SHOWN) or "none-of-google/github/slack"
        except (Unverified, ValueError, TypeError, KeyError):
            out.plugins = "unreadable"
        out.live, out.version = True, cli
    except Unverified as exc:
        out.reason = str(exc)
    out.warnings = [*doctor_warnings, *serve.warnings(w.commands, port, out.cli, os.getpid(), env)]
    return out


UPDATE_SECONDS = 900
REPO_REFUSAL = re.compile(r"^Can[\u2019']t read the repository of ([a-z0-9][a-z0-9._-]*): (.+?)\.?$", re.MULTILINE)
GITHUB_REFUSED = "GitHub refused access"


def no_gui_session(commands: Any, env: dict[str, str]) -> bool:
    """This is an ssh login (SSH_CONNECTION) whose session has no GUI: the system's launchctl answers exactly Background.
    The login keychain cannot be read here; anything else may be a GUI session."""
    if not env.get("SSH_CONNECTION"):
        return False
    manager = commands.run([LAUNCHCTL, "managername"], timeout=READ_SECONDS, env=env)
    return bool(manager.rc == 0 and manager.out.strip() == "Background")


def credentials_only(output: str) -> list[str]:
    """The plugins whose repository the product could not read, when every such refusal is GitHub refusing access (in a
    session without the keychain: no credentials); empty when there is none, or any other refusal (network, missing
    repository, anything else) is among them: those keep their own words."""
    found = REPO_REFUSAL.findall(output)
    if not found or any(not why.startswith(GITHUB_REFUSED) for _, why in found):
        return []
    return sorted({name for name, _ in found})


class Updater:
    """`sm mini update`'s product commands, each printed as one step: in the GUI login session when this is an ssh login
    without one (the keychain is readable only there), else right here."""

    def __init__(self, w: probes.World, cli_name: str, env: dict[str, str]) -> None:
        self.w, self.cli, self.env = w, cli_name, env
        self.commands: Any = w.commands
        self.steps: list[str] = []
        self.no_gui = no_gui_session(self.commands, env)
        self.gui = gui.Gui(self.commands, w.clock, w.state_dir / "mini-update")
        self.gui_refused = ""  # why the GUI session could not run it (then it ran here)

    def run(self, *words: str, timeout: float = UPDATE_SECONDS) -> Any:
        argv = [self.cli, *words]
        if self.no_gui and not self.gui_refused:
            try:
                done = self.gui.run(argv, self.env, timeout)
                self.steps.append(f"{' '.join(argv)}: ran in the GUI login session ({self.gui.domain}), exit {done.rc}")
                return done
            except gui.NoGui as why:
                self.gui_refused = str(why)
                self.steps.append(f"the GUI login session could not run it ({why}); running it in this ssh session")
        done = self.commands.run(argv, timeout=timeout, env=self.env)
        return done

    def kickstart(self, label: str) -> Any:
        return self.commands.run([LAUNCHCTL, "kickstart", "-k", f"gui/{os.getuid()}/{label}"], timeout=60)


def update_refusal(u: Updater, done: Any) -> str:
    """NOT-LIVE's reason for a failed product update; a keychain-only refusal in a session without it says so plainly."""
    names = credentials_only(f"{done.out}\n{done.err}") if u.no_gui and u.gui_refused else []
    if names:
        return (f"credentials unavailable here: this ssh session has no GUI, so the keychain cannot be read and the private "
                f"repositories of {', '.join(names)} could not be checked (the product said GitHub refused access). The "
                f"update refused and no check was skipped; the GUI login session could not run it: {u.gui_refused}")
    tail = (done.err or done.out).strip().splitlines()[-1:] or [""]
    return f"{u.cli} system update exited {done.rc}: {tail[0][:160]}"


def clear_stale_marker(u: Updater, s: dict[str, Any]) -> str:
    """When the product's state folder is known and its mutation marker is an old one the running supervised web server
    owns, restart that web job (launchctl kickstart -k, the job the product installed) so its recovery archives the
    marker, then `hz system doctor fix --yes` if it is still there. Returns NOT-LIVE's reason, "" to go on. Every
    step is printed; a marker of any other owner is left to the product."""
    folder = stale.state_dir(s)
    if folder is None:
        return ""
    path = folder / stale.MARKER
    if not stale.present(path):
        return ""
    found = stale.owner(path, u.w.now())
    if found is None:
        u.steps.append("mutation marker present but not the product's exact record: left to the product")
        return ""
    label = str(s.get("mini_web_job") or MiniSettings.model_fields["mini_web_job"].default)
    minutes = int(s.get("mini_stale_marker_minutes") or MiniSettings.model_fields["mini_stale_marker_minutes"].default)
    why = stale.stale_web_owner(u.commands, found, f"gui/{os.getuid()}/{label}", minutes * 60, u.env, folder / stale.LIFECYCLE_LOCK)
    if why:
        u.steps.append(f"mutation marker of pid {found.pid} left to the product: {why}")
        return ""
    u.steps.append(f"stale mutation marker ({int(found.age // 60)} min old) owned by the supervised web server pid {found.pid}: restarting {label}")
    kicked = u.kickstart(label)
    if kicked.rc:
        return f"launchctl kickstart -k {label} exited {kicked.rc}; the stale mutation marker stays"
    u.steps.append(f"kickstarted {label}")
    wait = int(s.get("mini_marker_wait_seconds") or MiniSettings.model_fields["mini_marker_wait_seconds"].default)
    deadline = u.w.now() + wait
    clock: Any = u.w.clock
    while stale.alive(u.commands, found.pid, u.env) and u.w.now() < deadline:
        clock.sleep(5)
    if stale.alive(u.commands, found.pid, u.env):
        return f"the web server pid {found.pid} still runs after the restart; the stale mutation marker stays"
    u.steps.append(f"the marker's owner pid {found.pid} ended")
    while stale.present(path) and u.w.now() < deadline:
        clock.sleep(5)
    if stale.present(path):
        fixed = u.run("system", "doctor", "fix", "--yes", timeout=DOCTOR_SECONDS * 2)
        u.steps.append(f"{u.cli} system doctor fix --yes: exit {fixed.rc}")
        if stale.present(path):
            return "the stale mutation marker remained after the web restart and `hz system doctor fix --yes`; nothing was updated"
    u.steps.append("the stale mutation marker is gone (taken by the product's recovery)")
    return ""


def held_back(gh: Any, version: str, repair: bool = False) -> str:
    """Why the live Mini is not brought to `version` ('' when it may be): it is a release candidate, by its name or, with a
    plain number, by its stage on GitHub. A stage nobody can say holds it back too: GitHub does not answer, or the facts contradict
    each other, and then the stable channel may offer just what nobody released. REPAIR: the Mini mends itself while GitHub is
    silent; `hz system update --channel stable` never takes a pre-release, and the proof reads the release again."""
    from .release_lib import stage

    try:
        candidate = by_name(version) or stage.exact(stage.reader(gh, release_stages.CORE), version) == stage.CANDIDATE
    except stage.Unclear as why:
        if repair and isinstance(why, stage.Unread):
            return ""
        return f"it cannot be said whether v{version} is a release or a candidate ({why}), so it is not made live on the Mini"
    return candidate_reason(version) if candidate else ""


def by_name(version: str) -> bool:
    return re.fullmatch(RC_VERSION, version) is not None


def candidate_reason(version: str) -> str:
    return (f"v{version} is a release candidate and the Mini follows the {CHANNEL} channel, which never offers one: "
            "a candidate is never made live on the Mini (run its release without --live)")


def update(w: probes.World, minimum: str | None = None) -> MiniVerify:
    """Make the proof hold: nothing when it holds already. Else: a stale mutation marker of the supervised web server is
    cleared (clear_stale_marker); the supported `hz system update --channel stable --yes` runs, in the GUI login session
    when this is an ssh login without one; when the proof still fails, `launchctl kickstart -k` of both jobs, then the
    proof again until the version served on the port equals the installed one and the rest holds (or the wait ends). An
    installed version older than --minimum after the update (the stable channel does not offer it yet) restarts nothing.
    With the setting mini_host, the host's own sm does all of it there."""
    if minimum and by_name(minimum):  # before the host hop: nothing runs, nothing restarts
        return MiniVerify(target=minimum, target_kind="minimum", reason=candidate_reason(minimum))
    if mini_host.host_of(w.settings):
        return on_host(w, "update", minimum)
    if why := mini_host.local_refusal(w.settings or {}):
        return MiniVerify(target=minimum or "", target_kind="minimum" if minimum else "latest", reason=why)
    if minimum and (why := held_back(w.gh, minimum, repair=True)):
        return MiniVerify(target=minimum, target_kind="minimum", reason=why)
    before = verify(w, minimum)
    if before.live:
        return before.model_copy(update={"updated": ["nothing to do: already live"]})
    s = w.settings or {}
    cli_name, env = product(s)
    u = Updater(w, cli_name, env)
    if blocked := clear_stale_marker(u, s):
        return before.model_copy(update={"reason": blocked, "updated": u.steps})
    done = u.run("system", "update", "--channel", "stable", "--yes")
    if done.rc:
        return before.model_copy(update={"reason": update_refusal(u, done), "updated": u.steps})
    steps = [*u.steps, f"{cli_name} system update --channel stable --yes: ok"]
    after = verify(w, minimum)
    if after.live:
        return after.model_copy(update={"updated": steps})
    if after.cli and minimum and version_key(after.cli) < version_key(minimum):
        return after.model_copy(update={"updated": [*steps, f"the stable channel does not offer v{minimum} yet; nothing restarted"]})
    for job in s.get("mini_jobs") or MiniSettings.model_fields["mini_jobs"].default:
        kicked = u.kickstart(job)
        if kicked.rc:
            return after.model_copy(update={"reason": f"launchctl kickstart -k {job} exited {kicked.rc}", "updated": steps})
        steps.append(f"kickstarted {job}")
    deadline = w.now() + int(s.get("mini_update_wait_seconds") or 180)
    while not (after := verify(w, minimum)).live and w.now() < deadline:
        clock: Any = w.clock
        clock.sleep(10)
    if not after.live and after.web_version and after.web_version != after.cli and after.cli:
        after.reason = f"the version served on port {int(s.get('mini_port') or 8737)} is {after.web_version or '?'}, the installed one {after.cli}"
    return after.model_copy(update={"updated": steps})


def reconcile_update(w: probes.World, proof: MiniVerify) -> None:
    """Retire only the window for this live version and its exact published acceptance run."""
    if (not proof.live or not re.fullmatch(VERSION, proof.version) or proof.acceptance_run is None
            or release_stages.window_version(release_stages.window_path()) != proof.version):
        return
    observed_at = w.now()
    tag, repository = f"v{proof.version}", release_stages.CORE
    try:
        release = w.gh_json(["release", "view", tag, "-R", repository, "--json", "tagName,isDraft,isPrerelease"])
        if (not isinstance(release, dict) or release.get("tagName") != tag or release.get("isDraft") is not False
                or release.get("isPrerelease") is not False):
            raise Unverified("release is not public and final")
        asset = w.gh.run(["release", "download", tag, "-R", repository, "-p", "acceptance.json", "-O", "-"], retry=False)
        if asset.rc != 0:
            raise Unverified("public acceptance marker is unavailable")
        marker = object_data(asset.out, "public acceptance marker")
        if (type(marker.get("schema")) is not int or marker["schema"] != 1 or marker.get("project") != "heinzel"
                or marker.get("version") != proof.version or marker.get("accepted") is not True
                or type(marker.get("acceptance_run")) is not int or marker["acceptance_run"] != proof.acceptance_run):
            raise Unverified("public and local acceptance records do not match")
    except (RuntimeError, Unverified):
        proof.warnings.append(f"release window for {tag} kept: exact public acceptance could not be verified")
        return
    if release_stages.reconcile_live_window(w.state_dir, proof.version, observed_at):
        proof.updated.append(f"recorded LIVE-OK and closed the release window for {tag}")


@native("mini verify", writes=False, replaces=("hz-verify-mini",), help=H(
    "Prove the production host runs a healthy, accepted Core release (LIVE-OK).",
    "Use after a release is published and before telling the owner it is live.",
    "nothing (read-only; it reads the live service's status and two URLs, never restarts or signals it).",
    "sm mini verify --minimum 0.9.39", "sm work sweep   (after LIVE-OK)",
    "Local proof requires this machine to have the release-test role in the management hosts file.\n"
    "Without --minimum the installed version must be the latest one with a finished positive acceptance receipt; with it,\n"
    "that version or a newer accepted one. An unclosed receipt is answered by the release's published acceptance marker.\n"
    "The last line is `LIVE-OK X.Y.Z` (exit 0) or `NOT-LIVE: reason` (exit 1).\n"
    "Proof: the installed version, its acceptance receipt, web and daemon owned, loaded, ready and on that version with a\n"
    "fresh daemon tick, HTTP 200 locally and at the remote URL, and a healthy doctor: no check down, its status and exit\n"
    "code agreeing. Excused, each as a WARN line: the Slack and credential checks that could not run because the keychain\n"
    "cannot be read in an ssh session without a GUI (-25308; in the GUI session it fails), and the listed sign-in and\n"
    "load checks degraded (degraded never fails the proof).\n"
    "With the setting mini_host (the live service runs on another Mac), the host's own sm makes the same proof there over\n"
    "ssh (setting mini_host_sm) and this command prints its report; an unreachable host is a refusal (exit 1, on stderr) and nothing is checked."))
def mini_verify(minimum: str | None = typer.Option(None, "--minimum", metavar="X.Y.Z", help="Accept this version or a newer accepted one.")) -> MiniVerify:
    if minimum is not None and not re.fullmatch(VERSION, minimum):
        raise Refuse("--minimum requires an exact X.Y.Z", "sm mini verify --minimum 0.9.39", code=2)
    w = world()
    reachable(w, "sm mini verify")
    return verify(w, minimum)


def reachable(w: probes.World, command: str) -> None:
    """Refuse when the live service is on another Mac (setting mini_host) and that Mac does not answer over ssh."""
    if not (name := mini_host.host_of(w.settings)):
        return
    try:
        mini_host.reach(w.commands, name)
    except mini_host.HostError as why:
        raise Refuse(f"{command}: the live service's host {name} is unreachable over ssh ({why}); nothing was checked", f"ssh {name} true") from None


@native("mini update", writes=True, help=H(
    "Bring the production host to a healthy, accepted Core release and prove it (LIVE-OK).",
    "Use after a release is accepted, when `sm mini verify` says NOT-LIVE; `sm release drive VERSION --live` runs it itself.",
    "runs `hz system update --channel stable --yes` (from an ssh login without a GUI: as a one-shot launchd job in the GUI login session); "
    "restarts the web job to clear a stale mutation marker it owns, and web and daemon jobs if needed; records LIVE-OK and closes its matching release window after checking public acceptance.",
    "sm mini update --minimum 0.9.53", "sm work sweep   (after LIVE-OK)",
    "In an ssh login without a GUI the keychain cannot be read, so private plugin repositories look refused: the update runs\n"
    "in the GUI login session instead. When no GUI session can run it and the only refusals are GitHub refusing access, the\n"
    "reason says `credentials unavailable here`; nothing is skipped and it stays NOT-LIVE. Any other refusal keeps its words.\n"
    "A daemon/mutation-pending.json older than mini_stale_marker_minutes whose owner is the running supervised web server\n"
    "(same boot, the web job's launchd pid, `ui serve --supervised`, Core's daemon/lifecycle.lock free right now) is cleared\n"
    "by `launchctl kickstart -k` of that job and\n"
    "the product's own recovery (then `hz system doctor fix --yes`); any other marker is left to the product.\n"
    "The restart happens only when the proof still fails after the update and the installed version is not older than\n"
    "--minimum. Then it waits (setting mini_update_wait_seconds) until the version served on the port equals the\n"
    "installed one and the whole proof of `sm mini verify` holds. The last line is `LIVE-OK X.Y.Z` (exit 0) or `NOT-LIVE: reason` (exit 1).\n"
    "With the setting mini_host, the host's own sm updates and proves there over ssh (its receipts are written there), then\n"
    "this machine closes its own matching release window; an unreachable host is a refusal (exit 1, on stderr) and nothing changes."))
def mini_update(minimum: str | None = typer.Option(None, "--minimum", metavar="X.Y.Z", help="Accept this version or a newer accepted one.")) -> MiniVerify:
    if minimum is not None and not re.fullmatch(VERSION, minimum):
        raise Refuse("--minimum requires an exact X.Y.Z", "sm mini update --minimum 0.9.53", code=2)
    w = world()
    reachable(w, "sm mini update")
    proof = update(w, minimum)
    reconcile_update(w, proof)
    return proof
