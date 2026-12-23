"""`sm release status | candidate | verify | pins | after | notes-audit | assets` through the command tree.

fixtures/release/train/: train.json, v0.9.35.json (done) and v0.9.36.json (cleared) of the release train's state
directory, copied 2026-11-12 23:05 CET with `cp` (read only). GitHub is `steuermaschine.github.testing.FakeGh`."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.github.testing import FakeGh
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.native import release_read as area
from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.plugin import plugin

REAL = Path(__file__).parent / "fixtures" / "release"
REPO = "helmut-hoffer-von-ankershoffen/heinzel"


class Commands(FakeGh):
    """The scripted `gh`; `git` runs for real, on the throwaway checkouts the tests create."""

    def run(self, argv, cwd=None, timeout=None, env=None):
        if argv[0] != "git":
            return super().run(argv, cwd=cwd, timeout=timeout, env=env)
        done = subprocess.run([str(a) for a in argv], cwd=cwd, capture_output=True, text=True, check=False)
        return Result(done.returncode, done.stdout, done.stderr)


@pytest.fixture
def gh():
    return Commands()


@pytest.fixture
def rt(tmp_path, monkeypatch, gh):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    shutil.copytree(REAL / "train", tmp_path / "train")
    conf = {"release_train_state_dir": str(tmp_path / "train"), "release_dir": str(tmp_path / "work"), "release_core_checkout": str(tmp_path / "core"),
            "release_assets_cache": str(tmp_path / "assets.json"), "lock_directory": str(tmp_path / ".cache"), "queue_records_dir": str(tmp_path / "records")}
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": conf}, Path("."))
    runtime = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings, _providers=fake_providers(commands=gh))
    runtime.home = tmp_path
    return runtime


def doc(rt, model, *args):
    out = invoke(rt, ["--format", "json", *args])
    return out, model.model_validate(json.loads(out.stdout))


# ----------------------------------------------------------------------------- status
def test_status_without_a_release_in_flight_reads_the_real_train_files(rt, gh):
    gh.on("run list", [])
    out = invoke(rt, ["release", "status"])
    assert out.exit_code == 0 and out.stdout.splitlines()[0] == "no release in flight"  # 0.9.35 is done, 0.9.36 is cleared
    assert out.stdout.splitlines()[1] == "CI release chain: no run yet (sm release VERSION --dry-run dispatches one; sm release drive VERSION cuts a release)"
    assert all("release-chain.yml" in " ".join(call) for call in gh.calls)  # the CI chain only; the local train is files
    out, status = doc(rt, area.ReleaseStatus, "release", "status", "--line")
    assert status.active is False and status.lines == []


def in_flight(rt, gh, ci="failure"):
    train = json.loads((REAL / "train" / "v0.9.36.json").read_text()) | {"phase": "release", "start": rt.providers.clock.now() - 1800}
    (rt.home / "train" / "v0.9.36.json").write_text(json.dumps(train))
    gh.on("pr list", [{"number": 705, "mergeable": "MERGEABLE", "statusCheckRollup": [
        {"status": "COMPLETED", "conclusion": "SUCCESS"}, {"status": "COMPLETED", "conclusion": "FAILURE"}, {"status": "IN_PROGRESS", "conclusion": ""}]}])
    gh.on("run list", [{"databaseId": 901, "name": "CI", "status": "completed", "conclusion": ci, "attempt": 1},
                       {"databaseId": 902, "name": "Acceptance", "status": "completed", "conclusion": "success", "attempt": 1}])
    gh.on("run view 901", "Test (macos-latest, Python 3.14, integration)\nCoverage\n")


def test_status_of_a_release_in_flight_names_blockers_and_the_next_step_in_sm_words(rt, gh):
    in_flight(rt, gh)
    (rt.home / ".cache" / "gate.hold").touch()
    out, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert out.exit_code == 0 and status.active and status.version == "0.9.36" and status.pull_request == 705 and status.phase == "release"
    assert status.age_minutes == 30 and status.candidate_ci == "failure" and status.acceptance == "success" and status.frozen
    assert status.checks.model_dump() == {"ok": 1, "fail": 1, "run": 1, "skip": 0}
    assert status.blockers == ["candidate CI failed: Test (macos-latest, Python 3.14, integration), Coverage"]
    assert "sm ci one" in status.next and "hz-" not in out.stdout
    text = invoke(rt, ["release", "status"]).stdout
    assert text.splitlines()[0] == "RELEASE v0.9.36  PR #705  train phase release  age 30 min" and "freeze: ON (gate hold)" in text
    assert [c[1:3] for c in gh.calls[:3]] == [["pr", "list"], ["run", "list"], ["run", "view"]] and all(c[0] == "gh" for c in gh.calls)
    assert gh.writes() == []


def test_status_line_is_one_line(rt, gh):
    in_flight(rt, gh, ci="success")
    out = invoke(rt, ["release", "status", "--line"])
    assert out.stdout.splitlines() == ["RELEASE v0.9.36 PR #705 30m: CI success, acceptance success #1, freeze off; "
                                       "train merges when checks are green; verify tag, publish, sm release verify --mini"]


@pytest.mark.parametrize("receipt_problem", ["unreadable", "stale"])
def test_status_keeps_failed_train_evidence_when_local_receipt_disagrees(rt, gh, monkeypatch, receipt_problem):
    from steuermaschine_heinzel.native.release_lib import runner

    in_flight(rt, gh)
    if receipt_problem == "unreadable":
        def unreadable():
            raise runner.Stop("release receipt is unreadable or corrupt; preserving it for recovery")

        monkeypatch.setattr(runner, "state", unreadable)
        warning = "local release state unknown: release receipt is unreadable or corrupt"
    else:
        token = "d" * 32
        monkeypatch.setattr(runner, "state", lambda: {
            "version": "0.9.35", "merge_route": "reviewed-release-queue", "freeze_token": token,
            "hold_events": [{"action": "pause", "version": "0.9.35", "token": token, "at": "2026-11-12T01:00:00Z"}],
        })
        warning = "local reviewed release v0.9.35 conflicts with active train v0.9.36"

    out, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert out.exit_code == 0 and status.active and status.version == "0.9.36" and status.pull_request == 705
    assert status.candidate_ci == "failure" and status.checks.fail == 1
    assert any("candidate CI failed:" in blocker and "Coverage" in blocker for blocker in status.blockers)
    assert any(warning in blocker for blocker in status.blockers)
    text = invoke(rt, ["release", "status"]).stdout
    assert "RELEASE v0.9.36 PR #705" in text and "candidate CI failed:" in text and warning in text
    line = invoke(rt, ["release", "status", "--line"]).stdout
    assert len(line.splitlines()) == 1 and "v0.9.36 PR #705" in line and "candidate CI: failure" in line and warning in line
    assert status.next.startswith("inspect") and status.next in text and status.next in line
    assert "resume 0.9.35" not in text + line and "merges when checks are green" not in text + line and gh.writes() == []


@pytest.mark.parametrize(("pr", "train_ci", "exact_ci"), [
    (705, "failure", "in_progress"),
    (705, "success", "failure"),
    (706, "success", "failure"),
])
def test_status_reconciles_reviewed_pin_and_train(rt, gh, monkeypatch, pr, train_ci, exact_ci):
    in_flight(rt, gh, ci=train_ci)
    monkeypatch.setattr(area.statedir, "root", lambda: rt.home)
    token, head = "d" * 32, "a" * 40
    (rt.home / "release-holds").mkdir()
    (rt.home / "release-holds" / token).write_text("0.9.36")
    (rt.home / "release.json").write_text(json.dumps({
        "version": "0.9.36", "merge_route": "reviewed-release-queue", "freeze_token": token,
        "release_pr_opened": {"pr": pr, "head": head, "at": "2026-11-12T01:00:00Z"},
    }))
    gh.on("headRefOid", [{"number": pr, "headRefOid": head, "state": "OPEN", "baseRefName": "main",
                          "title": "chore(release): v0.9.36", "isCrossRepository": False}])
    gh.on("actions/runs?", {"workflow_runs": [run_row(run_id=903, status="completed" if exact_ci == "failure" else exact_ci,
                                                      conclusion="failure" if exact_ci == "failure" else "")
                                               | {"head_branch": "release/v0.9.36"}]})

    out, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert out.exit_code == 0 and status.pull_request == 705
    text = invoke(rt, ["release", "status"]).stdout
    line = invoke(rt, ["release", "status", "--line"]).stdout
    assert len(line.splitlines()) == 1 and status.next in text and status.next in line and gh.writes() == []
    assert "merges when checks are green" not in text + line
    if pr != 705:
        assert status.candidate_ci == "unknown" and status.next.startswith("inspect")
        assert any("PR #706 conflicts with active train PR #705" in blocker for blocker in status.blockers)
        assert "candidate CI run 903" not in text + line
    else:
        exact_run = f"candidate CI run 903 attempt 1: {exact_ci}"
        assert status.candidate_ci == exact_ci and exact_run in status.lines
        assert exact_run in text and exact_run in line and f"PR #705 open at {head}" in status.lines
        if train_ci == "failure":
            assert status.next.startswith("sm why 903")
            assert any("train reported: candidate CI failed:" in blocker for blocker in status.blockers)
        else:
            assert status.next.startswith("sm release candidate 903")
            assert any("run 903 did not pass" in blocker for blocker in status.blockers)


def test_status_after_the_tag_shows_the_tail_stages_not_pr_none(rt, gh, monkeypatch):
    in_flight(rt, gh)
    gh.on("pr list", [])  # the release PR is merged and gone
    tails = rt.home / "release"
    tails.mkdir()
    (tails / "v0.9.36.json").write_text(json.dumps({"pypi": "2026-11-12T18:00:00Z", "pypi_run_id": 11}))
    real = area.statedir.path
    monkeypatch.setattr(area.statedir, "path", lambda *names: tails if names == ("release",) else real(*names))
    text = invoke(rt, ["release", "status"]).stdout
    assert "PR #None" not in text and "ok ?" not in text and "tail stages:" in text and "PyPI" in text and "run 11" in text
    line = invoke(rt, ["release", "status", "--line"]).stdout
    assert line.startswith("RELEASE v0.9.36 tagged 30m: tail publish not started, PyPI run 11") and "PR #" not in line
    out, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert out.exit_code == 0 and status.active and status.pull_request is None and any("PyPI" in ln for ln in status.lines)


# ----------------------------------------------------------------------------- candidate
def run_row(run_id=77, attempt=1, status="completed", conclusion="failure"):
    return {"id": run_id, "name": "CI", "status": status, "conclusion": conclusion, "run_attempt": attempt, "head_branch": "release/v0.9.40",
            "head_sha": "a" * 40, "event": "pull_request", "created_at": "2026-11-12T18:00:00Z", "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}"}


def candidate(gh, **over):
    row = run_row(**over)
    gh.on("actions/runs?", {"workflow_runs": [row, run_row(run_id=70) | {"name": "Acceptance"}, run_row(run_id=60) | {"created_at": "2026-11-12T10:00:00Z"}]})
    gh.on(f"actions/runs/{row['id']}", row)
    gh.on(f"actions/runs/{row['id']}/jobs", {"jobs": [
        {"id": 1, "name": "Lint", "status": "completed", "conclusion": "success"},
        {"id": 2, "name": "Test (macos-latest, Python 3.14, integration)", "status": "completed", "conclusion": "failure",
         "steps": [{"name": "Run tests", "conclusion": "failure"}]},
        {"id": 3, "name": "Coverage", "status": "completed", "conclusion": "cancelled"},
        {"id": 4, "name": "CI OK", "status": "completed", "conclusion": "failure"}]})
    gh.on("actions/jobs/2/logs", "2026-11-12T18:20:00.0000000Z one\n2026-11-12T18:20:01.0000000Z FAILED tests/x.py::test_y\n")
    gh.on("actions/jobs/3/logs", 404)
    gh.on("actions/jobs/4/logs", "gate failed\n")


def test_candidate_by_version_shows_failed_and_cancelled_jobs_with_log_tails_and_the_rule(rt, gh):
    candidate(gh)
    out, found = doc(rt, area.ReleaseCandidate, "release", "candidate", "0.9.40", "--lines", "1")
    assert out.exit_code == 1 and found.run == "77" and found.version == "0.9.40" and found.first_attempt and not found.counts
    assert [j.name for j in found.failed] == ["Test (macos-latest, Python 3.14, integration)", "CI OK"] and [j.name for j in found.cancelled] == ["Coverage"]
    assert found.failed[0].log_tail == ["FAILED tests/x.py::test_y"] and found.failed[0].failed_steps == ["Run tests"]
    assert found.cancelled[0].log_state.startswith("unknown:") and found.rule.startswith("rerun rule:")
    text = invoke(rt, ["release", "candidate", "v0.9.40"]).stdout.splitlines()
    assert text[0] == "candidate run 77 v0.9.40 attempt 1: completed failure"
    assert text[1] == "verdict: RED (failure): 2 failed, 1 cancelled; rerun the failed jobs or fix forward" and text[2] == area.CANDIDATE_RULE
    assert "FAILED Test (macos-latest, Python 3.14, integration) (step: Run tests)" in text and "    FAILED tests/x.py::test_y" in text
    assert gh.writes() == [] and not any("rerun" in line for line in gh.lines())


def test_a_green_rerun_counts_like_a_green_first_attempt(rt, gh):
    candidate(gh, attempt=2, conclusion="success")
    out, found = doc(rt, area.ReleaseCandidate, "release", "candidate", "77", "--jobs", "1")
    assert out.exit_code == 0 and not found.first_attempt and found.counts and found.verdict == "GREEN on attempt 2: it counts"
    assert len(found.failed) == 1 and found.omitted == ["CI OK", "Coverage"]
    candidate(gh, attempt=1, conclusion="success")
    out, found = doc(rt, area.ReleaseCandidate, "release", "candidate", "77")
    assert out.exit_code == 0 and found.counts and found.verdict == "GREEN on attempt 1: it counts"


def test_a_running_candidate_waits_and_an_unknown_target_refuses(rt, gh):
    candidate(gh, status="in_progress", conclusion=None, attempt=2)
    out, found = doc(rt, area.ReleaseCandidate, "release", "candidate", "77")
    assert out.exit_code == 75 and found.verdict == "running (attempt 2)"
    assert invoke(rt, ["release", "candidate", "main"]).exit_code == 2
    gh.on("actions/runs?", {"workflow_runs": []})
    out = invoke(rt, ["release", "candidate", "0.9.41"])
    assert out.exit_code == 1 and "no candidate run for v0.9.41" in out.stderr
    gh.on("actions/runs/5", 404)
    assert invoke(rt, ["release", "candidate", "5"]).exit_code == 1


# ----------------------------------------------------------------------------- verify
def test_verify_checks_pypi_core_release_and_app_release(rt, gh, monkeypatch):
    import urllib.request

    seen = []

    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"info": {"home_page": "", "project_urls": {"Homepage": "https://heinzel.team"}}}).encode()

    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=0: seen.append(request.full_url) or Reply())
    gh.on(f"api repos/{REPO}/releases/tags/v0.9.40", {"tag_name": "v0.9.40"})
    gh.on(f"api repos/{REPO}-plugins/releases/tags/app-v0.9.40", {"tag_name": "app-v0.9.40"}).on(f"api repos/{REPO}-plugins/releases/latest", {"tag_name": "app-v0.9.39"})
    out, found = doc(rt, area.ReleaseVerify, "release", "verify", "0.9.40", "--homepage", "heinzel.team", "--latest")
    assert out.exit_code == 1 and seen == ["https://pypi.org/pypi/heinzel/0.9.40/json"]
    assert found.lines == ["PASS pypi heinzel 0.9.40", "PASS pypi heinzel links to heinzel.team", "PASS release v0.9.40 in heinzel",
                           "PASS release app-v0.9.40 in heinzel-plugins", "FAIL release app-v0.9.40 is latest"]
    assert [c.passed for c in found.checks] == [True, True, True, True, False] and found.mini_live is None
    out = invoke(rt, ["release", "verify", "0.9.40", "--surface", "release"])
    assert out.exit_code == 0 and out.stdout.splitlines() == ["PASS release v0.9.40 in heinzel"]
    out = invoke(rt, ["release", "verify", "--site", "/imprint/", "--contains", "nope"])
    assert out.exit_code == 1 and out.stdout.splitlines() == ["PASS site https://heinzel.team/imprint/", "FAIL site https://heinzel.team/imprint/ contains 'nope'"]


def test_verify_refuses_what_it_cannot_check(rt):
    for args in (["release", "verify"], ["release", "verify", "x"], ["release", "verify", "0.9.40", "--surface", "web"], ["release", "verify", "0.9.40", "--minimum", "0.9.40"]):
        assert invoke(rt, args).exit_code == 2, args


def test_verify_mini_calls_the_read_only_check_of_the_live_service(rt, monkeypatch):
    import sys
    import types

    from steuermaschine_heinzel.native import go

    class Proof:
        live, version, reason = False, "0.9.39", "below the minimum 0.9.40"

        def render(self):
            return ["NOT-LIVE: below the minimum 0.9.40"]

    asked = []
    mini = types.ModuleType("steuermaschine_heinzel.native.mini")
    mini.verify = lambda world, minimum=None: asked.append((world, minimum)) or Proof()
    monkeypatch.setitem(sys.modules, "steuermaschine_heinzel.native.mini", mini)
    monkeypatch.setattr(go, "world", lambda: "the world", raising=False)
    out, found = doc(rt, area.ReleaseVerify, "release", "verify", "--mini", "--minimum", "0.9.40")
    assert out.exit_code == 1 and asked == [("the world", "0.9.40")]
    assert found.mini_live is False and found.mini_version == "0.9.39" and found.lines == ["NOT-LIVE: below the minimum 0.9.40"]


# ----------------------------------------------------------------------------- pins
def test_the_pins_command_is_gone(rt):
    """No checksum of Core's files is kept or compared: the release commit and its ci_change verdict bind them."""
    assert invoke(rt, ["release", "pins"]).exit_code != 0


# ----------------------------------------------------------------------------- after, notes-audit, assets
def test_after_prints_the_checklist_in_sm_commands(rt, gh, monkeypatch):
    from steuermaschine_heinzel.native.release_lib import stage

    monkeypatch.setattr(stage, "exact", lambda read, version: stage.RELEASE)
    gh.on("releases/tags/v0.9.40", {"tag_name": "v0.9.40", "draft": False, "prerelease": False})
    out, found = doc(rt, area.ReleaseAfter, "release", "after", "0.9.40")
    assert out.exit_code == 0 and len(found.steps) == 5 and found.lines[0] == "Post-publish checklist for v0.9.40 (run in order):"
    assert found.steps[0].startswith("1. sm release train resume-ci --dry-run") and "sm release verify --mini" in found.steps[2]
    assert "sm work stamp-released --version" in found.steps[3] and "sm work sweep" in found.steps[3]
    assert "hz-" not in out.stdout and invoke(rt, ["release", "after", "next"]).exit_code == 2


def test_notes_audit_names_dropped_combine_members(rt):
    work = rt.home / "work"
    work.mkdir()
    out, found = doc(rt, area.NotesAudit, "release", "notes-audit")
    assert out.exit_code == 1 and found.problem == "CHANGELOG.md unreadable" and found.missing == []

    def git(*args):
        subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)

    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, capture_output=True)
    (work / "CHANGELOG.md").write_text("# Changelog\n\n## 0.9.40\n\n- combined work (#770, #732)\n")
    git("add", "-A")
    git("commit", "-q", "-m", "feat: combine (#770)\n\nCombines #732 feat: one\nCombines #737 fix: two\n")
    out, found = doc(rt, area.NotesAudit, "release", "notes-audit", "--base", "main")
    assert out.exit_code == 1 and found.missing == ["737"]
    assert invoke(rt, ["release", "notes-audit", "--base", "main"]).stdout.splitlines()[0] == "notes audit: the release notes drop combine members #737"
    (work / "CHANGELOG.md").write_text("# Changelog\n\n## 0.9.40\n\n- combined work (#770, #732, #737)\n")
    out, found = doc(rt, area.NotesAudit, "release", "notes-audit", "--base", "main", "--checkout", str(work))
    assert out.exit_code == 0 and found.missing == [] and found.render()[0].startswith("notes audit: ok")


def test_assets_probes_the_urls_of_the_core_checkout_and_writes_only_its_cache(rt, monkeypatch):
    import urllib.error
    import urllib.request

    core = rt.home / "core" / "scripts"
    core.mkdir(parents=True)
    (core / "tools.toml").write_text('[gitleaks]\nversion = "8.1"\nurl = "https://example.invalid/{version}/{file}"\n[gitleaks.files.darwin-arm64]\nfile = "gitleaks_{version}.tgz"\n')

    class Reply:
        status = 206

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size):
            return b""

    def urlopen(request, timeout=0):
        if "gitleaks" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 503, "down", {}, None)
        return Reply()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    out, found = doc(rt, area.ReleaseAssets, "release", "assets")
    assert out.exit_code == 1 and next((r.name, r.ok, r.status) for r in found.results) == ("gitleaks:darwin-arm64", False, "503")
    assert sum(r.ok for r in found.results) == 2 and found.digest == "ASSETS: BAD 1/3 (gitleaks:darwin-arm64)"
    assert json.loads((rt.home / "assets.json").read_text())["results"][0]["url"] == "https://example.invalid/8.1/gitleaks_8.1.tgz"
    out = invoke(rt, ["release", "assets", "--digest"])
    assert out.exit_code == 0 and out.stdout.strip() == "ASSETS: BAD 1/3 (gitleaks:darwin-arm64)"  # the digest only reports, as before
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=0: Reply())
    out, found = doc(rt, area.ReleaseAssets, "release", "assets", "--stable", "2", "--interval", "7")
    assert out.exit_code == 0 and found.stable is True and rt.providers.clock.slept == [7] and "stable streak 2/2" in out.stderr


def test_the_assets_cache_is_replaced_atomically(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native.release_read_lib import assets

    cache = tmp_path / "cache" / "assets.json"
    assets.save([("a", "u", True, 206)], str(cache))
    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(assets.os, "replace", lambda src, dst: replaced.append((src, dst)) or real_replace(src, dst))
    assets.save([("b", "u", False, 504)], str(cache))
    assert len(replaced) == 1 and replaced[0][1] == str(cache) and os.path.dirname(replaced[0][0]) == str(cache.parent)
    assert json.loads(cache.read_text())["results"][0]["name"] == "b" and os.listdir(cache.parent) == ["assets.json"]

    def broken(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(assets.os, "replace", broken)
    with pytest.raises(OSError):
        assets.save([("c", "u", True, 200)], str(cache))
    assert json.loads(cache.read_text())["results"][0]["name"] == "b" and os.listdir(cache.parent) == ["assets.json"]


@pytest.mark.parametrize("argv", [["release", "assets"]])
def test_without_the_core_checkout_setting_assets_refuses_and_names_the_key(tmp_path, monkeypatch, gh, argv):
    """No machine path is a default: unset, the command refuses (usage error) and probes or reads nothing."""
    monkeypatch.setenv("HOME", str(tmp_path))
    settings, _ = stack_of(plugin).validate({"heinzel": {"release_assets_cache": str(tmp_path / "assets.json")}}, Path("."))
    assert settings.of("heinzel")["release_core_checkout"] is None
    runtime = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack_of(plugin), settings,
                      _providers=fake_providers(commands=gh))
    out = invoke(runtime, argv)
    assert out.exit_code == 2 and "release_core_checkout" in out.stderr and out.stdout == "", out
    assert gh.calls == [] and not (tmp_path / "assets.json").exists()


def test_status_reads_the_freeze_from_the_queue_source_not_only_the_gate_hold(rt, gh, monkeypatch):
    """Bead 6s9: a release hold freezes merges (sm why says freeze ON); release status must not print 'freeze: off'."""
    in_flight(rt, gh, ci="success")
    monkeypatch.setattr(area.statedir, "root", lambda: rt.home)
    token = "e" * 32
    (rt.home / "release-holds").mkdir()
    (rt.home / "release-holds" / token).write_text("0.9.36")
    (rt.home / "release.json").write_text(json.dumps({"version": "0.9.36", "freeze_token": token}))
    assert hzlib.freeze_scope(rt.home) == "release"
    _, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert status.frozen and status.freeze_scope == "release"
    text = invoke(rt, ["release", "status"]).stdout
    assert "freeze: ON (release hold: merges wait)" in text and "freeze: off" not in text
    assert "freeze on" in invoke(rt, ["release", "status", "--line"]).stdout


@pytest.mark.parametrize("approved", [False, True])
def test_reviewed_status_shows_review_pending_and_both_shas(rt, gh, monkeypatch, approved):
    """53h44: an exact candidate without an approving verdict says `review pending: DIGEST`; the synthetic checkout SHA
    from the CI run's name and the candidate head are two labelled lines. Read-only."""
    from dataclasses import asdict

    from steuermaschine import verdicts
    from steuermaschine_heinzel.native.release_lib import exact_queue

    monkeypatch.setattr(area.statedir, "root", lambda: rt.home)
    token, head, merge = "d" * 32, "a" * 40, "e" * 40
    (rt.home / "release-holds").mkdir()
    (rt.home / "release-holds" / token).write_text("0.9.36")
    (rt.home / "release.json").write_text(json.dumps({"version": "0.9.36", "merge_route": "reviewed-release-queue", "freeze_token": token}))
    exact = exact_queue.Candidate("0.9.36", token, 705, head, "b" * 40, "c" * 40, 903)
    records = rt.providers.store
    records.put_receipt(exact_queue.KIND, f"0.9.36.{token}", asdict(exact))
    verdicts.register(records, exact.digest, exact_queue.KIND, author="builder")
    if approved:
        verdicts.record_head_verdict(records, exact.digest, head, {"digest": exact.digest, "reviewer": "other", "model": "m", "verdict": "approve"})
    gh.on("headRefOid", [{"number": 705, "headRefOid": head, "state": "OPEN", "baseRefName": "main",
                          "title": "chore(release): v0.9.36", "isCrossRepository": False}])
    gh.on("actions/runs/903", run_row(run_id=903, status="in_progress", conclusion="") | {"head_branch": "release/v0.9.36", "name": f"CI {merge}"})
    monkeypatch.setattr(exact_queue, "store", lambda: records)

    out, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert out.exit_code == 0, out
    assert f"candidate head: {head}" in status.lines and f"CI checkout (synthetic merge): {merge}" in status.lines
    pending = [line for line in status.lines if line.startswith("review pending:")]
    assert pending == ([] if approved else [f"review pending: {exact.digest} ({exact.review_command()})"])
    assert gh.writes() == []


TOKEN, PIN = "d" * 32, "a" * 40


def reviewed_only(rt, gh, monkeypatch, rows, **state):
    """No train in flight: the local reviewed release receipt alone decides what `release status` says."""
    gh.on("run list", [])
    monkeypatch.setattr(area.statedir, "root", lambda: rt.home)
    (rt.home / "release-holds").mkdir(exist_ok=True)
    (rt.home / "release-holds" / TOKEN).write_text("0.9.37")
    (rt.home / "release.json").write_text(json.dumps({"version": "0.9.37", "merge_route": "reviewed-release-queue", "freeze_token": TOKEN, **state}))
    gh.on("headRefOid", rows)
    return doc(rt, area.ReleaseStatus, "release", "status")


def pr_row(state="OPEN", number=707, head=PIN):
    return {"number": number, "headRefOid": head, "state": state, "baseRefName": "main", "title": "chore(release): v0.9.37", "isCrossRepository": False}


@pytest.mark.parametrize(("rows", "state", "expect"), [
    (Result(1, "", "HTTP 502"), {}, "cannot read the release PR"),
    ([], {"release_pr_opened": {"pr": 707, "head": PIN, "at": "2026-11-12T01:00:00Z"}}, "the recorded release PR pin has no matching open or merged PR"),
    ([pr_row(number=0)], {}, "cannot read the release PR number or exact head"),
    ([pr_row(state="MERGED")], {}, "the merged release PR has no exact candidate receipt"),
    ([pr_row(), pr_row(number=708)], {}, "more than one release PR matches"),
    ([pr_row(head="b" * 40)], {"release_pr_opened": {"pr": 707, "head": PIN, "at": "2026-11-12T01:00:00Z"}},
     "the current PR or head differs from the recorded release PR pin"),
])
def test_reviewed_status_alone_names_what_it_cannot_establish(rt, gh, monkeypatch, rows, state, expect):
    out, status = reviewed_only(rt, gh, monkeypatch, rows, **state)
    assert out.exit_code == 0 and status.version == "0.9.37" and any(expect in blocker for blocker in status.blockers), status
    assert status.next == "inspect the local release state before resuming" and gh.writes() == []


def test_reviewed_status_without_a_pr_asks_for_the_intro(rt, gh, monkeypatch):
    _, status = reviewed_only(rt, gh, monkeypatch, [])
    assert status.next == 'sm release resume 0.9.37 --snapshot-acceptance --reviewed-queue --intro "what changed for users"' and not status.blockers


def test_reviewed_status_follows_the_exact_run_of_the_open_pr(rt, gh, monkeypatch):
    gh.on("actions/runs?", {"workflow_runs": []})
    _, status = reviewed_only(rt, gh, monkeypatch, [pr_row()])
    assert "candidate CI: no matching run verified" in status.lines and status.next == "sm why 707 to inspect candidate CI"
    gh.on("actions/runs?", {"workflow_runs": [run_row(run_id=905, conclusion="success") | {"head_branch": "release/v0.9.37"}]})
    _, green = reviewed_only(rt, gh, monkeypatch, [pr_row()])
    assert green.candidate_ci == "success" and green.next == "sm release resume 0.9.37 --snapshot-acceptance --reviewed-queue"
    assert "CI checkout (synthetic merge): not named by the run" in green.lines


def test_reviewed_status_with_an_invalid_or_unreadable_receipt_says_so(rt, gh, monkeypatch):
    from steuermaschine_heinzel.native.release_lib import runner

    gh.on("run list", [])
    monkeypatch.setattr(runner, "state", lambda: {"version": "x", "merge_route": "reviewed-release-queue"})
    _, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert "local reviewed release state has no valid version" in status.lines

    def unreadable():
        raise runner.Stop("release receipt is unreadable")

    monkeypatch.setattr(runner, "state", unreadable)
    _, status = doc(rt, area.ReleaseStatus, "release", "status")
    assert "local release state unknown: release receipt is unreadable" in status.lines


def test_reviewed_status_alone_reports_a_drop_a_pause_and_a_missing_hold(rt, gh, monkeypatch):
    _, dropped = reviewed_only(rt, gh, monkeypatch, [], drop={"version": "0.9.37"})
    assert any("release drop is recorded" in blocker for blocker in dropped.blockers)
    pause = [{"action": "pause", "version": "0.9.37", "token": TOKEN, "at": "2026-11-12T01:00:00Z"}]
    _, paused = reviewed_only(rt, gh, monkeypatch, [], hold_events=pause)
    assert "release hold: pause" in paused.lines and paused.next == "sm release resume 0.9.37 --snapshot-acceptance --reviewed-queue"
    (rt.home / "release-holds" / TOKEN).unlink()
    gh.on("run list", [])
    (rt.home / "release.json").write_text(json.dumps({"version": "0.9.37", "merge_route": "reviewed-release-queue", "freeze_token": "e" * 32}))
    _, unheld = doc(rt, area.ReleaseStatus, "release", "status")
    assert "release-owned hold: absent" in unheld.lines


def test_reviewed_status_one_line_joins_the_details(rt, gh, monkeypatch):
    reviewed_only(rt, gh, monkeypatch, [pr_row()])
    line = invoke(rt, ["release", "status", "--line"]).stdout
    assert len(line.splitlines()) == 1 and "PR #707 open at" in line
