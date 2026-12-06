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


def _live(c, *more):
    return invoke(runtime(c), ["release", "tools", "0.4.2", "--live", *more])


def test_each_unreadable_or_failed_github_answer_refuses_and_names_it():
    import pytest

    cases = [
        (["gh", "api", f"repos/{REPO}/commits/main"], Result(1, "", "boom"), "cannot read the exact head"),
        (["gh", "workflow", "run"], Result(1, "", "forbidden"), "dispatching tools-release.yml failed: forbidden"),
        (["gh", "run", "list"], Result(1, "", "down"), "cannot list the runs"),
        (["gh", "run", "view"], Result(1, "", "gone"), "cannot read run 77"),
        (["gh", "api", f"repos/{REPO}/git/ref/tags/tools-v0.4.2"], Result(1, "", "404"), "the tag tools-v0.4.2 does not exist"),
        (["gh", "release", "download"], Result(1, "", "no space"), "cannot download the assets of tools-v0.4.2: no space"),
    ]
    for prefix, answer, why in cases:
        c = world()
        c.on(prefix, answer)
        out = _live(c)
        assert out.exit_code == 1 and why in out.stderr, (prefix, out.stderr)
    with pytest.raises(AssertionError):  # the table is not vacuous: a green world releases
        assert _live(world()).exit_code == 1


def test_an_annotated_tag_that_cannot_be_peeled_refuses():
    c = world(annotated=True)
    c.on(["gh", "api", f"repos/{REPO}/git/tags/{'t' * 40}"], Result(1, "", "404"))
    out = _live(c)
    assert out.exit_code == 1 and "cannot peel the annotated tag tools-v0.4.2" in out.stderr


def test_a_run_that_is_not_a_dispatch_on_main_refuses():
    c = world()
    c.on(["gh", "run", "view"], ok({"status": "completed", "conclusion": "success", "headSha": SHA, "event": "push", "headBranch": "main"}))
    out = _live(c)
    assert out.exit_code == 1 and "is not a dispatch on main (push on main)" in out.stderr


def test_no_run_within_the_window_and_a_run_that_never_completes_refuse():
    c = world(runs=[])
    out = _live(c)
    assert out.exit_code == 1 and "appeared within" in out.stderr
    c = world()
    c.on(["gh", "run", "view"], ok({"status": "in_progress", "conclusion": "", "headSha": SHA, "event": "workflow_dispatch", "headBranch": "main"}))
    out = _live(c, "--timeout", "1")
    assert out.exit_code == 1 and "has not completed after 1 min" in out.stderr


def test_a_given_run_is_verified_without_a_dispatch_and_a_bad_run_id_is_a_usage_error():
    c = world()
    out = _live(c, "--run", "77")
    assert out.exit_code == 0, out.stderr
    assert gh_calls(c, "gh", "workflow", "run") == []
    assert invoke(runtime(world()), ["release", "tools", "0.4.2", "--run", "x"]).exit_code == 2


def test_an_unparsable_creation_time_is_never_ours():
    assert tools._epoch("not a time") == 0.0


def moving_main(*heads):
    """main's head as successive reads give it; the last one stays."""
    left = list(heads)
    return lambda argv: ok({"sha": left.pop(0) if len(left) > 1 else left[0]})


def test_a_main_that_moved_before_the_dispatch_is_read_again_and_its_new_head_dispatched():
    c = world(run_sha=OTHER, tag_sha=OTHER, runs=[{"databaseId": 77, "headSha": OTHER, "createdAt": stamp(START + 3), "status": "queued", "conclusion": ""}])
    c.on(["gh", "api", f"repos/{REPO}/commits/main"], moving_main(SHA, OTHER))
    done = _live(c)
    assert done.exit_code == 0, done
    assert len(gh_calls(c, "gh", "workflow", "run")) == 1 and OTHER[:12] in done.stdout


def test_a_main_that_moves_around_the_dispatch_still_finds_its_one_run():
    c = world(run_sha=OTHER, tag_sha=OTHER, runs=[{"databaseId": 77, "headSha": OTHER, "createdAt": stamp(START + 3), "status": "queued", "conclusion": ""}])
    c.on(["gh", "api", f"repos/{REPO}/commits/main"], moving_main(SHA, SHA, OTHER))
    done = _live(c)
    assert done.exit_code == 0, done
    assert len(gh_calls(c, "gh", "workflow", "run")) == 1 and OTHER[:12] in done.stdout


def test_runs_at_both_heads_around_the_dispatch_refuse_instead_of_guessing():
    c = world(runs=[{"databaseId": n, "headSha": sha, "createdAt": stamp(START + 3), "status": "queued", "conclusion": ""} for n, sha in ((77, SHA), (78, OTHER))])
    c.on(["gh", "api", f"repos/{REPO}/commits/main"], moving_main(SHA, SHA, OTHER))
    done = _live(c)
    assert done.exit_code != 0 and "which is ours is not known" in done.stderr
