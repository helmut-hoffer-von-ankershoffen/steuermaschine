"""`sm release X.Y.ZrcN` on the existing release path (bead 9z155): the driver's guard, the Mini never follows an rc,
the snapshot needs pre-releases for an rc, the exact queue and the flow record take it; finals unchanged."""

import contextlib
import hashlib
import json
from types import SimpleNamespace

import pytest
from coord_kit import app_runtime

from steuermaschine.engine import Refuse, Wait
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native import mini, release, release_drive, release_read
from steuermaschine_heinzel.native.queue_lib import release_flow
from steuermaschine_heinzel.native.release_lib import exact_queue, versions
from steuermaschine_heinzel.native.release_lib import snapshot as snap
from steuermaschine_heinzel.native.release_read import ReleaseStatus

FINAL = [{"tagName": "v0.9.98"}, {"tagName": "v0.9.97"}, {"tagName": "nightly"}]
WITH_RC = [{"tagName": "v0.9.99rc2"}, {"tagName": "v0.9.99rc1"}, {"tagName": "v0.10.0rc1"}, *FINAL]
MALFORMED = ("0.9.99rc0", "0.9.99RC1", "0.9.99rc01", "0.9rc1", "1.0rc", "0.9.99.dev1", "0.9.99-rc1", "0.9.99rc", "v0.9.99rc1", "0.9.99 rc1")


def refused(version, rows, in_flight=""):
    with pytest.raises(Refuse) as caught:
        release_drive.guard(version, rows, in_flight)
    assert caught.value.code == 2
    return caught.value


# ----------------------------------------------------------------------------- the driver's guard
def test_the_first_rc_of_the_next_patch_or_minor_is_rc1():
    for version in ("0.9.99rc1", "0.10.0rc1"):
        release_drive.guard(version, FINAL, "")


def test_the_next_rc_is_one_above_the_highest_rc_tag_of_that_version():
    release_drive.guard("0.9.99rc3", WITH_RC, "")
    release_drive.guard("0.10.0rc2", WITH_RC, "")
    assert release_drive.next_rc("0.9.99", WITH_RC) == 3 and release_drive.next_rc("0.9.100", WITH_RC) == 1
    for version, want in (("0.9.99rc1", "0.9.99rc3"), ("0.9.99rc2", "0.9.99rc3"), ("0.9.99rc4", "0.9.99rc3"), ("0.10.0rc3", "0.10.0rc2")):
        assert f"sm release {want}" in refused(version, WITH_RC).next_cmd


def test_an_rc_of_anything_but_the_next_patch_or_minor_after_the_latest_final_is_refused():
    for version in ("0.9.98rc1", "0.9.97rc1", "0.9.100rc1", "0.11.0rc1", "1.0.0rc1"):
        assert "no release candidate of the next patch or minor after the latest final release 0.9.98" in refused(version, WITH_RC).message
    assert "(none known)" in refused("0.0.1rc1", []).message


def test_the_rc_in_flight_resumes():
    release_drive.guard("0.9.99rc2", WITH_RC, "0.9.99rc2")


@pytest.mark.parametrize("version", MALFORMED)
def test_a_mistyped_rc_is_refused_with_exit_2(version):
    assert "is no version" in refused(version, WITH_RC).message
    assert "is no version" in refused(version, None).message  # before GitHub is even needed


@pytest.mark.parametrize("version", ["0.9.97", "0.9.98", "0.9.99", "0.10.0", "0.9.100", "1.0.0", "0.9.5x", "patch"])
def test_a_final_gets_the_same_answer_with_rc_tags_beside_it(version):
    """Finals byte-for-byte: rc tags in the release list change neither what is allowed nor the refusal."""
    def answer(rows):
        try:
            release_drive.guard(version, rows, "")
        except Refuse as refusal:
            return refusal.code, refusal.message, refusal.next_cmd
        return "ok"

    assert answer(FINAL) == answer(WITH_RC)
    assert release_drive.released(WITH_RC) == "0.9.98"


def test_a_mistyped_rc_runs_nothing(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ran.append(kw))
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    c = FakeCommands()
    c.on(["gh", "release", "list"], Result(0, json.dumps(WITH_RC)))
    c.on(["gh", "api"], Result(0, "[]"))
    rt = app_runtime(tmp_path, c)
    for version in ("0.9.99rc0", "0.9.99RC3", "0.9.99rc03", "0.9.99rc1"):
        out = invoke(rt, ["release", version])
        assert out.exit_code == 2 and not ran, out.stderr


@pytest.mark.parametrize("count", [10, 101])
def test_release_driver_looks_past_candidates_for_the_final(monkeypatch, count):
    history = [{"tagName": f"v0.9.99rc{n}"} for n in range(count, 0, -1)] + FINAL

    def read(argv):
        if argv[0] == "api":
            return []  # no rc tag without its GitHub release here
        return history[:int(argv[argv.index("-L") + 1])]

    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: "ran")
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=read))
    assert release_drive.release_drive(version=f"0.9.99rc{count + 1}", absorb=False) == "ran"
    with pytest.raises(Refuse, match="not the next release candidate"):
        release_drive.release_drive(version=f"0.9.99rc{count + 2}", absorb=False)


def test_the_rc_runs_the_driver(monkeypatch):
    seen = []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: seen.append(kw) or "ran")
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=lambda argv: [] if argv[0] == "api" else WITH_RC))
    assert release_drive.release_drive(version="0.9.99rc3", absorb=False) == "ran" and seen[0]["version"] == "0.9.99rc3"


def tag_reader(refs, seen=None):
    """gh_json: the release list WITH_RC; the matching-refs API answers `refs` (a list, or an exception to raise)."""
    def read(argv):
        if argv[0] != "api":
            return WITH_RC
        if seen is not None:
            seen.append(argv)
        if isinstance(refs, Exception):
            raise refs
        return refs
    return read


def test_the_next_rc_may_start_once_the_previous_rc_is_tagged(monkeypatch):
    """Bead bq0vx: rc3 is tagged, its GitHub release does not exist yet (publish and tail still run); rc4 is the next."""
    seen, ran = [], []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ran.append(kw["version"]) or "ran")
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    refs = [{"ref": "refs/tags/v0.9.99rc1"}, {"ref": "refs/tags/v0.9.99rc2"}, {"ref": "refs/tags/v0.9.99rc3"}]
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=tag_reader(refs, seen)))
    assert release_drive.release_drive(version="0.9.99rc4", absorb=False) == "ran" and ran == ["0.9.99rc4"]
    assert seen == [["api", "repos/o/r/git/matching-refs/tags/v0.9.99rc"]]
    with pytest.raises(Refuse, match=r"that is 0\.9\.99rc4") as caught:  # too high: no rc5 tag exists, no resume hint
        release_drive.release_drive(version="0.9.99rc5", absorb=False)
    assert "resume" not in caught.value.message and caught.value.next_cmd == "sm release 0.9.99rc4"
    assert ran == ["0.9.99rc4"]


def run_rc(monkeypatch, version, refs, releases=WITH_RC):
    ran = []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ran.append(kw["version"]) or "ran")
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    reader = lambda argv: refs if argv[0] == "api" else releases  # noqa: E731
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=reader))
    with contextlib.suppress(Refuse):
        release_drive.release_drive(version=version, absorb=False)
    return ran


TAGS3 = [{"ref": f"refs/tags/v0.9.99rc{n}"} for n in (1, 2, 3)]


def test_rerunning_a_tagged_unpublished_rc_resumes_it_through_the_driver(monkeypatch):
    """F1: rc3 is tagged, no GitHub release yet; the same command (advised after exit 75) resumes it, once."""
    assert run_rc(monkeypatch, "0.9.99rc3", TAGS3) == ["0.9.99rc3"]
    assert run_rc(monkeypatch, "0.9.99rc4", TAGS3) == ["0.9.99rc4"]  # the next one still starts


def test_an_older_or_published_rc_is_refused_with_the_next_number(monkeypatch):
    assert run_rc(monkeypatch, "0.9.99rc2", TAGS3) == []  # tagged AND published
    with pytest.raises(Refuse, match="already tagged and published") as caught:
        release_drive.guard("0.9.99rc2", WITH_RC, "", lambda base: [{"tagName": f"v{base}rc{n}"} for n in (1, 2, 3)])
    assert caught.value.next_cmd == "sm release 0.9.99rc4" and "resume" not in caught.value.message


def test_the_first_rc_counts_its_tag(monkeypatch):
    """F2: rc1 tagged without a release: rc1 resumes, rc2 is next, rc3 is refused."""
    refs = [{"ref": "refs/tags/v0.9.99rc1"}]
    assert run_rc(monkeypatch, "0.9.99rc1", refs, FINAL) == ["0.9.99rc1"]
    assert run_rc(monkeypatch, "0.9.99rc2", refs, FINAL) == ["0.9.99rc2"]
    assert run_rc(monkeypatch, "0.9.99rc3", refs, FINAL) == []
    tags = lambda base: [{"tagName": "v0.9.99rc1"}]  # noqa: E731
    with pytest.raises(Refuse, match=r"that is 0\.9\.99rc2"):
        release_drive.guard("0.9.99rc3", FINAL, "", tags)


def test_a_tag_lower_than_the_highest_release_and_malformed_tags(monkeypatch):
    refs = [{"ref": "refs/tags/v0.9.99rc1"}, {"ref": "refs/tags/v0.9.99rc03"}, {"ref": "refs/tags/v0.9.99rc3-old"}]
    releases = [{"tagName": f"v0.9.99rc{n}"} for n in (3, 2, 1)] + FINAL
    assert run_rc(monkeypatch, "0.9.99rc4", refs, releases) == ["0.9.99rc4"]


def test_the_hint_for_a_wrong_base_counts_the_tags():
    with pytest.raises(Refuse) as caught:
        release_drive.guard("0.9.100rc1", FINAL, "", lambda base: [{"tagName": "v0.9.99rc1"}])
    assert caught.value.next_cmd == "sm release 0.9.99rc2"


@pytest.mark.parametrize("refs", [RuntimeError("gh: HTTP 502"), {"message": "Not Found"}, ["refs/tags/v0.9.99rc3"], [{"message": "x"}], [{"ref": None}], [{"ref": "heads/main"}]])
def test_unreadable_rc_tags_wait_and_run_nothing(monkeypatch, refs):
    ran = []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ran.append(kw))
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=tag_reader(refs)))
    with pytest.raises(Wait, match="rc tags of GitHub could not be read"):
        release_drive.release_drive(version="0.9.99rc3", absorb=False)
    assert not ran


@pytest.mark.parametrize("version", ["0.9.99", "0.10.0", "0.9.97", "patch"])
def test_a_final_never_reads_the_rc_tags(monkeypatch, version):
    """Finals byte-for-byte: no tag read and the same release list call as before."""
    seen, ran = [], []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ran.append(kw["version"]) or "ran")
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    reader = tag_reader(AssertionError("a final must not read rc tags"), seen)
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=reader))
    with contextlib.suppress(Refuse):
        release_drive.release_drive(version=version, absorb=False)
    assert seen == []


# ----------------------------------------------------------------------------- the Mini never follows an rc
def test_resume_live_of_an_rc_is_refused_before_the_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "runner", lambda: (_ for _ in ()).throw(AssertionError("the runner must not start")))
    rt = app_runtime(tmp_path, FakeCommands())
    out = invoke(rt, ["release", "resume", "0.9.99rc1", "--live"])
    assert out.exit_code == 2 and "release candidate" in out.stderr and "never made live on the Mini" in out.stderr


def test_mini_update_never_takes_an_rc_and_runs_nothing():
    w = SimpleNamespace(settings=None, commands=None)  # any use of the world would fail
    proof = mini.update(w, "0.9.99rc1")  # type: ignore[arg-type]
    assert not proof.live and proof.exit_code == 1 and "release candidate" in proof.reason and proof.target == "0.9.99rc1"
    assert mini.CHANNEL == "stable" and not mini.follows("0.9.99rc1") and mini.follows("0.9.99")


def test_mini_commands_still_take_only_a_final_minimum(tmp_path):
    rt = app_runtime(tmp_path, FakeCommands())
    for command in ("verify", "update"):
        out = invoke(rt, ["mini", command, "--minimum", "0.9.99rc1"])
        assert out.exit_code == 2 and "--minimum requires an exact X.Y.Z" in out.stderr


# ----------------------------------------------------------------------------- snapshot: an rc is a pre-release
def asset(name, digest):
    return {"name": name, "digest": f"sha256:{digest}"}


def core(version, prerelease, held_assets=True):
    assets = [asset(f"heinzel-{version}-py3-none-any.whl", "a" * 64)]
    assets += [asset("artifact-manifest.json", "e" * 64)] if held_assets else []
    return {"tag_name": f"v{version}", "draft": False, "prerelease": prerelease, "assets": assets}


def test_an_rc_core_release_must_be_a_pre_release():
    assert snap.core_wheel_digest(core("0.9.99rc1", True, held_assets=False), "0.9.99rc1") == "a" * 64
    for prerelease in (False, None):
        with pytest.raises(snap.InvalidSnapshot, match="release candidate is not published as a pre-release"):
            snap.core_wheel_digest(core("0.9.99rc1", prerelease), "0.9.99rc1")


def test_a_final_core_release_keeps_its_rules():
    assert snap.core_wheel_digest(core("0.9.99", False, held_assets=False), "0.9.99") == "a" * 64
    assert snap.core_wheel_digest(core("0.9.99", True), "0.9.99") == "a" * 64  # held (core ADR 0114)
    with pytest.raises(snap.InvalidSnapshot, match=r"exactly one artifact-manifest\.json"):
        snap.core_wheel_digest(core("0.9.99", True, held_assets=False), "0.9.99")
    for bad in ("0.9.99rc0", "0.9.99RC1"):
        with pytest.raises(snap.InvalidSnapshot, match="differs from the requested version"):
            snap.core_wheel_digest(core(bad, True), bad)


def profile(version, prerelease):
    wheel = f"heinzel-{version}-py3-none-any.whl"
    data = {"format": 2, "core_version": version, "artifacts": [{"name": "heinzel", "version": version, "filename": wheel, "sha256": "a" * 64,
            "url": f"https://github.com/{snap.hzlib.PLUGINS}/releases/download/app-v{version}/{wheel}"}]}
    raw = json.dumps(data).encode()
    app = {"draft": False, "prerelease": prerelease, "assets": [asset("standard.json", hashlib.sha256(raw).hexdigest()), asset(wheel, "a" * 64)]}
    return raw, app


def test_an_rc_app_must_be_a_pre_release_and_a_final_app_final():
    raw, app = profile("0.9.99rc1", True)
    assert snap.validate_profile(raw, "0.9.99rc1", "a" * 64, app) == hashlib.sha256(raw).hexdigest()
    raw, app = profile("0.9.99rc1", False)
    with pytest.raises(snap.InvalidSnapshot, match="release candidate is not published as a pre-release"):
        snap.validate_profile(raw, "0.9.99rc1", "a" * 64, app)
    raw, app = profile("0.9.99", False)
    assert snap.validate_profile(raw, "0.9.99", "a" * 64, app) == hashlib.sha256(raw).hexdigest()
    raw, app = profile("0.9.99", True)
    with pytest.raises(snap.InvalidSnapshot, match="release is not published and final"):
        snap.validate_profile(raw, "0.9.99", "a" * 64, app)


# ----------------------------------------------------------------------------- exact queue, flow record, versions
def candidate(version):
    return exact_queue.Candidate(version, "0" * 32, 5, "a" * 40, "b" * 40, "c" * 40, 9)


def test_the_exact_queue_takes_an_rc_and_refuses_a_mistyped_one():
    assert candidate("0.9.99rc1").subject == "chore(release): v0.9.99rc1"
    for bad in ("0.9.99rc0", "0.9.99RC1", "0.9.99rc01", "0.9.099", "0.9.99.dev1"):
        with pytest.raises(exact_queue.ExactReleaseError):
            candidate(bad)


def test_a_final_candidate_digest_is_unchanged():
    assert candidate("0.9.99").digest == candidate("0.9.99").digest and candidate("0.9.99").digest != candidate("0.9.99rc1").digest


def test_the_flow_record_takes_an_rc_and_refuses_a_mistyped_one():
    assert release_flow.sidecar("0.9.99rc1").name == "v0.9.99rc1.json" and release_flow.sidecar("0.9.99").name == "v0.9.99.json"
    for bad in ("0.9.99rc0", "0.9.99RC1", "0.9.99rc"):
        with pytest.raises(release_flow.FlowError):
            release_flow.sidecar(bad)


def test_versions_order_and_base():
    assert versions.key("0.9.99rc1") < versions.key("0.9.99") and versions.base("0.9.99rc1") == "0.9.99" and versions.base("0.9.99") == "0.9.99"
    assert versions.is_rc("0.10.0rc12") and not versions.is_rc("0.9.99") and not versions.is_rc("0.9.99rc0") and not versions.is_rc(None)
    with pytest.raises(ValueError):
        versions.key("not a version")


def test_the_drivers_rc_receipt_is_no_evidence_for_the_mini_and_breaks_nothing():
    assert mini.core_receipt({"version": "0.9.99rc1", "freeze_token": "0" * 32}) == {}
    assert mini.core_receipt({"version": "0.9.98", "accepted": True}) == {"version": "0.9.98", "accepted": True}
    for bad in ("0.9.99rc0", "0.9.99RC1", "x"):
        with pytest.raises(mini.Unverified, match="no exact version"):
            mini.core_receipt({"version": bad})


# ----------------------------------------------------------------------------- iOS: a candidate gets its TestFlight build too
def test_an_accepted_rc_drive_starts_its_ios_stage(monkeypatch):
    stages = []
    done = release.ReleaseRun(action="resume", version="0.9.99rc3", exit=0, finished=True, accepted=True)
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: done)
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=lambda argv: [] if argv[0] == "api" else WITH_RC))
    monkeypatch.setattr(release_drive.release_ios, "stage", lambda w, v: stages.append(v) or ["IOS-OK"])
    assert release_drive.release_drive(version="0.9.99rc3", absorb=False).ios == ["IOS-OK"] and stages == ["0.9.99rc3"]


def test_the_driver_records_one_request_before_reading_the_release_list(tmp_path, monkeypatch):
    from steuermaschine.subjects import Journals

    moments = iter([100.0, 500.0])
    journals = Journals(tmp_path)
    w = SimpleNamespace(repo="o/r", gh_json=lambda argv: [] if argv[0] == "api" else WITH_RC, now=lambda: next(moments), journals=journals)
    monkeypatch.setattr(release_drive, "world", lambda: w)
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: "ran")
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    for _ in range(2):
        assert release_drive.release_drive(version="0.9.99rc3", absorb=False) == "ran"
    assert journals.events("version", "0.9.99rc3") == [{"at": 100.0, "data": {"version": "0.9.99rc3"}, "event": "requested"}]
