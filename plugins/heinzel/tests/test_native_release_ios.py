"""release ios, native: the scripted Mini (git, xcodebuild, the tag's testflight and verifier) in a temporary state
directory. No test starts a process, reads the network or sleeps."""

import fcntl
import hashlib
import json
import os
import plistlib
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import release_ios
from steuermaschine_heinzel.native.alarm_lib import rules
from steuermaschine_heinzel.native.release_lib import ios
from steuermaschine_heinzel.plugin import plugin

SHA = "a" * 40
ASC_CALL = ["asc-fixture"]
TAGGED_PROCESS = ["uv", "run", "--quiet", "--script"]
OPTIONS = {"method": "app-store-connect", "destination": "upload", "teamID": "ABCDE12345", "signingStyle": "manual",
           "provisioningProfiles": {"team.example.app": "App Profile", "team.example.app.widgets": "Widget Profile"},
           "manageAppVersionAndBuildNumber": True}


def row(short, build, state="VALID", group="in-group", expired=False):
    return f"{short} ({build}) {state} expired={expired} {group} id=x{build}"


def flight_verb(argv):
    return argv[1] if argv[:1] == ASC_CALL else argv[5]


def apple_command(argv):
    return argv[:1] == ASC_CALL or argv[0] in {"uv", "xcodebuild"}


@pytest.fixture(autouse=True)
def fake_native_asc(monkeypatch):
    minis = []
    monkeypatch.setattr(Mini, "active", minis, raising=False)
    monkeypatch.setattr(ios.ios_inventory, "tag_identity", lambda _: ("fixture-app", "fixture-group", "en-US"))

    def invoke(tool, action, *args, timeout):
        mini, = (m for m in minis if tool.is_relative_to(m.state))
        assert timeout == (180 if action == "inventory" else 120)
        result = mini.commands.run([*ASC_CALL, action, str(tool), *args])
        if result.rc:
            raise ios.ios_inventory.AscRequestError(result.err or result.out)
        return result.out

    monkeypatch.setattr(ios.ios_inventory, "invoke", invoke)


class Mini:
    def __init__(self, tmp_path, version="0.9.53", **table):
        self.state = tmp_path / "state"
        self.active.append(self)
        self.version = version
        self.marketing = version.split("rc")[0]  # what Apple sees: X.Y.Z, also for a release candidate
        self.pyproject = version
        self.asc: list[str] = [row("0.1.0", 31), row("0.1.0", 30)]
        self.processing = 0  # status reads that still say PROCESSING after the upload
        self.auto_group = True
        self.archived: list[list[str]] = []
        self.uploads: list[list[str]] = []
        self.verified = 0
        self.fail: dict[str, Result] = {}
        self.archive_version: str | None = None
        self.archive_release: str | bool | None = None  # HeinzelReleaseVersion: None = what the xcconfig says, False = absent (an older tag)
        self.beta = ["IN_BETA_TESTING"]  # the internal beta states read in turn (the last one stays)
        self.notes: list[str] = []
        self.release_notes = Result(0, "- Faster chats\n")
        c = self.commands = FakeCommands()
        c.on(["git", "-C", str(tmp_path / "core"), "rev-parse"], lambda argv: self.fail.get("tag") or Result(0, SHA + "\n"))
        c.on(["git", "-C", str(tmp_path / "core"), "worktree"], self.worktree)
        c.on(["git", "-C", str(tmp_path / "core"), "fetch"], self.fetch)
        self.remote_tag = SHA  # the commit origin's tag peels to
        c.on(["git", "-C", str(tmp_path / "core"), "ls-remote"], self.ls_remote)
        self.on_testflight(self.testflight)
        c.on([*ASC_CALL, "inventory"], lambda argv: Result(0, json.dumps({"app": "test-app", "builds": {
            r["id"]: dict(r, short=None if r["short"] == "None" else r["short"]) for r in ios.parse_status("\n".join(self.asc))}})))
        c.on(["uv", "run", "--quiet", "--no-project"], self.verify)
        c.on(["xcodebuild", "archive"], self.archive)
        c.on(["gh", "release", "view"], lambda argv: self.release_notes)
        c.on(["git", "-C", str(tmp_path / "core"), "show"], lambda argv: self.fail.get("show") or Result(0, "# the tool at the ref\n"))
        stack = stack_of(plugin)
        settings, _ = stack.validate({"heinzel": {"legacy_state_dir": str(self.state), "queue_core_repo": str(tmp_path / "core"), **table}}, Path("."))
        self.rt = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, settings, _providers=fake_providers(commands=c))

    def worktree(self, argv):
        if argv[4] == "add":
            src = Path(argv[-2])
            (src / "apple/distribution").mkdir(parents=True)
            (src / "pyproject.toml").write_text(f'[project]\nname = "x"\nversion = "{self.pyproject}"\n')
            (src / ios.EXPORT_OPTIONS).write_bytes(plistlib.dumps(OPTIONS))
        return Result(0)

    def fetch(self, argv):
        assert argv[-1] == f"refs/tags/v{self.version}:refs/tags/v{self.version}"
        if self.fail.pop("tag_until_fetched", None):
            self.fail.pop("tag")
        return Result(0)

    def ls_remote(self, argv):
        ref = f"refs/tags/v{self.version}"
        assert argv[4:] == ["origin", ref, ref + "^{}"]
        return self.fail.get("ls-remote") or Result(0, f"{'f' * 40}\t{ref}\n{self.remote_tag}\t{ref}^{{}}\n")

    def on_testflight(self, callback):
        self.commands.on(TAGGED_PROCESS, callback)
        for action in ("status", "beta", "notes", "assign"):
            self.commands.on([*ASC_CALL, action], callback)

    def testflight(self, argv):
        verb = flight_verb(argv)
        if verb in {"beta", "notes", "assign"}:
            assert argv[:1] == ASC_CALL
            number, version, identifier = argv[3:6]
            assert version == self.marketing and identifier == f"x{number}"
        if verb in self.fail:
            return self.fail[verb]
        if verb == "upload":
            self.uploads.append(argv)
            build = self.archived[-1][-1]
            self.asc.insert(0, row(self.marketing, build, "PROCESSING", "NOT-in-group"))
            return Result(0)
        if verb == "beta":
            state = self.beta.pop(0) if len(self.beta) > 1 else self.beta[0]
            return Result(0, f"build {number} internalBuildState={state}\n")
        if verb == "notes":
            self.notes.append(Path(argv[6]).read_text())
            return Result(0, "notes set\n")
        if verb == "assign":
            self.asc = [line.replace("NOT-in-group", "in-group") if f"({number})" in line else line for line in self.asc]
            return Result(0, f"assigned build {number}\n")
        if self.processing:
            self.processing -= 1
        else:
            self.asc = [line.replace("PROCESSING", "VALID").replace("NOT-in-group", "in-group" if self.auto_group else "NOT-in-group") for line in self.asc]
        assert verb == "status" and argv[:1] == ASC_CALL
        return Result(0, "\n".join(line for line in self.asc if f"({argv[3]})" in line) + "\n")

    def archive(self, argv):
        if "archive" in self.fail:
            return self.fail["archive"]
        archive = Path(argv[argv.index("-archivePath") + 1])
        config = Path(argv[argv.index("-xcconfig") + 1]).read_text()
        build = next(line.split(" = ")[1] for line in config.splitlines() if line.startswith("CURRENT_PROJECT_VERSION"))
        self.archived.append([config, build])
        app = archive / "Products/Applications/Heinzel.app"
        app.mkdir(parents=True)
        ext = app / "PlugIns/HeinzelWidgets.appex"
        ext.mkdir(parents=True)
        for bundle in (app, ext):
            (bundle / "fixture").write_bytes(b"signed executable fixture")
            release = next((line.split(" = ")[1] for line in config.splitlines() if line.startswith("HEINZEL_RELEASE_VERSION")), "")
            shown = {} if self.archive_release is False else {"HeinzelReleaseVersion": self.archive_release or release}
            (bundle / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": self.archive_version or self.marketing,
                                                                "CFBundleExecutable": "fixture", "CFBundleVersion": build, **shown}))
        return Result(0)

    def verify(self, argv):
        self.verified += 1
        return self.fail.get("verify") or Result(0, "Widget configuration archive passed\n")

    def run(self, version=None):
        return invoke(self.rt, ["release", "ios", version or self.version])

    def receipt(self):
        return json.loads((self.state / "ios" / f"v{self.version}.json").read_text())


def test_builds_the_next_number_verifies_uploads_and_confirms_the_group(tmp_path):
    m = Mini(tmp_path)
    m.processing = 1  # the first confirmation read still says PROCESSING
    out = m.run()
    assert out.exit_code == 0, out
    assert out.stdout.splitlines()[-1] == "IOS-OK 0.9.53 build 32 IN_BETA_TESTING in the internal TestFlight group"
    assert m.notes == ["Heinzel 0.9.53\n\n- Faster chats\n"] and "ios: What to Test set from the v0.9.53 release notes" in out.stdout
    config, build = m.archived[0]
    assert build == "32" and "MARKETING_VERSION = 0.9.53" in config and f"HEINZEL_SOURCE_REVISION = {SHA}" in config
    assert "DEVELOPMENT_TEAM = ABCDE12345" in config and "HZ_PROFILE_team_example_app_widgets = Widget Profile" in config
    assert m.verified == 1 and len(m.uploads) == 1
    assert not Path(m.uploads[0][m.uploads[0].index("--plist") + 1]).exists()  # the work directory of a clean run is removed
    receipt = m.receipt()
    assert receipt["clean"] and receipt["build"] == "32" and receipt["uploaded"] and receipt["revision"] == SHA and receipt["in_group"]
    assert receipt["running"] is False and receipt["notes"] and receipt["beta"] == "IN_BETA_TESTING"
    assert m.rt.providers.clock.slept == [15]
    assert not (m.state / "ios" / "work" / "v0.9.53" / "src").exists()


def test_the_upload_keeps_the_archive_numbers(tmp_path):
    m = Mini(tmp_path)
    seen = {}

    def keep(argv):
        if argv[5] == "upload":
            seen.update(plistlib.loads(Path(argv[argv.index("--plist") + 1]).read_bytes()))
        return Mini.testflight(m, argv)
    m.commands.on(["uv", "run", "--quiet", "--script"], keep)
    assert m.run().exit_code == 0
    assert seen["manageAppVersionAndBuildNumber"] is False and seen["teamID"] == "ABCDE12345"


def official_release(m, fault=""):
    from steuermaschine_heinzel.native.queue_lib import hzlib

    tag = f"v{m.version}"
    root = f"repos/{hzlib.CORE}/"
    get = ["gh", "api", "--hostname", "github.com"]
    marker = {"schema": 1, "project": "heinzel", "version": m.version, "accepted": True, "acceptance_run": 17}
    run = {
        "id": 17, "run_attempt": 1, "path": ".github/workflows/acceptance.yml", "event": "workflow_dispatch",
        "head_branch": tag, "head_sha": SHA, "status": "completed", "conclusion": "success",
        "repository": {"full_name": hzlib.CORE}, "head_repository": {"full_name": hzlib.CORE},
    }
    acceptance_faults = {
        "run-id": {"id": 18},
        "run-retried": {"run_attempt": 0},
        "run-workflow": {"path": ".github/workflows/ci.yml"},
        "run-event": {"event": "push"},
        "run-tag": {"head_branch": "main"},
        "run-source": {"head_sha": "b" * 40},
        "run-pending": {"status": "in_progress"},
        "run-failed": {"conclusion": "failure"},
        "run-repository": {"repository": {"full_name": "other/heinzel"}},
        "run-fork": {"head_repository": {"full_name": "other/heinzel"}},
    }
    if fault.startswith("tail"):  # Core's hosted tail named in the verdict (0.9.83 after --replace-tag)
        run.update(path=".github/workflows/release-tail.yml", head_branch="main", display_title=f"Release tail {tag}")
        run.update({"tail-title": {"display_title": "Release tail v0.9.56"}, "tail-branch": {"head_branch": tag},
                    "tail-source": {"head_sha": "b" * 40}, "tail-event": {"event": "push"},
                    "tail-failed": {"conclusion": "failure"}}.get(fault, {}))
    if fault != "run-unavailable":
        run.update(acceptance_faults.get(fault, {}))
        m.commands.on([*get, root + "actions/runs/17"], Result(0, json.dumps(run)))
    wheel_name = f"heinzel-{m.version}-py3-none-any.whl"
    wheel = "1" * 64
    manifest = {"schema": 1, "project": "heinzel", "version": m.version, "commit": SHA, "files": {wheel_name: wheel}}
    ref = {"ref": f"refs/tags/{tag}", "object": {"type": "commit", "sha": SHA}}
    release = {"tag_name": tag, "draft": False, "prerelease": False, "assets": [{"name": wheel_name, "digest": "sha256:" + wheel}]}
    if fault.endswith("-missing-files"):
        del manifest["files"]
    if fault.endswith("-other-file"):
        manifest["files"] = {"other.whl": wheel}
    if fault.endswith("-producer-mismatch"):
        manifest["files"] = {wheel_name: "a" * 64}
    if fault == "rejected":
        marker["accepted"] = False
    if fault == "wrong-version":
        marker["version"] = "0.9.56"
    if fault == "wrong-project":
        marker["project"] = "unrelated"
    if fault in ("wrong-commit", "tail-wrong-commit"):
        manifest["commit"] = "b" * 40
    if fault == "wrong-ref":
        ref["ref"] = "refs/heads/" + tag
    if fault == "wrong-remote-sha":
        ref["object"]["sha"] = "c" * 40
    if fault == "unpublished":
        release["draft"] = True
    if fault in ("annotated", "wrong-peel"):
        ref["object"] = {"type": "tag", "sha": "f" * 40}
        annotated = {"sha": "f" * 40 if fault == "annotated" else "d" * 40, "object": {"type": "commit", "sha": SHA}}
        m.commands.on([*get, root + "git/tags/" + "f" * 40], Result(0, json.dumps(annotated)))
    if fault.startswith(("hosted", "tail")) and fault != "tail-unpinned":
        profile = "2" * 64
        marker.update(wheel_sha256=wheel, profile_sha256=profile)
        app = {"tag_name": f"app-{tag}", "draft": False, "prerelease": False, "assets": [
            {"name": "standard.json", "digest": "sha256:" + (profile if fault not in ("hosted-profile", "tail-profile") else "3" * 64)}]}
        m.commands.on([*get, f"repos/{hzlib.PLUGINS}/releases/tags/app-{tag}"], Result(0, json.dumps(app)))
    for i, (name, doc) in enumerate([("acceptance.json", marker), ("artifact-manifest.json", manifest)], start=1):
        raw = json.dumps(doc) + "\n"
        digest = hashlib.sha256(raw.encode()).hexdigest()
        if name == "acceptance.json" and fault == "missing":
            continue
        asset = {"name": name, "id": i, "digest": "sha256:" + ("0" * 64 if name == "acceptance.json" and fault == "wrong-digest" else digest)}
        release["assets"].append(asset)
        if name == "acceptance.json" and fault == "duplicate":
            release["assets"].append(asset)
        m.commands.on([*get, root + f"releases/assets/{i}", "-H", "Accept: application/octet-stream"], Result(0, raw))
    m.commands.on([*get, root + f"releases/tags/{tag}"], Result(0, json.dumps(release)))
    m.commands.on([*get, root + f"git/ref/tags/{tag}"], Result(0, json.dumps(ref)))


@pytest.mark.parametrize("fault", ["missing", "rejected", "wrong-version", "wrong-project", "wrong-digest", "duplicate",
                                   "wrong-commit", "wrong-ref", "wrong-remote-sha", "wrong-peel", "unpublished", "hosted-profile",
                                   "local-missing-files", "local-other-file", "local-producer-mismatch",
                                   "hosted-missing-files", "hosted-other-file", "hosted-producer-mismatch",
                                   "run-id", "run-retried", "run-workflow", "run-event", "run-tag", "run-source",
                                   "run-pending", "run-failed", "run-repository", "run-fork", "run-unavailable",
                                   "tail-title", "tail-branch", "tail-source", "tail-event", "tail-failed", "tail-unpinned",
                                   "tail-profile", "tail-wrong-commit"])
def test_replacement_refuses_before_asc_when_official_acceptance_is_unbound(tmp_path, fault):
    m = Mini(tmp_path, version="0.9.57")
    m.asc = [row(m.version, 1)]
    official_release(m, fault)
    out = invoke(m.rt, ["release", "ios", m.version, "--supersede-build-id", "x1", "--expected-revision", SHA])
    assert out.exit_code == 1 and not m.receipt()["clean"]
    if fault.endswith(("-missing-files", "-other-file", "-producer-mismatch")):
        assert "producer manifest does not bind the published release wheel" in m.receipt()["reason"]
    if fault.startswith("run-") or fault in ("tail-title", "tail-branch", "tail-source", "tail-event", "tail-failed", "tail-unpinned"):
        expected = "cannot authenticate" if fault == "run-unavailable" else "acceptance run is not a successful run"
        assert expected in m.receipt()["reason"]
    if fault == "tail-profile":
        assert "acceptance marker differs from the published wheel or profile" in m.receipt()["reason"]
    if fault == "tail-wrong-commit":
        assert "published release artifact source differs from the requested tag revision" in m.receipt()["reason"]
    assert not any(apple_command(cmd) or "add" in cmd for cmd in m.commands.calls)
    assert not (m.state / "ios/submissions").exists() and not m.notes


@pytest.mark.parametrize("evidence", ["annotated", "hosted-valid", "tail-valid"])
def test_accepted_canonical_replacement_reads_proof_before_first_apple_command(tmp_path, evidence):
    m = Mini(tmp_path, version="0.9.57")
    official_release(m, evidence)
    m.asc = [row(m.version, 1)]
    out = invoke(m.rt, ["release", "ios", m.version, "--supersede-build-id", "x1", "--expected-revision", SHA])
    assert out.exit_code == 0, out.stdout
    calls = m.commands.calls
    first_apple = next(i for i, cmd in enumerate(calls) if apple_command(cmd))
    assert calls[first_apple][:2] == [*ASC_CALL, "inventory"]
    assert all(i < first_apple for i, cmd in enumerate(calls) if cmd[:2] == ["gh", "api"])
    assert len(m.uploads) == len(m.notes) == 1


def test_existing_unbound_rehearsal_requires_explicit_exact_replacement(tmp_path):
    m = Mini(tmp_path, version="0.9.57")
    m.asc = [row("0.9.56", 35), row(m.version, 1)]
    official_release(m)
    for flags in ([], ["--supersede-build-id", "x2", "--expected-revision", SHA],
                  ["--supersede-build-id", "x1"], ["--supersede-build-id", "x1", "--expected-revision", "b" * 40]):
        out = invoke(m.rt, ["release", "ios", m.version, *flags])
        assert out.exit_code == 1 and not m.receipt()["clean"]
        assert not m.notes and not m.uploads and not m.archived
    out = invoke(m.rt, ["release", "ios", m.version, "--supersede-build-id", "x1", "--expected-revision", SHA])
    assert out.exit_code == 0, out.stdout
    assert m.receipt()["build"] == "36"
    assert m.run().exit_code == 0
    assert len(m.uploads) == 1 and len(m.archived) == 1 and not m.receipt()["uploaded"]


def built_from_a_replaced_tag(tmp_path):
    """0.9.83: build 32 was uploaded from the old tag commit; then the tag was replaced and origin and the checkout agree on SHA."""
    old = "e" * 40
    m = Mini(tmp_path, version="0.9.57")
    m.commands.on(["git", "-C", str(tmp_path / "core"), "rev-parse"], lambda argv: Result(0, old + "\n"))
    m.remote_tag = old
    assert m.run().exit_code == 0 and m.receipt()["revision"] == old
    m.commands.on(["git", "-C", str(tmp_path / "core"), "rev-parse"], lambda argv: Result(0, SHA + "\n"))
    m.remote_tag = SHA
    official_release(m, "tail-valid")
    path = m.state / "ios/submissions/v0.9.57.json"
    return m, old, path, json.loads(path.read_text())


def test_a_build_of_a_replaced_tag_is_superseded_by_its_exact_id_and_its_receipt_kept(tmp_path):
    m, _old, path, stale = built_from_a_replaced_tag(tmp_path)
    assert stale["asc_id"] == "x32" and stale["status"] == "submitted"
    assert m.run().exit_code == 1
    assert m.receipt()["reason"].endswith(f"build 32 is from eeeeeeeeeeee, not the tag's commit aaaaaaaaaaaa: supersede it with "
                                          f"sm release ios 0.9.57 --supersede-build-id x32 --expected-revision {SHA}")
    out = invoke(m.rt, ["release", "ios", m.version, "--supersede-build-id", "x32", "--expected-revision", SHA])
    assert out.exit_code == 0, out.stdout
    assert "ios: superseding build 32 of eeeeeeeeeeee, not the tag's commit; its receipt kept as history" in out.stdout
    fresh = json.loads(path.read_text())
    assert (fresh["build"], fresh["revision"], fresh["superseded_id"], fresh["status"]) == ("33", SHA, "x32", "submitted")
    assert f"HEINZEL_SOURCE_REVISION = {SHA}" in m.archived[-1][0] and len(m.uploads) == 2
    assert json.loads((path.parent / "history/v0.9.57-build32.json").read_text()) == stale
    assert m.receipt()["clean"] and m.receipt()["revision"] == SHA
    out = invoke(m.rt, ["release", "ios", m.version, "--supersede-build-id", "x32", "--expected-revision", SHA])
    assert out.exit_code == 0 and len(m.uploads) == 2, "the replacement resumes; the history is never superseded again"


@pytest.mark.parametrize("change", ["other-id", "unlisted", "uncertain", "history-differs", "no-authority"])
def test_a_stale_receipt_is_reconciled_only_for_its_exact_build(tmp_path, change):
    m, old, path, stale = built_from_a_replaced_tag(tmp_path)
    supersede = "x31" if change == "other-id" else "x32"
    if change == "unlisted":
        m.asc = [line for line in m.asc if "(32)" not in line]
    if change == "uncertain":
        path.write_text(json.dumps(stale | {"status": "submitting"}))
    if change == "history-differs":
        (path.parent / "history").mkdir()
        (path.parent / "history/v0.9.57-build32.json").write_text(json.dumps(stale | {"revision": "d" * 40}))
    if change == "no-authority":
        official_release(m, "tail-source")
    m.commands.calls.clear()
    out = invoke(m.rt, ["release", "ios", m.version, "--supersede-build-id", supersede, "--expected-revision", SHA])
    assert out.exit_code == 1 and len(m.uploads) == 1 and not any(cmd[:2] == ["xcodebuild", "archive"] for cmd in m.commands.calls)
    assert json.loads(path.read_text())["revision"] == old


def test_default_resume_of_replacement_rechecks_authority_before_apple(tmp_path):
    m = Mini(tmp_path, version="0.9.57", ios_wait_minutes=1)
    m.asc = [row(m.version, 1)]
    m.beta = ["READY_FOR_BETA_SUBMISSION"]
    official_release(m)
    flags = ["--supersede-build-id", "x1", "--expected-revision", SHA]
    assert invoke(m.rt, ["release", "ios", m.version, *flags]).exit_code == 1
    assert len(m.uploads) == 1 and not m.notes
    official_release(m, "rejected")
    m.commands.calls.clear()
    m.beta = ["IN_BETA_TESTING"]
    assert m.run().exit_code == 1 and not m.receipt()["clean"]
    assert not any(apple_command(cmd) for cmd in m.commands.calls)
    assert len(m.uploads) == 1 and not m.notes


def test_ambiguous_upload_never_submits_again_or_adopts_a_visible_build(tmp_path):
    m = Mini(tmp_path)
    m.fail["upload"] = Result(1, "", "timeout")
    assert m.run().exit_code == 1
    m.fail.clear()
    m.asc.insert(0, row(m.version, 32))
    assert m.run().exit_code == 1 and "uncertain upload" in m.receipt()["reason"]
    assert not m.notes and len(m.archived) == 1


def test_successful_upload_with_temporary_processing_delay_resumes_same_build(tmp_path):
    m = Mini(tmp_path, ios_wait_minutes=1)
    m.beta = ["READY_FOR_BETA_SUBMISSION"]
    assert m.run().exit_code == 1 and len(m.uploads) == 1
    m.beta = ["IN_BETA_TESTING"]
    assert m.run().exit_code == 0 and m.receipt()["build"] == "32" and len(m.uploads) == 1


def test_a_version_already_in_app_store_connect_is_only_verified(tmp_path):
    """Reconfirm an already distributed build bound to the current source and submission."""
    m = Mini(tmp_path)
    assert m.run().exit_code == 0 and m.receipt()["clean"]
    m.commands.calls.clear()

    assert m.run().exit_code == 0
    assert m.receipt()["build"] == "32" and m.receipt()["clean"]
    assert any(call[:2] == [*ASC_CALL, "status"] for call in m.commands.calls)
    assert len(m.archived) == len(m.uploads) == 1
    assert not any(call[:2] == ["xcodebuild", "archive"] for call in m.commands.calls)


def test_assigns_a_valid_build_outside_the_group_at_the_first_valid_read(tmp_path):
    """0.9.99rc1 (gxtue): a VALID build outside the group is assigned at once, never after a grace; no wait in between."""
    m = Mini(tmp_path)
    m.auto_group = False
    out = m.run()
    assert out.exit_code == 0 and "ios: assigned build 32 to the internal group" in out.stdout
    assert m.rt.providers.clock.slept == []


def test_automatic_group_membership_catches_up_after_valid(tmp_path):
    m = Mini(tmp_path)
    m.auto_group = False
    m.beta = ["READY_FOR_BETA_SUBMISSION", "IN_BETA_TESTING"]
    verbs = []
    stale_reads = 0

    def propagate(argv):
        nonlocal stale_reads
        verb = flight_verb(argv)
        verbs.append(verb)
        if verb == "assign":  # the group takes its builds by itself: nothing to add, the listing lags
            return Result(0, "")
        result = m.testflight(argv)
        if verb == "status" and f"{m.version} (32) VALID expired=False NOT-in-group" in result.out:
            stale_reads += 1
            m.auto_group = stale_reads == 4
        return result

    m.on_testflight(propagate)
    out = m.run()
    assert out.exit_code == 0
    assert verbs.count("assign") == 1 and verbs.index("assign") == verbs.index("status") + 1  # at the first VALID read
    assert verbs.count("upload") == 1 and verbs.count("beta") == 2
    assert m.rt.providers.clock.slept == [15] * 4
    receipt = m.receipt()
    assert receipt["clean"] and receipt["in_group"] and receipt["beta"] == "IN_BETA_TESTING" and receipt["notes"]
    assert m.notes == ["Heinzel 0.9.53\n\n- Faster chats\n"]


def test_a_first_valid_read_after_the_deadline_assigns_nothing(tmp_path):
    m = Mini(tmp_path, ios_wait_minutes=1)
    m.auto_group = False
    clock = m.rt.providers.clock

    def late_status(argv):
        result = m.testflight(argv)
        if flight_verb(argv) == "status" and not m.rt.providers.clock.slept and "(32) VALID" in result.out:
            clock.sleep(60)  # the first VALID row arrives when the confirmation ends
        return result

    m.on_testflight(late_status)
    out = m.run()
    assert out.exit_code == 1 and "not in the internal group" in out.stdout
    assert "assigned build" not in out.stdout and not any(c[:2] == [*ASC_CALL, "assign"] for c in m.commands.calls)
    assert not m.notes and clock.slept == [60]


def test_unrelated_assignment_errors_fail_at_once(tmp_path):
    m = Mini(tmp_path)
    m.auto_group = False
    m.fail["assign"] = Result(1, "", "GET /v1/apps/demo/betaGroups: HTTP 403 forbidden")
    out = m.run()
    assert out.exit_code == 1 and "HTTP 403 forbidden" in out.stdout
    assert not m.notes and not m.receipt()["clean"]
    assert m.rt.providers.clock.slept == []


def test_a_group_that_takes_its_builds_by_itself_is_waited_for(tmp_path):
    m = Mini(tmp_path)
    m.auto_group = False
    verbs = []

    def late_membership(argv):
        verb = flight_verb(argv)
        verbs.append(verb)
        if verb == "assign":  # nothing to add: App Store Connect lists the build on its own a little later
            m.auto_group = True
            return Result(0, "")
        return m.testflight(argv)

    m.on_testflight(late_membership)
    out = m.run()
    assert out.exit_code == 0 and m.receipt()["clean"] and verbs.count("assign") == 1
    assert "assigned build" not in out.stdout


GROUP_POST = "POST /v1/betaGroups/example/relationships/builds: HTTP 422 "
GROUP_REFUSAL = {
    "code": "ENTITY_UNPROCESSABLE",
    "title": "Builds cannot be assigned to this internal group.",
    "detail": "Cannot add internal group to a build.",
}


@pytest.mark.parametrize("membership_appears", [True, False])
def test_known_assignment_refusal_requires_positive_membership_before_success(tmp_path, membership_appears):
    m = Mini(tmp_path, ios_wait_minutes=3)
    m.auto_group = False
    verbs = []

    def assign_race(argv):
        verb = flight_verb(argv)
        verbs.append(verb)
        if verb == "assign":
            m.auto_group = membership_appears
            return Result(1, "", GROUP_POST + json.dumps({"errors": [GROUP_REFUSAL]}, indent=2))
        return m.testflight(argv)

    m.on_testflight(assign_race)
    out = m.run()
    assert verbs.count("assign") == verbs.count("upload") == 1
    assert m.receipt()["clean"] is membership_appears
    assert bool(m.notes) is membership_appears
    if membership_appears:
        assert out.exit_code == 0 and m.receipt()["in_group"] and m.receipt()["beta"] == "IN_BETA_TESTING"
        assert "assigned build" not in out.stdout
    else:
        assert out.exit_code == 1 and "did not appear in the group before the deadline" in out.stdout
        assert "beta" not in verbs


@pytest.mark.parametrize("other", [
    GROUP_POST + json.dumps({"errors": [{**GROUP_REFUSAL, "detail": "different rejection"}]}),
    GROUP_POST + json.dumps({"errors": [GROUP_REFUSAL, {"code": "FORBIDDEN"}]}),
    "GET /v1/betaGroups/example/relationships/builds: HTTP 422 " + json.dumps({"errors": [GROUP_REFUSAL]}),
    GROUP_POST + '{"errors":',
])
def test_other_assignment_errors_are_never_treated_as_propagation(other):
    assert not ios.internal_group_refusal(other)


def test_a_tag_this_checkout_has_not_fetched_yet_is_fetched(tmp_path):
    m = Mini(tmp_path)
    m.fail.update(tag=Result(128, "", "unknown revision"), tag_until_fetched=Result(0))
    out = m.run()
    assert out.exit_code == 0, out


@pytest.mark.parametrize(("fault", "reason"), [
    ("replaced", "the local tag v0.9.53 is aaaaaaaaaaaa, but origin's v0.9.53 is bbbbbbbbbbbb (the tag was replaced); nothing archived"),
    ("unreadable", "cannot read origin's tag v0.9.53 (git ls-remote exited 128); nothing archived"),
])
def test_a_local_tag_that_is_not_origins_is_never_archived(tmp_path, fault, reason):
    """0.9.83: the release checkout kept the old tag after --replace-tag, and TestFlight build 58 came from it."""
    m = Mini(tmp_path)
    if fault == "replaced":
        m.remote_tag = "b" * 40
    else:
        m.fail["ls-remote"] = Result(128, "", "fatal: unable to access")
    assert m.run().exit_code == 1
    assert m.receipt()["reason"].startswith(reason)
    assert not any(apple_command(cmd) or "add" in cmd for cmd in m.commands.calls)
    assert not (m.state / "ios/submissions").exists()


def test_the_remote_tag_is_read_with_its_peeled_commit_in_real_git(tmp_path):
    import subprocess

    from steuermaschine.defaults import Subprocess

    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    origin, core = tmp_path / "origin", tmp_path / "core"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    git(origin, "commit", "-q", "--allow-empty", "-m", "old")
    git(origin, "tag", "-a", "v1.2.3", "-m", "old")
    subprocess.run(["git", "clone", "-q", str(origin), str(core)], check=True)
    old = git(core, "rev-parse", "v1.2.3^{commit}")
    w = type("W", (), {"commands": Subprocess()})()
    assert ios.commit_of(w, core, "1.2.3") == old
    git(origin, "commit", "-q", "--allow-empty", "-m", "replacement")
    git(origin, "tag", "-f", "-a", "v1.2.3", "-m", "replacement")
    git(core, "fetch", "-q", "origin")  # keeps the old tag
    with pytest.raises(ios.IosFailed, match=f"the local tag v1.2.3 is {old[:12]}, but origin's"):
        ios.commit_of(w, core, "1.2.3")
    git(core, "fetch", "-q", "--no-tags", "origin", "+refs/tags/v1.2.3:refs/tags/v1.2.3")
    assert ios.commit_of(w, core, "1.2.3") == git(origin, "rev-parse", "v1.2.3^{commit}") != old


@pytest.mark.parametrize(("change", "reason"), [
    (lambda m: setattr(m, "pyproject", "0.9.52"), "pyproject.toml at v0.9.53 says version 0.9.52, not 0.9.53"),
    (lambda m: m.fail.update(tag=Result(128, "", "bad")), "tag v0.9.53 is not in"),
    (lambda m: m.fail.update(archive=Result(65, "", "error: signing\n")), "xcodebuild archive exited 65: error: signing"),
    (lambda m: setattr(m, "archive_version", "0.1.0"), "the archive says version 0.1.0, not 0.9.53"),
    (lambda m: m.fail.update(verify=Result(1, "", "Widget configuration check failed: x")), "widget_configuration.py archive exited 1"),
    (lambda m: m.fail.update(upload=Result(70, "", "denied")), "testflight upload exited 70: denied"),
    (lambda m: m.asc.insert(0, row("0.9.53", 32, "FAILED", "NOT-in-group")), "every build of 0.9.53 in App Store Connect failed processing (32)"),
    (lambda m: setattr(m, "processing", 10_000), "build 32 is PROCESSING after 120 min; run the same command again"),
    (lambda m: setattr(m, "beta", ["READY_FOR_BETA_SUBMISSION"]), "build 32 is VALID, beta READY_FOR_BETA_SUBMISSION after 120 min"),
    (lambda m: setattr(m, "beta", ["MISSING_EXPORT_COMPLIANCE"]), "build 32 beta state is MISSING_EXPORT_COMPLIANCE"),
    (lambda m: setattr(m, "release_notes", Result(1, "", "not found")), "the release notes of v0.9.53 are unreadable (gh release view exited 1)"),
    (lambda m: m.fail.update(notes=Result(2, "", "notes unavailable")), "testflight notes failed: notes unavailable"),
    (lambda m: m.fail.update(notes=Result(1, "", "ASC PATCH request failed: HTTP 409")), "testflight notes failed: ASC PATCH request failed: HTTP 409"),
])
def test_a_failure_is_not_clean_with_its_reason_and_an_alarm(tmp_path, change, reason):
    m = Mini(tmp_path)
    change(m)
    out = m.run()
    assert out.exit_code == 1 and out.stdout.splitlines()[-1].startswith("IOS NOT-CLEAN 0.9.53: ") and reason in out.stdout, out
    data = m.receipt()
    assert data["clean"] is False and reason in data["reason"]
    alarm = rules.ios_alarm(ios.latest_receipt(m.state), m.rt.providers.clock.now())
    assert alarm and alarm["cls"] == "ALERT" and alarm["key"] == "ios:0.9.53"
    assert not (m.state / "ios" / "work" / "v0.9.53" / "src").exists()


XCODE_OUTPUT = "\n".join([
    "/tmp/src/apple/Heinzel/HeinzelApp.swift:4861:17: error: cannot find type 'LocalService' in scope",
    "/tmp/src/apple/Heinzel/HeinzelApp.swift:4861:17: error: cannot find type 'LocalService' in scope",  # repeated per arch
    "/tmp/src/apple/Heinzel/Chat.swift:12: error: missing return",
    "warning: something harmless",
    "** ARCHIVE FAILED **",
])


def test_a_compile_error_keeps_the_log_names_the_errors_and_says_fix_forward(tmp_path):
    m = Mini(tmp_path)
    m.fail.update(archive=Result(65, XCODE_OUTPUT, "note: stderr part\n"))
    out = m.run()
    assert out.exit_code == 1, out
    reason = m.receipt()["reason"]
    assert reason.startswith("code error, fix forward, do not rerun: HeinzelApp.swift:4861: cannot find type 'LocalService' in scope; "
                             "Chat.swift:12: missing return; xcodebuild archive exited 65; log: ios/work/v0.9.53/work/xcodebuild-archive.log")
    assert reason.count("LocalService") == 1 and "/tmp/src" not in reason
    log = (m.state / "ios" / "work" / "v0.9.53" / "work" / ios.ARCHIVE_LOG).read_text()
    assert "** ARCHIVE FAILED **" in log and "note: stderr part" in log
    line = ios.summary(ios.latest_receipt(m.state))
    assert "HeinzelApp.swift:4861: cannot find type 'LocalService'" in line and line.endswith("do not rerun sm release ios 0.9.53")
    alarm = rules.ios_alarm(ios.latest_receipt(m.state), m.rt.providers.clock.now())
    assert alarm and "Chat.swift:12: missing return" in alarm["text"] and alarm["text"].endswith("do not rerun sm release ios 0.9.53")


def test_compile_errors_are_distinct_and_at_most_five():
    text = "\n".join(f"/x/F{n % 7}.swift:{n % 7}:1: error: e{n % 7}" for n in range(30))
    assert ios.compile_errors(text) == [f"F{n}.swift:{n}: e{n}" for n in range(5)]
    assert ios.compile_errors("error: No signing certificate\n** ARCHIVE FAILED **") == []


def test_an_archive_failure_without_a_compile_error_keeps_the_log_and_invites_a_retry(tmp_path):
    m = Mini(tmp_path)
    m.fail.update(archive=Result(65, "", "error: No signing certificate\n** ARCHIVE FAILED **\n"))
    m.run()
    reason = m.receipt()["reason"]
    assert reason.startswith("xcodebuild archive exited 65: ** ARCHIVE FAILED **; log: ") and "code error" not in reason
    assert ios.summary(m.receipt()).endswith("; sm release ios 0.9.53")
    assert (m.state / "ios" / "work" / "v0.9.53" / "work" / ios.ARCHIVE_LOG).read_text().startswith("error: No signing certificate")


def test_processing_that_ends_badly_stops_at_once(tmp_path):
    m = Mini(tmp_path)
    real = m.testflight

    def bad(argv):
        out = real(argv)
        if flight_verb(argv) == "status":
            out = Result(0, out.out.replace("(32) VALID", "(32) INVALID"))
        return out
    m.on_testflight(bad)
    out = m.run()
    assert out.exit_code == 1 and "processing of build 32 ended INVALID" in out.stdout


def test_locked_tag_reports_only_a_fresh_same_version_completion(tmp_path):
    import fcntl

    from steuermaschine.native import NativeRuntime, using

    m = Mini(tmp_path)
    lock = m.state / "ios" / "work"
    lock.mkdir(parents=True)
    version = "0.9.99rc12"
    step = release_ios.Stage()
    with using(NativeRuntime(m.rt.providers, m.rt.settings, m.rt.project)), (lock / "ios.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        step.start(version)
        step.thread.join(10)
        assert not step.thread.is_alive()
        assert not ios.read_receipt(m.state, version)
    step.at_published(version)
    now = m.rt.providers.clock.now()
    clean = ios.IosResult(version=version, clean=True, revision=SHA, state="VALID", build="86", in_group=True, beta="IN_BETA_TESTING")
    ios.write_receipt(m.state, clean, now - 60, ended=now - 10)
    ios.write_receipt(m.state, ios.IosResult(version="0.9.99rc13", clean=True), now)
    assert "deferred" in step.lines()[0] and len(step.lines()) == 1
    ios.write_receipt(m.state, clean, now - 60, ended=now)
    lines = step.lines()
    assert "deferred" in lines[0] and lines[1] == ios.summary(ios.read_receipt(m.state, version))
    assert "build 86" in lines[1] and "internal group" in lines[1] and not m.uploads


def test_refusals_and_the_lock(tmp_path):
    m = Mini(tmp_path)
    assert m.run("0.9").exit_code == 2
    lock = (m.state / "ios" / "work")
    lock.mkdir(parents=True)
    import fcntl
    with (lock / "ios.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        out = m.run()
        ios.write_initial_failure(m.state, ios.IosResult(m.version, reason="setup failed"), 1.0)
        assert not (m.state / "ios" / f"v{m.version}.json").exists()
    assert out.exit_code == 1 and "holds the lock" in out.stdout
    assert ios.publish(m.rt.providers, "bad", tmp_path, tmp_path).reason == "VERSION must be X.Y.Z or X.Y.ZrcN"


def test_without_a_core_repository_it_is_not_clean_with_a_receipt(tmp_path):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.go import world
    m = Mini(tmp_path)
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"legacy_state_dir": str(m.state)}}, Path("."))
    rt = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, settings, _providers=fake_providers(commands=m.commands))
    out = invoke(rt, ["release", "ios", "0.9.53"])
    assert out.exit_code == 1 and "set ios_core_repo (or queue_core_repo)" in out.stdout
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        lines = release_ios.stage(world(), "0.9.53")
    assert lines[-1].startswith("IOS NOT-CLEAN 0.9.53: `sm release ios` checks out the release tag")
    assert rules.ios_alarm(ios.latest_receipt(m.state), 0)["key"] == "ios:0.9.53"


def test_summary_and_latest_receipt(tmp_path):
    assert ios.summary(None) == ""
    assert ios.latest_receipt(tmp_path / "none") is None
    (tmp_path / "ios").mkdir()
    (tmp_path / "ios" / "v0.9.9.json").write_text(json.dumps({"version": "0.9.9", "clean": True, "build": "5", "state": "VALID"}))
    (tmp_path / "ios" / "v0.9.10.json").write_text(json.dumps({"version": "0.9.10", "clean": False, "reason": "x"}))
    (tmp_path / "ios" / "v0.9.11.json").write_text("broken")
    (tmp_path / "ios" / "notes.txt").write_text("")
    assert ios.latest_receipt(tmp_path)["version"] == "0.9.10"
    assert ios.summary(ios.latest_receipt(tmp_path)) == "ios: v0.9.10 NOT-CLEAN: x; sm release ios 0.9.10"
    assert ios.summary({"version": "0.9.9", "clean": True, "build": "5", "state": "VALID"}) == "ios: v0.9.9 TestFlight build 5 VALID, in the internal group"
    assert ios.summary({"version": "0.9.9", "clean": True, "build": "5", "beta": "IN_BETA_TESTING"}).endswith("build 5 IN_BETA_TESTING, in the internal group")
    assert rules.ios_alarm({"version": "0.9.9", "clean": True}, 0) is None and rules.ios_alarm(None, 0) is None
    running = {"version": "0.9.9", "clean": False, "running": True, "at": "2026-11-21T10:00:00+00:00"}
    start = 1_795_255_200.0  # 2026-11-21T10:00:00Z
    whole = 3600 + 60 * ios.CONFIRM_WAIT_MINUTES  # a run without a gate: archive, upload and its whole confirmation
    assert rules.ios_alarm(running, start + whole - 1) is None
    assert rules.ios_alarm(running, start + whole)["key"] == "ios:0.9.9:stuck"
    assert rules.ios_alarm(running, start + 3600 + 1800, confirm_minutes=30)["key"] == "ios:0.9.9:stuck"  # it follows ios_wait_minutes
    assert ios.summary(running) == "ios: v0.9.9 TestFlight step running since 2026-11-21T10:00:00+00:00"
    assert ios.parse_status("garbage\n" + row("None", 3)) == [{"short": "None", "build": "3", "state": "VALID", "expired": False, "in_group": True, "id": "x3"}]
    assert ios.next_build([]) == "1"


def test_beta_waits_for_in_beta_testing(tmp_path):
    m = Mini(tmp_path)
    m.beta = ["PROCESSING", "IN_BETA_TESTING"]
    out = m.run()
    assert out.exit_code == 0 and m.rt.providers.clock.slept == [15]


def test_the_tool_can_come_from_a_ref(tmp_path):
    m = Mini(tmp_path, ios_tool_ref="origin/main")
    tools = []

    def record(argv):
        if argv[:1] != ASC_CALL:
            tools.append(argv[4])
        return Mini.testflight(m, argv)
    m.on_testflight(record)
    assert m.run().exit_code == 0
    assert tools and all(tool.endswith("/work/testflight") for tool in tools)
    native_tools = [cmd[2] for cmd in m.commands.calls if cmd[:1] == ASC_CALL]
    assert native_tools and all(tool.endswith("/src/apple/scripts/testflight") for tool in native_tools)
    m.fail["show"] = Result(128, "", "bad ref")
    out = m.run()
    assert out.exit_code == 1 and "apple/scripts/testflight is not at origin/main" in out.stdout


def test_tool_override_with_different_apple_identity_refuses_before_apple(tmp_path, monkeypatch):
    m = Mini(tmp_path, ios_tool_ref="origin/main")
    monkeypatch.setattr(ios.ios_inventory, "tag_identity", lambda tool: (
        "other-app" if tool.parent.name == "work" else "tagged-app", "internal", "en-US",
    ))
    out = m.run()
    assert out.exit_code == 1 and "does not match the tagged ASC identity" in out.stdout
    assert not any(apple_command(cmd) for cmd in m.commands.calls)


def test_a_running_receipt_is_written_first(tmp_path):
    m = Mini(tmp_path)
    seen = []
    m.commands.on(["git", "-C", str(tmp_path / "core"), "rev-parse"], lambda argv: seen.append(m.receipt()) or Result(0, SHA + "\n"))
    assert m.run().exit_code == 0
    assert seen[0]["running"] is True and seen[0]["clean"] is False


def test_the_hook_never_raises_and_records_any_error(tmp_path, monkeypatch):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.go import world
    m = Mini(tmp_path)

    def broken(*args, **kwargs):
        raise RuntimeError("xcodebuild vanished")
    monkeypatch.setattr(ios, "publish", broken)
    with using(NativeRuntime(m.rt.providers, m.rt.settings, m.rt.project)):
        lines = release_ios.stage(world(), "0.9.53")
    assert lines == ["IOS NOT-CLEAN 0.9.53: the TestFlight step died (RuntimeError)"]
    assert m.receipt()["clean"] is False and m.receipt()["reason"] == "the TestFlight step died (RuntimeError)"
    assert rules.ios_alarm(ios.latest_receipt(m.state), 0)["cls"] == "ALERT"


# ----------------------------------------------------------------------------- the verbs sm calls against the recorded tool help
def test_every_testflight_verb_sm_calls_is_in_the_recorded_help():
    """tests/fixtures/testflight-help.txt is `testflight -h` of the Core tag v0.9.54; no Core checkout is read."""
    import inspect
    import re

    helptext = (Path(__file__).parent / "fixtures" / "testflight-help.txt").read_text()
    offered = set(re.search(r"\{([a-z,]+)\}", helptext)[1].split(","))
    source = inspect.getsource(ios)
    called = set(re.findall(r"testflight\(\s*\"([a-z]+)\"", source)) | set(re.findall(r"\.testflight\(\s*\"([a-z]+)\"", source))
    assert called == {"upload"}
    assert called <= offered, f"sm calls testflight verbs the tool does not have: {sorted(called - offered)}"


def test_an_older_not_clean_is_superseded_once_a_newer_build_is_assigned(tmp_path):
    state = tmp_path / "state"
    ios.write_receipt(state, ios.IosResult(version="0.9.54", reason="stuck"), 1.0)
    assert ios.superseded_line(state) == ""
    ios.write_receipt(state, ios.IosResult(version="0.9.55", build="33", clean=True, beta="IN_BETA_TESTING"), 2.0)
    assert ios.superseded_line(state) == "ios: v0.9.54 NOT-CLEAN superseded by v0.9.55 build 33"
    assert ios.superseded_by(state, ios.read_receipt(state, "0.9.55")) is None


def test_after_accepted_ignores_old_verify_only_success_and_leaves_rehearsal_untouched(tmp_path):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.go import world

    m = Mini(tmp_path, version="0.9.57")
    ios.write_receipt(m.state, ios.IosResult(version=m.version, build="1", clean=True, revision=SHA), 0)
    m.asc.insert(0, row(m.version, 1))
    with using(NativeRuntime(m.rt.providers, m.rt.settings, m.rt.project)):
        output = release_ios.stage(world(), m.version)
    assert output[-1].startswith("IOS NOT-CLEAN") and not m.receipt()["clean"]
    assert not m.uploads and not m.notes and not m.archived


def test_submitted_asc_id_drift_refuses_a_successful_old_number(tmp_path):
    m = Mini(tmp_path)
    assert m.run().exit_code == 0
    m.asc[0] = m.asc[0].replace("id=x32", "id=unrelated")
    assert m.run().exit_code == 1 and "build ID" in m.receipt()["reason"]
    assert len(m.notes) == len(m.uploads) == 1


def test_unknown_marketing_version_blocks_allocation(tmp_path):
    m = Mini(tmp_path)
    m.asc.append(row("None", 500))
    assert m.run().exit_code == 1 and "without a marketing version" in m.receipt()["reason"]
    assert not m.uploads and not m.notes


def asc_page(identifier, number, *, total=2, link=None):
    return {"meta": {"paging": {"total": total}}, "links": {"next": link},
            "included": [{"type": "preReleaseVersions", "id": "v", "attributes": {"version": "0.9.56"}}],
            "data": [{"type": "builds", "id": identifier, "attributes": {"version": number, "expired": False, "processingState": "VALID"},
                      "relationships": {"preReleaseVersion": {"data": {"type": "preReleaseVersions", "id": "v"}}}}]}


@pytest.mark.parametrize("fault", ["", "truncated", "repeat-id", "changed-total", "different-app", "external-host"])
def test_inventory_follows_only_complete_app_scoped_pages(fault):
    from steuermaschine_heinzel.native.release_lib.ios_inventory import inventory

    api = "https://asc.invalid"
    next_page = api + "/v1/builds?filter%5Bapp%5D=fixture&include=preReleaseVersion&cursor=123"
    if fault == "different-app":
        next_page = next_page.replace("fixture", "elsewhere")
    if fault == "external-host":
        next_page = next_page.replace("asc.invalid", "remote.invalid")
    pages = [asc_page("record-1", "2", link=None if fault == "truncated" else next_page),
             asc_page("record-1" if fault == "repeat-id" else "record-2", "400", total=3 if fault == "changed-total" else 2)]
    if fault:
        with pytest.raises(ValueError):
            inventory(lambda path: pages.pop(0), "fixture", api)
    else:
        result = inventory(lambda path: pages.pop(0), "fixture", api)
        assert result["builds"]["record-2"]["build"] == "400" and result["builds"]["record-1"]["short"] == "0.9.56"
        assert not pages


def test_failed_verification_can_retry_without_overwriting_the_old_archive(tmp_path):
    m = Mini(tmp_path)
    m.fail["verify"] = Result(1, "", "signed extension has wrong revision")
    assert m.run().exit_code == 1 and not m.uploads and not m.notes
    m.fail.clear()
    assert m.run().exit_code == 0 and len(m.archived) == 2 and len(m.uploads) == 1


def test_the_receipt_time_is_the_end_of_the_step_and_a_verify_only_run_keeps_when_testers_got_the_build(tmp_path):
    """G1 stops when testers have the build, not when the step starts (v0.9.90: the receipt said 03:05:49, the step ended 03:12)."""
    import datetime

    def iso(seconds):
        return datetime.datetime.fromtimestamp(seconds, datetime.UTC).isoformat(timespec="seconds")

    m = Mini(tmp_path)
    m.processing = 1  # one wait of 15 seconds for App Store Connect
    assert m.run().exit_code == 0
    first = m.receipt()
    assert first["ended"] - first["started"] == 15 and first["at"] == iso(first["ended"]) != iso(first["started"])
    assert first["delivered"] == first["at"] == ios.delivered_at(first) == ios.finished_at(first)
    m.rt.providers.clock.sleep(600)
    assert m.run().exit_code == 0  # the same build, only verified: the receipt is newer, the delivery time is not
    again = m.receipt()
    assert not again["uploaded"] and again["at"] != first["at"] and ios.delivered_at(again) == first["at"] and len(m.uploads) == 1
    # A receipt from before `ended` existed stays readable: its `at` is the start of the uploading run, as it always was.
    old = {"version": "0.9.90", "clean": True, "uploaded": True, "at": "2026-12-14T03:05:49+00:00", "started": 1.0, "running": False}
    assert ios.delivered_at(old) == ios.finished_at(old) == old["at"] and ios.delivered_at(dict(old, uploaded=False)) == ""
    # Running or NOT-CLEAN: no delivery, and a running step has no end.
    running = ios.IosResult(version="0.9.91").receipt(5.0) | {"running": True}
    assert running["at"] == iso(5.0) and "ended" not in running and ios.finished_at(running) == ios.delivered_at(running) == ""
    ios.write_receipt(m.state, ios.IosResult(version="0.9.92", uploaded=True, reason="stuck"), 5.0, ended=65.0)
    failed = ios.read_receipt(m.state, "0.9.92")
    assert failed["at"] == iso(65.0) == ios.finished_at(failed) and ios.delivered_at(failed) == "" and ios.delivered_at(None) == ""


def test_the_stage_at_publish_runs_beside_its_caller_and_never_raises(monkeypatch):
    import threading

    began, go = threading.Event(), threading.Event()

    def slow(w, version, gate, proven):
        began.set()
        assert go.wait(10)
        return [f"IOS-OK {version} build 7"]
    monkeypatch.setattr(release_ios, "world", lambda: object())
    monkeypatch.setattr(release_ios, "stage", slow)
    beside = release_ios.Stage()
    assert not beside.started
    beside.start("0.9.91")  # returns while the step still runs
    beside.start("0.9.91")  # a second publish step in one call starts nothing more
    assert beside.started and began.wait(10) and beside.thread.is_alive()
    go.set()
    assert beside.lines() == ["IOS-OK 0.9.91 build 7"]
    monkeypatch.setattr(release_ios, "world", lambda: (_ for _ in ()).throw(RuntimeError("no settings")))
    broken = release_ios.Stage()
    broken.start("0.9.91")
    assert not broken.started and broken.lines() == ["ios: not started (RuntimeError)"]
    # Whatever `stage` lets through (it catches every Exception) ends as a NOT-CLEAN line, never as a lost thread.
    monkeypatch.setattr(release_ios, "world", lambda: object())
    monkeypatch.setattr(release_ios, "stage", lambda w, version, gate, proven: (_ for _ in ()).throw(SystemExit(3)))
    died = release_ios.Stage()
    died.start("0.9.91")
    assert died.lines() == ["IOS NOT-CLEAN 0.9.91: the TestFlight step died (SystemExit: 3); sm release ios 0.9.91"]


# ----------------------------------------------------------------------------- started at the tag (0.9.95: G1 55 min, iOS 23.5 min after publish)
def at_tag(m, gate, proven=""):
    """The step as the release driver starts it at the tag: `gate` stands for the wait for the published release."""
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.go import world
    with using(NativeRuntime(m.rt.providers, m.rt.settings, m.rt.project)):
        return release_ios.run(world(), m.version, gate=gate, proven=proven)


def confirming(m):
    """The calls that confirm or announce a build: ASC status, beta, group, What to Test and the release notes."""
    return [c for c in m.commands.calls if c[:2] == ["gh", "release"] or (c[:1] == ASC_CALL and c[1] in {"status", "beta", "assign", "notes"})]


def test_a_step_started_at_the_tag_uploads_the_tag_commit_at_once_and_confirms_only_after_publish(tmp_path):
    m = Mini(tmp_path)
    seen = {}

    def published(seconds):
        assert seconds == ios.CONFIRM_POLL_SECONDS
        seen.update(uploads=len(m.uploads), confirming=len(confirming(m)), receipt=m.receipt())
        return ""
    done = at_tag(m, published)
    assert done.clean and done.build == "32" and done.revision == SHA, done.lines
    # Archive and upload of the tag's commit ran before the publish; nothing confirmed, grouped or noted before it.
    assert seen["uploads"] == 1 and seen["confirming"] == 0 and f"HEINZEL_SOURCE_REVISION = {SHA}" in m.archived[0][0]
    assert seen["receipt"]["running"] is True and "publish_wait" in seen["receipt"]["phases"] and "published" not in seen["receipt"]["phases"]
    # At the publish origin's tag is read again: it must still be the archived commit.
    assert sum(1 for c in m.commands.calls if c[3:4] == ["ls-remote"]) == 2
    assert f"ios: release v0.9.53 published at {SHA[:12]}, the commit of build 32" in done.lines
    phases = m.receipt()["phases"]
    assert list(phases) == [p for p in ios.PHASES if p in phases] and set(ios.PHASES) == set(phases)
    assert phases == dict(sorted(phases.items(), key=lambda item: item[1]))  # stamped in order


@pytest.mark.parametrize(("fault", "reason"), [
    ("moved", f"at publish origin's v0.9.53 is bbbbbbbbbbbb, but build 32 was archived from {SHA[:12]}: it is not the release (a build of a moved tag, internal group only), nothing confirmed"),
    ("deleted", "at publish origin's v0.9.53 is unreadable (deleted?); build 32 of an unpublished tag, internal group only, not confirmed"),
])
def test_a_tag_moved_or_deleted_after_the_upload_is_refused_at_publish(tmp_path, fault, reason):
    m = Mini(tmp_path)

    def published(seconds):
        if fault == "moved":
            m.remote_tag = "b" * 40
        else:
            m.fail["ls-remote"] = Result(2, "", "fatal: couldn't find remote ref")
        return ""
    done = at_tag(m, published)
    assert not done.clean and reason in done.reason and confirming(m) == []
    assert m.receipt()["clean"] is False and m.receipt()["uploaded"] is True and "published" in m.receipt()["phases"]
    assert rules.ios_alarm(ios.latest_receipt(m.state), m.rt.providers.clock.now())["key"] == "ios:0.9.53"
    if fault == "moved":  # the ledger keeps the build's own commit; a rerun refuses as for any replaced tag (0.9.83)
        assert json.loads(ios.submission_path(m.state, "0.9.53").read_text())["revision"] == SHA
        out = m.run()
        assert out.exit_code == 1 and "(the tag was replaced); nothing archived" in out.stdout and len(m.uploads) == 1


def test_a_release_never_published_leaves_its_uploaded_build_not_clean_and_a_later_run_resumes_it(tmp_path):
    m = Mini(tmp_path)
    done = at_tag(m, lambda seconds: "the release v0.9.53 was not published by this release call; sm release ios 0.9.53 once it is")
    assert not done.clean and confirming(m) == [] and len(m.uploads) == 1
    assert done.reason == ("the release v0.9.53 was not published by this release call; sm release ios 0.9.53 once it is; "
                           "build 32 of an unpublished tag, internal group only, uploaded and not confirmed")
    assert "published" not in m.receipt()["phases"] and not m.receipt()["running"]
    out = m.run()  # after the publish: the same build of the same commit is resumed, never uploaded again
    assert out.exit_code == 0 and len(m.uploads) == 1 and "ios: resuming verified 0.9.53 (32) at aaaaaaaaaaaa" in out.stdout


def test_a_candidate_off_main_is_archived_at_its_tag_and_uploaded_only_once_it_is_published(tmp_path):
    """Its testers get every uploaded build by themselves, so a build uploaded earlier would reach them before its release."""
    m, seen = Mini(tmp_path), []

    def published(seconds):
        seen.append((len(m.archived), len(m.uploads), m.receipt()["running"]))
        return None if len(seen) < 3 else ""
    done = at_tag(m, published, SHA)
    assert done.clean and done.build == "32" and len(m.uploads) == 1, done.lines
    assert seen[:3] == [(1, 0, True)] * 3  # archived at once, beside the Mac release; nothing sent to Apple while it waits
    again = at_tag(m, lambda seconds: "", SHA)  # a later run of the same candidate resumes its build
    assert again.clean and len(m.uploads) == 1


@pytest.mark.parametrize("fault", ["never", "moved"])
def test_a_candidate_that_is_refused_or_moved_is_never_uploaded(tmp_path, fault):
    m = Mini(tmp_path)

    def gate(seconds):
        m.remote_tag = "b" * 40 if fault == "moved" else m.remote_tag
        return "" if fault == "moved" else "the release v0.9.53 was not published in time after its tag"
    done = at_tag(m, gate, SHA)
    assert not done.clean and len(m.archived) == 1 and m.uploads == [] and "nothing uploaded" in done.reason
    assert not ios.submission_path(m.state, "0.9.53").exists()  # no build number is taken, no upload is left uncertain
    if fault == "never":
        assert ios.unconfirmed(m.receipt())  # the follower waits for the publication without using an attempt


def test_only_the_proven_commit_is_checked_out(tmp_path):
    m = Mini(tmp_path)
    done = at_tag(m, lambda seconds: "", "b" * 40)
    assert not done.clean and "was proven; nothing checked out" in done.reason and m.archived == [] and m.uploads == []
    assert not [c for c in m.commands.calls if c[3:5] == ["worktree", "add"]]


def test_a_failure_before_the_publish_never_waits_for_it(tmp_path):
    m = Mini(tmp_path)
    m.fail.update(archive=Result(65, "", "error: signing\n"))
    done = at_tag(m, lambda seconds: pytest.fail("a failed archive waited for the publish"))
    assert not done.clean and "xcodebuild archive exited 65" in done.reason and m.uploads == []
    assert {"archive_start", "checkout", "lock"} <= set(m.receipt()["phases"]) and "archive_end" not in m.receipt()["phases"]


def test_the_stage_gate_opens_at_publish_and_stops_when_the_release_call_ends(monkeypatch):
    import threading

    monkeypatch.setattr(release_ios, "world", lambda: type("W", (), {"settings": {"ios_publish_wait_minutes": 90}})())
    said, waiting = [], threading.Event()

    def step(w, version, gate, proven):
        waiting.set()
        while (reason := gate(0.01)) is None:
            pass
        said.append(reason)
        return [f"step {version}"]
    monkeypatch.setattr(release_ios, "stage", step)
    published = release_ios.Stage()
    published.start("0.9.95")
    assert waiting.wait(10) and published.thread.is_alive()  # held at the gate until the release is published
    published.at_published("0.9.95")
    assert published.lines() == ["step 0.9.95"] and said == [""]
    waiting.clear()
    stopped = release_ios.Stage()
    stopped.start("0.9.95")
    assert waiting.wait(10)
    stopped.release_ended()  # the release call ended before its publish step
    assert stopped.lines() == ["step 0.9.95"] and said[-1] == "the release v0.9.95 was not published by this release call; sm release ios 0.9.95 once it is"
    late = release_ios.Stage()  # a resume past the tag and the publish: the publish hook starts it, and it does not wait
    late.at_published("0.9.95")
    assert late.started and late.lines() == ["step 0.9.95"] and said[-1] == ""
    import time
    assert release_ios.Stage().wait_published("0.9.95", time.monotonic() + 60, 0.01) is None  # still awaited: the step reads ASC meanwhile
    assert release_ios.Stage().wait_published("0.9.95", time.monotonic(), 30) == "the release v0.9.95 was not published in time after its tag; sm release ios 0.9.95 once it is"


def test_phase_spans_name_each_stamped_phase_for_why():
    stamps = {"requested": "2026-12-15T10:17:17+00:00", "lock": "2026-12-15T10:17:17+00:00", "checkout": "2026-12-15T10:17:20+00:00",
              "archive_start": "2026-12-15T10:17:21+00:00", "archive_end": "2026-12-15T10:17:56+00:00", "upload_start": "2026-12-15T10:17:57+00:00",
              "upload_end": "2026-12-15T10:19:16+00:00", "listed": "2026-12-15T10:34:28+00:00", "valid": "2026-12-15T10:36:00+00:00"}
    spans = dict((name, (start, end)) for name, start, end in ios.phase_spans({"phases": stamps}))
    assert spans["archive"] == ("2026-12-15T10:17:21+00:00", "2026-12-15T10:17:56+00:00")
    assert spans["ASC listing"] == ("2026-12-15T10:19:16+00:00", "2026-12-15T10:34:28+00:00")
    assert spans["internal group"] == ("2026-12-15T10:36:00+00:00", "") and "wait for publish" not in spans and "What to Test" not in spans
    assert ios.phase_spans(None) == ios.phase_spans({"phases": "x"}) == []


def test_the_wait_for_the_publish_reads_the_asc_listing_and_says_the_build_is_of_an_unpublished_tag(tmp_path):
    m = Mini(tmp_path)
    m.processing = 1  # the second read while waiting finds it VALID and in the group
    answers, seen = [None, None, ""], []

    def gate(seconds):
        seen.append((ios.summary(m.receipt()), dict(m.receipt()["phases"]), [c[1] for c in confirming(m)]))
        return answers.pop(0)
    done = at_tag(m, gate)
    assert done.clean, done.lines
    # While waiting: Apple's listing and VALID are stamped and the ASC ID pinned; only reads, never the group or the notes.
    assert seen[2][2] == ["status", "status", "beta"] and "valid" in seen[2][1]
    assert seen[0][0].startswith("ios: v0.9.53 TestFlight build 32 of an unpublished tag, internal group only, waiting for the publish since ")
    assert "listed" in seen[1][1] and "published" not in seen[2][1]
    assert json.loads(ios.submission_path(m.state, "0.9.53").read_text())["asc_id"] == "x32"
    assert ios.summary(m.receipt()).startswith("ios: v0.9.53 TestFlight build 32") and "unpublished" not in ios.summary(m.receipt())
    # A later verify-only run keeps the archive and upload stamps of the same build.
    archived = m.receipt()["phases"]["archive_start"]
    assert m.run().exit_code == 0 and m.receipt()["phases"]["archive_start"] == archived and "publish_wait" not in m.receipt()["phases"]


def test_a_healthy_wait_for_the_publish_is_not_stuck(tmp_path):
    start = 1_797_329_837.0
    iso = ios.iso
    running = {"version": "0.9.95", "clean": False, "running": True, "at": iso(start), "build": "71",
               "phases": {"lock": iso(start), "publish_wait": iso(start + 300)}}
    assert rules.ios_alarm(running, start + 3600 + 200) is None  # 58 min of waiting for signing is not a hang
    assert rules.ios_alarm(running, start + 300 + 3600)["key"] == "ios:0.9.95:stuck"
    running["phases"]["published"] = iso(start + 3000)
    confirm = 60 * ios.CONFIRM_WAIT_MINUTES + ios.CONFIRM_STUCK_MARGIN  # the confirmation may run its whole bound (gxtue)
    assert rules.ios_alarm(running, start + 3000 + 70 * 60) is None  # Apple's 70 min for 0.9.99rc1 is not a hang
    assert rules.ios_alarm(running, start + 3000 + confirm - 1) is None and rules.ios_alarm(running, start + 3000 + confirm)["key"] == "ios:0.9.95:stuck"
    assert release_ios.PUBLISH_WAIT_MINUTES * 60 < ios.STUCK_SECONDS


def test_the_tag_hook_never_raises(monkeypatch):
    class Broken:
        settings = {"ios_publish_wait_minutes": "forty"}
    monkeypatch.setattr(release_ios, "world", Broken)
    stage = release_ios.Stage()
    stage.start("0.9.95")  # a bad setting: said, never raised into the release
    assert not stage.started and stage.lines() == ["ios: not started (ValueError)"]


# ----------------------------------------------------------------------------- release candidates (9z155)
def rc_then_final(tmp_path, final="0.9.99", *candidates):
    """Release candidates of FINAL, then FINAL, on one Mini and one App Store Connect: each a clean `sm release ios`."""
    m = Mini(tmp_path, version=candidates[0] if candidates else final)
    for version in [*candidates, final]:
        m.version, m.marketing, m.pyproject = version, version.split("rc")[0], version
        out = m.run()
        assert out.exit_code == 0, out.stdout
    return m


def test_a_release_candidate_uploads_its_marketing_version_and_keeps_its_own_names(tmp_path):
    m = rc_then_final(tmp_path, "0.9.99rc1")  # the candidate alone: marketing 0.9.99
    config, build = m.archived[0]
    assert build == "32" and "MARKETING_VERSION = 0.9.99\n" in config and "CURRENT_PROJECT_VERSION = 32\n" in config
    assert [line for line in config.splitlines() if "rc" in line] == ["HEINZEL_RELEASE_VERSION = 0.9.99rc1"]  # only what the app shows
    assert all("rc1" not in arg for call in m.commands.calls if call[:1] == ASC_CALL for arg in call[3:5])  # Apple never sees rcN
    assert m.notes == ["Heinzel 0.9.99rc1\n\n- Faster chats\n"]
    assert m.receipt()["version"] == "0.9.99rc1" and m.receipt()["clean"]
    assert m.receipt()["marketing"] == "0.9.99" and m.receipt()["build"] == "32"  # the mapping rc -> (marketing version, build)
    assert ios.mapping(m.receipt()) == "0.9.99rc1 = TestFlight 0.9.99 (32)"
    assert ios.summary(m.receipt()) == "ios: v0.9.99rc1 TestFlight build 32 (0.9.99 (32)) IN_BETA_TESTING, in the internal group"
    assert m.run().stdout.splitlines()[-1] == "IOS-OK 0.9.99rc1 build 32 (TestFlight 0.9.99 (32)) IN_BETA_TESTING in the internal TestFlight group"
    ledger = json.loads((m.state / "ios" / "submissions" / "v0.9.99rc1.json").read_text())
    assert ledger["version"] == "0.9.99rc1" and ledger["build"] == "32"
    assert not (m.state / "ios" / "submissions" / "v0.9.99.json").exists()


def test_rc_tag_pyproject_and_archive_must_agree(tmp_path):
    m = Mini(tmp_path, version="0.9.99rc1")
    m.pyproject = "0.9.99"  # the tag says the final: not this candidate
    assert m.run().exit_code == 1 and "says version 0.9.99, not 0.9.99rc1" in m.receipt()["reason"]
    m.pyproject, m.archive_version = "0.9.99rc1", "0.9.99rc1"  # an archive that carries rcN as CFBundleShortVersionString
    assert m.run().exit_code == 1 and "the archive says version 0.9.99rc1, not 0.9.99" in m.receipt()["reason"] and not m.uploads


def test_the_archive_must_show_the_release_version_when_the_tag_has_the_key(tmp_path):
    m = Mini(tmp_path, version="0.9.99rc1")
    m.archive_release = "0.9.99"  # a candidate's app that would show the final's version
    assert m.run().exit_code == 1 and "the archive says release '0.9.99', not 0.9.99rc1" in m.receipt()["reason"] and not m.uploads
    m.archive_release = False  # a tag from before the app showed its release version: the marketing check alone
    assert m.run().exit_code == 0 and len(m.uploads) == 1


def test_a_final_receipt_keeps_its_lines_and_names_its_marketing_version(tmp_path):
    m = Mini(tmp_path)
    assert m.run().stdout.splitlines()[-1] == "IOS-OK 0.9.53 build 32 IN_BETA_TESTING in the internal TestFlight group"
    assert m.receipt()["marketing"] == "0.9.53" and ios.mapping(m.receipt()) == "0.9.53 = TestFlight 0.9.53 (32)"
    assert ios.summary(m.receipt()) == "ios: v0.9.53 TestFlight build 32 IN_BETA_TESTING, in the internal group"
    assert ios.mapping(None) == "" and ios.mapping({"version": "0.9.53"}) == "" and ios.mapping({"version": "x", "build": "3"}) == ""


def test_a_final_after_its_release_candidates_gets_a_strictly_higher_build_never_a_reuse(tmp_path):
    m = rc_then_final(tmp_path, "0.9.99", "0.9.99rc1", "0.9.99rc2")
    builds = [int(build) for _, build in m.archived]
    assert builds == [32, 33, 34] and len(m.uploads) == 3  # rc1, rc2, final: three uploads, each above the one before
    receipts = {v: ios.read_receipt(m.state, v) for v in ("0.9.99rc1", "0.9.99rc2", "0.9.99")}
    assert [receipts[v]["build"] for v in receipts] == ["32", "33", "34"] and all(r["clean"] for r in receipts.values())
    assert ios.latest_receipt(m.state)["version"] == "0.9.99"
    shorts = [line.split(" (")[0] for line in m.asc]
    assert shorts.count("0.9.99") == 3  # App Store Connect holds all three under the one marketing version


def test_a_final_resumes_its_own_submission_never_a_candidates(tmp_path):
    m = rc_then_final(tmp_path, "0.9.99", "0.9.99rc1")
    m.commands.calls.clear()
    assert m.run().exit_code == 0 and m.receipt()["build"] == "33" and len(m.uploads) == 2  # verify only, no third upload


@pytest.mark.parametrize("ledger", ["uncertain", "later", "foreign-name"])
def test_a_build_of_the_same_marketing_version_not_bound_to_an_earlier_candidate_refuses(tmp_path, ledger):
    m = rc_then_final(tmp_path, "0.9.99rc1")
    path = m.state / "ios" / "submissions" / "v0.9.99rc1.json"
    known = json.loads(path.read_text())
    if ledger == "uncertain":
        known["status"] = "submitting"
    elif ledger == "later":
        known["version"] = "0.9.99rc3"
        path.unlink()
        path = path.with_name("v0.9.99rc3.json")
    else:
        path.unlink()
        path = path.with_name("v0.9.99rc9.json")  # the file name and the recorded version disagree
    path.write_text(json.dumps(known))
    m.version, m.marketing, m.pyproject = "0.9.99rc2", "0.9.99", "0.9.99rc2"
    assert m.run().exit_code == 1 and len(m.uploads) == 1
    assert ("uncertain upload" if ledger == "uncertain" else "no verified source receipt") in m.receipt()["reason"]


def test_an_rc_after_its_final_refuses_the_finals_build_as_unbound(tmp_path):
    m = rc_then_final(tmp_path, "0.9.99")
    m.version, m.pyproject = "0.9.99rc1", "0.9.99rc1"
    assert m.run().exit_code == 1 and "no verified source receipt" in m.receipt()["reason"] and len(m.uploads) == 1


@pytest.mark.parametrize("version", ["0.9.99rc0", "0.9.99RC1", "0.9.99rc01", "0.9.99.dev1", "0.9.99-rc1", "0.9.99rc", "0.9.99a1", "v0.9.99rc1"])
def test_malformed_versions_fail_closed(tmp_path, version):
    m = Mini(tmp_path)
    assert m.run(version).exit_code == 2 and not m.commands.calls
    assert ios.publish(m.rt.providers, version, tmp_path, tmp_path).reason == "VERSION must be X.Y.Z or X.Y.ZrcN"
    with pytest.raises(ValueError):
        ios.marketing_of(version)


def test_version_order_and_marketing():
    assert ios.marketing_of("0.9.99rc12") == "0.9.99" and ios.marketing_of("0.9.99") == "0.9.99"
    order = ["0.9.98", "0.9.99rc1", "0.9.99rc2", "0.9.99rc10", "0.9.99", "0.9.100rc1", "0.9.100"]
    assert sorted(reversed(order), key=ios.vtuple) == order
    assert ios.vtuple("0.9.53") == (0, 9, 53, 1, 0)


def test_an_rc_not_clean_is_superseded_by_its_final(tmp_path):
    state = tmp_path / "state"
    ios.write_receipt(state, ios.IosResult(version="0.9.99rc1", reason="stuck"), 1.0)
    ios.write_receipt(state, ios.IosResult(version="0.9.99", build="33", clean=True, beta="IN_BETA_TESTING"), 2.0)
    assert ios.superseded_line(state) == "ios: v0.9.99rc1 NOT-CLEAN superseded by v0.9.99 build 33"
    assert ios.latest_receipt(state)["version"] == "0.9.99"


def test_a_latest_release_candidate_is_never_accepted_latest():
    from steuermaschine_heinzel.native.release_lib.ios_acceptance import accepted_latest

    class Gh:
        def try_json(self, argv):
            return {"tag_name": "v0.9.99rc1"}, ""

        def run(self, argv):  # pragma: no cover - never reached
            raise AssertionError(argv)
    assert accepted_latest(Gh(), "o/r") == (None, "no readable Latest release (v0.9.99rc1)")


@pytest.mark.parametrize("forgery", ["bare", "no-asc-id", "no-digests", "asc-id-contradicted", "build-twice"])
def test_a_candidates_ledger_exempts_its_build_only_when_bound_by_digests_and_asc_id(tmp_path, forgery):
    """R1: a ledger exempts an earlier candidate's build only by its verified ASC ID; a forged or foreign receipt fails closed."""
    m = rc_then_final(tmp_path, "0.9.99rc1")  # genuine rc1: build 32, asc_id x32, digests
    path = m.state / "ios" / "submissions" / "v0.9.99rc1.json"
    known = json.loads(path.read_text())
    if forgery == "bare":  # a foreign build 40 and a forged rc2 ledger for it with only status submitted
        m.asc.insert(0, row("0.9.99", 40))
        forged = m.state / "ios" / "submissions" / "v0.9.99rc2.json"
        forged.write_text(json.dumps({"app": "test-app", "version": "0.9.99rc2", "revision": "c" * 40, "build": "40", "status": "submitted"}))
    elif forgery == "no-asc-id":
        known.pop("asc_id")
        previous_release(m)
    elif forgery == "no-digests":
        known.pop("artifacts")
    elif forgery == "asc-id-contradicted":  # ASC lists build 32 of 0.9.99 under another ID than the ledger records
        m.asc = [line.replace("id=x32", "id=y32") for line in m.asc]
    else:
        m.asc.insert(0, row("0.9.99", 32).replace("id=x32", "id=z32"))
    path.write_text(json.dumps(known))
    m.version, m.marketing, m.pyproject = "0.9.99", "0.9.99", "0.9.99"
    assert m.run().exit_code == 1 and "no verified source receipt" in m.receipt()["reason"]
    assert len(m.uploads) == 1 and len(m.archived) == 1
    reason = m.receipt()["reason"]
    if forgery == "no-asc-id":
        assert "rerun sm release ios 0.9.99rc1" in reason and "supersede" not in reason
    else:
        assert "rerun sm release ios" not in reason


def test_a_replaced_candidate_tag_names_the_candidate_and_the_next_candidate_not_a_supersede(tmp_path):
    """R2: the hint for a replaced rc tag never names the final, and never a supersede (a pre-release has no authority)."""
    old = "e" * 40
    m = Mini(tmp_path, version="0.9.99rc1")
    m.commands.on(["git", "-C", str(tmp_path / "core"), "rev-parse"], lambda argv: Result(0, old + "\n"))
    m.remote_tag = old
    assert m.run().exit_code == 0
    m.commands.on(["git", "-C", str(tmp_path / "core"), "rev-parse"], lambda argv: Result(0, SHA + "\n"))
    m.remote_tag = SHA
    assert m.run().exit_code == 1
    reason = m.receipt()["reason"]
    assert reason.endswith("build 32 is from eeeeeeeeeeee, not the tag's commit aaaaaaaaaaaa: a replaced candidate tag is not superseded: cut the next candidate")
    assert "0.9.99 " not in reason and "--supersede-build-id" not in reason
    m.version, m.pyproject = "0.9.99rc2", "0.9.99rc2"  # the next candidate: rc1's ledger (old revision) still binds build 32
    out = m.run()
    assert out.exit_code == 0, out.stdout
    assert m.receipt()["build"] == "33" and len(m.uploads) == 2


def test_rc1_timeline_the_step_reads_apple_from_the_upload_on_and_logs_every_read(tmp_path):
    """0.9.99rc1 (gxtue): archived and uploaded at the tag, published 6 min later, VALID after Apple's processing, then the
    internal beta state lagged. With a fake clock: App Store Connect is read every poll from the end of the upload on
    (not from the publish), so `valid` is Apple's time even before the publish; the group is asked only after the
    publish, at its first read; testers are told within one poll of IN_BETA_TESTING; every read is in the receipt."""
    m = Mini(tmp_path, version="0.9.99rc1", ios_wait_minutes=30)
    m.auto_group = False
    m.processing = 3  # the first three reads after the upload still say PROCESSING
    m.beta = ["PROCESSING", "PROCESSING", "IN_BETA_TESTING"]
    clock = m.rt.providers.clock
    start = clock.now()
    running_seen, order = [], []

    def published(seconds):  # the release driver's gate: the pre-release is public 6 minutes after the tag
        assert seconds == ios.CONFIRM_POLL_SECONDS == 15
        if clock.now() - start >= 360:
            order.append("published")
            return ""
        clock.sleep(seconds)
        return None

    def watched(argv):
        order.append(flight_verb(argv))
        result = m.testflight(argv)
        if flight_verb(argv) == "beta":
            running_seen.append(m.receipt())
        return result

    m.on_testflight(watched)
    done = at_tag(m, published)
    assert done.clean and done.build == "32", done.lines
    receipt = m.receipt()
    phases = receipt["phases"]
    # The first read follows the upload directly; the group is asked only after the publish.
    assert order[:2] == ["upload", "status"] and order.index("assign") > order.index("published")
    assert phases["upload_end"] <= phases["publish_wait"] < phases["valid"] < phases["published"]
    assert phases["valid"] == ios.iso(start + 4 * 15)  # the 4th read after the upload, 300 s before the publish
    assert ios.iso(start + 360) == phases["published"]  # the publish is seen within one 15-second poll of the gate
    # 24 polls of the gate (one read each); after the publish VALID and assigned at once, beta PROCESSING twice, IN_BETA_TESTING.
    assert clock.slept == [15] * (24 + 2)
    assert phases["group"] == ios.iso(start + 360 + 30) and receipt["delivered"] == ios.iso(start + 360 + 30)
    polls = receipt["polls"]
    assert [(p["state"], p["in_group"], p["beta"], p.get("wait", ""), p.get("assign", "")) for p in polls] == [
        ("PROCESSING", False, "", "publish", ""), ("VALID", False, "", "publish", ""),
        ("VALID", False, "", "", ""), ("VALID", False, "", "", "assigned build 32"),
        ("VALID", True, "PROCESSING", "", ""), ("VALID", True, "IN_BETA_TESTING", "", "")]
    assert [p["reads"] for p in polls] == [3, 21, 1, 1, 2, 1]  # every read is counted: 24 before the publish, 4 after it
    assert [(p["at"], p["last"]) for p in polls] == [(ios.iso(start + a), ios.iso(start + b)) for a, b in (
        (15, 45), (60, 360), (360, 360), (360, 360), (360, 375), (390, 390))]
    assert {p["run"] for p in polls} == {phases["lock"]}
    assert running_seen[0]["running"] is True and running_seen[0]["polls"][-1]["assign"] == "assigned build 32"  # live in the running receipt
    assert running_seen[0]["heartbeat"] == ios.iso(start + 360) and "heartbeat" not in receipt
    assert "ios: assigned build 32 to the internal group" in done.lines


def test_a_confirmation_that_runs_out_is_not_clean_logs_the_wait_and_a_retry_never_uploads_a_second_build(tmp_path):
    """Fail closed (F2, go90e): the bounded confirmation ends NOT-CLEAN with the states it saw; the retry resumes the same
    build number from the ledger, never archives or uploads again; an uncertain upload still refuses."""
    m = Mini(tmp_path, ios_wait_minutes=1)
    m.beta = ["PROCESSING"]
    out = m.run()
    assert out.exit_code == 1 and "beta PROCESSING after 1 min" in out.stdout
    first = m.receipt()
    assert not first["clean"] and first["running"] is False
    assert [(p["state"], p["beta"]) for p in first["polls"]] == [("VALID", "PROCESSING")]  # a state that does not change is logged once
    assert m.rt.providers.clock.slept == [15] * 4
    m.beta = ["IN_BETA_TESTING"]
    assert m.run().exit_code == 0
    assert m.receipt()["build"] == "32" and len(m.archived) == len(m.uploads) == 1
    # The retry keeps what the run before it read and when Apple listed and processed the build (F3 of the sm 230 review).
    second = m.receipt()
    assert second["polls"][:len(first["polls"])] == first["polls"] and second["polls"][-1]["run"] != first["polls"][0]["run"]
    assert second["phases"]["valid"] == first["phases"]["valid"] < second["phases"]["lock"]


def test_the_poll_log_keeps_the_newest_changes_only(tmp_path):
    m = Mini(tmp_path, ios_wait_minutes=5)
    m.beta = ["PROCESSING", "READY_FOR_BETA_TESTING"] * 3 + ["IN_BETA_TESTING"]
    m.processing = 0
    import steuermaschine_heinzel.native.release_lib.ios as module
    original = module.POLLS_KEPT
    module.POLLS_KEPT = 3
    try:
        assert m.run().exit_code == 0
    finally:
        module.POLLS_KEPT = original
    polls = m.receipt()["polls"]
    assert len(polls) == 3 and polls[-1]["beta"] == "IN_BETA_TESTING"


def test_a_valid_read_shortly_before_the_deadline_asks_once_and_the_last_wait_is_cut_to_the_deadline(tmp_path):
    """Review R1 (sm 230): the first VALID 5 s before the end; the group adds nothing; the last wait is 5 s, not a poll."""
    m = Mini(tmp_path, ios_wait_minutes=1)
    m.auto_group = False
    clock = m.rt.providers.clock

    def late_status(argv):
        if flight_verb(argv) == "assign":
            return Result(0, "")  # nothing added, and the listing never shows it
        result = m.testflight(argv)
        if flight_verb(argv) == "status" and not clock.slept and "(32) VALID" in result.out:
            clock.sleep(55)
        return result

    m.on_testflight(late_status)
    out = m.run()
    assert out.exit_code == 1 and "not in the internal group after 1 min" in out.stdout
    assert sum(1 for c in m.commands.calls if c[:2] == [*ASC_CALL, "assign"]) == 1
    assert not m.notes and clock.slept == [55, 5]


def flaky(m, verb, errors):
    """App Store Connect answers VERB with each of ERRORS in turn (stderr of the call), then as usual."""
    queue = list(errors)
    calls = []

    def answer(argv):
        if flight_verb(argv) == verb:
            calls.append(argv)
            if queue:
                return Result(1, "", queue.pop(0))
        return m.testflight(argv)
    m.on_testflight(answer)
    return calls


@pytest.mark.parametrize(("errors", "waits"), [
    (["ASC GET request failed: HTTP 429"] * 2, [60, 120]),
    (["ASC GET request failed: HTTP 503", "ASC GET request failed: HTTP 500"], [15, 30]),
    (["ASC GET request failed", "App Store Connect request deadline exhausted"], [15, 30]),  # no connection, a timeout
])
def test_app_store_connect_not_answering_is_waited_out_with_a_back_off(tmp_path, errors, waits):
    m = Mini(tmp_path)
    flaky(m, "status", errors)
    out = m.run()
    assert out.exit_code == 0 and m.receipt()["clean"], out.stdout
    assert m.rt.providers.clock.slept == waits
    polls = m.receipt()["polls"]
    assert polls[0].get("error") and not polls[-1].get("error") and errors[-1] in polls[-2]["error"]
    assert len(polls) == 1 + len(set(errors))  # the same error twice in a row is logged once
    assert len(m.uploads) == 1


def test_an_assignment_or_notes_app_store_connect_did_not_answer_is_asked_again(tmp_path):
    m = Mini(tmp_path)
    m.auto_group = False
    assigns = flaky(m, "assign", ["ASC POST request failed: HTTP 502"])
    out = m.run()
    assert out.exit_code == 0 and len(assigns) == 2 and "ios: assigned build 32 to the internal group" in out.stdout
    assert m.rt.providers.clock.slept == [15]
    n = Mini(tmp_path / "notes")
    flaky(n, "notes", ["ASC PATCH request failed: HTTP 429"])
    assert n.run().exit_code == 0 and n.notes and n.rt.providers.clock.slept == [60]


def test_a_final_refusal_is_not_retried(tmp_path):
    m = Mini(tmp_path)
    calls = flaky(m, "status", ["ASC GET request failed: HTTP 403"] * 5)
    out = m.run()
    assert out.exit_code == 1 and "HTTP 403" in out.stdout and len(calls) == 1 and m.rt.providers.clock.slept == []


def test_app_store_connect_silent_to_the_end_is_not_clean_within_the_bound_and_the_retry_uploads_nothing(tmp_path):
    """Fail closed: the back-off never passes the bound, the step ends NOT-CLEAN, the retry resumes build 32 (F2, go90e)."""
    m = Mini(tmp_path, ios_wait_minutes=5)
    flaky(m, "status", ["ASC GET request failed: HTTP 429"] * 100)
    out = m.run()
    assert out.exit_code == 1 and "did not answer 4 read(s) in a row until the end of 5 min" in out.stdout
    assert sum(m.rt.providers.clock.slept) == 300 and m.rt.providers.clock.slept == [60, 120, 120]
    assert not m.receipt()["clean"] and len(m.uploads) == 1
    m.on_testflight(m.testflight)
    assert m.run().exit_code == 0 and m.receipt()["build"] == "32" and len(m.archived) == len(m.uploads) == 1


def test_one_run_waits_out_apples_seventy_minutes_by_default(tmp_path):
    """0.9.99rc1: 70 min from the upload to IN_BETA_TESTING. The default bound (120 min) holds it in one run, so no
    NOT-CLEAN, no alarm and no wait for the follower's next tick."""
    m = Mini(tmp_path)
    m.beta = ["PROCESSING"] * (70 * 4) + ["IN_BETA_TESTING"]
    out = m.run()
    assert out.exit_code == 0 and m.receipt()["clean"]
    assert sum(m.rt.providers.clock.slept) == 70 * 60
    assert ios.CONFIRM_WAIT_MINUTES == 120 and release_ios.IosSettings().ios_wait_minutes == 120


def lock_free(rt):
    """Whether a switch of the live sm would get the writers' lock now."""
    with (Path(rt.project.home) / "writers.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def test_the_step_holds_the_writers_lock_only_while_it_writes_a_receipt(tmp_path, monkeypatch):
    """Archive, upload and Apple's processing take an hour; a switch of the live sm waits for none of them."""
    m = Mini(tmp_path)
    seen, renamed = [], Path.replace
    m.commands.on(["xcodebuild", "archive"], lambda argv: seen.append(("archive", lock_free(m.rt))) or m.archive(argv))
    monkeypatch.setattr(Path, "replace", lambda self, target: seen.append((Path(target).parent.name, lock_free(m.rt))) or renamed(self, target))
    assert m.run().exit_code == 0
    assert set(seen) == {("archive", True), ("ios", False), ("submissions", False)}


# ----------------------------------------------------------------------------- gxtue follow-ups: heartbeat, Retry-After, back-off bounds
def test_a_running_step_beats_while_xcodebuild_blocks_and_stops_beating_before_its_final_receipt(tmp_path, monkeypatch):
    """D-A of the sm 230 review: the running receipt carries a heartbeat from its own thread, also while one long
    subprocess (xcodebuild, the upload) blocks the step; the final receipt has none and no beat overwrites it."""
    import threading

    monkeypatch.setattr(ios, "HEARTBEAT_SECONDS", 0.01)
    m = Mini(tmp_path)
    clock = m.rt.providers.clock
    initial = clock.now()
    beats = []
    before, during = threading.Event(), threading.Event()
    write = ios.write_receipt

    def watched(state_dir, result, started, running=False, ended=None):
        write(state_dir, result, started, running, ended)
        if running and threading.current_thread().name.startswith("ios-heartbeat-"):
            stamp = m.receipt().get("heartbeat")
            if stamp == ios.iso(initial):
                before.set()
            elif stamp == ios.iso(initial + 100):
                during.set()
    monkeypatch.setattr(ios, "write_receipt", watched)

    def blocking_archive(argv):
        # Exercise a beat before advancing the clock. It must not satisfy the wait for a fresh beat.
        assert before.wait(10)
        assert not during.is_set()
        clock.sleep(100)
        assert during.wait(10)
        beats.append(m.receipt().get("heartbeat"))
        return m.archive(argv)

    m.commands.on(["xcodebuild", "archive"], blocking_archive)
    assert m.run().exit_code == 0
    assert beats == [ios.iso(clock.now() - sum(clock.slept) + 100)]
    assert "heartbeat" not in m.receipt() and m.receipt()["running"] is False
    assert not [t for t in threading.enumerate() if t.name.startswith("ios-heartbeat-")]


def test_a_step_without_a_heartbeat_for_two_minutes_is_dead_for_the_follower_and_the_alarm():
    now = 1_800_000_000.0
    alive = {"version": "0.9.99rc2", "running": True, "at": ios.iso(now - 600), "started": now - 600, "heartbeat": ios.iso(now - ios.HEARTBEAT_STALE + 1)}
    gone = dict(alive, heartbeat=ios.iso(now - ios.HEARTBEAT_STALE))
    assert ios.HEARTBEAT_STALE == 120 and ios.HEARTBEAT_SECONDS * 3 < ios.HEARTBEAT_STALE
    assert not ios.dead(alive, now) and ios.running_now(alive, now) and rules.ios_alarm(alive, now) is None
    assert ios.dead(gone, now) and not ios.running_now(gone, now)
    alarm = rules.ios_alarm(gone, now)
    assert alarm["key"] == "ios:0.9.99rc2:stuck" and f"died: no heartbeat since {gone['heartbeat']}" in alarm["text"]
    assert ios.dead(dict(alive, heartbeat="garbled"), now)
    old = {k: v for k, v in alive.items() if k != "heartbeat"}  # a receipt from before the heartbeat: judged by its parts only
    assert not ios.dead(old, now) and ios.running_now(old, now) and not ios.dead(dict(gone, running=False), now)


@pytest.mark.parametrize(("error", "waits"), [
    ("ASC GET request failed: HTTP 429; retry after 200 s", [200]),  # longer than the back-off: Apple's wait
    ("ASC GET request failed: HTTP 503; retry after 5 s", [15]),  # shorter: the back-off
    ("ASC GET request failed: HTTP 429; retry after 9000 s", [300]),  # past the bound: cut to it, then NOT-CLEAN
])
def test_retry_after_is_honoured_within_the_bound(tmp_path, error, waits):
    m = Mini(tmp_path, ios_wait_minutes=5)
    flaky(m, "status", [error] * (1 if waits != [300] else 3))
    out = m.run()
    assert m.rt.providers.clock.slept == waits
    assert (out.exit_code == 0) is (waits != [300]) and len(m.uploads) == 1


def test_the_back_off_stops_doubling_at_five_minutes(tmp_path):
    """D5: the 300 s cap."""
    m = Mini(tmp_path)
    flaky(m, "status", ["ASC GET request failed: HTTP 503"] * 6)
    assert m.run().exit_code == 0
    assert m.rt.providers.clock.slept == [15, 30, 60, 120, 240, 300] and ios.BACKOFF_MAX == 300


def test_a_good_read_resets_the_back_off(tmp_path):
    """D7: the failure count starts again after App Store Connect answered."""
    m = Mini(tmp_path)
    m.processing = 1  # the answered read still says PROCESSING
    answers = ["fail", "fail", "ok", "fail"]

    def status(argv):
        if flight_verb(argv) == "status" and answers and answers.pop(0) == "fail":
            return Result(1, "", "ASC GET request failed: HTTP 503")
        return m.testflight(argv)
    m.on_testflight(status)
    assert m.run().exit_code == 0
    assert m.rt.providers.clock.slept == [15, 30, 15, 15]  # without the reset the last wait would be 60


def test_what_to_test_is_retried_ten_minutes_at_most(tmp_path):
    """D10: testers have the build; What to Test is retried within NOTES_WAIT_SECONDS, then NOT-CLEAN."""
    m = Mini(tmp_path)
    calls = flaky(m, "notes", ["ASC PATCH request failed: HTTP 429"] * 50)
    out = m.run()
    assert out.exit_code == 1 and "What to Test not set after 5 tries" in out.stdout and not m.notes
    assert m.rt.providers.clock.slept == [60, 120, 240, 180] and sum(m.rt.providers.clock.slept) == ios.NOTES_WAIT_SECONDS == 600
    assert len(calls) == 5


def test_the_wait_for_the_publish_backs_off_and_honours_retry_after_when_app_store_connect_does_not_answer(tmp_path):
    """F1 of the sm 235 review: a read before the publish that App Store Connect does not answer is followed by the
    same back-off as in the confirmation (Retry-After included), not by the next 15-second poll; a good read resets it."""
    m = Mini(tmp_path)
    answers = ["ASC GET request failed: HTTP 429; retry after 200 s", "ASC GET request failed: HTTP 503", "", "ASC GET request failed: HTTP 503"]

    def status(argv):
        if flight_verb(argv) == "status" and answers and (error := answers.pop(0)):
            return Result(1, "", error)
        return m.testflight(argv)
    m.on_testflight(status)
    waits = []

    def gate(seconds):
        waits.append(seconds)
        return "" if len(waits) == 6 else None
    done = at_tag(m, gate)
    assert done.clean, done.lines
    # Retry-After 200; the second failure doubles the 5xx back-off; a good read resets it (15, not 60, after the next failure).
    assert waits == [15, 200, 30, 15, 15, 15]
    errors = [p.get("error", "") for p in m.receipt()["polls"] if p.get("wait")]
    assert errors[0].endswith("HTTP 429; retry after 200 s") and errors[1].endswith("HTTP 503") and errors[2] == ""


def test_the_receipt_is_written_by_one_writer_at_a_time(tmp_path):
    """F2: the step and its heartbeat thread write the same receipt through one `.partial` file; WRITING serializes them."""
    import threading

    done = threading.Event()
    result = ios.IosResult(version="0.9.99rc2")
    with ios.WRITING:
        writer = threading.Thread(target=lambda: (ios.write_receipt(tmp_path, result, 1.0, running=True), done.set()))
        writer.start()
        assert not done.wait(0.2)  # held while another writer is inside
    assert done.wait(10)
    writer.join()
    assert ios.read_receipt(tmp_path, "0.9.99rc2")["running"] is True


def test_the_heartbeat_keeps_beating_after_any_failed_write(monkeypatch):
    """F2: a beat that fails for any reason (not only OSError) is tried again; the thread never dies silently."""
    import threading

    monkeypatch.setattr(ios, "HEARTBEAT_SECONDS", 0.01)
    calls, again = [], threading.Event()

    def write(w, result, started):
        calls.append(started)
        if len(calls) == 1:
            raise RuntimeError("anything")
        again.set()
    monkeypatch.setattr(ios, "write_running", write)
    with ios.Heartbeat(object(), ios.IosResult(version="0.9.99rc2"), 1.0):
        assert again.wait(10)
    assert len(calls) >= 2


@pytest.mark.parametrize(("exit_code", "cause"), [(3, "SystemExit: 3"), ("private error detail", "SystemExit")])
def test_fatal_testflight_error_keeps_the_attempt_and_reports_a_safe_cause(tmp_path, monkeypatch, exit_code, cause):
    from steuermaschine.native import NativeRuntime, using

    m = Mini(tmp_path)
    stage = release_ios.Stage()

    def die(*args):
        raise SystemExit(exit_code)

    monkeypatch.setattr(ios, "set_notes", die)
    with using(NativeRuntime(m.rt.providers, m.rt.settings, m.rt.project)):
        stage.at_published(m.version)
        lines = stage.lines()
    receipt = m.receipt()
    assert receipt["clean"] is False and receipt["running"] is False
    assert receipt["uploaded"] and receipt["revision"] == SHA and receipt["build"] == "32"
    assert receipt["polls"] and receipt["ended"] >= receipt["started"]
    assert receipt["reason"] == f"the TestFlight step died ({cause})"
    assert receipt["reason"] in lines[-1] and receipt["reason"] in rules.ios_alarm(receipt, m.rt.providers.clock.now())["text"]
    assert "private error detail" not in str(lines) + str(receipt)


def test_a_direct_ios_interruption_propagates_after_the_failure_is_recorded(tmp_path, monkeypatch):
    m = Mini(tmp_path)

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(ios, "commit_of", interrupted)
    with pytest.raises(KeyboardInterrupt):
        at_tag(m, lambda _: "")
    assert m.receipt()["reason"] == "the TestFlight step died (KeyboardInterrupt)"
    assert not m.uploads


def test_unexpected_error_after_upload_keeps_one_final_receipt_without_private_details(tmp_path, monkeypatch):
    from steuermaschine.native import NativeRuntime, using

    m = Mini(tmp_path)
    written = []
    write = ios.write_receipt

    def track(*args, **kwargs):
        if not kwargs.get("running"):
            written.append(kwargs.get("ended"))
        write(*args, **kwargs)

    def broken(*args):
        raise RuntimeError("private error detail")

    monkeypatch.setattr(ios, "write_receipt", track)
    monkeypatch.setattr(ios, "set_notes", broken)
    stage = release_ios.Stage()
    with using(NativeRuntime(m.rt.providers, m.rt.settings, m.rt.project)):
        stage.at_published(m.version)
        lines = stage.lines()
    receipt = m.receipt()
    assert written == [receipt["ended"]]
    assert not receipt["clean"] and not receipt["running"]
    assert receipt["build"] == "32" and receipt["uploaded"] and receipt["polls"] and receipt["revision"] == SHA
    assert receipt["reason"] == "the TestFlight step died (RuntimeError)" and receipt["reason"] in lines[-1]
    assert "private error detail" not in str(lines) + str(receipt)


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_stage_error_outside_publish_never_replaces_a_completed_attempt(tmp_path, monkeypatch, when):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.go import world

    m = Mini(tmp_path)
    run = release_ios.run
    if when == "before":
        assert m.run().exit_code == 0

    def broken(*args, **kwargs):
        if when == "after":
            run(*args, **kwargs)
        raise RuntimeError("private error detail")

    monkeypatch.setattr(release_ios, "run", broken)
    with using(NativeRuntime(m.rt.providers, m.rt.settings, m.rt.project)):
        lines = release_ios.stage(world(), m.version)
    assert "NOT-CLEAN" in lines[-1] and "private error detail" not in str(lines)
    assert m.receipt()["clean"] and m.receipt()["build"] == "32" and m.receipt()["uploaded"]


def previous_release(m, fault=""):
    tag = "v0.9.99rc1"
    publication = {"tagName": tag, "isDraft": fault == "draft", "publishedAt": None if fault == "pending" else "2026-01-01T12:00:00Z"}
    if fault == "bad-time":
        publication["publishedAt"] = "not a time"
    m.commands.on(["gh", "release", "view", tag], Result(1 if fault == "offline" else 0, json.dumps(publication)))
    revision = "f" * 40 if fault == "moved" else SHA
    ref = f"refs/tags/{tag}"
    checkout = m.state / "ios" / "work" / "v0.9.99" / "src"
    m.commands.on(["git", "-C", str(checkout), "ls-remote", "origin", ref, ref + "^{}"], Result(0, f"{revision}\t{ref}\n"))


@pytest.mark.parametrize("fault", ["draft", "pending", "moved", "missing", "malformed", "bad-time", "offline"])
def test_unconfirmed_candidate_advice_requires_publication_at_its_submitted_commit(tmp_path, fault):
    m = rc_then_final(tmp_path, "0.9.99rc1")
    path = ios.submission_path(m.state, m.version)
    known = json.loads(path.read_text())
    known.pop("asc_id")
    if fault == "missing":
        known.pop("revision")
    if fault == "malformed":
        known["revision"] = "bad"
    path.write_text(json.dumps(known))
    previous_release(m, fault)
    m.version = m.marketing = m.pyproject = "0.9.99"
    assert m.run().exit_code == 1
    reason = m.receipt()["reason"]
    assert "no verified source receipt" in reason and "rerun sm release ios" not in reason and "supersede" not in reason
    assert len(m.uploads) == 1 and len(m.notes) == 1


# ----------------------------------------------------------------------------- an uncertain upload is settled (go90e F2)
def uncertain_upload(tmp_path, version="0.9.53", hours=3):
    """The upload command failed after the archive was handed over: nobody knows whether Apple has build 32."""
    m = Mini(tmp_path, version=version)
    m.fail["upload"] = Result(1, "", "timeout")
    assert m.run().exit_code == 1
    m.fail.clear()
    ledger = m.state / f"ios/submissions/v{version}.json"
    then = m.rt.providers.clock.now() - hours * 3600
    os.utime(ledger, (then, then))
    m.commands.on(["pgrep", "-f"], Result(1))  # no process uses the archive any more
    return m, ledger


def reconcile(m, *flags, version=None):
    return invoke(m.rt, ["release", "ios-reconcile", version or m.version, *flags])


def test_a_received_upload_is_reconciled_by_its_exact_id_and_then_confirmed(tmp_path):
    m, ledger = uncertain_upload(tmp_path)
    m.asc.insert(0, row(m.version, 32))
    blocked = m.run()
    assert blocked.exit_code == 1 and "uncertain upload" in blocked.stdout and "sm release ios-reconcile 0.9.53" in blocked.stdout
    before = ledger.read_text()
    looked = reconcile(m)
    assert looked.exit_code == 1 and looked.stdout.splitlines()[-1] == "NEXT     sm release ios-reconcile 0.9.53 --build-id x32"
    for flags in (["--build-id", "x31"], ["--not-received"], ["--build-id", "x32", "--not-received"]):
        assert reconcile(m, *flags).exit_code in (1, 2) and ledger.read_text() == before
    done = reconcile(m, "--build-id", "x32")
    assert done.exit_code == 0, done
    assert json.loads(ledger.read_text())["status"] == "submitted" and json.loads(ledger.read_text())["asc_id"] == "x32"
    assert m.run().exit_code == 0 and m.receipt()["build"] == "32" and len(m.archived) == 1 and not m.uploads  # confirmed, never uploaded again
    assert "nothing to reconcile" in reconcile(m, "--build-id", "x32").stderr


def test_an_upload_apple_never_got_frees_the_next_version_and_keeps_its_number_used(tmp_path):
    m, ledger = uncertain_upload(tmp_path, "0.9.99rc1")
    m.version, m.pyproject = "0.9.99rc2", "0.9.99rc2"
    assert m.run().exit_code == 1 and "sm release ios-reconcile 0.9.99rc1" in m.receipt()["reason"]
    looked = reconcile(m, version="0.9.99rc1")
    assert looked.exit_code == 1 and looked.stdout.splitlines()[-1] == "NEXT     sm release ios-reconcile 0.9.99rc1 --not-received"
    done = reconcile(m, "--not-received", version="0.9.99rc1")
    assert done.exit_code == 0 and not ledger.exists(), done
    kept = json.loads((ledger.parent / "history/v0.9.99rc1-build32.json").read_text())
    assert kept["status"] == "not-received" and kept["build"] == "32"
    assert m.run().exit_code == 0 and m.receipt()["build"] == "33"  # never 32 again: Apple may still show it


def test_an_upload_whose_process_still_runs_is_never_declared_lost(tmp_path):
    """The upload command is stopped after 30 min, its child goes on: silence counts from then, and never while it runs."""
    m, ledger = uncertain_upload(tmp_path, hours=2.25)
    assert "Apple may still list it: again after 150 min" in reconcile(m, "--not-received").stderr
    m, ledger = uncertain_upload(tmp_path / "later")
    asked = ["pgrep", "-f", r"Heinzel-0\.9\.53-32\.xcarchive"]
    for answer, why in ((Result(0, "4242\n"), "still uses the archive"), (Result(127, "", "no pgrep"), "cannot tell whether")):
        m.commands.on(asked, answer)
        assert why in reconcile(m, "--not-received").stderr and ledger.exists()
    m.commands.on(asked, Result(1))
    assert reconcile(m, "--not-received").exit_code == 0


def test_a_build_apple_lists_after_not_received_is_settled_by_its_id(tmp_path):
    m, ledger = uncertain_upload(tmp_path, "0.9.99rc1")
    assert reconcile(m, "--not-received").exit_code == 0
    m.asc.insert(0, row("0.9.99", 32))
    m.version = m.pyproject = "0.9.99rc2"
    assert m.run().exit_code == 1 and m.receipt()["reason"].endswith("reconcile it: sm release ios-reconcile 0.9.99rc1")
    looked = reconcile(m, version="0.9.99rc1")
    assert looked.stdout.splitlines()[-1] == "NEXT     sm release ios-reconcile 0.9.99rc1 --build-id x32"
    assert reconcile(m, "--build-id", "x31", version="0.9.99rc1").exit_code == 1 and not ledger.exists()
    assert reconcile(m, "--build-id", "x32", version="0.9.99rc1").exit_code == 0
    assert json.loads(ledger.read_text())["asc_id"] == "x32" and not list((ledger.parent / "history").glob("*"))
    assert m.run().exit_code == 0 and m.receipt()["build"] == "33"  # the next candidate is free


def test_a_late_build_beside_a_newer_upload_of_its_version_blocks_no_later_one(tmp_path):
    m, ledger = uncertain_upload(tmp_path, "0.9.99rc1")
    assert reconcile(m, "--not-received").exit_code == 0 and m.run().exit_code == 0 and m.receipt()["build"] == "33"
    m.asc.insert(0, row("0.9.99", 32))
    late = reconcile(m, "--build-id", "x32")
    assert late.exit_code == 0 and "blocks no later version" in late.stdout
    assert json.loads(ledger.read_text())["build"] == "33"
    m.version = m.pyproject = "0.9.99rc2"
    assert m.run().exit_code == 0 and m.receipt()["build"] == "34"


def test_a_fresh_silence_and_a_foreign_build_number_settle_nothing(tmp_path):
    m, ledger = uncertain_upload(tmp_path, hours=1)
    early = reconcile(m, "--not-received")
    assert early.exit_code == 1 and "Apple may still list it" in early.stderr and ledger.exists()
    m.asc.insert(0, row("0.9.52", 32))
    foreign = reconcile(m, "--build-id", "x32")
    assert foreign.exit_code == 1 and "does not list build 32 of 0.9.53 as exactly x32" in foreign.stderr
    assert "a person decides" in reconcile(m).stdout
    m.asc[0] = row(m.version, 32)
    (ledger.parent / "v0.9.52.json").write_text(json.dumps(json.loads(ledger.read_text()) | {"version": "0.9.52"}))
    assert "also in the ledger of v0.9.52" in reconcile(m, "--build-id", "x32").stderr
    assert json.loads(ledger.read_text())["status"] == "submitting"


@pytest.mark.parametrize(("content", "why"), [
    (None, "nothing to reconcile"), ("{bad", "is unreadable"), ("[]", "is malformed"), ({"version": "0.9.52"}, "is malformed"),
    ({"artifacts": {}}, "names no verified archive"), ({"app": "other"}, "a different app")])
def test_reconcile_refuses_a_ledger_it_cannot_trust(tmp_path, content, why):
    m, ledger = uncertain_upload(tmp_path)
    if content is None:
        ledger.unlink()
    else:
        ledger.write_text(content if isinstance(content, str) else json.dumps(json.loads(ledger.read_text()) | content))
    refused = reconcile(m, "--not-received")
    assert refused.exit_code == 1 and why in refused.stderr


def test_reconcile_waits_for_a_running_step_and_needs_the_tag_and_a_readable_inventory(tmp_path):
    m, ledger = uncertain_upload(tmp_path)
    held = ios.attempt_lock(m.state / "ios/work")
    assert reconcile(m, "--not-received").exit_code == 75
    held.close()
    m.fail["show"] = Result(128, "", "no such tag")
    assert "is not readable at tag" in reconcile(m, "--not-received").stderr
    m.fail.clear()
    m.commands.on([*ASC_CALL, "inventory"], lambda argv: Result(0, "{}"))
    assert "malformed ASC inventory" in reconcile(m, "--not-received").stderr and ledger.exists()
    assert reconcile(m, "--not-received", version="latest").exit_code == 2
