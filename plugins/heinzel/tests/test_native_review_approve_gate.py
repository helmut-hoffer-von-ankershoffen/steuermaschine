"""`sm review approve-gate PR --reason R` (L8, release 0.9.59): label after the guard's run started, re-run the guard job;
refuse the owner's own approvals (paid review enablement, security weakening). GitHub is a FakeGh."""

import json
from pathlib import Path

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.github.testing import FakeGh
from steuermaschine.plugins import stack_of
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.native import review_gate
from steuermaschine_heinzel.plugin import plugin

REPO = "example/plugins"
HEAD = "d" * 40
RUN, JOB = 4630, 9911
GATE_DIFF = "diff --git a/scripts/coverage_floor.py b/scripts/coverage_floor.py\n--- a/scripts/coverage_floor.py\n+++ b/scripts/coverage_floor.py\n@@ -1 +1 @@\n-FLOOR = 90\n+FLOOR = 91\n"


def runtime_for(tmp_path, gh):
    stack = stack_of(plugin)
    validated, _ = stack.validate({"heinzel": {"repo": "example/core", "legacy_state_dir": str(tmp_path / "state")}}, Path("."))
    providers = fake_providers(commands=gh, tracker=None)
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, validated, _providers=providers)


def github(labels=(), files=("scripts/coverage_floor.py",), diff=GATE_DIFF, status="completed", conclusion="failure", state="OPEN"):
    gh = FakeGh()
    gh.on("pr view 144", {"state": state, "headRefOid": HEAD, "labels": [{"name": n} for n in labels], "files": [{"path": p} for p in files]})
    gh.on("pr diff 144", diff)
    url = f"https://github.com/{REPO}/actions/runs/{RUN}/job/{JOB}"
    gh.on(f"commits/{HEAD}/check-runs", {"check_runs": [{"name": "Gate guard", "status": status, "conclusion": conclusion, "details_url": url,
                                                         "started_at": "2026-11-29T10:00:00Z"}]})
    gh.on("issues/144/labels", [{"name": review_gate.LABEL}])
    gh.on("issues/144/comments", {"id": 1})
    gh.on(f"actions/jobs/{JOB}/rerun", {})
    return gh


def run(tmp_path, gh, *extra):
    return invoke(runtime_for(tmp_path, gh), ["review", "approve-gate", "144", "--repo", REPO, "--reason", "routine floor raise", *extra])


def test_the_label_is_added_now_and_the_failed_guard_job_rerun(tmp_path):
    gh = github()
    out = run(tmp_path, gh)
    assert out.exit_code == 0, out.stdout
    writes = gh.writes()
    assert writes == [f"api -X POST repos/{REPO}/issues/144/labels -f labels[]={review_gate.LABEL}",
                      f"api -X POST repos/{REPO}/issues/144/comments -f body=Gate change approved ({review_gate.LABEL}) at {HEAD}: routine floor raise",
                      f"api -X POST repos/{REPO}/actions/jobs/{JOB}/rerun"]
    assert f"APPROVED PR #144 {HEAD[:12]}" in out.stdout


def test_a_label_added_before_the_run_is_removed_and_added_again(tmp_path):
    gh = github(labels=(review_gate.LABEL,))
    assert run(tmp_path, gh).exit_code == 0
    writes = gh.writes()
    assert writes[0] == f"api -X DELETE repos/{REPO}/issues/144/labels/{review_gate.LABEL}" and "issues/144/labels -f" in writes[1]
    assert writes[-1].endswith(f"actions/jobs/{JOB}/rerun")


def test_a_dry_run_changes_nothing(tmp_path):
    gh = github(labels=(review_gate.LABEL,))
    out = invoke(runtime_for(tmp_path, gh), ["--format", "json", "review", "approve-gate", "144", "--repo", REPO, "--reason", "r", "--dry-run"])
    assert out.exit_code == 0 and gh.writes() == []
    doc = json.loads(out.stdout)
    assert doc["relabelled"] is True and doc["job"] == JOB and doc["live"] is False


def test_paid_review_enablement_is_the_owners_and_refused(tmp_path):
    diff = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-x\n+  CLAUDE_REVIEW: true\n"
    for files, text in (((".github/workflows/claude-review.yml",), GATE_DIFF), ((".github/workflows/ci.yml",), diff)):
        gh = github(files=files, diff=text)
        out = run(tmp_path, gh)
        assert out.exit_code == 1 and "paid review" in out.stdout + out.stderr and gh.writes() == []


def test_a_security_weakening_change_is_refused(tmp_path):
    diff = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n--- a/x\n+++ b/x\n@@ -1,2 +1 @@\n-      - uses: gitleaks/gitleaks-action@v2\n keep\n"
    for files, text in (((".gitleaks.toml",), GATE_DIFF), ((".github/workflows/ci.yml",), diff)):
        gh = github(files=files, diff=text)
        out = run(tmp_path, gh)
        assert out.exit_code == 1 and "security" in out.stdout + out.stderr and gh.writes() == []


def test_a_running_guard_waits_and_a_green_or_missing_one_refuses(tmp_path):
    assert run(tmp_path, github(status="in_progress", conclusion=None)).exit_code == 75
    gh = github(conclusion="success")
    out = run(tmp_path, gh)
    assert out.exit_code == 1 and "not failure" in out.stdout + out.stderr and gh.writes() == []
    gh = github()
    gh.on(f"commits/{HEAD}/check-runs", {"check_runs": []})
    assert run(tmp_path, gh).exit_code == 1 and gh.writes() == []


def test_a_closed_pr_or_an_empty_reason_refuses(tmp_path):
    gh = github(state="MERGED")
    assert run(tmp_path, gh).exit_code == 1 and gh.writes() == []
    out = invoke(runtime_for(tmp_path, github()), ["review", "approve-gate", "144", "--repo", REPO, "--reason", "  "])
    assert out.exit_code == 2


def test_owner_only_lists_nothing_for_a_routine_gate_change():
    assert review_gate.owner_only(["scripts/coverage_floor.py", "pyproject.toml"], GATE_DIFF) == []
