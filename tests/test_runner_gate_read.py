"""Execute the read-only runner probe against a temporary config with scripted macOS measurements."""

import subprocess

import pytest

from steuermaschine import runners

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               100000.
Pages active:                             900000.
Pages inactive:                           200000.
Pages speculative:                         50000.
Pages throttled:                               0.
Pages wired down:                         300000.
Pages purgeable:                           49744.
Pages copy-on-write:                  123456789.
"""


def reasons(tmp_path, config):
    """What the probe says of a Mac whose scripts have this configuration and these measurements."""
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "config.sh").write_text(config)
    script = runners.GATE_TEMPLATE.replace("{dir}", "$HOME")
    output = subprocess.run(["/bin/sh", "-c", script], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                            capture_output=True, text=True, timeout=5, check=True)
    host = runners.Host(name="builder", supervisor="up")
    runners.gates(host, output.stdout)
    return runners.availability(host, runners.RunnersView()).reasons


def test_the_low_memory_probe_reports_pressure_and_swap_even_when_the_available_floor_is_disabled(tmp_path):
    assert reasons(tmp_path, """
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
""") == ["memory: pressure level 2, swap used 59392 MB (limit 4096 MB)"]


@pytest.mark.parametrize(("page", "told"), [
    ("echo 16384", "available memory 6246 MB (floor 8192 MB)"),  # free, inactive, speculative and purgeable, as the supervisor adds them up
    ("return 1", "available memory floor 8192 MB"),  # nothing measured is no zero
])
def test_the_low_memory_probe_measures_what_is_available_as_the_supervisor_does(tmp_path, page, told):
    assert reasons(tmp_path, f"""
MIN_AVAILABLE_MB=8192
POWER_GATE=0
SLOTS=2
memory_ok() {{ return 1; }}
readlink() {{ return 1; }}
vm_stat() {{ cat <<'END'
{VM_STAT}END
}}
sysctl() {{
    case "$2" in
        kern.memorystatus_vm_pressure_level) echo 1 ;;
        vm.swapusage) echo "total = 7800.00M  used = 5680.12M  free = 2119.88M  (encrypted)" ;;
        hw.pagesize) {page} ;;
        *) return 1 ;;
    esac
}}
""") == [f"memory: pressure level 1, swap used 5680 MB, {told}"]
