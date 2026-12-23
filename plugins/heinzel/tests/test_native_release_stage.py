"""Build, candidate or release: read from where the tag was cut and from its GitHub release, never from the number."""

import json

import pytest

from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine_heinzel.native import mini
from steuermaschine_heinzel.native.release_lib import rc, stage
from steuermaschine_heinzel.native.status_lib import activity, goals, metrics

REPO, TAG = "o/core", "v0.9.100"
COMMIT, MAIN, OTHER, TAG_OBJECT = "a" * 40, "f" * 40, "b" * 40, "e" * 40
RECORD = [{"name": stage.RECORD, "created_at": "2026-12-26T10:00:00Z"}]
NOW = 1_798_300_000.0  # 26 Dec 2026


def github(on_main="diverged", branch=COMMIT, release=None):
    gh = FakeGh()
    gh.on(f"repos/{REPO}/", 404)
    gh.on(f"git/ref/tags/{TAG}", {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": TAG_OBJECT}})
    gh.on(f"git/tags/{TAG_OBJECT}", {"object": {"type": "commit", "sha": COMMIT}})
    gh.on("git/ref/heads/main", {"object": {"sha": MAIN}})
    gh.on(f"compare/{COMMIT}...{MAIN}", {"status": on_main})
    if branch:
        gh.on(f"git/ref/heads/release/{TAG}", {"ref": f"refs/heads/release/{TAG}", "object": {"sha": branch}})
    if release is not None:
        gh.on(f"releases/tags/{TAG}", {"draft": False, "assets": []} | release)
    return gh


def exact(gh, version=TAG):
    return stage.exact(stage.reader(Gh(gh, repo=REPO), REPO), version)


@pytest.mark.parametrize(("facts", "found"), [
    ({}, stage.CANDIDATE),  # tagged, not published yet
    ({"release": {"prerelease": True}}, stage.CANDIDATE),
    ({"release": {"prerelease": None, "draft": True}}, stage.CANDIDATE),
    ({"release": {"prerelease": False, "assets": RECORD}}, stage.RELEASE),  # promoted: the same files
    ({"on_main": "ahead", "branch": "", "release": {"prerelease": True}}, stage.RELEASE),  # the older path holds a release until its acceptance
    ({"on_main": "identical", "release": {"prerelease": False}}, stage.RELEASE),
])
def test_the_stage_of_a_plain_number_comes_from_its_origin_and_its_record(facts, found):
    assert exact(github(**facts)) == found and exact(github(**facts), "0.9.100") == found


@pytest.mark.parametrize(("facts", "why"), [
    ({"release": {"prerelease": False}}, "without a promotion"),
    ({"branch": OTHER}, "neither on main nor the head"),
    ({"branch": "", "release": {"prerelease": True}}, "neither on main nor the head"),
    ({"release": {"prerelease": "yes"}}, "release of v0.9.100 cannot be read"),
    ({"on_main": None}, "whether main contains v0.9.100 cannot be read"),
])
def test_facts_that_contradict_each_other_are_no_stage(facts, why):
    with pytest.raises(stage.Unclear, match=why):
        exact(github(**facts))


def test_an_unreadable_answer_is_never_a_missing_one():
    gh = github()
    gh.on(f"releases/tags/{TAG}", 502)
    with pytest.raises(stage.Unclear, match="cannot be read"):
        exact(gh)
    gh = github()
    gh.on(f"git/tags/{TAG_OBJECT}", {"object": {"type": "tree", "sha": COMMIT}})
    with pytest.raises(stage.Unclear, match=r"commit of v0\.9\.100"):
        exact(gh)
    gh = github()
    gh.on(f"git/ref/tags/{TAG}", 404)
    assert exact(gh) == ""  # no tag and no release: nothing was cut under this number
    with pytest.raises(stage.Unclear, match="is no version"):
        exact(github(), "0.9")


def test_a_number_with_a_suffix_says_its_stage_and_reads_no_origin():
    gh = FakeGh().on("releases/tags/v1.2.3rc4", {"draft": False, "prerelease": True})
    assert exact(gh, "1.2.3rc4") == stage.CANDIDATE and len(gh.calls) == 1
    assert exact(FakeGh(), "v1.2.3.dev4") == stage.BUILD
    gh.on("releases/tags/v1.2.3rc4", {"draft": False, "prerelease": False})
    with pytest.raises(stage.Unclear, match="without the pre-release flag"):
        exact(gh, "1.2.3rc4")


def test_the_mini_never_goes_to_a_candidate_whatever_its_number():
    assert "cannot be said whether v0.9.100 is a release or a candidate" in mini.held_back(Gh(FakeGh().on("api", 502), repo=REPO), "0.9.100")
    cleared = github(release={"prerelease": False})  # review of 2cdeff9, S2: the flag cleared by hand, no record of a promotion
    assert "cannot be said" in mini.held_back(Gh(cleared, repo=REPO), "0.9.100") and "cannot be said" in mini.held_back(Gh(cleared, repo=REPO), "0.9.100", repair=True)
    assert mini.held_back(Gh(FakeGh().on("api", 502), repo=REPO), "0.9.100", repair=True) == ""  # the Mini mends itself while GitHub is silent
    gh = github(release={"prerelease": True})
    assert "0.9.100 is a release candidate" in mini.held_back(Gh(gh, repo=REPO), "0.9.100")
    gh.on(f"releases/tags/{TAG}", {"draft": False, "prerelease": False, "assets": RECORD})
    assert mini.held_back(Gh(gh, repo=REPO), "0.9.100") == ""
    assert "release candidate" in mini.held_back(None, "0.9.99rc33")


def row(tag, days, prerelease=False, promoted=""):
    return activity.Release(repo=REPO, tag=tag, published_at=activity.utc(NOW - days * 86400), stage=stage.listed(tag, prerelease), promoted_at=promoted)


def test_the_list_carries_the_stage_and_the_time_of_the_promotion():
    page = [{"tag_name": tag, "published_at": activity.utc(NOW - 3600), "draft": False, "html_url": "u", "prerelease": pre, "assets": assets}
            for tag, pre, assets in (("v0.9.101", True, []), (TAG, False, RECORD), ("v0.9.99", False, []), ("v0.9.102.dev1", True, []), ("app-v0.9.99", False, []))]
    found, _ = activity.core_publications(Gh(FakeGh().on("releases?per_page", page), repo=REPO), REPO, NOW)
    assert {r.tag: (r.stage, r.candidate, r.released_at == r.published_at) for r in found} == {
        "v0.9.101": ("candidate", True, True), TAG: ("release", True, False), "v0.9.99": ("release", False, True), "v0.9.102.dev1": ("build", False, True),
        "app-v0.9.99": ("", False, True)}
    assert activity.Release(repo=REPO, tag="v0.9.99", published_at="x").kind == "release"  # an answer an older sm kept


def test_a_plain_candidate_counts_as_a_candidate_and_as_stable_only_from_its_promotion_on():
    promoted = activity.utc(NOW - 600)
    rows = [row("v0.9.101", 0.5, prerelease=True), row(TAG, 3, promoted=promoted), row("v0.9.99", 5), row("v0.9.102.dev1", 0.1, prerelease=True)]
    found = metrics.build([], rows, REPO, NOW, gate="CI", pypi=lambda *_: "", testflight=lambda _: "")
    by = {m.key: m for m in found.metrics}
    assert "2 of 2" not in by["lead"].note and by["lead"].note.startswith("0 of the last 2 stable")  # 0.9.100 and 0.9.99, never 0.9.101
    assert by["rcs_per_hour"].per_day == 1  # one candidate; the build of the hour is none
    plain = {r.tag for r in rows if r.candidate}
    assert plain == {"v0.9.101", TAG} and rc.publication_counts([(r.tag, r.published_at) for r in rows], NOW, plain) == (0, 2)
    view = rc.view(Gh(FakeGh().on("releases/tags/v0.9.101", 502), repo=REPO), REPO, [(r.tag, r.published_at) for r in rows], NOW, lambda *_: "", lambda _: "", [], [], plain=plain)
    assert view.tried == "v0.9.101"  # the newest candidate


def test_a_promoted_candidate_stays_published_in_the_scorecard():
    """Its pre-release flag is gone: without the record it read as "not published yet: GitHub pre-release public"."""
    release = {"published_at": "2026-12-26T10:00:00Z", "created_at": "2026-12-26T09:50:00Z", "draft": False, "prerelease": False, "assets": RECORD}
    gh = Gh(FakeGh().on(f"releases/tags/{TAG}", release), repo=REPO)
    found, _ = rc.one(gh, REPO, TAG, lambda *_: "", lambda _: "", [])
    assert (found.stages[0].done, found.stages[0].detail, found.promoted_at) == (True, "promoted to Stable 2026-12-26T10:00", "2026-12-26T10:00:00Z")
    assert rc.RcView(newest=found, named=True).headline().endswith("; promoted to Stable 2026-12-26T10:00")
    found, _ = rc.one(Gh(FakeGh().on(f"releases/tags/{TAG}", {**release, "assets": []}), repo=REPO), REPO, TAG, lambda *_: "", lambda _: "", [])
    assert found.stages[0].done is False and found.promoted_at == ""  # the flag is gone and nobody promoted it


def test_pypi_is_no_stage_of_a_plain_candidate_and_g1_does_not_wait_for_it():
    release = {"published_at": "2026-12-26T10:00:00Z", "draft": False, "prerelease": True, "assets": []}
    names = [s.name for s in rc.stages(Gh(FakeGh(), repo=REPO), REPO, release, "0.9.100", lambda *_: "", lambda _: "")]
    assert "PyPI" not in names and "PyPI" in [s.name for s in rc.stages(Gh(FakeGh(), repo=REPO), REPO, release, "0.9.99rc1", lambda *_: "", lambda _: "")]
    store, asked = {}, []
    goal = goals.g1([], [row("v0.9.101", 0.1, prerelease=True)], store, lambda n, v: asked.append(v) or "", lambda _: activity.utc(NOW), lambda *_: None, 10, NOW,
                    started=lambda tag, at: activity.utc(NOW - 0.1 * 86400 - 600))
    assert asked == [] and goal.samples[0].complete and goal.samples[0].note == ""
    assert json.loads(json.dumps(store))["v0.9.101"]["candidate"] is True
