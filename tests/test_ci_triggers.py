"""ci.yml runs each PR head once: push is limited to main, pull_request stays, PR runs are cancelled by a newer push."""

import re
import subprocess
import textwrap
from pathlib import Path

CI = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml").read_text()
HEAD = CI.split("permissions:", 1)[0]


def test_push_runs_only_on_main():
    assert "  push:\n    branches: [main]\n" in HEAD


def test_pull_request_trigger_stays():
    assert "  pull_request:\n" in HEAD


def test_pr_runs_are_cancelled_by_a_newer_push():
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in HEAD


# ---------------------------------------------------------------- main tests like a pull request: in shards, once
JOBS = dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", CI.split("\njobs:\n", 1)[1], re.M | re.S))


def test_main_uses_the_shards_and_runs_no_suite_twice():
    """22 Dec 2026: main ran the whole suite twice in one process and once with coverage, 30 minutes; the limit cancelled it."""
    assert "\n    if:" not in JOBS["tests"] and "\n    if:" not in JOBS["coverage"]  # both events
    assert "github.event.pull_request.head.sha || github.sha" in JOBS["tests"] and "github.event.pull_request.head.sha || github.sha" in JOBS["coverage"]
    assert not re.search(r"run: make (check|test)\b", CI) and "ubuntu" not in JOBS["test"].split("steps:")[0]
    assert [name for name, body in JOBS.items() if "pytest" in body and "run:" in body] == ["integration", "test", "tests"]
    assert re.findall(r"pytest -q -p no:cacheprovider (\S+)", JOBS["integration"]) == [SWITCH]  # one test, by name
    assert "-n auto" in JOBS["test"]  # one process took 17 minutes on the Mac


SWITCH = "tests/test_release_ci.py::test_the_gate_review_scope_skips_cleanly_only_on_an_explicit_false"


def step(job, name):
    return next(part for part in re.split(r"\n      - ", JOBS[job]) if part.startswith(f"name: {name}"))


def test_the_review_switch_is_tested_where_pyyaml_is_and_never_skipped():
    body = step("integration", "The gate review switch")
    assert all("--frozen --no-build --no-sync" in line for line in body.splitlines() if "uv run" in line)  # it installs nothing
    assert "import yaml" in body and SWITCH in body and "make install" in JOBS["integration"]
    assert f"def {SWITCH.rsplit('::', 1)[1]}(" in (Path(__file__).parent / "test_release_ci.py").read_text()


def test_proofs_never_come_from_the_checkout(tmp_path):
    job = JOBS["integration"]
    assert job.index("No proofs from the checkout") < job.index("actions/cache/restore")
    script = textwrap.dedent(step("integration", "No proofs from the checkout").split("run: |\n", 1)[1])

    def run():
        return subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, check=False, capture_output=True).returncode

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    kept = tmp_path / ".owner-squash-proofs"
    kept.write_text("a" * 40)
    assert run() == 0 and not kept.exists()
    kept.write_text("a" * 40)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-f", kept.name], check=True)
    assert run() == 1


def test_a_hanging_analysis_is_cut_at_the_step_not_at_the_job():
    """A job at its limit is cancelled and cancels the run; a step at its limit fails, and continue-on-error passes it."""
    scan = step("sonar-main", "Submit main analysis")
    limit = int(re.search(r"timeout-minutes: (\d+)", scan)[1])
    assert "continue-on-error: true" in scan and limit <= 4 < int(re.search(r"\n    timeout-minutes: (\d+)", JOBS["sonar-main"])[1])


def test_the_scripts_are_measured_and_only_the_packages_have_the_floor():
    """Sonar counted 22 tested lines of scripts/ as untested: nobody measured them."""
    assert "--cov=bin --cov=scripts" in JOBS["tests"] and '--omit="bin/*,scripts/*" --fail-under' in JOBS["coverage"]


def test_the_analysis_of_main_holds_nothing_up():
    assert "continue-on-error: true" in JOBS["sonar-main"] and "sonar-main" not in JOBS["check"]
    assert "sonarqube" not in JOBS["integration"].lower()


OK = {"INTEGRATION": "success", "SHARDS": "success", "COVERAGE": "success"}
PUSH, PULL = OK | {"TEST": "success", "SONAR": "skipped"}, OK | {"TEST": "skipped", "SONAR": "success"}


def verdict(event, results):
    script = textwrap.dedent(JOBS["check"].split("        run: |\n", 1)[1])
    return subprocess.run(["bash", "-e", "-c", script], env={"PATH": "/usr/bin:/bin", "GITHUB_EVENT_NAME": event, **results}, check=False).returncode


def test_the_required_check_is_green_only_with_every_part():
    assert verdict("push", PUSH) == 0 and verdict("pull_request", PULL) == 0
    for event, results in (("push", PUSH), ("pull_request", PULL)):
        for part in results:
            for bad in ("failure", "cancelled", "skipped" if results[part] == "success" else "success"):
                assert verdict(event, results | {part: bad}) != 0, (event, part, bad)
