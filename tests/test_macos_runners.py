"""Owner 12-11: macOS jobs run on the owner's Tart VM runners, never on a GitHub-hosted macOS image."""

import re
from pathlib import Path

WORKFLOWS = sorted((Path(__file__).resolve().parent.parent / ".github" / "workflows").glob("*.y*ml"))
HOSTED_MACOS = re.compile(r"\bmacos-(latest|\d+)")
VM = "fromJSON('[\"self-hosted\",\"heinzel-mac"


def offending(text: str) -> list[str]:
    """Every runs-on line of a workflow that names a macOS label without routing it to the VM runners."""
    if not HOSTED_MACOS.search(re.sub(r"#.*", "", text)):
        return []
    return [line.strip() for line in text.splitlines()
            if line.strip().startswith("runs-on:") and ("macos" in line or "matrix.os" in line) and VM not in line]


def test_every_macos_job_runs_on_the_vm_runners():
    assert WORKFLOWS
    bad = {path.name: lines for path in WORKFLOWS if (lines := offending(path.read_text()))}
    assert not bad, f"hosted macOS runner labels (route them to self-hosted + heinzel-mac-ci): {bad}"


def test_the_check_catches_a_hosted_label():
    assert offending("jobs:\n  t:\n    runs-on: macos-latest\n")
    assert offending("jobs:\n  t:\n    runs-on: ${{ matrix.os }}\n    strategy:\n      matrix:\n        os: [macos-15]\n")
    assert not offending("jobs:\n  t:\n    runs-on: ubuntu-24.04\n")
