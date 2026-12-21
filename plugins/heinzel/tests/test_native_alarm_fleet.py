"""alarm_lib.fleet: a Mac off Tailscale but up on the LAN is an ALERT naming the Mac and the LAN fallback."""

from types import SimpleNamespace

from steuermaschine_heinzel.native.alarm_lib import fleet

HOSTS = """
[[host]]
name = "mini"
ssh = "mini"
hostname = "Helmuts-Mac-Mini"
[[host]]
name = "pro"
ssh = "pro"
hostname = "Helmuts-Mac-Mini-Pro"
"""


class Commands:
    def __init__(self, up):
        self.up, self.seen = up, []

    def run(self, argv, timeout=0):
        dest = argv[-2]
        self.seen.append(dest)
        ok = dest in self.up
        return SimpleNamespace(rc=0 if ok else 255, out="", err="" if ok else f"ssh: connect to host {dest} port 22: Operation timed out")


def hosts_file(tmp_path):
    path = tmp_path / "hosts.toml"
    path.write_text(HOSTS)
    return path


def test_lan_only_is_an_alert_with_the_fallback(tmp_path):
    found = fleet.alarms(Commands({"mini.local"}), hosts_file(tmp_path), here="Helmuts-Mac-Mini-Pro")
    assert [a["cls"] for a in found] == ["ALERT"]
    assert found[0]["key"] == "fleet-reach:mini"
    assert "mini dropped off Tailscale" in found[0]["text"]
    assert "ssh mini.local '/Applications/Tailscale.app/Contents/MacOS/Tailscale up --accept-routes'" in found[0]["text"]


def test_reachable_is_quiet_and_skips_this_mac(tmp_path):
    commands = Commands({"mini"})
    assert fleet.alarms(commands, hosts_file(tmp_path), here="Helmuts-Mac-Mini-Pro.local") == [None]
    assert commands.seen == ["mini"]


def test_neither_is_a_warn(tmp_path):
    found = fleet.alarms(Commands(set()), hosts_file(tmp_path), here="Helmuts-Mac-Mini-Pro")
    assert found[0]["cls"] == "WARN" and "neither" in found[0]["text"]


def test_no_hosts_file_reads_nothing(tmp_path):
    assert fleet.alarms(Commands(set()), None) == []
    assert fleet.alarms(Commands(set()), tmp_path / "missing.toml") == []
