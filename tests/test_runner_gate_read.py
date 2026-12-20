"""Execute the read-only runner probe against a temporary config with scripted macOS measurements."""

import subprocess

from steuermaschine import runners


def test_the_low_memory_probe_reports_pressure_and_swap_even_when_the_available_floor_is_disabled(tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "config.sh").write_text("""
MAX_SWAP_USED_MB=4096
MIN_AVAILABLE_MB=0
POWER_GATE=0
SLOTS=2
memory_ok() { return 1; }
readlink() { return 1; }
sysctl() {
    case "$2" in
        kern.memorystatus_vm_pressure_level) echo 2 ;;
        vm.swapusage) echo "total = 60000.00M  used = 59392.56M  free = 607.44M  (encrypted)" ;;
        *) return 1 ;;
    esac
}
""")
    script = runners.GATE_TEMPLATE.replace("{dir}", "$HOME")
    output = subprocess.run(["/bin/sh", "-c", script], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                            capture_output=True, text=True, timeout=5, check=True)
    host = runners.Host(name="builder", supervisor="up")
    runners.gates(host, output.stdout)
    assert runners.availability(host, runners.RunnersView()).reasons == ["memory: pressure level 2, swap used 59392 MB (limit 4096 MB)"]
