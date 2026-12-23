"""mini verify, native. Compared with the old tool on the live Mini on 2026-11-12 23:00 (same five lines, LIVE-OK
0.9.39, with the remote URL set); the live status documents are private and are NOT recorded: the fakes below carry
only the fields the proof reads. No test starts a process or reads the network."""

import json
import socket
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import mini, release_stages
from steuermaschine_heinzel.plugin import plugin

NOW = 1_800_000_000
TICK = "2027-01-15T07:58:00+00:00"  # two minutes before NOW
REMOTE = "https://mini.example.ts.net/"


@pytest.fixture(autouse=True)
def not_in_an_ssh_login(monkeypatch):
    """No test inherits the ssh login of the machine that runs it (a CI runner started over ssh has SSH_CONNECTION):
    `sm mini verify` asks for the session only there. Tests of the ssh path set it themselves."""
    monkeypatch.delenv("SSH_CONNECTION", raising=False)


class Mini:
    """The scripted Mini: change an attribute to break one piece of evidence."""

    def __init__(self, tmp_path, remote=REMOTE):
        self.state = tmp_path / "state"
        (self.state / "release").mkdir(parents=True)
        self.receipt("0.9.39", 43158281029)
        self.cli = "0.9.39"
        self.web = {"installed": True, "loaded": True, "ready": True, "port": 8737, "instance": "a" * 32, "version": "0.9.39", "secret": "never shown"}
        self.daemon = {"installed": True, "owned": True, "loaded": True, "paused": False, "version_mismatch": False, "version": "0.9.39",
                       "installed_version": "0.9.39", "last_tick": TICK, "interval_minutes": 5}
        self.doctor = {"status": "degraded", "checks": {"system.daemon": [{"name": "last tick", "status": "up"}], "web": [{"name": "http", "status": "degraded"}]}}
        self.codes = {"http://127.0.0.1:8737/": "200", REMOTE: "200"}
        self.plugins = [{"distribution": "heinzel-google", "version": "0.9.1", "source_kind": "pypi"}, {"distribution": "other", "version": "1"}]
        self.commands = FakeCommands()
        c = self.commands
        c.on(["hz", "--version"], lambda argv: Result(0, f"hz {self.cli}\n"))
        c.on(["hz", "ui", "status"], lambda argv: Result(0, json.dumps(self.web)))
        c.on(["hz", "system", "daemon"], lambda argv: Result(0, json.dumps(self.daemon)))
        c.on(["hz", "system", "doctor"], lambda argv: Result(0, json.dumps(self.doctor)))
        c.on(["hz", "system", "plugin"], lambda argv: Result(0, json.dumps(self.plugins)))
        self.ps = "  500     1 02:00:00 /opt/hz/bin/hz ui serve --port 8737\n"  # the owned backend only
        self.listener = "p500\n"
        c.on(["ps"], lambda argv: Result(0, self.ps))
        c.on(["lsof"], lambda argv: Result(0, self.listener))
        c.on(["curl"], lambda argv: Result(0, self.codes.get(argv[-1], "000")))
        stack = stack_of(plugin)
        (tmp_path / "config").mkdir()
        hostname = socket.gethostname().split(".")[0]
        (tmp_path / "config/hosts.toml").write_text(f'[[host]]\nname = "live"\nhostname = {json.dumps(hostname)}\nroles = ["release-test"]\n')
        table = {"legacy_state_dir": str(self.state), "queue_records_dir": str(tmp_path), **({"mini_remote_url": remote} if remote else {})}
        settings, _ = stack.validate({"heinzel": table}, Path("."))
        providers = fake_providers(commands=c)
        providers.clock.t = NOW
        self.rt = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, settings, _providers=providers)

    def receipt(self, version, run, **over):
        data = {"version": version, "accepted": True, "finished": True, "acceptance_run": run, "acceptance_run_id": run, **over}
        (self.state / "release" / f"v{version}.json").write_text(json.dumps(data))

    def run(self, *args):
        return invoke(self.rt, ["mini", "verify", *args])


def test_live_ok_prints_the_five_lines_of_the_old_tool(tmp_path):
    m = Mini(tmp_path)
    out = m.run()
    assert out.exit_code == 0, out
    assert out.stdout.splitlines() == ["latest=0.9.39 (local receipts; GitHub Latest unavailable) cli=0.9.39", "web=0.9.39 web_ok=True daemon=0.9.39 daemon_ok=True acceptance_run=43158281029",
                                       "local=200 tail=200 doctor=healthy", "plugins: google=0.9.1/pypi", "LIVE-OK 0.9.39"]
    assert "never shown" not in out.stdout
    assert {argv[0] for argv in m.commands.calls} == {"hz", "curl", "ps", "lsof", "gh"} and not [a for a in m.commands.calls if a[0] == "hz" and a[1] not in ("--version", "ui", "system")]


def test_json_is_one_document_of_the_model(tmp_path):
    m = Mini(tmp_path)
    out = invoke(m.rt, ["--format", "json", "mini", "verify", "--minimum", "0.9.38"])
    doc = mini.MiniVerify.model_validate_json(out.stdout)
    assert out.exit_code == 0 and doc.live and doc.version == "0.9.39" and doc.target == "0.9.38" and doc.target_kind == "minimum" and doc.acceptance_run == 43158281029


def not_live(m, *args):
    out = m.run(*args)
    assert out.exit_code == 1, out
    return out.stdout.splitlines()


def test_an_installed_version_below_the_target_or_not_the_latest_accepted_is_not_live(tmp_path):
    m = Mini(tmp_path)
    assert not_live(m, "--minimum", "0.9.40") == ["minimum=0.9.40 cli=0.9.39", "NOT-LIVE: installed v0.9.39 does not satisfy minimum v0.9.40"]
    m.receipt("0.9.40", 5)
    assert not_live(m)[-1] == "NOT-LIVE: installed v0.9.39 does not satisfy latest v0.9.40"
    m.receipt("0.9.40", 5, accepted=False)  # a NOT ACCEPTED release is not the latest accepted one
    assert m.run().exit_code == 0


def test_receipts_must_be_positive_finished_consistent_and_regular_files(tmp_path):
    m = Mini(tmp_path)
    m.receipt("0.9.39", 7, absorbed_by="0.9.40")
    assert not_live(m, "--minimum", "0.9.39")[-1] == "NOT-LIVE: v0.9.39 has no finished positive acceptance verdict"
    assert not_live(m)[-1] == "NOT-LIVE: no finished accepted Core release receipt"
    m.receipt("0.9.39", 7)
    (m.state / "release.json").write_text(json.dumps({"version": "0.9.39", "accepted": True, "finished": True, "acceptance_run": 8}))
    assert not_live(m)[-1] == "NOT-LIVE: conflicting release receipts for v0.9.39"
    (m.state / "release.json").write_text(json.dumps({"version": "soon"}))
    assert not_live(m)[-1] == "NOT-LIVE: global release receipt has no exact version"
    (m.state / "release.json").unlink()
    (m.state / "release.json").symlink_to(m.state / "release" / "v0.9.39.json")
    assert not_live(m)[-1] == "NOT-LIVE: release.json is not a regular release receipt"


STAMPS = {"plugin-heinzel-clock-0.9.8": "2026-11-13T14:20:46Z", "plugin-heinzel-theme-0.1.5_run_id": 7,
          "plugin-heinzel-theme-0.1.5_dispatch": {"repo": "r", "sha": "a" * 40}}


def test_plugin_stamps_in_the_global_receipt_are_not_core_evidence(tmp_path):
    """heinzel-management-98cw: an older `sm release plugin` left only its stamps in the global receipt."""
    m = Mini(tmp_path)
    (m.state / "release.json").write_text(json.dumps(STAMPS))
    assert m.run().stdout.splitlines()[-1] == "LIVE-OK 0.9.39"
    assert m.run("--minimum", "0.9.39").exit_code == 0
    (m.state / "release" / "v0.9.39.json").unlink()  # the stamps never stand in for the tail receipt
    assert not_live(m)[-1] == "NOT-LIVE: no finished accepted Core release receipt"


def test_a_core_key_without_a_version_next_to_plugin_stamps_stays_not_live(tmp_path):
    m = Mini(tmp_path)
    (m.state / "release.json").write_text(json.dumps({**STAMPS, "freeze_token": "x"}))
    assert not_live(m)[-1] == "NOT-LIVE: global release receipt has no exact version"
    (m.state / "release.json").write_text(json.dumps({**STAMPS, "version": "0.9.39", "accepted": True, "finished": True, "acceptance_run": 8}))
    assert not_live(m)[-1] == "NOT-LIVE: conflicting release receipts for v0.9.39"


def test_web_and_daemon_must_be_owned_ready_on_the_version_with_a_fresh_tick(tmp_path):
    m = Mini(tmp_path)
    m.daemon["last_tick"] = "2027-01-15T07:00:00+00:00"  # an hour old at a 5 minute interval
    lines = not_live(m)
    assert lines[1] == "web=0.9.39 web_ok=True daemon=0.9.39 daemon_ok=False acceptance_run=43158281029"
    assert lines[-1] == "NOT-LIVE: web or daemon ownership, readiness, or running version is unverified" and len(lines) == 3
    m.daemon["last_tick"] = TICK
    m.web["version"] = "0.9.38-dirty"
    assert not_live(m)[1].startswith("web=? web_ok=False")
    m.web.update(version="0.9.39", port=9000)
    assert "web_ok=False" in not_live(m)[1]


def test_a_problem_the_web_status_names_is_printed_with_its_command(tmp_path):
    m = Mini(tmp_path)
    m.web.update(ready=False, version=None, problem="The owned web launcher needs migration.\n Run `hz ui install` with its recorded port.")
    lines = not_live(m)
    assert lines[1].startswith("web=? web_ok=False")
    assert lines[-3:] == ["NOT-LIVE: web or daemon ownership, readiness, or running version is unverified: web: The owned web launcher needs "
                          "migration. Run `hz ui install` with its recorded port.",
                          "PROBLEM  web: The owned web launcher needs migration. Run `hz ui install` with its recorded port.",
                          "NEXT     hz ui install"]
    m.web["problem"] = "Launcher at /Users/someone/Library/x is not owned."  # no command named, no home path shown
    lines = not_live(m)
    assert lines[-1] == "PROBLEM  web: Launcher at ~/Library/x is not owned." and "someone" not in "".join(lines)
    m.web["problem"] = 7  # not text: nothing shown
    assert not_live(m)[-1] == "NOT-LIVE: web or daemon ownership, readiness, or running version is unverified"


def test_reachability_and_doctor(tmp_path):
    m = Mini(tmp_path)
    m.codes[REMOTE] = "502"
    assert not_live(m)[-2:] == ["local=200 tail=unverified doctor=healthy", "NOT-LIVE: HTTP reachability or doctor health is unverified"]
    m.codes[REMOTE] = "200"
    m.doctor["checks"]["system.daemon"][0]["status"] = "down"
    assert not_live(m)[-2] == "local=200 tail=200 doctor=unverified"
    unset = Mini(tmp_path / "b", remote=None)
    assert not_live(unset)[-2:] == ["local=200 tail=unverified doctor=healthy",
                                    "NOT-LIVE: the remote URL is not configured (setting mini_remote_url), so reachability for users is unverified"]


def test_a_missing_or_failing_command_is_named_and_a_bad_minimum_is_usage(tmp_path):
    m = Mini(tmp_path)
    m.commands.on(["hz", "ui", "status"], Result(1, "", "boom"))
    assert not_live(m)[-1] == "NOT-LIVE: hz ui status --json exited 1"
    m.commands.on(["hz", "--version"], Result(127, "", "not found"))
    assert not_live(m) == ["NOT-LIVE: hz --version unavailable"]
    out = m.run("--minimum", "0.9")
    assert out.exit_code == 2 and "--minimum requires an exact X.Y.Z" in out.stderr + out.stdout


def test_the_doctor_gets_its_own_timeout_and_a_timeout_is_named(tmp_path, monkeypatch):
    """heinzel-management-ixtt7: a doctor of 24 s was cut off at 12 s and called unavailable."""
    m = Mini(tmp_path)
    bounds: dict[str, float] = {}
    real = m.commands.run

    def run(argv, **options):
        bounds[" ".join(argv[:3])] = options.get("timeout")
        return real(argv, **options)

    monkeypatch.setattr(m.commands, "run", run)
    assert m.run().exit_code == 0
    assert bounds["hz system doctor"] == 90 and bounds["hz ui status"] == 12
    m.commands.on(["hz", "system", "doctor"], Result(124, "", "timed out after 90s: hz"))
    assert not_live(m)[-1] == "NOT-LIVE: hz system doctor --json timed out after 90 s"


def test_go_live_carries_the_proof_into_the_decision(tmp_path):
    from test_native_go import MAIN, run_row

    m = Mini(tmp_path)
    (m.state / "focused-admission-receipts").mkdir()
    c = m.commands
    c.on(["git", "-C"], Result(0, f"{MAIN}\trefs/heads/main\n"))
    c.on(["git", "-C", str(Path("~/Code/heinzel").expanduser()), "rev-list"], Result(0, "0\n"))
    c.on(["gh", "run", "list"], Result(0, json.dumps([run_row(1)])))
    c.on(["gh", "pr", "list"], Result(0, "[]"))
    c.on(["gh", "api"], lambda args: Result(0, json.dumps({"tag_name": "v0.9.39"} if args[2].endswith("/releases/latest") else {"variables": []})))
    c.on(["ps"], Result(0, ""))
    ok = invoke(m.rt, ["go", "--live"])
    assert "latest release v0.9.39; Mini CLI 0.9.39; live: LIVE-OK 0.9.39" in ok.stdout, ok
    m.codes[REMOTE] = "000"
    bad = invoke(m.rt, ["go", "--live"]).stdout.splitlines()
    assert bad[0] == "THIS MAC  live: release-test; no driver named"
    assert bad[1] == "PHASE    v0.9.39 published, live proof missing: NOT-LIVE: HTTP reachability or doctor health is unverified" and bad[2] == "NEXT     sm mini verify --minimum 0.9.39"


def test_unreadable_status_and_invalid_tick_are_not_evidence():
    import pytest

    for raw in ("{", "[]", "null"):
        with pytest.raises(mini.Unverified):
            mini.object_data(raw, "status")
    for value, interval in ((None, 5), ("not-a-date", 5), ("2027-01-15T07:58:00", 5), (TICK, 0)):
        assert not mini.fresh_tick(value, interval, NOW)


# ----------------------------------------------------------------------------- mini update
def hung_web_after_update(m, fixed_by_kickstart=True):
    """0.9.52's case: the update installs 0.9.40, the daemon follows, the web job keeps serving the old version."""
    m.receipt("0.9.40", 43158281030)
    m.web["version"] = m.daemon["version"] = m.daemon["installed_version"] = "0.9.39"

    def update(argv):
        m.cli = m.daemon["version"] = m.daemon["installed_version"] = "0.9.40"
        return Result(0, "updated\n")

    def kick(argv):
        if fixed_by_kickstart and argv[-1].endswith("heinzel.web"):
            m.web["version"] = "0.9.40"
        return Result(0, "")
    m.commands.on(["hz", "system", "update"], update)
    m.commands.on(["launchctl", "kickstart"], kick)


def update_run(m, *args):
    return invoke(m.rt, ["mini", "update", *args])


def test_update_does_nothing_when_already_live(tmp_path):
    m = Mini(tmp_path)
    out = update_run(m, "--minimum", "0.9.39")
    assert out.exit_code == 0 and out.stdout.splitlines()[0] == "update: nothing to do: already live" and out.stdout.splitlines()[-1] == "LIVE-OK 0.9.39"
    assert not [a for a in m.commands.calls if a[:3] == ["hz", "system", "update"] or a[0].endswith("launchctl")]


def accepted_window(m, tmp_path, monkeypatch, *, version="0.9.39", marker=None):
    window = release_stages.window_path(tmp_path / "home")
    monkeypatch.setattr(release_stages, "window_path", lambda home=None: window)
    release_stages.open_window(version, NOW - 60)
    m.commands.on(["gh", "release", "view", "v0.9.39"], lambda argv: Result(
        0, json.dumps({"tagName": "v0.9.39", "isDraft": False, "isPrerelease": False})))
    m.commands.on(["gh", "release", "download", "v0.9.39"], lambda argv: Result(
        0, json.dumps({"schema": 1, "accepted": True, "project": "heinzel", "version": "0.9.39",
                       "acceptance_run": 43158281029} | (marker or {}))))
    return window


def test_standalone_update_reconciles_only_after_public_exact_acceptance(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    window = accepted_window(m, tmp_path, monkeypatch)
    assert m.run().exit_code == 0 and window.is_file()
    assert not [call for call in m.commands.calls if call[:3] != ["gh", "release", "list"] and call[0] == "gh"]
    assert not release_stages.read_record(m.state, "0.9.39")

    out = update_run(m, "--minimum", "0.9.39")
    assert out.exit_code == 0 and "closed the release window for v0.9.39" in out.stdout
    assert not window.exists()
    record = release_stages.read_record(m.state, "0.9.39")
    assert record == {"version": "0.9.39", "live_at": "2027-01-15T08:00:00Z"}
    assert update_run(m, "--minimum", "0.9.39").exit_code == 0
    assert release_stages.read_record(m.state, "0.9.39") == record
    assert {call[0] for call in m.commands.calls} == {"hz", "curl", "ps", "lsof", "gh"}
    assert len([call for call in m.commands.calls if call[0] == "gh" and call[2] != "list" and "/releases/tags/" not in call[2]]) == 2
    assert not [call for call in m.commands.calls if call[:3] == ["hz", "system", "update"]]


@pytest.mark.parametrize("marker", [{"acceptance_run": 1}, {"version": "0.9.38"}, {"accepted": False}])
def test_live_update_keeps_window_when_public_acceptance_does_not_match(tmp_path, monkeypatch, marker):
    m = Mini(tmp_path)
    window = accepted_window(m, tmp_path, monkeypatch, marker=marker)
    out = update_run(m, "--minimum", "0.9.39")
    assert out.exit_code == 0 and "exact public acceptance could not be verified" in out.stdout
    assert window.is_file() and not release_stages.read_record(m.state, "0.9.39")


def test_live_update_preserves_newer_window_even_when_it_opens_during_public_read(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    window = accepted_window(m, tmp_path, monkeypatch)

    def advance(argv):
        assert release_stages.open_window("0.9.40", NOW)
        return Result(0, json.dumps({"schema": 1, "accepted": True, "project": "heinzel", "version": "0.9.39",
                                     "acceptance_run": 43158281029}))

    m.commands.on(["gh", "release", "download", "v0.9.39"], advance)
    out = update_run(m, "--minimum", "0.9.39")
    assert out.exit_code == 0 and "closed the release window" not in out.stdout
    assert release_stages.window_version(window) == "0.9.40"
    assert not release_stages.read_record(m.state, "0.9.39")


def test_update_kickstarts_both_jobs_until_the_served_version_is_the_installed_one(tmp_path):
    m = Mini(tmp_path)
    hung_web_after_update(m)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 0, out
    lines = out.stdout.splitlines()
    assert lines[0] == "update: hz system update --channel stable --yes: ok" and lines[-1] == "LIVE-OK 0.9.40"
    kicks = [a for a in m.commands.calls if a[0].endswith("launchctl")]
    assert [a[:3] for a in kicks] == [["/bin/launchctl", "kickstart", "-k"]] * 2  # the system's own, never through PATH
    assert [a[3].rsplit(".", 1)[-1] for a in kicks] == ["web", "daemon"] and all(a[3].startswith("gui/") for a in kicks)
    assert ["hz", "system", "update", "--channel", "stable", "--yes"] in m.commands.calls


def test_update_waits_and_names_the_served_version_when_the_web_job_stays_old(tmp_path):
    m = Mini(tmp_path)
    hung_web_after_update(m, fixed_by_kickstart=False)
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1
    assert out.stdout.splitlines()[-1] == "NOT-LIVE: the version served on port 8737 is 0.9.39, the installed one 0.9.40"
    assert m.rt.providers.clock.t >= NOW + 180


def test_update_failure_and_an_older_stable_restart_nothing(tmp_path):
    m = Mini(tmp_path)
    m.commands.on(["hz", "system", "update"], Result(3, "", "network down\n"))
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and out.stdout.splitlines()[-1] == "NOT-LIVE: hz system update exited 3: network down"
    m.commands.on(["hz", "system", "update"], Result(0, "already newest\n"))
    out = update_run(m, "--minimum", "0.9.40")
    assert out.exit_code == 1 and "update: the stable channel does not offer v0.9.40 yet; nothing restarted" in out.stdout
    assert not [a for a in m.commands.calls if a[0].endswith("launchctl")]


def test_update_stops_when_a_kickstart_fails_and_refuses_a_loose_minimum(tmp_path):
    m = Mini(tmp_path)
    hung_web_after_update(m)
    m.commands.on(["launchctl", "kickstart"], Result(113, "", "no such job"))
    out = update_run(m)
    assert out.exit_code == 1 and out.stdout.splitlines()[-1].startswith("NOT-LIVE: launchctl kickstart -k io.github.")
    assert update_run(m, "--minimum", "0.9").exit_code == 2


def test_extra_and_stale_ui_serve_processes_are_warned_about_with_pid_age_and_version(tmp_path):
    m = Mini(tmp_path)
    m.ps += ("  611     1 3-04:05:06 /Users/x/.local/share/uv/tools/heinzel/0.9.31/bin/hz ui serve --port 8800\n"
             "  612   611 01:00 /opt/hz/bin/python -m other\n"
             "  700     1 05:00 /opt/hz/bin/hz ui serve --port 8737\n")
    out = m.run()
    assert out.exit_code == 0 and out.stdout.splitlines()[-1] == "LIVE-OK 0.9.39", out  # a warning never changes the proof
    warn = [line for line in out.stdout.splitlines() if line.startswith("WARN")]
    assert len(warn) == 2
    assert "pid 611 age 3d 4h version 0.9.31 (STALE: installed is 0.9.39)" in warn[0] and "owned backend is pid 500" in warn[0]
    assert "pid 700 age 5m version unknown" in warn[1] and "STALE" not in warn[1]


def test_the_launcher_and_workers_of_the_owned_backend_are_not_extra(tmp_path):
    m = Mini(tmp_path)
    m.ps = ("  400     1 05:00 /opt/hz/bin/hz ui serve --port 8737\n  500   400 05:00 /opt/hz/bin/python hz ui serve --port 8737\n"
            "  501   500 05:00 /opt/hz/bin/python worker\n")
    assert not [line for line in m.run().stdout.splitlines() if line.startswith("WARN")]


def test_unreadable_processes_and_a_missing_owner_are_said_not_hidden(tmp_path):
    m = Mini(tmp_path)
    m.commands.on(["ps"], Result(1, "", "boom"))
    assert "WARN  serve processes unread (ps exited 1)" in m.run().stdout
    m = Mini(tmp_path / "b")
    m.listener = ""
    m.ps = "  611     1 05:00 /opt/hz/bin/hz ui serve --port 8800\n"
    assert "nobody listens on port 8737" in m.run().stdout


def test_update_reports_the_same_warnings(tmp_path):
    m = Mini(tmp_path)
    m.ps += "  611     1 05:00 /opt/hz/bin/hz ui serve --port 8800\n"
    out = invoke(m.rt, ["mini", "update"])
    assert "WARN  extra `ui serve` pid 611" in out.stdout and out.stdout.splitlines()[-1] == "LIVE-OK 0.9.39"


def marker(version="0.9.39", **over):
    return json.dumps({"schema": 1, "project": "heinzel", "version": version, "accepted": True, "acceptance_run": 7, **over})


@pytest.mark.parametrize("answer, live", [
    (Result(0, marker()), True),
    (Result(0, marker(accepted=False)), False),
    (Result(0, marker(version="0.9.38")), False),
    (Result(1, ""), False),
])
def test_an_unclosed_receipt_is_answered_by_the_published_acceptance_marker(tmp_path, answer, live):
    m = Mini(tmp_path)
    m.receipt("0.9.39", None, accepted=False, finished=False)
    m.commands.on(["gh", "release", "download"], lambda argv: answer)
    out = m.run("--minimum", "0.9.39")
    assert (out.exit_code == 0) is live, out
    assert ("acceptance_run=7" in out.stdout) is live



LOCKED = ("HeinzelError: The keychain (keyring (macOS Keyring)) could not read the credential slack/{}: KeyringError: Can't get "
          "password from keychain: (-25308, 'Unknown Error'). Unlock the keychain, or set [system.credential] backend = "
          "\"environment\" and export HZ_CREDENTIAL_SLACK_TOKEN.")
STATUS_LINE = "local=200 tail=200 doctor=unverified"


def doctor_over_ssh(m, monkeypatch, manager="Background"):
    """The Mini's doctor read over ssh on 2026-12-14 (heinzel-management-i515x), cut to the checks that matter: exit 1."""
    monkeypatch.setenv("SSH_CONNECTION", "100.64.0.1 50000 100.64.0.2 22")
    m.commands.on([mini.LAUNCHCTL, "managername"], Result(0, f"{manager}\n"))
    m.doctor = {"status": "down", "checks": {
        "ai.access": [{"name": "ai access", "status": "degraded", "detail": "claude-code: not signed in; /Users/someone/.local/bin/claude"}],
        "slack": [{"name": "checks", "status": "down", "detail": LOCKED.format("bot-token")}],
        "system.credential": [{"name": "checks", "status": "down", "detail": LOCKED.format("app-token")}],
        "system.daemon": [{"name": "daemon", "status": "up"}, {"name": "last tick", "status": "up"}],
        "system.doctor": [{"name": "installation", "status": "up"}, {"name": "release", "status": "up"},
                          {"name": "process activity", "status": "degraded", "detail": "daemon uses 54% of one core: job hm:verdicts 25%"}],
        "system.runner": [{"name": "claude-code login", "status": "degraded", "detail": "Claude Code isn't logged in"}]}}
    m.commands.on(["hz", "system", "doctor"], lambda argv: Result(1 if m.doctor["status"] == "down" else 0, json.dumps(m.doctor)))
    return m


def doctor_unverified(m):
    lines = not_live(m)
    assert STATUS_LINE in lines and lines[-1] == "NOT-LIVE: HTTP reachability or doctor health is unverified", lines
    return lines


def test_a_keychain_an_ssh_session_cannot_read_is_a_warning_not_a_verdict(tmp_path, monkeypatch):
    """heinzel-management-i515x: in an ssh login without a GUI the Slack and credential checks cannot run; LIVE-OK with WARN."""
    m = doctor_over_ssh(Mini(tmp_path), monkeypatch)
    out = m.run()
    lines = out.stdout.splitlines()
    assert out.exit_code == 0 and lines[-1] == "LIVE-OK 0.9.39" and "local=200 tail=200 doctor=healthy" in lines, out
    warns = [line.split(" (")[0] for line in lines if line.startswith("WARN  doctor ")]
    assert warns == ["WARN  doctor ai.access ai access degraded", "WARN  doctor slack: none of its checks ran",
                     "WARN  doctor system.credential: none of its checks ran", "WARN  doctor system.doctor process activity degraded",
                     "WARN  doctor system.runner claude-code login degraded"]
    assert "someone" not in out.stdout and ["/bin/launchctl", "managername"] in m.commands.calls


@pytest.mark.parametrize("session", ["gui", "login-window", "system", "other-text", "no-ssh", "empty-ssh", "launchctl-fails",
                                     "launchctl-timeout", "launchctl-empty"])
def test_the_keychain_excuse_needs_an_ssh_session_without_a_gui(tmp_path, monkeypatch, session):
    """In the GUI session -25308 means the item no longer admits the binary (a release fault): NOT-LIVE. Only an ssh
    login whose system launchctl answers exactly Background excuses it; every other answer fails closed."""
    manager = {"gui": "Aqua", "login-window": "LoginWindow", "system": "System", "other-text": "Background\nAqua"}.get(session, "Background")
    m = doctor_over_ssh(Mini(tmp_path), monkeypatch, manager=manager)
    if session == "no-ssh":
        monkeypatch.delenv("SSH_CONNECTION")
    if session == "empty-ssh":
        monkeypatch.setenv("SSH_CONNECTION", "")
    if session == "launchctl-fails":
        m.commands.on([mini.LAUNCHCTL, "managername"], Result(1, ""))
    if session == "launchctl-timeout":
        m.commands.on([mini.LAUNCHCTL, "managername"], Result(124, "Background\n"))
    if session == "launchctl-empty":
        m.commands.on([mini.LAUNCHCTL, "managername"], Result(0, ""))
    lines = doctor_unverified(m)
    assert not [line for line in lines if "none of its checks ran" in line]
    probes = [a for a in m.commands.calls if a[1:] == ["managername"]]
    # the system's launchctl by absolute path, never one on PATH (the release's bin folder comes first there)
    assert probes == ([] if session in ("no-ssh", "empty-ssh") else [["/bin/launchctl", "managername"]])


def test_the_session_is_asked_only_in_a_local_ssh_login(tmp_path, monkeypatch):
    """Without SSH_CONNECTION (a plain local run, as on any CI runner) launchctl is never asked; with mini_host set the
    host's own sm decides there, so this machine asks nothing even inside an ssh login."""
    m = Mini(tmp_path)
    assert m.run().exit_code == 0
    assert not [a for a in m.commands.calls if "launchctl" in a[0]]
    monkeypatch.setenv("SSH_CONNECTION", "100.64.0.1 50000 100.64.0.2 22")
    here = Mini(tmp_path / "here")
    here.rt.settings.update({"mini_host": "live.example"})
    here.commands.on(["ssh"], lambda argv: Result(0, "", "") if argv[-1] == "true" else Result(255, "", "Connection reset by peer"))
    assert here.run().exit_code == 1
    assert {a[0] for a in here.commands.calls} == {"ssh"}


def test_a_release_fault_beside_the_keychain_stays_not_live(tmp_path, monkeypatch):
    m = doctor_over_ssh(Mini(tmp_path), monkeypatch)
    m.doctor["checks"]["system.doctor"][0] = {"name": "installation", "status": "down", "detail": "installation continuity broken"}
    doctor_unverified(m)


SECOND_ERROR = ("HeinzelError: The keychain (x) could not read the credential slack/a: KeyringError: item not found (-25300, 'x'); "
                "and socket (-25308, 'y'). Unlock the keychain, or set [system.credential] backend = \"environment\" and export A.")


@pytest.mark.parametrize("change", [
    lambda d: d["checks"]["slack"][0].update(detail=LOCKED.format("bot-token").replace("-25308", "-25300")),  # missing item
    lambda d: d["checks"]["slack"][0].update(detail=LOCKED.format("bot-token").replace("-25308", "-253080")),  # not the whole code
    lambda d: d["checks"]["slack"][0].update(detail=SECOND_ERROR),  # the first error is another one
    lambda d: d["checks"]["slack"][0].update(detail=LOCKED.format("bot-token") + " And then: installation broken."),  # trailing text
    lambda d: d["checks"]["slack"][0].update(detail=LOCKED.format("bot-token").replace("HeinzelError", "RuntimeError")),
    lambda d: d["checks"]["slack"][0].update(detail=LOCKED.format("bot-token").replace("could not read", "could not store")),
    lambda d: d["checks"]["slack"][0].update(detail=LOCKED.format("bot-token").replace("slack/", "google/")),  # slack excuses only slack's
    lambda d: d["checks"]["slack"].append({"name": "auth.test", "status": "down", "detail": "invalid_auth"}),  # another check down
    lambda d: d["checks"]["system.credential"][0].update(name="vault"),  # another check of the group
    lambda d: d["checks"]["system.runner"][0].update(status="down"),  # an excused check, but worse than it may be
    lambda d: d["checks"].update({"google": [{"name": "checks", "status": "down", "detail": LOCKED.format("x")}]}),  # a group not listed
    lambda d: d["checks"]["slack"][0].pop("detail"),
    lambda d: d["checks"]["system.daemon"][1].update(status="degraded"),  # a stale tick
    lambda d: d["checks"].update({"web": "not a list"}),
    lambda d: d["checks"]["web"].append("not a check") if "web" in d["checks"] else d["checks"].update({"web": ["not a check"]}),
    lambda d: d.update(status="broken"),
])
def test_only_the_listed_checks_are_excused(tmp_path, monkeypatch, change):
    m = doctor_over_ssh(Mini(tmp_path), monkeypatch)
    change(m.doctor)
    doctor_unverified(m)


def test_the_doctor_exit_and_its_report_must_agree(tmp_path, monkeypatch):
    m = doctor_over_ssh(Mini(tmp_path), monkeypatch)
    report = json.dumps(m.doctor)
    m.commands.on(["hz", "system", "doctor"], Result(1, "Traceback"))
    assert not_live(m)[-1] == "NOT-LIVE: doctor returned malformed JSON"
    m.commands.on(["hz", "system", "doctor"], Result(1, ""))
    assert not_live(m)[-1] == "NOT-LIVE: doctor returned malformed JSON"
    m.commands.on(["hz", "system", "doctor"], Result(2, report))
    assert not_live(m)[-1] == "NOT-LIVE: hz system doctor --json exited 2"
    m.commands.on(["hz", "system", "doctor"], Result(0, report))  # exit 0 with status down
    doctor_unverified(m)
    healthy = Mini(tmp_path / "b")
    healthy.commands.on(["hz", "system", "doctor"], Result(1, json.dumps(healthy.doctor)))  # exit 1 with status up
    doctor_unverified(healthy)
    healthy.commands.on(["hz", "system", "doctor"], Result(0, json.dumps({**healthy.doctor, "status": "degraded"})))
    assert healthy.run().exit_code == 0  # degraded is the worst check: agrees
    healthy.commands.on(["hz", "system", "doctor"], Result(0, json.dumps({**healthy.doctor, "status": "up"})))
    doctor_unverified(healthy)  # status up beside a degraded check: contradicts its checks
    m.doctor["status"] = "up"  # status up with excused downs: contradicts its checks
    m.commands.on(["hz", "system", "doctor"], Result(0, json.dumps(m.doctor)))
    doctor_unverified(m)
    m.doctor["status"] = "down"
    m.doctor["checks"] = {"system.daemon": [{"name": "last tick", "status": "up"}]}  # down with no check down
    m.commands.on(["hz", "system", "doctor"], Result(1, json.dumps(m.doctor)))
    doctor_unverified(m)


def github(m, latest="0.9.98", rows=None, accepted=True):
    rows = rows if rows is not None else [{"tagName": "v0.9.99rc2", "isLatest": False, "isPrerelease": True, "isDraft": False},
                                          {"tagName": f"v{latest}", "isLatest": True, "isPrerelease": False, "isDraft": False}]
    m.commands.on(["gh", "release", "list"], Result(0, json.dumps(rows)))
    m.commands.on(["gh", "release", "download"], lambda argv: Result(0, marker(version=argv[3][1:], accepted=accepted)))


def newer_install(m, version="0.9.98"):
    m.cli = m.web["version"] = m.daemon["version"] = m.daemon["installed_version"] = version


def test_latest_is_the_accepted_github_latest_not_stale_receipts(tmp_path):
    m = Mini(tmp_path)
    m.receipt("0.9.83", 5)
    (m.state / "release" / "v0.9.39.json").unlink()
    github(m)
    newer_install(m)
    out = m.run()
    assert out.exit_code == 0 and out.stdout.splitlines()[0] == "latest=0.9.98 (GitHub Latest, accepted) cli=0.9.98", out
    assert out.stdout.splitlines()[-1] == "LIVE-OK 0.9.98"


def test_a_published_rc_is_never_latest(tmp_path):
    m = Mini(tmp_path)
    m.receipt("0.9.83", 5)
    github(m, rows=[{"tagName": "v0.9.99rc2", "isLatest": True, "isPrerelease": True, "isDraft": False}])
    newer_install(m, "0.9.83")
    out = m.run()
    assert out.stdout.splitlines()[0].startswith("latest=0.9.83 (local receipts; GitHub Latest unavailable)")


def test_an_install_older_than_latest_is_not_live(tmp_path):
    m = Mini(tmp_path)
    github(m, latest="0.9.98")
    assert not_live(m)[-1] == "NOT-LIVE: installed v0.9.39 does not satisfy latest v0.9.98"


def test_a_newer_install_satisfies_an_older_latest(tmp_path):
    m = Mini(tmp_path)
    m.receipt("0.9.83", 5)
    newer_install(m, "0.9.98")
    m.receipt("0.9.98", 9)
    out = m.run()
    assert out.exit_code == 0 and "cli=0.9.98" in out.stdout and "satisfy" not in out.stdout
