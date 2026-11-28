"""819p: `sm release tools VERSION` dispatches tools-release.yml on the plugins main and proves tag and attestations.
GitHub is the fake process runner's: nothing is dispatched or published."""

import json
from datetime import UTC, datetime
from pathlib import Path

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeClock, FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import release_tools as tools
from steuermaschine_heinzel.plugin import plugin

REPO = tools.PLUGINS
SHA = "a" * 40
OTHER = "b" * 40
START = 1_800_000_000.0


def ok(data):
    return Result(0, data if isinstance(data, str) else json.dumps(data), "")


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")


def world(conclusion="success", run_sha=SHA, tag_sha=SHA, annotated=False, assets=("tools.tar.gz",), attest_rc=0, runs=None):
    c = FakeCommands()
    c.on(["gh", "api", f"repos/{REPO}/commits/main"], ok({"sha": SHA}))
    c.on(["gh", "workflow", "run"], ok(""))
    listed = runs if runs is not None else [{"databaseId": 77, "headSha": SHA, "createdAt": stamp(START + 3), "status": "queued", "conclusion": ""},
                                            {"databaseId": 70, "headSha": SHA, "createdAt": stamp(START - 3600), "status": "completed", "conclusion": "success"}]
    c.on(["gh", "run", "list"], ok(listed))
    c.on(["gh", "run", "view"], ok({"status": "completed", "conclusion": conclusion, "headSha": run_sha, "event": "workflow_dispatch", "headBranch": "main"}))
    if annotated:
        c.on(["gh", "api", f"repos/{REPO}/git/ref/tags/tools-v0.4.2"], ok({"object": {"type": "tag", "sha": "t" * 40}}))
        c.on(["gh", "api", f"repos/{REPO}/git/tags/{'t' * 40}"], ok({"object": {"type": "commit", "sha": tag_sha}}))
    else:
        c.on(["gh", "api", f"repos/{REPO}/git/ref/tags/tools-v0.4.2"], ok({"object": {"type": "commit", "sha": tag_sha}}))
    c.on(["gh", "release", "view"], ok({"assets": [{"name": a} for a in assets]}))
    c.on(["gh", "release", "download"], ok(""))
    c.on(["gh", "attestation", "verify"], Result(attest_rc, "", "" if attest_rc == 0 else "no matching attestation"))
    return c


def runtime(c):
    stack = stack_of(plugin)
    settings, _ = stack.validate({}, Path("."))
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                   _providers=fake_providers(commands=c, clock=FakeClock(START)))


def gh_calls(c, *prefix):
    return [call for call in c.calls if call[: len(prefix)] == list(prefix)]


def test_a_dry_run_reads_main_and_dispatches_nothing():
    c = world()
    out = invoke(runtime(c), ["release", "tools", "0.4.2"])
    assert out.exit_code == 0, out.stderr
    assert "DRY RUN tools-v0.4.2" in out.stdout and "gh workflow run tools-release.yml -R " + REPO + " --ref main -f publish=true" in out.stdout
    assert gh_calls(c, "gh", "workflow") == []


def test_live_dispatches_once_follows_its_run_and_verifies_tag_and_attestations():
    c = world(annotated=True)
    rt = runtime(c)
    out = invoke(rt, ["--format", "json", "release", "tools", "0.4.2", "--live"])
    assert out.exit_code == 0, out.stderr
    doc = json.loads(out.stdout)
    assert doc["released"] and doc["run_id"] == "77" and doc["sha"] == SHA and doc["assets"] == ["tools.tar.gz"]
    assert gh_calls(c, "gh", "workflow", "run") == [["gh", *tools.dispatch_argv(REPO)]]
    assert len(gh_calls(c, "gh", "attestation", "verify")) == 1
    again = invoke(rt, ["release", "tools", "0.4.2", "--live"])  # idempotent through the receipt: no second dispatch
    assert again.exit_code == 0 and len(gh_calls(c, "gh", "workflow", "run")) == 1


def test_a_run_of_another_sha_refuses():
    out = invoke(runtime(world(run_sha=OTHER)), ["release", "tools", "0.4.2", "--live"])
    assert out.exit_code != 0 and "not the dispatched" in out.stderr


def test_a_tag_on_another_commit_refuses():
    out = invoke(runtime(world(tag_sha=OTHER)), ["release", "tools", "0.4.2", "--live"])
    assert out.exit_code != 0 and "points at bbbbbbbbbbbb, not at the dispatched" in out.stderr


def test_a_missing_attestation_or_no_asset_refuses():
    out = invoke(runtime(world(attest_rc=1)), ["release", "tools", "0.4.2", "--live"])
    assert out.exit_code != 0 and "no valid attestation" in out.stderr
    out = invoke(runtime(world(assets=())), ["release", "tools", "0.4.2", "--live"])
    assert out.exit_code != 0 and "has no assets" in out.stderr


def test_a_red_run_stops_before_the_tag_is_read():
    c = world(conclusion="failure")
    out = invoke(runtime(c), ["release", "tools", "0.4.2", "--live"])
    assert out.exit_code != 0 and "ended failure" in out.stderr
    assert gh_calls(c, "gh", "api", f"repos/{REPO}/git/ref/tags/tools-v0.4.2") == []


def test_two_candidate_runs_refuse_instead_of_guessing():
    two = [{"databaseId": n, "headSha": SHA, "createdAt": stamp(START + n), "status": "queued", "conclusion": ""} for n in (1, 2)]
    out = invoke(runtime(world(runs=two)), ["release", "tools", "0.4.2", "--live"])
    assert out.exit_code != 0 and "2 runs of tools-release.yml" in out.stderr


def test_a_bad_version_is_a_usage_error():
    assert invoke(runtime(world()), ["release", "tools", "v1"]).exit_code == 2
