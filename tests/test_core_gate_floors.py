"""vdus: one place holds the gate's numbers. The coverage floors live in pyproject.toml ([tool.steuermaschine.gate]):
bin/check reads the core and plugin floors from there and `make check` (hosted CI) its own; the core's mypy runs
with no disabled error class (the debt list is gone)."""

import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def floors():
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["steuermaschine"]["gate"]


def test_the_floors_are_one_table_and_the_core_and_plugin_stay_separate():
    gate = floors()
    assert set(gate) >= {"coverage_core", "coverage_plugin", "coverage_ci"}
    assert gate["coverage_core"] >= 90 and gate["coverage_plugin"] >= 90  # bin/check's bar is never lowered to CI's


def test_bin_check_and_the_makefile_name_no_floor_of_their_own():
    check, make = (ROOT / "bin" / "check").read_text(), (ROOT / "Makefile").read_text()
    assert "--fail-under=90" not in check and "fail-under=$floor_core" in check and "fail-under=$floor_plugin" in check
    assert "COV_FLOOR := 82" not in make and "coverage_ci" in make
    assert "MYPY_DEBT" not in make and "--disable-error-code" not in make


def test_make_reads_the_ci_floor_from_pyproject():
    out = subprocess.run(["make", "--no-print-directory", "-s", "print-cov-floor"], cwd=ROOT, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == str(floors()["coverage_ci"])
