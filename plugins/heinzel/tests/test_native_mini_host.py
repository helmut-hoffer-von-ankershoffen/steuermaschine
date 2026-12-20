"""The live service on another Mac (setting mini_host): `sm mini verify` and `sm mini update` print the proof the host's
own sm made there over ssh, an unreachable host refuses before anything is checked, and the plain probes (`hz --version`,
the updater's state file) run there read-only. No process starts, no network: ssh is scripted."""

import json
import socket
from types import SimpleNamespace

import pytest
from test_native_mini import Mini, accepted_window, not_in_an_ssh_login, update_run  # noqa: F401 (the autouse fixture)

from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import mini, updater_hold
from steuermaschine_heinzel.native.go_lib import probes
from steuermaschine_heinzel.native.mini_lib import host
from steuermaschine_heinzel.native.sweep_lib import evidence

HOST = "live.example"
LIVE = ["latest=0.9.39 (local receipts; GitHub Latest unavailable) cli=0.9.39", "web=0.9.39 web_ok=True daemon=0.9.39 daemon_ok=True acceptance_run=43158281029",
        "local=200 tail=200 doctor=healthy", "plugins: google=0.9.1/pypi", "LIVE-OK 0.9.39"]


def remote(tmp_path, *, reach=Result(0, "", ""), answer=None, **settings):
    """A Mini harness whose live service is on HOST: the local `hz` is never asked; ssh answers with the host's report."""
    here = Mini(tmp_path)
    local = Mini(tmp_path / "host")  # the host's own sm makes this proof there
    report = answer if answer is not None else Result(0, invoke(local.rt, ["--format", "json", "mini", "verify"]).stdout, "")
    here.rt.settings.update({"mini_host": HOST, **settings})
    proofs = []

    def ssh(argv):
        if argv[-1] == "true":
            return reach
        proofs.append(argv)
        return report(argv) if callable(report) else report

    here.commands.on(["ssh"], ssh)
    return here, proofs


@pytest.mark.parametrize("roster", ["driver-only", "elsewhere", "missing", "invalid"])
def test_verify_and_update_refuse_an_unidentified_local_target(tmp_path, monkeypatch, roster):
    m = Mini(tmp_path)
    window = accepted_window(m, tmp_path, monkeypatch)
    saved = window.read_bytes()
    hosts = tmp_path / "config/hosts.toml"
    if roster == "driver-only":
        hosts.write_text('driver = "live"\n' + hosts.read_text().replace('roles = ["release-test"]', "roles = []"))
    elif roster == "elsewhere":
        monkeypatch.setattr(socket, "gethostname", lambda: "another-mac.local")
    elif roster == "missing":
        hosts.unlink()
    else:
        hosts.write_text("invalid TOML")
    for result in (m.run(), update_run(m, "--minimum", "0.9.39")):
        assert result.exit_code == 1 and "NOT-LIVE" in result.stdout and "set mini_host" in result.stdout
    assert not m.commands.calls
    assert window.read_bytes() == saved and not mini.release_stages.read_record(m.state, "0.9.39")


def test_delegated_proof_requires_the_selected_ssh_target_and_respects_the_role(tmp_path, monkeypatch):
    m = Mini(tmp_path)
    hosts = tmp_path / "config/hosts.toml"
    hosts.write_text(hosts.read_text().replace('roles = ["release-test"]', 'ssh = "my-target"\nroles = []'))
    monkeypatch.setenv(host.ON_HOST, "1")
    monkeypatch.setenv(host.TARGET, "wrong-target")
    assert m.run().exit_code == 1 and not m.commands.calls
    monkeypatch.setenv(host.TARGET, "my-target")
    assert m.run().exit_code == 1 and not m.commands.calls
    monkeypatch.setenv("SSH_CONNECTION", "100.64.0.1 50000 100.64.0.2 22")
    assert m.run().exit_code == 0
    hosts.write_text(hosts.read_text() + '[[host]]\nname = "other"\nhostname = "other-mac"\nroles = ["release-test"]\n')
    assert m.run().exit_code == 1


def test_verify_prints_the_hosts_own_proof_and_asks_nothing_here(tmp_path):
    m, proofs = remote(tmp_path)
    out = m.run("--minimum", "0.9.38")
    assert out.exit_code == 0 and out.stdout.splitlines() == LIVE, out
    (argv,) = proofs
    assert argv[:3] == ["ssh", "-o", "BatchMode=yes"] and HOST in argv
    assert argv[-1].endswith('env HZ_SM_MINI_TARGET=live.example HZ_SM_MINI_ON_HOST=1 sm mini verify --format json --minimum 0.9.38')
    assert 'export PATH="$HOME/.local/bin' in argv[-1]
    assert {call[0] for call in m.commands.calls} == {"ssh"}  # no hz, curl, ps or lsof on this machine


def test_an_unreachable_host_refuses_before_any_check(tmp_path):
    m, proofs = remote(tmp_path, reach=Result(255, "", "ssh: connect to host live.example port 22: Operation timed out"))
    for args in (["mini", "verify"], ["mini", "update"]):
        out = invoke(m.rt, args)
        assert out.exit_code == 1 and f"the live service's host {HOST} is unreachable over ssh (ssh: connect" in out.stderr
        assert "nothing was checked" in out.stderr and f"ssh {HOST} true" in out.stderr and out.stdout == ""
    assert not proofs


def test_a_host_that_gives_no_report_is_not_live_with_the_reason(tmp_path):
    cases = [
        (Result(255, "", "Connection reset by peer"), f"NOT-LIVE: the live service's host {HOST} gave no proof: Connection reset by peer"),
        (Result(127, "", "sm: command not found"), f"NOT-LIVE: the live service's host {HOST} gave no proof: `sm mini verify` on {HOST} exited 127 without a report"),
        (Result(1, json.dumps({"error": "the stable install is promoting", "code": 1, "hint": ""}), ""),
         f"NOT-LIVE: the live service's host {HOST} gave no proof: `sm mini verify` on {HOST} refused: the stable install is promoting"),
        (Result(0, "[]", ""), f"NOT-LIVE: the live service's host {HOST} gave no proof: `sm mini verify` on {HOST} refused: no report"),
        (Result(0, json.dumps({"live": "maybe"}), ""), f"NOT-LIVE: the proof of {HOST} is not a report: "),
    ]
    for number, (answer, said) in enumerate(cases):
        m, _ = remote(tmp_path / str(number), answer=answer)
        out = m.run()
        assert out.exit_code == 1 and out.stdout.splitlines()[-1].startswith(said), (said, out)


def test_update_runs_on_the_host_restarts_nothing_here_and_closes_this_machines_window(tmp_path, monkeypatch):
    done = json.loads(invoke(Mini(tmp_path / "h").rt, ["--format", "json", "mini", "verify"]).stdout)
    done["updated"] = ["hz system update --channel stable --yes: ok"]
    m, proofs = remote(tmp_path, answer=Result(0, json.dumps(done), ""), mini_host_sm="/opt/sm/bin/sm")
    closed = []
    monkeypatch.setattr(mini, "reconcile_update", lambda w, proof: closed.append(proof.version))
    out = update_run(m, "--minimum", "0.9.39")
    assert out.exit_code == 0 and out.stdout.splitlines() == ["update: hz system update --channel stable --yes: ok", *LIVE]
    assert proofs[0][-1].endswith("env HZ_SM_MINI_TARGET=live.example HZ_SM_MINI_ON_HOST=1 /opt/sm/bin/sm mini update --format json --minimum 0.9.39")
    assert closed == ["0.9.39"] and not [c for c in m.commands.calls if c[0] in ("hz", "launchctl")]


def test_go_and_release_verify_use_the_same_proof(tmp_path):
    m, proofs = remote(tmp_path)
    w = SimpleNamespace(settings=m.rt.settings, commands=m.commands)
    assert mini.verify(w).live and mini.update(w, "0.9.39").live
    assert [argv[-1].split(" mini ")[1].split()[0] for argv in proofs] == ["verify", "update"]


def test_words_keep_the_hosts_home_and_quote_the_rest():
    assert host.word("~/.local/bin/sm") == '"$HOME"/.local/bin/sm' and host.word("a b") == "'a b'"
    assert host.argv(HOST, ["cat", "~/state file.json"])[-1].endswith('cat "$HOME"/\'state file.json\'')
    assert host.host_of(None) == "" and host.host_of({"mini_host": None}) == ""


def test_go_reads_the_hosts_version_and_updater_hold_over_ssh(tmp_path):
    calls = []

    def run(argv, cwd=None, timeout=None):
        calls.append(argv)
        line = argv[-1]
        if line.endswith("hz --version"):
            return SimpleNamespace(rc=0, out="hz 0.9.40\n", err="")
        if " cat " in line:
            return SimpleNamespace(rc=0, out=json.dumps({"core_held": "0.9.41"}), err="")
        return SimpleNamespace(rc=0, out="", err="")

    w = probes.World(commands=SimpleNamespace(run=run), clock=SimpleNamespace(now=lambda: 1.0), state_dir=tmp_path, core=str(tmp_path), repo="o/r",
                     settings={"mini_host": HOST, "mini_update_state": "~/Library/hz/auto-update.json"})
    got = probes.probe_mini(w)
    assert got["cli"] == "0.9.40" and got["held"] == "0.9.41"
    assert all(argv[0] == "ssh" and HOST in argv for argv in calls)
    assert calls[1][-1].endswith('cat "$HOME"/Library/hz/auto-update.json')


def test_an_unreadable_hold_on_the_host_is_no_hold(tmp_path):
    def run(argv, cwd=None, timeout=None):
        return SimpleNamespace(rc=1 if " cat " in argv[-1] else 0, out="hz 0.9.40\n", err="No such file")

    w = probes.World(commands=SimpleNamespace(run=run), clock=SimpleNamespace(now=lambda: 1.0), state_dir=tmp_path, core=str(tmp_path), repo="o/r",
                     settings={"mini_host": HOST, "mini_update_state": "/x/auto-update.json"})
    assert probes.probe_mini(w)["held"] is None
    assert updater_hold.held_version({"mini_update_state": "/x"}, lambda path: "not json") is None
    assert updater_hold.held_version({"mini_update_state": "/x"}, lambda path: None) is None
    assert updater_hold.held_version({"mini_update_state": "/x"}, lambda path: '{"core_held": "0.9.2"}') == "0.9.2"


def test_the_sweep_reads_the_inventory_version_on_the_host():
    calls = []

    def run(argv, env=None, timeout=None):
        calls.append(argv)
        return SimpleNamespace(rc=0, out="hz 0.9.40\n", err="")

    rt = SimpleNamespace(settings={"mini_host": HOST, "coord_document": "/x/AGENTS.md"}, providers=SimpleNamespace(commands=SimpleNamespace(run=run), clock=None, store=None))
    assert evidence.World(rt).inventory_version() == "0.9.40"
    assert calls[0][0] == "ssh" and calls[0][-1].endswith("hz --version")
    rt.settings = {"coord_document": "/x/AGENTS.md"}
    assert evidence.World(rt).inventory_version() == "0.9.40" and calls[-1] == ["hz", "--version"]


def test_the_hosts_own_run_probes_its_machine_and_a_long_refusal_is_cut(tmp_path, monkeypatch):
    monkeypatch.setenv(host.ON_HOST, "1")
    assert host.host_of({"mini_host": HOST}) == ""
    monkeypatch.delenv(host.ON_HOST)
    m, _ = remote(tmp_path, answer=Result(1, json.dumps({"error": "unknown setting " + "x" * 2000, "code": 1, "hint": ""}), ""))
    reason = m.run().stdout.splitlines()[-1]
    assert reason.startswith(f"NOT-LIVE: the live service's host {HOST} gave no proof:") and len(reason) < 450
