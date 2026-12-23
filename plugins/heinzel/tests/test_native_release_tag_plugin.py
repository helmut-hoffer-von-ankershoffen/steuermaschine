"""n2i2: `sm release plugin acme` takes the tag path: dispatch release.yml, check its release PR's diff, and after the
pinned merge verify the tag on the merge commit and the GitHub release. GitHub is the fake process runner's."""

import json
from datetime import UTC, datetime
from pathlib import Path

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeClock, FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native.admission_lib.identity import OWNER
from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.plugin import plugin

REPO = f"{OWNER}/heinzel-acme"
SHA, HEAD, MERGE = "a" * 40, "c" * 40, "d" * 40
START = 1_800_000_000.0


def ok(data):
    return Result(0, data if isinstance(data, str) else json.dumps(data), "")


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")


class World:
    def __init__(self, files=("pyproject.toml", "plugins/heinzel-acme-payments/pyproject.toml", "uv.lock", "CHANGELOG.md"),
                 state="OPEN", tag=MERGE, assets=("heinzel_acme-0.4.0.tar.gz",), run_sha=SHA):
        self.state, self.files = state, files
        c = self.c = FakeCommands()
        c.on(["gh", "api", f"repos/{REPO}/commits/main"], ok({"sha": SHA}))
        c.on(["gh", "workflow", "run"], ok(""))
        c.on(["gh", "run", "list"], ok([{"databaseId": 9, "headSha": SHA, "createdAt": stamp(START + 2), "status": "queued", "conclusion": ""}]))
        c.on(["gh", "run", "view"], ok({"status": "completed", "conclusion": "success", "headSha": run_sha}))
        c.on(["gh", "pr", "list"], lambda argv: ok([{"number": 41, "title": "chore(release): v0.4.0", "headRefName": "release/v0.4.0", "headRefOid": HEAD,
                                                     "state": self.state, "createdAt": stamp(START + 30), "mergeCommit": {"oid": MERGE} if self.state == "MERGED" else None,
                                                     "files": [{"path": f} for f in self.files]}]))
        c.on(["gh", "api", f"repos/{REPO}/git/ref/tags/v0.4.0"], ok({"object": {"type": "commit", "sha": tag}}))
        c.on(["gh", "release", "view"], ok({"assets": [{"name": a} for a in assets]}))


def runtime(c, store=None):
    stack = stack_of(plugin)
    settings, _ = stack.validate({}, Path("."))
    over = dict(commands=c, clock=FakeClock(START))
    if store is not None:
        over["store"] = store
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                   _providers=fake_providers(**over))


def dispatches(c):
    return [call for call in c.calls if call[:3] == ["gh", "workflow", "run"]]


def test_without_live_nothing_is_dispatched():
    w = World()
    out = invoke(runtime(w.c), ["release", "plugin", "acme"])
    assert out.exit_code == 0, out.stderr
    assert "DRY RUN acme: would dispatch release.yml on " + REPO in out.stdout and dispatches(w.c) == []


def test_without_a_noreply_address_no_merge_is_printed(monkeypatch):
    monkeypatch.setattr(hzlib, "OWNER_EMAIL", "someone@example.com")
    out = invoke(runtime(World().c), ["release", "plugin", "acme", "--live"])
    said = out.stdout + out.stderr
    assert out.exit_code == 1 and "release PR #41 is ready, and nothing may merge it: OWNER_EMAIL" in said
    assert "gh pr merge" not in said and "example.com" not in said


def test_happy_path_dispatch_check_then_after_the_merge_verify():
    w = World()
    rt = runtime(w.c)
    out = invoke(rt, ["release", "plugin", "acme", "--live"])
    assert out.exit_code == 0, out.stderr
    assert "READY acme v0.4.0: release PR #41" in out.stdout and f"--match-head-commit {HEAD} --author-email {hzlib.OWNER_EMAIL}" in out.stdout
    assert dispatches(w.c) == [["gh", "workflow", "run", "release.yml", "-R", REPO, "--ref", "main", "-f", "bump=auto"]]
    assert not any(call[:3] == ["gh", "pr", "merge"] for call in w.c.calls)  # this slice never merges
    w.state = "MERGED"
    out = invoke(rt, ["--format", "json", "release", "plugin", "acme", "--live"])
    assert out.exit_code == 0, out.stderr
    doc = json.loads(out.stdout)
    assert doc["step"] == "released" and doc["merge_commit"] == MERGE and doc["assets"] == ["heinzel_acme-0.4.0.tar.gz"]
    assert len(dispatches(w.c)) == 1  # the recorded run was followed
    again = invoke(rt, ["release", "plugin", "acme", "--live"])  # idempotent through the receipt
    assert again.exit_code == 0 and "RELEASED acme v0.4.0" in again.stdout and len(dispatches(w.c)) == 1


def test_a_release_pr_touching_other_files_is_refused():
    w = World(files=("pyproject.toml", "src/heinzel_acme/payments.py"))
    out = invoke(runtime(w.c), ["release", "plugin", "acme", "--live"])
    assert out.exit_code != 0 and "not version files: src/heinzel_acme/payments.py" in out.stderr


def test_a_tag_on_the_wrong_commit_is_refused():
    w = World(state="MERGED", tag="e" * 40)
    out = invoke(runtime(w.c), ["release", "plugin", "acme", "--live"])
    assert out.exit_code != 0 and "not at the merge commit" in out.stderr


def test_a_missing_release_asset_is_reported():
    w = World(state="MERGED", assets=())
    out = invoke(runtime(w.c), ["release", "plugin", "acme", "--live"])
    assert out.exit_code != 0 and "has no assets yet" in out.stderr


def test_a_run_of_another_commit_is_refused():
    w = World(run_sha="f" * 40)
    out = invoke(runtime(w.c), ["release", "plugin", "acme", "--live"])
    assert out.exit_code != 0 and "not the dispatched" in out.stderr


def test_pypi_plugins_refuse_the_tag_options_and_tag_plugins_refuse_redispatch():
    w = World()
    assert invoke(runtime(w.c), ["release", "plugin", "audio", "--live"]).exit_code == 2
    assert invoke(runtime(w.c), ["release", "plugin", "acme", "--redispatch"]).exit_code == 2


def test_each_failed_step_of_the_release_refuses_with_its_reason():
    cases = [
        (["gh", "pr", "list"], Result(1, "", "down"), "cannot list the release PRs"),
        (["gh", "pr", "list"], ok([]), "0 release PRs of"),
        (["gh", "workflow", "run"], Result(1, "", "forbidden"), "dispatching release.yml failed: forbidden"),
        (["gh", "run", "view"], ok({"status": "completed", "conclusion": "failure", "headSha": SHA}), "ended failure: no release PR"),
    ]
    for prefix, answer, why in cases:
        w = World()
        w.c.on(prefix, answer)
        out = invoke(runtime(w.c), ["release", "plugin", "acme", "--live"])
        assert out.exit_code == 1 and why in out.stderr, (prefix, out.stderr)
    w = World(files=())
    out = invoke(runtime(w.c), ["release", "plugin", "acme", "--live"])
    assert out.exit_code == 1 and "lists no changed files" in out.stderr


def test_a_release_pr_that_moved_after_its_check_is_refused():
    w = World()
    rt = runtime(w.c)
    assert invoke(rt, ["release", "plugin", "acme", "--live"]).exit_code == 0
    w.c.on(["gh", "pr", "list"], ok([{"number": 41, "title": "chore(release): v0.4.0", "headRefName": "release/v0.4.0", "headRefOid": "e" * 40,
                                      "state": "OPEN", "createdAt": stamp(START + 30), "mergeCommit": None, "files": [{"path": "uv.lock"}]}]))
    out = invoke(rt, ["release", "plugin", "acme", "--live"])
    assert out.exit_code == 1 and "moved from the checked head" in out.stderr
