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
    assert [name for name, body in JOBS.items() if "pytest" in body and "run:" in body] == ["test", "tests"]
    assert "-n auto" in JOBS["test"]  # one process took 17 minutes on the Mac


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
