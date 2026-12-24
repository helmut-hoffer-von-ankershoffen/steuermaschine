"""`sm release build` and the RC view (`sm status --metrics`, bare `sm status`, `sm why X.Y.ZrcN`). GitHub is `FakeGh`;
nothing is dispatched unless Core's side and every owner setting read ready, and no setting is ever written."""

import base64
import json
from pathlib import Path

import pytest
from test_native_release_ci import make
from test_native_status_metrics import NOW, iso
from test_native_status_metrics import run as run_metrics
from test_native_status_metrics import world as metrics_world

from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import rc_follow, why_subject
from steuermaschine_heinzel.native import status as status_area
from steuermaschine_heinzel.native.flow_lib import record
from steuermaschine_heinzel.native.release_lib import rc
from steuermaschine_heinzel.native.status_lib import metrics

REPO = "helmut-hoffer-von-ankershoffen/heinzel"
SHA = "a" * 40
WORKFLOW = """name: Candidate
on:
  workflow_dispatch:
    inputs:
      commit:
        description: the requested commit
        required: false
jobs: {}
"""


def content(text):
    return {"content": base64.b64encode(text.encode()).decode()}


def not_ready(gh):
    gh.on(f"repos/{REPO}/commits/main", {"sha": SHA})
    gh.on(f"repos/{REPO}/compare/{SHA}...main", {"status": "identical"})
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.96\nrefs/tags/v0.9.97\n")
    gh.on(f"repos/{REPO}/contents/", 404)
    gh.on("actions/variables/", 404)
    gh.on("environments/release/secrets", {"total_count": 0, "secrets": []})
    gh.on(f"repos/{REPO}/rulesets", [])
    gh.on("deployment-branch-policies", {"branch_policies": [{"name": "main", "type": "branch"}]})


def ready(gh, workflow=WORKFLOW):
    not_ready(gh)
    gh.on(f"repos/{REPO}/contents/.github/workflows/candidate.yml", content(workflow))
    gh.on(f"repos/{REPO}/contents/scripts/release_cut.py", content("# cut"))
    gh.on("actions/variables/RELEASE_CHANNELS", {"name": "RELEASE_CHANNELS", "value": "rc"})
    gh.on("environments/release/secrets", {"secrets": [{"name": "RELEASE_DEPLOY_KEY"}]})
    gh.on(f"repos/{REPO}/rulesets", [{"id": 1, "enforcement": "active"}, {"id": 2, "enforcement": "active"}, {"id": 3, "enforcement": "active"}, {"id": 4, "enforcement": "disabled"}])
    for number, (_, pattern, rules) in enumerate(rc.RULESETS, 1):
        gh.on(f"repos/{REPO}/rulesets/{number}", {"conditions": {"ref_name": {"include": [pattern]}}, "rules": [{"type": r} for r in rules]})
    gh.on("deployment-branch-policies", {"branch_policies": [{"name": "main", "type": "branch"}, {"name": "v*rc*", "type": "tag"}]})
    gh.on("workflow run candidate.yml", "")


@pytest.fixture
def gh():
    return FakeGh()


@pytest.fixture
def rt(tmp_path, monkeypatch, gh):
    monkeypatch.setattr(rc_follow, "start", lambda: None)  # never a real process
    return make(tmp_path, monkeypatch, gh)


def plan(rt, *args):
    out = invoke(rt, ["--format", "json", "release", "build", *args])
    return out, (rc.RcPlan.model_validate(json.loads(out.stdout)) if out.exit_code in (0, 75) else None)


# ----------------------------------------------------------------------------- names
def test_the_next_rc_counts_from_the_tags():
    assert rc.next_rc([]) == "0.0.1rc1"
    assert rc.next_rc(["v0.9.96", "v0.9.97", "app-v0.9.97", "v0.9.97rc1"]) == "0.9.98rc1"  # an RC of a released version is spent
    assert rc.next_rc(["v0.9.97", "v0.9.98rc1", "v0.9.98rc2"]) == "0.9.98rc3"
    assert rc.next_rc(["v0.9.97", "v0.9.98rc4", "v0.10.0rc1"]) == "0.10.0rc2"
    assert rc.key("0.9.98rc1") < rc.key("0.9.98") < rc.key("0.9.99rc1") and rc.is_rc("v0.9.98rc1") and not rc.is_rc("0.9.98")
    assert not rc.is_rc("app-v0.9.98rc1") and not rc.is_rc("0.9.98rc1.dev1")
    with pytest.raises(ValueError):
        rc.key("0.9.98.dev1")


def test_rc_versions_are_versions_for_sm_why_and_refused_by_the_stable_release(rt, gh):
    assert why_subject.kind("0.9.98rc1") == "version" and why_subject.kind("v0.9.98rc12") == "version" and why_subject.kind("0.9.98") == "version"
    assert why_subject.kind("0.9.98rc") == "bead"
    out = invoke(rt, ["release", "0.9.98rc1"])
    assert out.exit_code == 2 and "sm release build" in out.stdout + out.stderr and gh.calls == []


# ----------------------------------------------------------------------------- sm release build
def test_not_ready_prints_the_plan_names_every_missing_piece_and_dispatches_nothing(rt, gh):
    not_ready(gh)
    out, found = plan(rt)
    assert out.exit_code == 75 and found is not None and not found.dispatched and not found.ready
    assert found.commit == SHA and found.version == "0.9.98rc1" and found.on_main
    missing = {c.name for c in found.checks if c.state == rc.MISSING}
    assert {"Core: .github/workflows/candidate.yml on main", "Core: scripts/release_cut.py on main", "variable RELEASE_CHANNELS",
            "secret RELEASE_DEPLOY_KEY", "ruleset refs/heads/release/v*rc*", "ruleset refs/tags/v*rc*", "ruleset refs/tags/v*", "environment macos-developer-id admits tag v*rc*",
            } == missing
    assert not any("HEINZEL_IOS_TESTFLIGHT" in c.name or "app-store-connect" in c.name for c in found.checks)  # no iOS setting
    assert not any("HEINZEL_IOS_TESTFLIGHT" in line or "app-store-connect" in line for line in gh.lines())
    assert found.lines[-1].startswith("NOT-READY: Core's cut job is not built") and "RELEASE_CHANNELS" in found.lines[-1]
    assert not any("workflow" in line and "run" in line.split() for line in gh.lines()) and gh.writes() == []
    text = invoke(rt, ["release", "build"]).stdout
    assert text.startswith("BUILD PLAN") and "MISSING  variable RELEASE_CHANNELS: unset -> owner setting" in text and "no setting is changed here" in text


def test_unreadable_settings_fail_closed_and_are_named(rt, gh):
    ready(gh)
    gh.on("environments/release/secrets", 403)
    out, found = plan(rt, "--dry-run")
    assert out.exit_code == 75 and not found.ready and next(c for c in found.checks if c.name == "secret RELEASE_DEPLOY_KEY").state == rc.UNKNOWN
    assert "cannot read the setting secret RELEASE_DEPLOY_KEY" in found.lines[-1]
    for needle in ("actions/variables/RELEASE_CHANNELS", "environments/release/secrets",
                   f"repos/{REPO}/rulesets", "deployment-branch-policies"):
        gh.on(needle, 500)
    out, found = plan(rt)
    assert out.exit_code == 75 and not found.dispatched and found.lines[-1].startswith("NOT-READY: cannot read the setting variable RELEASE_CHANNELS")
    assert not [c for c in gh.calls if c[1:3] == ["workflow", "run"]] and rt.providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) is None
    gh.on(f"repos/{REPO}/contents/scripts/release_cut.py", 500)
    out, found = plan(rt, "--dry-run")
    assert out.exit_code == 75 and "cannot read the setting Core: scripts/release_cut.py on main" in found.lines[-1]


def test_ready_dispatches_the_cut_on_main_with_the_commit_and_records_the_request(rt, gh):
    ready(gh)
    gh.on(f"repos/{REPO}/commits/abc", {"sha": SHA})
    out, found = plan(rt, "--dry-run")
    assert out.exit_code == 0 and found.ready and not found.dispatched and found.lines[-1] == "READY: --dry-run, nothing dispatched"
    assert not [c for c in gh.calls if c[1:3] == ["workflow", "run"]]
    out, found = plan(rt, "abc")
    assert out.exit_code == 0 and found.dispatched and found.requested == "abc" and found.lines[-1].startswith("DISPATCHED candidate.yml")
    sent = next(c for c in gh.calls if c[1:3] == ["workflow", "run"])
    assert sent[sent.index("--ref") + 1] == "main" and f"commit={SHA}" in sent
    stored = rt.providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)
    assert stored["requests"][0]["commit"] == SHA and stored["requests"][0]["at"].endswith("Z")
    assert not [line for line in gh.lines() if "variable set" in line or "-X " in line]  # no setting is ever written


def test_main_head_dispatches_without_inputs_and_a_commit_needs_the_input(rt, gh):
    ready(gh, workflow="on:\n  workflow_dispatch:\njobs: {}\n")
    out, found = plan(rt)
    sent = next(c for c in gh.calls if c[1:3] == ["workflow", "run"])
    assert out.exit_code == 0 and found.dispatched and "-f" not in sent
    gh.on(f"repos/{REPO}/commits/abc", {"sha": SHA})
    out, _ = plan(rt, "abc")
    assert out.exit_code == 2 and "takes no input `commit`" in out.stdout + out.stderr


def test_a_commit_off_main_or_unknown_refuses_and_a_failed_dispatch_says_so(rt, gh):
    ready(gh)
    gh.on(f"repos/{REPO}/commits/side", {"sha": "b" * 40})
    gh.on(f"repos/{REPO}/compare/{'b' * 40}...main", {"status": "diverged"})
    assert plan(rt, "side")[0].exit_code == 2
    gh.on(f"repos/{REPO}/commits/nope", 404)
    assert plan(rt, "nope")[0].exit_code == 2
    gh.on("workflow run candidate.yml", 422)
    out, _ = plan(rt)
    assert out.exit_code == 1 and "dispatching candidate.yml failed" in out.stdout + out.stderr
    assert rt.providers.store.load(rc.REQUEST_KIND, rc.REQUEST_KEY) is None  # a request counts only once dispatched


def test_unreadable_tags_leave_the_version_to_the_cut_job(rt, gh):
    not_ready(gh)
    gh.on("git/matching-refs/tags/v", 502)
    out, found = plan(rt)
    assert out.exit_code == 75 and found.version == "" and any(line.startswith("UNKNOWN  the tags could not be read") for line in found.lines)


def test_takes_commit_reads_only_the_dispatch_inputs():
    assert rc.takes_commit(WORKFLOW)
    assert not rc.takes_commit("on:\n  push:\n    inputs:\n      commit:\n")
    assert not rc.takes_commit("on:\n  workflow_dispatch:\n    inputs:\n      version:\n")


# ----------------------------------------------------------------------------- the RC view
def rc_release(tag="v0.9.98rc1", created=None, draft=False, prerelease=True, assets=None):
    version = tag.removeprefix("v")
    return {"tag_name": tag, "html_url": "u", "draft": draft, "prerelease": prerelease, "created_at": created or iso(30 * 60),
            "published_at": iso(20 * 60),
            "assets": assets if assets is not None else [
                {"name": f"heinzel-{version}-py3-none-any.whl", "digest": "sha256:" + "c" * 64, "updated_at": iso(22 * 60)},
                {"name": f"heinzel-desktop-swift-{version}-darwin-arm64.tar.gz", "updated_at": iso(21 * 60)},
                {"name": "acceptance.json"}]}


def client(fake):
    return Gh(fake, repo=REPO)


def times(at):
    return lambda *_: at


def test_a_published_rc_has_five_done_stages_and_g1_from_the_request():
    gh = FakeGh()
    gh.on(f"repos/{REPO}/releases/tags/v0.9.98rc1", rc_release())
    gh.on("release download v0.9.98rc1", {"project": "heinzel", "version": "0.9.98rc1", "accepted": True})
    gh.on("attestations/sha256:", {"attestations": [{"bundle": {}}]})
    requests = [{"at": iso(45 * 60), "commit": SHA}, {"at": iso(10 * 3600), "commit": SHA}]
    view = rc.view(client(gh), REPO, [("v0.9.97", iso(3600)), ("v0.9.98rc1", iso(20 * 60)), ("v0.9.97rc1", iso(9 * 86400))], NOW,
                   times(iso(19 * 60)), times(iso(18 * 60)), requests, [rc.Mac(host="mini", version="0.9.97", live=True, source="follow")])
    newest = view.newest
    assert newest.tag == "v0.9.98rc1" and newest.published and [s.done for s in newest.stages] == [True] * 5
    assert newest.start == iso(45 * 60) and newest.start_kind == "request" and newest.end == iso(18 * 60) and newest.minutes == 27.0
    assert newest.met is True and newest.stretch_met is False and newest.accepted is True and view.published_7d == 1
    head = view.headline()
    assert head == "newest v0.9.98rc1: published; G1 27.0 min (from the request)  G1 MET; accepted"
    text = view.render()
    assert text[0].startswith("BUILDS  newest") and any("done     wheel attested" in line for line in text)
    assert any("Mac mini: 0.9.97 live, channel unknown" in line for line in text)
    row = metrics.rc_metric(view)
    assert (row.label, row.value, row.met, row.note) == ("6", 27.0, True, head)
    assert [s.name for s in row.stages][-1] == "TestFlight build in internal group" and row.stages[-1].minutes == 27.0
    named = rc.one(client(gh), REPO, "v0.9.98rc1", times(iso(19 * 60)), times(iso(18 * 60)), requests,
                   lambda version: f"{version} = TestFlight 0.9.98 (61)")[0]
    assert named.stages[-1].line().endswith("(0.9.98rc1 = TestFlight 0.9.98 (61))")  # the candidate's build as TestFlight names it
    waiting = rc.stages(client(gh), REPO, rc_release(), "0.9.98rc1", times(""), times(""), lambda version: f"{version} = TestFlight 0.9.98 (61)")
    assert waiting[-1].detail == "0.9.98rc1 = TestFlight 0.9.98 (61), not yet in the internal group"


@pytest.mark.parametrize("accepted", [True, False])
def test_the_verdict_sm_reads_on_the_release_is_noted_for_the_flow_record(accepted):
    gh = FakeGh()
    marker = {"project": "heinzel", "version": "0.9.98rc1", "accepted": accepted, "at": iso(60)}
    gh.on("release download v0.9.98rc1", marker)
    assert rc._verdict(client(gh), REPO, "v0.9.98rc1") is accepted
    assert json.loads(record.verdict_file("v0.9.98rc1").read_text()) == {"accepted": accepted, "at": iso(60)}


def test_an_rc_missing_a_stage_is_not_published_and_has_no_g1():
    gh = FakeGh()
    gh.on("releases/tags/v0.9.98rc2", rc_release("v0.9.98rc2", assets=[{"name": "heinzel-0.9.98rc2-py3-none-any.whl", "digest": "sha256:" + "d" * 64}]))
    gh.on("attestations/sha256:", 404)
    found, why = rc.one(client(gh), REPO, "v0.9.98rc2", times(""), times(""), [])
    assert why == "" and not found.published and found.minutes is None and found.met is None and found.accepted is False
    assert found.start_kind.startswith("release's creation") and found.start == found.created_at
    by = {s.name: s for s in found.stages}
    assert by["GitHub pre-release public"].done and by["wheel attested"].done is False and by["wheel attested"].detail == "no attestation"
    assert by["Mac app signed and notarized"].done is False and by["PyPI"].detail == "not on PyPI"
    head = rc.RcView(newest=found).headline()
    assert "not published yet: wheel attested, Mac app signed and notarized, PyPI, TestFlight build in internal group" in head and "G1 -" in head


def test_stage_odd_cases_draft_final_unreadable_attestation_and_missing_release():
    gh = FakeGh()
    gh.on("attestations/sha256:", 502)
    found = rc.stages(client(gh), REPO, rc_release(prerelease=False), "0.9.98rc1", times(""), times(""))
    assert found[0].done is False and found[0].detail == "published, but not marked a pre-release" and found[1].done is None
    found = rc.stages(client(gh), REPO, rc_release(draft=True, assets=[]), "0.9.98rc1", times(""), times(""))
    assert found[0].done is False and found[0].at == "" and found[1].detail == "no wheel with a digest on the release"
    missing, why = rc.one(client(gh), REPO, "v0.9.98rc9", times(""), times(""), [])
    assert missing is None and why.startswith("no fake answer")
    assert rc.requested_at([{"at": "bad"}, {"at": iso(5 * 3600)}], NOW) == "" and rc.requested_at([], None) == ""


def test_no_rc_yet_says_so_and_names_what_is_missing():
    gh = FakeGh()
    not_ready(gh)
    view = rc.view(client(gh), REPO, [("v0.9.97", iso(3600)), ("app-v0.9.97", iso(3600))], NOW, times(""), times(""), [], [])
    assert view.newest is None and view.published_7d == 0
    assert view.headline().startswith("No builds published yet: Core's cut job is not built (PRs C1, C2")
    assert "owner settings missing: variable RELEASE_CHANNELS, secret RELEASE_DEPLOY_KEY" in view.headline()
    assert rc.RcView().headline() == "No builds published yet: readiness not read"
    assert rc.summary([]) == "nothing missing that sm can read"
    row = metrics.rc_metric(view)
    assert row.value is None and row.met is None and row.stages == [] and row.note.startswith("No builds")


def test_status_metrics_carries_the_rc_view_and_bare_status_its_headline(tmp_path):
    fake = metrics_world()
    not_ready(fake)
    out = run_metrics(tmp_path, fake, "--format", "json")
    data = json.loads(out.stdout)
    assert out.exit_code == 0 and data["rc"]["newest"] is None and data["metrics"][-1]["key"] == "rc_g1"
    assert data["metrics"][-1]["note"].startswith("No builds published yet")
    text = run_metrics(tmp_path, fake, status_metrics_cache_seconds=0).stdout
    assert "\nBUILDS  No builds published yet" in text and "6. build" in text
    state = next(Path(tmp_path).rglob("status-metrics.json")).parent
    assert status_area.rc_line(state).startswith("Newest build  No builds published yet") and status_area.rc_line(tmp_path / "none") == ""
    (state / "status-metrics.json").write_text(json.dumps({"metrics": {"rc": {"newest": "broken"}}}))
    assert status_area.rc_line(state) == ""


def test_readiness_edges_unreadable_ruleset_bad_workflow_bytes_variable_errors_and_compare():
    gh = FakeGh()
    ready(gh)
    gh.on(f"repos/{REPO}/rulesets/2", 502)
    gh.on(f"repos/{REPO}/contents/.github/workflows/candidate.yml", {"content": "!!not base64!!"})
    gh.on("actions/variables/RELEASE_CHANNELS", 502)
    gh.on("environments/release/secrets", 404)
    checks, workflow = rc.readiness(client(gh), REPO)
    by = {c.name: c for c in checks}
    assert workflow == "" and by["Core: .github/workflows/candidate.yml on main"].state == rc.OK
    assert by["ruleset refs/tags/v*"].state == rc.UNKNOWN and by["variable RELEASE_CHANNELS"].state == rc.UNKNOWN
    assert by["secret RELEASE_DEPLOY_KEY"].state == rc.MISSING and by["secret RELEASE_DEPLOY_KEY"].detail == "no environment release"
    assert "variable HEINZEL_IOS_TESTFLIGHT" not in by
    assert rc.summary(checks) == ("owner settings missing: secret RELEASE_DEPLOY_KEY; cannot read the setting "
                                  f"variable RELEASE_CHANNELS ({by['variable RELEASE_CHANNELS'].detail}), ruleset refs/heads/release/v*rc* "
                                  f"({by['ruleset refs/heads/release/v*rc*'].detail}), "
                                  f"ruleset refs/tags/v*rc* ({by['ruleset refs/tags/v*rc*'].detail}), ruleset refs/tags/v* ({by['ruleset refs/tags/v*'].detail})")
    assert rc.Check(name="x", state=rc.OK, detail="d", needs="n").line() == "ok       x: d"
    gh.on("actions/variables/RELEASE_CHANNELS", {"value": "stable"})
    assert next(c for c in rc.readiness(client(gh), REPO)[0] if c.name == "variable RELEASE_CHANNELS").detail == "is 'stable'"
    gh.on(f"repos/{REPO}/commits/main", {"sha": SHA})
    gh.on(f"repos/{REPO}/compare/{SHA}...main", 502)
    sha, on_main, why = rc.resolve(client(gh), REPO, "main")
    assert (sha, on_main) == (SHA, False) and why


def test_this_mac_is_the_follower_record_and_the_channel_stays_unknown():
    from steuermaschine.testing import fake_providers

    store = fake_providers().store
    assert rc.this_mac(store, "mini") == []
    store.save(rc.FOLLOW_KIND, rc.FOLLOW_KEY, {"version": "0.9.97", "live": True})
    (mac,) = rc.this_mac(store, "")
    assert (mac.host, mac.version, mac.live, mac.channel) == ("this Mac", "", None, "unknown")
    assert (mac.follower_version, mac.follower_live) == ("0.9.97", True)
    row = rc.RcView(macs=[mac])
    assert "stable follower record 0.9.97 (recorded live); current version and channel unknown" in "\n".join(row.render())
    assert row.model_dump()["macs"][0]["live"] is None


def test_takes_commit_walks_the_dispatch_inputs_by_indentation_in_linear_time():
    import time

    inputs = "".join(f"      input{i}:\n        description: the input {i}\n\n        required: false\n" for i in range(12))
    steps = "".join(f"      - run: echo {i}\n        env:\n          commit: x\n" for i in range(12))
    big = f"name: Cut\non:\n  workflow_dispatch:\n    inputs:\n{inputs}jobs:\n  cut:\n    steps:\n{steps}"
    hostile = "on:\n  workflow_dispatch:\n    inputs:\n" + " \n" * 5000 + "    x" * 2000
    began = time.perf_counter()
    assert not rc.takes_commit(big) and not rc.takes_commit(hostile)  # a `commit:` of a job step is no input
    assert time.perf_counter() - began < 1.0
    assert rc.takes_commit(big.replace("      input3:", "      commit:")) and rc.takes_commit('"on":\n  workflow_dispatch:\n    inputs:\n      # c\n      commit:\n')
    assert not rc.takes_commit("on: [push, workflow_dispatch]\n") and not rc.takes_commit("on:\n  workflow_dispatch:\njobs: {}\n") and not rc.takes_commit("")


def test_a_published_rc_that_cannot_be_read_is_never_none_published():
    gh = FakeGh()
    gh.on("releases/tags/v0.9.98rc1", 502)
    view = rc.view(client(gh), REPO, [("v0.9.98rc1", iso(600)), ("app-v0.9.98rc2", iso(60))], NOW, times(""), times(""), [], [])
    assert view.newest is None and view.tried == "v0.9.98rc1" and not view.checks
    assert view.headline().startswith("newest v0.9.98rc1 could not be read:") and "No builds" not in view.headline()
    assert view.unknown and view.unknown[0].startswith("builds: cannot read releases")
    assert "could not be read" in metrics.rc_metric(view).note
    gh.on("releases/tags/v0.9.98rc1", 404)
    found, why = rc.one(client(gh), REPO, "v0.9.98rc1", times(""), times(""), [])
    assert found is None and why == "not found"
    assert rc.RcView(tried="v0.9.98rc5", absent=True).headline() == "v0.9.98rc5: no such release"


def test_rc_rows_stay_out_of_the_full_release_series():
    from test_native_status_metrics import GATE, NODES, RELEASES, release

    with_rc = [release("v0.9.98rc1", 60), release("app-v1.2.0", 90), *RELEASES]
    plain, mixed = (metrics.build(NODES, rows, REPO, NOW, gate=GATE, pypi=lambda *_: "") for rows in (RELEASES, with_rc))
    by = {m.key: m for m in mixed.metrics}
    assert [r.tag for r in mixed.releases] == [r.tag for r in plain.releases]
    assert [s.id for s in mixed.goals[0].samples] == ["v0.9.98rc1", *(s.id for s in plain.goals[0].samples)]  # G1 counts the RC; app mirrors stay out
    assert by["release_lead"].value == {m.key: m for m in plain.metrics}["release_lead"].value
    assert by["rcs_per_hour"].per_day == {m.key: m for m in plain.metrics}["rcs_per_hour"].per_day + 1 and "builds" in by["rcs_per_hour"].note


def test_sm_why_and_sm_status_pass_the_receipts_testflight_name_to_the_rc_view(tmp_path, monkeypatch):
    """M12, M12b: `sm why X.Y.ZrcN` and `sm status --metrics` hand the candidate's receipt mapping to the TestFlight stage."""
    from types import SimpleNamespace

    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native import go
    from steuermaschine_heinzel.native.release_lib import ios

    rt = make(tmp_path, monkeypatch, FakeGh())
    ios.write_receipt(tmp_path / "state", ios.IosResult(version="0.9.98rc1", clean=True, build="61", beta="IN_BETA_TESTING"), 1.0)
    w = SimpleNamespace(state_dir=tmp_path / "state", gh=None, settings={})
    names: list[str] = []

    def one(gh, repo, tag, pypi, testflight, requests, ios_build=None, upload=None, sample=None):
        names.append(ios_build(tag.removeprefix("v")))
        return None, "not found"

    def view(gh, repo, tags, now, pypi, testflight, requests, macs, ios_build=None, upload=None, history_error="", plain=()):
        names.append(ios_build("0.9.98rc1"))
        return rc.RcView()
    monkeypatch.setattr(rc, "one", one)
    monkeypatch.setattr(rc, "view", view)
    monkeypatch.setattr(why_subject, "world", lambda: w)
    monkeypatch.setattr(go, "world", lambda: w)
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        why_subject.release_candidate("0.9.98rc1")
        status_area.collect_rc(w, REPO, [], NOW, lambda v: "", [])
    assert names == ["0.9.98rc1 = TestFlight 0.9.98 (61)"] * 2

@pytest.mark.parametrize(("marker", "expected"), [
    ({"project": "heinzel", "version": "0.9.98rc1", "accepted": False}, "NOT ACCEPTED"),
    ({"project": "heinzel", "version": "0.9.98rc2", "accepted": True}, "acceptance unread"),
    ({"project": "heinzel", "version": "0.9.98rc1", "accepted": "true"}, "acceptance unread"),
    ({"project": "other", "version": "0.9.98rc1", "accepted": True}, "acceptance unread"),
    (404, "acceptance unread"), ("bad JSON", "acceptance unread"),
])
def test_rc_marker_must_prove_acceptance_for_this_release(marker, expected):
    gh = FakeGh().on("releases/tags/v0.9.98rc1", rc_release()).on("release download v0.9.98rc1", marker)
    gh.on("attestations/sha256:", {"attestations": []})
    tags = [("v0.9.98rc1", iso(60))] * 2 + [("v0.9.97rc2", iso(3600)), ("v0.9.96", iso(90))]
    view = rc.view(client(gh), REPO, tags, NOW, times(""), times(""), [], [])
    assert view.newest and view.newest.accepted is not True
    assert view.headline().endswith(expected)
    assert view.published_1h == 1
    assert "last hour: 1 (target 2)" in "\n".join(view.render())


@pytest.mark.parametrize("history", ["complete", "unread", "capped", "missing-tag", "malformed"])
def test_named_rc_count_requires_complete_matching_github_publications(tmp_path, monkeypatch, gh, rt, history):
    from types import SimpleNamespace

    from steuermaschine_heinzel.native import driver, release_ci
    from steuermaschine_heinzel.native.status_lib import activity, goals

    rt.providers.clock.t = NOW
    tag = "v0.9.98rc1"
    publication = rc_release(assets=[])
    gh.on(f"releases/tags/{tag}", publication)
    # A full first page includes old tags. GitHub does not order these rows by publication time.
    rows = [{"tag_name": f"v1.0.{i}", "published_at": iso(100 * 86400)} for i in range(activity.RELEASES_PAGE)]
    recent = {"tag_name": "v0.9.98rc2", "published_at": iso(2 * 86400)}
    rows[0] = recent
    listing = f"repos/{REPO}/releases?per_page=100"
    gh.on(listing, rows)
    other = [
        recent,
        {"tag_name": "v0.9.98rc3", "published_at": iso(60), "draft": True},
        {"tag_name": "app-v0.9.98rc4", "published_at": iso(60)},
        {"tag_name": "v0.9.98rc5", "published_at": iso(7 * 86400)},
        {"tag_name": "v0.9.98rc6", "published_at": iso(-60)},
    ]
    if history != "missing-tag":
        other.append(publication)
    if history == "malformed":
        other.append({"tag_name": "v0.9.98rc7", "published_at": "not a time"})
    gh.on(f"{listing}&page=2", 502 if history == "unread" else other)
    if history == "capped":
        monkeypatch.setattr(activity, "RELEASE_PAGES", 1)
    monkeypatch.setattr(release_ci, "client", lambda: client(gh))
    monkeypatch.setattr(why_subject, "world", lambda: SimpleNamespace(state_dir=tmp_path))
    monkeypatch.setattr(driver, "this_host", lambda: SimpleNamespace(name="build-a"))
    monkeypatch.setattr(goals, "pypi_upload", times(""))
    rt.providers.store.save(rc.FOLLOW_KIND, rc.FOLLOW_KEY, {"version": "0.9.97", "live": True})
    result = invoke(rt, ["--format", "json", "why", tag])
    assert result.exit_code == 0, result.stdout
    view = rc.RcView.model_validate_json(result.stdout)
    assert view.newest.tag == tag and view.headline().startswith(tag)
    text = "\n".join(view.render())
    assert view.macs[0].live is None and view.macs[0].follower_version == "0.9.97"
    if history == "complete":
        assert (view.published_1h, view.published_7d) == (1, 2)
        assert "GitHub builds published in the last 7 days: 2" in text
    else:
        assert view.published_1h is None and view.published_7d is None
        assert view.history_error and "last 7 days: unknown" in text
    assert not gh.writes()


def test_incomplete_release_history_cannot_report_zero_or_no_candidates():
    view = rc.view(client(FakeGh()), REPO, [], NOW, times(""), times(""), [], [], history_error="unavailable")
    assert view.newest is None and view.published_7d is None and view.published_1h is None
    assert view.headline() == "Build history incomplete"
    assert "last 7 days: unknown (unavailable)" in "\n".join(view.render())


def test_driver_clock_survives_retries_and_legacy_receipts_use_the_enclosing_call(tmp_path):
    from types import SimpleNamespace

    from steuermaschine.subjects import Journals

    w = SimpleNamespace(state_dir=tmp_path, journals=Journals(tmp_path / "journals"))
    for version, event, ago in [("1.0.0rc1", "receipt", 3600), ("1.0.0rc2", "receipt", 3000),
                                ("1.0.0rc3", "requested", 2500), ("1.0.0rc3", "receipt", 2400)]:
        w.journals.append("version", version, event, {"version": version}, NOW - ago)
    (tmp_path / "invocations.jsonl.1").write_text(json.dumps({"command": "release drive", "duration_ms": 15000, "started_at": iso(3007)}))
    rows = rc.driver_requests(w, ["v1.0.0", "v1.0.0rc1", "v1.0.0rc2", "v1.0.0rc3", "v1.0.0rc4"])
    assert [r["at"] for r in rows] == [iso(3600), iso(3007), iso(2500)]
    rows.extend([{"at": iso(120)}, {"at": iso(90), "version": "1.0.0rc2"}])
    assert rc.requested_at(rows, NOW, "v1.0.0rc2") == iso(3007)
    assert rc.requested_at(rows, NOW, "v1.0.0rc3") == iso(2500)
    assert rc.driver_requests(SimpleNamespace(), []) == []


@pytest.mark.parametrize("seconds", [None, 1801, 2871])
def test_g1_clock_agrees_even_when_creation_was_late_and_recent_samples_were_green(seconds):
    from test_native_status_metrics import release

    gh = FakeGh().on("releases/tags/v0.9.98rc1", rc_release()).on("attestations/sha256:", {"attestations": [{}]})
    tag = "v0.9.98rc1"
    end = iso(18 * 60)
    requests = [{"version": "0.9.98rc2", "at": iso(23 * 60)}]
    if seconds:
        requests.append({"version": tag[1:], "at": iso(18 * 60 + seconds)})
    view = rc.view(client(gh), REPO, [(tag, iso(20 * 60))], NOW, times(iso(19 * 60)), times(end), requests, [])
    previous = {f"v0.9.9{i}": {"order": iso(9000 + i), "start": iso(9600 + i), "published": iso(9000 + i),
                                "testflight": iso(9000 + i), "pypi": iso(9000 + i)} for i in range(3)}
    previous[tag] = {"start": iso(22 * 60)}
    got = metrics.build([], [release(tag, 20 * 60)], REPO, NOW, gate="CI OK", pypi=times(iso(19 * 60)), testflight=times(end), store={"g1": previous}, rc=view)
    g1 = got.goals[0]
    assert g1.median5 == 10.0
    assert g1.latest == got.metrics[-1].value == view.newest.minutes == (seconds / 60 if seconds else None)
    assert g1.met == got.metrics[-1].met == view.newest.met == (False if seconds else None)
    assert g1.samples[0].complete == bool(seconds)


def test_an_unwritable_intent_never_dispatches(rt, gh, monkeypatch):
    ready(gh)
    store = rt.providers.store
    save = store.save

    def fail(kind, key, data):
        if kind == rc.REQUEST_KIND:
            raise OSError("disk full")
        save(kind, key, data)

    monkeypatch.setattr(store, "save", fail)
    out, _ = plan(rt)
    assert out.exit_code != 0 and "cannot save the build request" in out.stdout + out.stderr
    assert not any(c[1:3] == ["workflow", "run"] for c in gh.calls)


def test_failed_dispatch_confirmation_keeps_the_request_and_refuses_a_second_cut(rt, gh, monkeypatch):
    ready(gh)
    store = rt.providers.store
    save = store.save

    def fail_confirmation(kind, key, data):
        if kind == rc.REQUEST_KIND and "pending" not in data:
            raise OSError("disk full")
        save(kind, key, data)

    monkeypatch.setattr(store, "save", fail_confirmation)
    out, found = plan(rt)
    assert out.exit_code == 0 and found.dispatched and "Do not retry" in out.stdout
    pending = store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)["pending"]
    assert pending["version"] == found.version and pending["commit"] == SHA
    assert rc.request_history(None, store, [f"v{found.version}"], []) == [pending]
    assert rc.request_history(None, store, ["v0.9.98rc9"], []) == []
    monkeypatch.setattr(store, "save", save)
    out, _ = plan(rt)
    assert out.exit_code != 0 and "unconfirmed" in out.stdout + out.stderr
    assert sum(c[1:3] == ["workflow", "run"] for c in gh.calls) == 1
    gh.on("git/matching-refs/tags/v", f"refs/tags/v0.9.97\nrefs/tags/v{found.version}\n")
    out, next_plan = plan(rt)
    assert out.exit_code == 0 and next_plan.dispatched and next_plan.version != found.version
    assert store.load(rc.REQUEST_KIND, rc.REQUEST_KEY)["requests"][1] == pending


def test_a_dispatch_with_an_ambiguous_network_error_is_not_replayed(rt, gh):
    ready(gh)
    gh.on("workflow run candidate.yml", 502)
    assert plan(rt)[0].exit_code != 0
    assert plan(rt)[0].exit_code != 0
    assert sum(c[1:3] == ["workflow", "run"] for c in gh.calls) == 1


def test_an_unreadable_driver_journal_only_degrades_the_request_clock(tmp_path, monkeypatch):
    def unreadable(w, tags):
        raise PermissionError("unreadable")

    monkeypatch.setattr(rc, "driver_requests", unreadable)
    fake = metrics_world()
    not_ready(fake)
    out = run_metrics(tmp_path, fake, "--format", "json")
    assert out.exit_code == 0
    data = json.loads(out.stdout)
    assert any("builds: request history unreadable" in s for s in data["unknown"])
    assert data["metrics"][0]["value"] and data["rc"] is not None


@pytest.mark.parametrize("old_marker", ["driver_clock", "rc_history_checked"])
def test_a_fresh_old_metrics_cache_cannot_hide_hourly_rc_counts(tmp_path, old_marker):
    fake = metrics_world()
    not_ready(fake)
    assert run_metrics(tmp_path, fake).exit_code == 0
    path = next(tmp_path.rglob("status-metrics.json"))
    old = json.loads(path.read_text())
    old.pop(old_marker)
    old["metrics"]["rc"].pop("published_1h", None)
    path.write_text(json.dumps(old))
    assert status_area.rc_line(path.parent) == ""
    fake.on(f"repos/{REPO}/releases?per_page=100", [{"tag_name": "v0.9.98rc1", "published_at": iso(60)}])
    fake.on("releases/tags/v0.9.98rc1", 502)
    out = run_metrics(tmp_path, fake)
    assert out.exit_code == 0 and "GitHub builds published in the last hour: 1 (target 2)" in out.stdout


@pytest.mark.parametrize(("cached", "cutoff", "driver", "expected"), [
    (20, None, [], 45), (25, None, [], None), (None, None, [], None),
    (None, None, [48], 48), (25, None, [48, 25], None), (25, None, [48, 24], 24),
    (20, 25, [48, 25], None), (20, 25, [48, 24], 24),
])
def test_why_only_reuses_a_request_for_the_live_publication(tmp_path, monkeypatch, cached, cutoff, driver, expected):
    from types import SimpleNamespace

    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native import release_ci
    from steuermaschine_heinzel.native.status_lib import goals

    gh = FakeGh().on("releases/tags/v0.9.98rc1", rc_release(assets=[]))
    rt = make(tmp_path, monkeypatch, gh)
    monkeypatch.setattr(why_subject, "world", lambda: SimpleNamespace(state_dir=tmp_path))
    monkeypatch.setattr(release_ci, "client", lambda: client(gh))
    monkeypatch.setattr(goals, "pypi_upload", times(""))
    row = {"request_start": iso(45 * 60), "published": iso(cached * 60) if cached else ""}
    if cutoff:
        row["request_after"] = iso(cutoff * 60)
    monkeypatch.setattr(rc, "driver_requests", lambda *_: [{"version": "0.9.98rc1", "at": iso(t * 60)} for t in driver])
    goals.save(tmp_path / "status-metrics-samples.json", {"g1": {"v0.9.98rc1": row}})
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        item = why_subject.release_candidate("0.9.98rc1").newest
    assert item.start == iso((expected or 30) * 60)
    assert (item.start_kind == "request") is (expected is not None)


def plain_ready(gh, without=()):
    """Core and the owner's settings with candidates under plain numbers."""
    ready(gh)
    gh.on("actions/variables/RELEASE_CHANNELS", {"value": "beta"})
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.99rc33\nrefs/tags/v0.9.99\nrefs/tags/v0.9.100\n")
    gh.on("git/matching-refs/heads/release/v", "refs/heads/release/v0.9.100\n")
    gh.on(f"repos/{REPO}/rulesets", [{"id": n, "enforcement": "active"} for n in (1, 2, 3)])
    rules = {1: (["refs/heads/release/v*"], ["creation", "update", "deletion", "non_fast_forward"], []), 2: (["refs/tags/v*"], ["creation", "update"], []),
             3: (["refs/tags/v*"], ["deletion"], [rc.BUILD_TAGS])}  # Core deletes old Dev builds: the deletion rule leaves them out
    for number, (include, kinds, exclude) in rules.items():
        kept = [{"type": k} for k in kinds if (number, k) not in without]
        gh.on(f"repos/{REPO}/rulesets/{number}", {"conditions": {"ref_name": {"include": include, "exclude": exclude}}, "rules": kept})
    gh.on("deployment-branch-policies", {"branch_policies": [{"name": "main", "type": "branch"}, {"name": "v*", "type": "tag"}]})


def test_with_beta_the_plan_has_the_next_plain_number_no_pypi_and_asks_the_rules_of_every_v_tag(gh, rt):
    plain_ready(gh)
    checks, _ = rc.readiness(client(gh), REPO)
    assert [c.line() for c in checks if c.state != rc.OK] == []
    assert {"ruleset refs/heads/release/v*", "ruleset refs/tags/v*", "environment macos-developer-id admits tag v*"} <= {c.name for c in checks}
    out = invoke(rt, ["--format", "json", "release", "build", "--dry-run"])
    plan = json.loads(out.stdout)
    assert plan["version"] == "0.9.101" and plan["plain"] is True and not [p for p in plan["publishes"] if "PyPI" in p] and out.exit_code == 0
    gh.on("git/matching-refs/tags/v", "refs/tags/v0.9.99rc33\nrefs/tags/v0.9.98\n")
    out = invoke(rt, ["release", "build"])
    assert out.exit_code == 75 and "no final release yet" in out.stdout and not [c for c in gh.calls if c[1:3] == ["workflow", "run"]]


@pytest.mark.parametrize(("without", "missing"), [
    ((2, "creation"), ["ruleset refs/tags/v*", "environment macos-developer-id admits tag v*"]),  # else a hand-pushed tag would be signed
    ((3, "deletion"), ["ruleset refs/tags/v*"]), ((1, "creation"), ["ruleset refs/heads/release/v*"])])
def test_with_beta_a_missing_rule_on_plain_tags_or_their_branches_blocks(gh, without, missing):
    plain_ready(gh, [without])
    assert [c.name for c in rc.readiness(client(gh), REPO)[0] if c.state != rc.OK] == missing


def test_the_next_plain_number_counts_burned_ones_and_waits_for_the_last_rc_series():
    assert rc.next_plain(["v0.9.99", "v0.9.99rc33"]) == "0.9.100" and rc.next_plain(["v0.9.99"], ["v0.9.100", "v0.9.99rc3", "vtopic"]) == "0.9.101"
    assert rc.next_plain(["v0.9.98", "v0.9.99rc33"]) == "" and rc.next_plain([]) == "0.0.1" and rc.next_plain(["v0.9.99", "v0.9.200.dev4"]) == "0.9.100"
