"""sm mini update over ssh (bead qpxf2): the update runs in the GUI login session where the keychain is readable; a
keychain-only refusal says `credentials unavailable here` and stays NOT-LIVE; a stale mutation marker owned by the
running supervised web server is cleared by restarting that job. launchd, ps and sysctl are fakes; no process starts."""

import json
import os
import plistlib
from pathlib import Path

import pytest
from test_native_mini import NOW, Mini, hung_web_after_update, update_run

from steuermaschine.protocols import Result
from steuermaschine_heinzel.native.mini_lib import gui
from steuermaschine_heinzel.native.mini_lib import marker as stale

SSH = "100.64.0.1 50000 100.64.0.2 22"
REFUSED = ("Can't read the repository of heinzel-hm: GitHub refused access (the repository is private, or this account "
           "has no access to it).\nNothing was updated.\nTo update everything else and keep the installed version, this "
           "once: hz system update --skip heinzel-hm\nIn the app: Updates, Review update details, then Skip.\n")
NETWORK = "Can't read the repository of heinzel-sf: GitHub couldn't be reached (network error).\n"
MISSING = "Can't read the repository of heinzel-xx: GitHub says there is no such repository (deleted, renamed or private, or no access to it).\n"
TARGET = f"gui/{os.getuid()}/{gui.LABEL}"
WEB = "io.github.helmut-hoffer-von-ankershoffen.heinzel.web"
BOOT = "9151c4a1-0000-4000-8000-000000000001"
PID = 74917
SERVE = "/opt/hz/python -m heinzel ui serve --no-browser --port 8737 --supervised\n"


class Launchd:
    """The user's gui/UID domain: a bootstrapped one-shot job runs its program through the scripted commands."""

    def __init__(self, m, *, bootstrap=0, finishes=True, ended=None):
        self.m, self.bootstrap_rc, self.finishes, self.ended = m, bootstrap, finishes, ended
        self.code: int | None = None
        self.loaded = False
        self.jobs: list[dict] = []
        c = m.commands
        c.on([gui.LAUNCHCTL, "managername"], Result(0, "Background\n"))
        c.on([gui.LAUNCHCTL, "bootstrap"], self.boot)
        c.on([gui.LAUNCHCTL, "print", TARGET], self.print)
        c.on([gui.LAUNCHCTL, "bootout", TARGET], self.out)

    def boot(self, argv):
        if self.bootstrap_rc:
            return Result(self.bootstrap_rc, "", "Bootstrap failed: 125: Domain does not support specified action\n")
        job = plistlib.loads(Path(argv[-1]).read_bytes())
        self.jobs.append(job)
        self.loaded = True
        if self.finishes:
            assert job["ProgramArguments"][0] == "/usr/bin/env"
            done = self.m.commands.run(job["ProgramArguments"][1:], env=job["EnvironmentVariables"])
            Path(job["StandardOutPath"]).write_text(done.out)
            Path(job["StandardErrorPath"]).write_text(done.err)
            self.code = done.rc
        return Result(0, "")

    def print(self, argv):
        if not self.loaded:
            return Result(113, "", "Could not find service\n")
        if self.ended is not None:
            return Result(0, self.ended)
        if self.code is None:
            return Result(0, "\tstate = running\n\tlast exit code = (never exited)\n")
        return Result(0, f"\tstate = not running\n\truns = 1\n\tlast exit code = {self.code}\n")

    def out(self, argv):
        self.loaded = False
        return Result(0, "")


@pytest.fixture(autouse=True)
def not_over_ssh(monkeypatch):
    """The host's own login decides nothing: a CI runner reached over ssh has SSH_CONNECTION set; over_ssh sets it."""
    monkeypatch.delenv("SSH_CONNECTION", raising=False)


def over_ssh(m, monkeypatch, **launchd):
    monkeypatch.setenv("SSH_CONNECTION", SSH)
    return Launchd(m, **launchd)


def calls(m, *prefix):
    return [a for a in m.commands.calls if a[:len(prefix)] == list(prefix)]


def last(out):
    return out.stdout.splitlines()[-1]


# ----------------------------------------------------------------------------- the GUI login session
def test_over_ssh_the_update_runs_in_the_gui_session_and_ends_live(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    hung_web_after_update(m)
    d = over_ssh(m, monkeypatch)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 0 and last(out) == "LIVE-OK 0.9.40", out
    assert f"update: hz system update --channel stable --yes: ran in the GUI login session (gui/{os.getuid()}), exit 0" in out.stdout
    [job] = d.jobs
    assert job["ProgramArguments"] == ["/usr/bin/env", "hz", "system", "update", "--channel", "stable", "--yes"]
    assert "SSH_CONNECTION" not in job["EnvironmentVariables"] and job["KeepAlive"] is False
    assert calls(m, gui.LAUNCHCTL, "bootout", TARGET) and not d.loaded
    assert not list((m.state / "mini-update").glob("*.plist"))


def test_a_refusal_in_the_gui_session_keeps_the_products_words(tmp_path, monkeypatch):
    """With the keychain readable, GitHub refusing is a real refusal: fail closed, nothing reworded."""
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", REFUSED))
    over_ssh(m, monkeypatch)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and last(out) == "NOT-LIVE: hz system update exited 1: In the app: Updates, Review update details, then Skip."
    assert "credentials unavailable" not in out.stdout
    assert not [a for a in m.commands.calls if "--skip" in a]


def test_a_job_still_running_at_the_deadline_is_left_running(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    over_ssh(m, monkeypatch, finishes=False)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and last(out).startswith("NOT-LIVE: hz system update exited 124: still running in the GUI session")
    assert not calls(m, gui.LAUNCHCTL, "bootout") and not calls(m, "hz", "system", "update")
    assert m.rt.providers.clock.t >= NOW + 900


def test_an_earlier_job_still_running_is_not_started_again(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    d = over_ssh(m, monkeypatch, finishes=False)
    d.loaded = True
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and "an earlier GUI-session job" in last(out)
    assert not calls(m, gui.LAUNCHCTL, "bootstrap") and not calls(m, gui.LAUNCHCTL, "bootout")
    assert not calls(m, "hz", "system", "update")


def test_without_an_ssh_login_it_runs_here_and_never_asks_launchd(tmp_path):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", REFUSED))
    out = update_run(m, "--minimum", "0.9.40")
    assert last(out) == "NOT-LIVE: hz system update exited 1: In the app: Updates, Review update details, then Skip."
    assert not [a for a in m.commands.calls if a[0].endswith("launchctl")]


# ----------------------------------------------------------------------------- credentials unavailable here
def test_no_gui_session_and_only_github_refusing_says_credentials_unavailable(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", REFUSED))
    over_ssh(m, monkeypatch, bootstrap=5)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1, out
    line = last(out)
    assert line.startswith("NOT-LIVE: credentials unavailable here: this ssh session has no GUI") and "heinzel-hm" in line
    assert "no check was skipped" in line and "launchctl bootstrap" in line and "GitHub refused access" in line
    assert "update: the GUI login session could not run it (launchctl bootstrap" in out.stdout
    assert calls(m, "hz", "system", "update", "--channel", "stable", "--yes")
    assert not [a for a in m.commands.calls if "--skip" in a]


@pytest.mark.parametrize("said", [REFUSED + NETWORK, MISSING, NETWORK, "Something else went wrong.\n"])
def test_any_other_refusal_keeps_its_own_words(tmp_path, monkeypatch, said):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", said))
    over_ssh(m, monkeypatch, bootstrap=5)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and "credentials unavailable" not in out.stdout
    assert last(out) == f"NOT-LIVE: hz system update exited 1: {said.strip().splitlines()[-1]}"


def test_a_gui_session_ssh_login_runs_here(tmp_path, monkeypatch):
    """An ssh login whose session answers Aqua can read the keychain: no launchd job, the product's words."""
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", REFUSED))
    over_ssh(m, monkeypatch)
    m.commands.on([gui.LAUNCHCTL, "managername"], Result(0, "Aqua\n"))
    out = update_run(m, "--minimum", "0.9.40")
    assert "credentials unavailable" not in out.stdout and not calls(m, gui.LAUNCHCTL, "bootstrap")


# ----------------------------------------------------------------------------- a stale marker of the web server
class Stale:
    """The Mini of 2026-12-15: the web server pid 74917 owns a mutation marker it left at a failed apply."""

    def __init__(self, m, tmp_path, *, age=3600.0, boot=BOOT, web_pid=PID, command=SERVE, archived_by_restart=True, fixed=True, lock=0):
        self.m, self.alive = m, True
        self.folder = tmp_path / "hz"
        self.path = self.folder / "daemon" / "mutation-pending.json"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"token": "a" * 64, "pid": PID, "boot": BOOT}, indent=2) + "\n")
        os.utime(self.path, (NOW - age, NOW - age))
        m.rt.settings["mini_state_dir"] = str(self.folder)
        self.lock = self.folder / stale.LIFECYCLE_LOCK
        self.lock.write_text("")
        c0 = m.commands
        c0.on([stale.LOCKF], Result(lock, ""))
        self.archived_by_restart, self.fixed = archived_by_restart, fixed
        c = m.commands
        c.on(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], Result(0, boot + "\n"))
        c.on([gui.LAUNCHCTL, "print", f"gui/{os.getuid()}/{WEB}"],
             lambda argv: Result(0, f"\tstate = running\n\tpid = {web_pid if self.alive else 99}\n"))
        c.on(["/bin/ps", "-p", str(PID), "-o", "command="], lambda argv: Result(0, command) if self.alive else Result(1, ""))
        c.on(["/bin/ps", "-p", str(PID), "-o", "pid="], lambda argv: Result(0, f"{PID}\n") if self.alive else Result(1, ""))
        c.on(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{WEB}"], self.kick)
        c.on(["hz", "system", "doctor", "fix"], self.fix)

    def kick(self, argv):
        if self.alive and self.archived_by_restart:
            self.path.unlink()
        self.alive = False
        self.m.web["version"] = self.m.cli  # a restart after the update serves the installed version
        return Result(0, "")

    def fix(self, argv):
        if self.fixed:
            self.path.unlink(missing_ok=True)
        return Result(0, "fixed\n")


def test_a_stale_marker_of_the_web_server_is_cleared_by_its_restart_then_the_update_runs(tmp_path):
    m = Mini(tmp_path)
    hung_web_after_update(m)
    Stale(m, tmp_path)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 0 and last(out) == "LIVE-OK 0.9.40", out
    lines = out.stdout.splitlines()
    assert lines[:5] == [
        f"update: stale mutation marker (60 min old) owned by the supervised web server pid {PID}: restarting {WEB}",
        f"update: kickstarted {WEB}",
        f"update: the marker's owner pid {PID} ended",
        "update: the stale mutation marker is gone (taken by the product's recovery)",
        "update: hz system update --channel stable --yes: ok"]
    order = [a[:3] for a in m.commands.calls if a[:2] in ([gui.LAUNCHCTL, "kickstart"], ["hz", "system"]) and a[2] in ("-k", "update")]
    assert order[:2] == [[gui.LAUNCHCTL, "kickstart", "-k"], ["hz", "system", "update"]]
    [probe] = calls(m, stale.LOCKF)
    assert probe == [stale.LOCKF, "-k", "-n", "-s", "-t", "0", str(tmp_path / "hz" / stale.LIFECYCLE_LOCK), "/usr/bin/true"]
    assert not calls(m, "hz", "system", "doctor", "fix")


def test_a_marker_the_restart_leaves_gets_the_products_doctor_fix(tmp_path):
    m = Mini(tmp_path)
    hung_web_after_update(m)
    Stale(m, tmp_path, archived_by_restart=False)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 0, out
    assert "update: hz system doctor fix --yes: exit 0" in out.stdout and calls(m, "hz", "system", "doctor", "fix", "--yes")


def test_a_marker_that_survives_the_fix_stops_before_the_update(tmp_path):
    m = Mini(tmp_path)
    Stale(m, tmp_path, archived_by_restart=False, fixed=False)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and last(out).startswith("NOT-LIVE: the stale mutation marker remained after the web restart")
    assert not calls(m, "hz", "system", "update")


def test_an_owner_that_survives_the_restart_or_a_failed_kickstart_stops(tmp_path):
    m = Mini(tmp_path)
    s = Stale(m, tmp_path)
    m.commands.on(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{WEB}"], Result(0, ""))
    out = update_run(m, "--minimum", "0.9.40")
    assert last(out) == f"NOT-LIVE: the web server pid {PID} still runs after the restart; the stale mutation marker stays"
    assert m.rt.providers.clock.t >= NOW + 120 and s.path.exists() and not calls(m, "hz", "system", "update")
    m.commands.on(["launchctl", "kickstart"], Result(113, "", "no such job"))
    assert last(update_run(m, "--minimum", "0.9.40")) == f"NOT-LIVE: launchctl kickstart -k {WEB} exited 113; the stale mutation marker stays"


@pytest.mark.parametrize(("change", "why"), [
    ({"age": 600}, "10 min old, younger than 30 min"),
    ({"boot": "9151c4a1-0000-4000-8000-000000000002"}, "not written in this boot"),
    ({"web_pid": 500}, f"owner pid {PID} is not the running web job"),
    ({"command": "/opt/hz/python -m heinzel ui serve --port 8737\n"}, "is not a supervised `ui serve`"),
    ({"command": "/usr/bin/python3 something --supervised\n"}, "is not a supervised `ui serve`"),
])
def test_any_other_marker_is_left_to_the_product(tmp_path, change, why):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", "Another installation change requires recovery.\n"))
    s = Stale(m, tmp_path, **change)
    out = update_run(m, "--minimum", "0.9.40")
    assert f"update: mutation marker of pid {PID} left to the product: " in out.stdout and why in out.stdout, out
    assert last(out) == "NOT-LIVE: hz system update exited 1: Another installation change requires recovery."
    assert not calls(m, gui.LAUNCHCTL, "kickstart") and s.path.exists()


@pytest.mark.parametrize("content", ['{"pid": 74917}\n', "not json", '{"token": "' + "a" * 64 + '", "pid": 1}\n',
                                     '{"token": "' + "a" * 64 + '", "pid": 74917, "extra": 1}\n'])
def test_a_marker_not_in_the_products_exact_form_is_left_alone(tmp_path, content):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", "busy\n"))
    s = Stale(m, tmp_path)
    s.path.write_text(content)
    out = update_run(m, "--minimum", "0.9.40")
    assert "update: mutation marker present but not the product's exact record: left to the product" in out.stdout
    assert not calls(m, gui.LAUNCHCTL, "kickstart") and not calls(m, "/bin/ps", "-p")


def test_without_a_known_state_folder_no_marker_is_read(tmp_path):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", "busy\n"))
    s = Stale(m, tmp_path)
    m.rt.settings["mini_state_dir"] = None
    out = update_run(m, "--minimum", "0.9.40")
    assert "mutation marker" not in out.stdout and not calls(m, "/usr/sbin/sysctl") and s.path.exists()
    m.rt.settings["mini_update_state"] = str(s.folder / "web" / "auto-update.json")  # the folder above the updater's file
    out = update_run(m, "--minimum", "0.9.40")
    assert "stale mutation marker (60 min old)" in out.stdout


# ----------------------------------------------------------------------------- review of PR 205: fail closed
@pytest.mark.parametrize(("lock", "why"), [(75, "holds the lifecycle lock right now"), (66, "lockf exited 66"),
                                           ("missing", "is missing or not a regular file"), ("link", "is missing or not a regular file")])
def test_a_held_missing_or_unreadable_lifecycle_lock_leaves_the_marker(tmp_path, lock, why):
    """A change that still runs after 30 min holds Core's lifecycle lock: the web server is never restarted under it."""
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", "Another installation change requires recovery.\n"))
    s = Stale(m, tmp_path, lock=lock if isinstance(lock, int) else 0)
    if lock == "missing":
        s.lock.unlink()
    if lock == "link":
        s.lock.unlink()
        s.lock.symlink_to(s.path)
    out = update_run(m, "--minimum", "0.9.40")
    assert f"update: mutation marker of pid {PID} left to the product: " in out.stdout and why in out.stdout, out
    assert not calls(m, gui.LAUNCHCTL, "kickstart") and s.path.exists() and s.alive
    assert bool(calls(m, stale.LOCKF)) is isinstance(lock, int)


@pytest.mark.parametrize("break_", ["sysctl-fails", "print-fails", "symlink", "exactly-30-min-is-stale", "inexact-bytes"])
def test_more_evidence_that_must_hold(tmp_path, break_):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(1, "", "busy\n"))
    s = Stale(m, tmp_path, age=1800.0 if break_ == "exactly-30-min-is-stale" else 3600.0)
    if break_ == "sysctl-fails":
        m.commands.on(["/usr/sbin/sysctl"], Result(1, ""))
    if break_ == "print-fails":
        m.commands.on([gui.LAUNCHCTL, "print", f"gui/{os.getuid()}/{WEB}"], Result(113, f"\tpid = {PID}\n"))
    if break_ == "symlink":
        real = s.path.with_name("real.json")
        s.path.rename(real)
        s.path.symlink_to(real)
    if break_ == "inexact-bytes":
        s.path.write_text(json.dumps({"token": "a" * 64, "pid": PID, "boot": BOOT}) + "\n")
        os.utime(s.path, (NOW - 3600, NOW - 3600))
    out = update_run(m, "--minimum", "0.9.40")
    kicked = bool(calls(m, gui.LAUNCHCTL, "kickstart"))
    assert kicked is (break_ == "exactly-30-min-is-stale"), out


def test_an_unreadable_ps_counts_as_alive(tmp_path):
    m = Mini(tmp_path)
    Stale(m, tmp_path)
    m.commands.on(["/bin/ps", "-p", str(PID), "-o", "pid="], Result(2, "", "ps: unreadable"))
    out = update_run(m, "--minimum", "0.9.40")
    assert last(out) == f"NOT-LIVE: the web server pid {PID} still runs after the restart; the stale mutation marker stays"
    assert not calls(m, "hz", "system", "update")


def test_after_the_gui_session_refused_once_it_is_not_asked_again(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    hung_web_after_update(m)
    Stale(m, tmp_path, archived_by_restart=False)
    over_ssh(m, monkeypatch, bootstrap=5)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 0, out
    assert len(calls(m, gui.LAUNCHCTL, "bootstrap")) == 1
    assert calls(m, "hz", "system", "doctor", "fix", "--yes") and calls(m, "hz", "system", "update")
    assert not list((m.state / "mini-update").glob("*.plist"))  # a refused bootstrap leaves no plist


@pytest.mark.parametrize(("printed", "rc", "said"), [
    ("\tstate = not running\n\truns = 1\n\tlast terminating signal = Killed: 9\n", 1, "ended without an exit code: last terminating signal = Killed: 9"),
    ("\tstate = not running\n\truns = 1\n", 1, "ended without an exit code: no reason given"),
    ("\tstate = not running\n\truns = 1\n\tlast exit code = 78: EX_CONFIG\n", 78, ""),
])
def test_a_job_ended_by_a_signal_or_a_named_code_fails_at_once(tmp_path, monkeypatch, printed, rc, said):
    m = Mini(tmp_path)
    d = over_ssh(m, monkeypatch, finishes=False, ended=printed)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and last(out).startswith(f"NOT-LIVE: hz system update exited {rc}"), out
    assert said in last(out) and m.rt.providers.clock.t < NOW + 60
    assert calls(m, gui.LAUNCHCTL, "bootout", TARGET) and d.jobs


def test_the_profile_folders_go_into_the_gui_job(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    hung_web_after_update(m)
    monkeypatch.setenv("HZ_CONFIG_DIR", "/private/tmp/profile/config")
    d = over_ssh(m, monkeypatch)
    assert update_run(m, "--minimum", "0.9.40").exit_code == 0
    assert d.jobs[0]["EnvironmentVariables"]["HZ_CONFIG_DIR"] == "/private/tmp/profile/config"
