"""Both ways of counting side by side: 0.9.99rc33 before, 0.9.100 and 0.9.101 as candidates on Beta after, and 0.9.100 promoted
to Stable with the same files. One story, told by every part of sm that names or counts a version."""

import json
from types import SimpleNamespace

import pytest
from test_native_bead_schema import run as tracker
from test_native_bead_schema import world as tracker_world
from test_native_coord_sweep import BEAD, native_runtime
from test_native_coord_sweep import world as sweep_world
from test_native_measure import DAYS, NOW, D, H, bug, iso, meta, rel
from test_native_measure_tokens import answer, key, run, work
from test_native_release_ci import make
from test_native_release_rc import client, times
from test_native_release_stage import COMMIT, MAIN, RECORD, TAG_OBJECT
from test_native_status_metrics import offline  # noqa: F401  (an autouse fixture)

from steuermaschine.github.testing import FakeGh
from steuermaschine.native import using
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native import driver, release_ci, release_stages, why_subject
from steuermaschine_heinzel.native.measure_lib import compute
from steuermaschine_heinzel.native.queue_lib import bead_stamp
from steuermaschine_heinzel.native.release_lib import stage
from steuermaschine_heinzel.native.release_read import ReleaseStatus
from steuermaschine_heinzel.native.release_read_lib import chores
from steuermaschine_heinzel.native.status_lib import goals, owner
from steuermaschine_heinzel.native.sweep_lib import evidence as sweep

TAGS = {"v0.9.100", "v0.9.101"}
OLD = [rel("v0.9.99rc33", 9 * D, 9 * D + H), rel("v0.9.99", 8 * D, 8 * D + H, pre=False)]
BETA = [rel("v0.9.101", 1 * D, 1 * D + H), rel("v0.9.100", 3 * D, 3 * D + H), *OLD]
PROMOTED = [rel("v0.9.101", 1 * D, 1 * D + H), rel("v0.9.100", 3 * D, 3 * D + H, pre=False, promoted=2 * D), *OLD]
ONLY_PROMOTED = PROMOTED[1:]


def versions(rows):
    return compute.versions(rows, TAGS)


# ----------------------------------------------------------------------------- the page Releases and the tokens
@pytest.mark.parametrize(("rows", "beta", "stable"), [
    (OLD, ("", "no release candidate under a plain number yet"), "0.9.99"),
    (BETA, ("0.9.101", ""), "0.9.99"),
    (PROMOTED, ("0.9.101", ""), "0.9.100"),
    (ONLY_PROMOTED, ("0.9.100", "promoted: Stable has the same files"), "0.9.100"),  # nothing newer yet: Beta keeps it
])
def test_the_channels_before_with_and_after_the_first_plain_candidates(rows, beta, stable):
    dev, on_beta, on_stable = compute.channels(versions(rows), NOW)
    assert dev.version in ("0.9.99rc33", "0.9.99") and (on_beta.version, on_beta.note) == beta and on_stable.version == stable
    if stable == "0.9.100":
        assert on_stable.age_hours == 48.0  # since the promotion
    if beta[0] == "0.9.100":
        assert on_beta.age_hours == 72.0  # since it came to Beta


def test_a_plain_candidate_is_no_build_and_a_promoted_one_counts_once():
    kinds = {v.version: (v.kind, v.from_main) for v in versions(PROMOTED)}
    assert kinds == {"0.9.99rc33": ("build", True), "0.9.99": ("release", True), "0.9.100": ("release", False), "0.9.101": ("candidate", False)}
    judged = compute.candidates_released(versions(PROMOTED), TAGS, DAYS)
    assert (judged.value, judged.n) == (100, 1)  # 0.9.101 is not decided


def test_a_bug_met_on_beta_did_not_reach_stable():
    found = [bug("beta", 2.5 * D, found="0.9.100"), bug("stable", 1.5 * D, found="0.9.100"), bug("now", H, found="0.9.101"), bug("old", H, found="0.9.99"), bug("far", H, found="0.9.90")]
    reached, _ = compute.bugs_on_stable(found, versions(PROMOTED), DAYS, NOW, meta)
    assert {c.id for c in reached.cases} == {"stable", "old", "far"}  # 0.9.100 was promoted two days ago; 0.9.101 is on Beta
    undated = versions([rel("v0.9.100", 3 * D, 3 * D, pre=False), *OLD])  # nobody knows since when it is the release: not left out
    assert {c.id for c in compute.bugs_on_stable(found[:1], undated, DAYS, NOW, meta)[0].cases} == {"beta"}


def test_tokens_per_candidate_run_from_beta_to_beta_and_per_release_from_promotion_to_promotion():
    runs = [run("a", "Fix a (ab12c)", *work(4, 3.5 * D), *work(2, 2.5 * D), *work(3, 1.5 * D), *work(1, 7.5 * D), *work(9, 8.5 * D))]
    found = answer(runs, found=versions(PROMOTED))
    release, candidate = key(found, "tokens_per_release"), key(found, "tokens_per_candidate")
    assert [(c.id, c.value) for c in release.cases] == [("0.9.100", 7.0)]  # 0.9.99 to the promotion: 1, 4 and 2; not what came after it
    assert {d.date: d.value for d in release.days}["2026-12-20"] == 7.0  # the day of the promotion, not of its Beta
    assert candidate.value is None  # one candidate alone has no candidate before it
    both = key(answer(runs, found=versions(BETA)), "tokens_per_candidate")
    assert [(c.id, c.value) for c in both.cases] == [("0.9.101", 5.0)]
    undated = [rel("v0.9.100", 3 * D, 3 * D, pre=False), *OLD]
    assert key(answer(runs, found=versions(undated)), "tokens_per_release").n == 0


# ----------------------------------------------------------------------------- sm why VERSION
def github(gh, tag, stable=None, cut="diverged", prerelease=True):
    version = tag.removeprefix("v")
    release = {"tag_name": tag, "draft": False, "prerelease": prerelease, "published_at": iso(3 * D), "created_at": iso(3 * D), "html_url": "u",
               "assets": [] if stable is None else [{"name": stage.RECORD, "created_at": iso(stable)}]}
    gh.on("api repos/", 404)
    gh.on(f"git/ref/tags/{tag}", {"ref": f"refs/tags/{tag}", "object": {"type": "tag", "sha": TAG_OBJECT}})
    gh.on(f"git/tags/{TAG_OBJECT}", {"object": {"type": "commit", "sha": COMMIT}})
    gh.on("git/ref/heads/main", {"object": {"sha": MAIN}})
    gh.on(f"compare/{COMMIT}...{MAIN}", {"status": cut})
    gh.on(f"git/ref/heads/release/{tag}", {"ref": f"refs/heads/release/{tag}", "object": {"sha": COMMIT}})
    gh.on(f"releases/tags/{tag}", release)
    gh.on("releases?per_page=100", [release])
    return version


@pytest.fixture
def why(tmp_path, monkeypatch):
    gh = FakeGh()
    rt = make(tmp_path, monkeypatch, gh)
    rt.providers.clock.t = NOW
    monkeypatch.setattr(release_ci, "client", lambda: client(gh))
    monkeypatch.setattr(why_subject, "world", lambda: SimpleNamespace(state_dir=tmp_path, repo="o/core", gh_json=lambda *a, **k: None))
    monkeypatch.setattr(driver, "this_host", lambda: SimpleNamespace(name="build-a"))
    monkeypatch.setattr(goals, "pypi_upload", times(""))
    monkeypatch.setattr(why_subject.release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    monkeypatch.setattr(why_subject.release_read, "reviewed_resume_status", lambda *a: None)

    def ask(version, *args):
        return invoke(rt, [*args, "why", version])

    return SimpleNamespace(gh=gh, ask=ask)


def test_why_says_that_a_plain_number_is_a_candidate_and_since_when(why):
    github(why.gh, "v0.9.100")
    lines = why.ask("0.9.100").stdout.splitlines()
    assert lines[0] == "v0.9.100: release candidate, on Beta since 2026-12-19 12:00 UTC (72.0 h); promoted, the same files are the release"
    assert lines[1].startswith("PROOFS  v0.9.100: not published yet: wheel attested") and not any("PyPI" in line for line in lines)
    data = json.loads(why.ask("v0.9.100", "--format", "json").stdout)
    assert data["newest"]["version"] == "0.9.100" and data["about"] == lines[0]


def test_why_says_when_a_candidate_became_the_release(why):
    github(why.gh, "v0.9.100", stable=2 * D, prerelease=False)
    done = why.ask("0.9.100")
    assert done.stdout.splitlines()[:2] == ["v0.9.100: release since 2026-12-20 12:00 UTC, promoted unchanged after 24.0 h on Beta", "v0.9.100: no release in flight"], done
    data = json.loads(why.ask("0.9.100", "--format", "json").stdout)
    assert (data["about"]["stage"], data["about"]["promoted_at"]) == ("release", iso(2 * D))
    newest = data["newest"]  # the clock and the proofs of its time on Beta stay readable
    assert (newest["version"], newest["published_at"], newest["promoted_at"], newest["stages"][0]["done"]) == ("0.9.100", iso(3 * D), iso(2 * D), True)


def test_why_of_a_release_cut_from_main_and_of_one_whose_stage_cannot_be_read(why):
    github(why.gh, "v0.9.99", cut="ahead")
    assert why.ask("0.9.99").stdout.splitlines()[0] == "v0.9.99: release cut from main, held until its acceptance"
    github(why.gh, "v0.9.99", cut="ahead", prerelease=False)
    assert why.ask("0.9.99").stdout.splitlines()[0] == "v0.9.99: release cut from main, public since 2026-12-19 12:00 UTC"
    why.gh.on("git/ref/heads/main", 502)
    said = why.ask("0.9.99").stdout.splitlines()
    assert said[0].startswith("v0.9.99: stage unknown: git/ref/heads/main cannot be read") and said[1] == "v0.9.99: no release in flight"
    assert not [line for line in said if line.startswith("NEXT")]
    why.gh.on("api repos/", 404)  # only a number nobody used is offered to the driver: never one that is on Beta, public or unread
    said = why.ask("0.9.200").stdout.splitlines()
    assert said[:2] == ["v0.9.200: nothing is tagged or published under this number", "v0.9.200: no release in flight"]
    assert len(said) == 3 and said[2].startswith("NEXT     sm release drive 0.9.200 ")


def test_a_candidate_of_the_old_kind_is_explained_as_before(why):
    github(why.gh, "v0.9.99rc33")
    lines = why.ask("0.9.99rc33").stdout.splitlines()
    assert lines[0].startswith("BUILDS  v0.9.99rc33: not published yet: wheel attested") and any("PyPI" in line for line in lines)


@pytest.mark.parametrize(("known", "line"), [
    (dict(stage="candidate"), "v1.2.3: release candidate, tagged but not public yet"),
    (dict(stage="release"), "v1.2.3: release cut from main, not public yet"),
    (dict(stage="release", promoted_at="2026-12-20T12:00:00Z"), "v1.2.3: release since 2026-12-20 12:00 UTC, promoted from Beta"),
    (dict(stage="candidate", published_at="soon"), "v1.2.3: release candidate, tagged but not public yet"),
    (dict(), ""),
])
def test_what_is_not_known_is_left_out_of_the_sentence(known, line):
    assert stage.About(version="1.2.3", **known).line(NOW) == line


def test_the_stage_table_of_a_promoted_version_shows_its_time_on_beta_and_no_pull_request(tmp_path):
    release = {"publishedAt": iso(3 * D), "isPrerelease": False, "assets": [{"name": stage.RECORD, "createdAt": iso(2 * D)}]}
    w = SimpleNamespace(state_dir=tmp_path, repo="o/core", gh_json=lambda argv, timeout=0: release if argv[0] == "release" else [])
    rows = {r.name: r for r in release_stages.gather(w, "0.9.100", {}, persist=False)}
    assert "candidate CI" not in rows and (rows["on Beta"].start, rows["on Beta"].end, rows["on Beta"].result) == (iso(3 * D), iso(2 * D), "promoted")
    assert rows["Mini follow"].start == iso(2 * D) and not any("TOTAL" in line for line in release_stages.render(list(rows.values())))
    release["isPrerelease"] = True  # promote.yml writes the record before it clears the flag: not yet promoted
    assert "on Beta" not in {r.name for r in release_stages.gather(w, "0.9.100", {}, persist=False)}


# ----------------------------------------------------------------------------- the tracker, the sweep and the stamps
LISTED = [{"tagName": "v0.9.101", "isPrerelease": True, "isDraft": False}, {"tagName": "v0.9.100", "isPrerelease": False, "isDraft": False}]


def off_main(commands, tags="v0.9.99rc33\nv0.9.100\nv0.9.101\n", listed=LISTED):
    plain = commands.run

    def run(argv, **kwargs):
        if "--no-merged" in argv:
            commands.calls.append(list(argv))
            return Result(0, tags)
        return plain(argv, **kwargs)

    commands.run = run
    commands.on(["gh", "release", "list"], Result(0, json.dumps(listed)) if listed is not None else Result(1, "", "HTTP 502"))
    return commands


def test_only_a_plain_tag_off_main_is_looked_up_and_only_a_public_one_is_a_release():
    commands = off_main(FakeCommands())
    assert stage.off_stable(commands, "/core", "o/core") == {"v0.9.101"}
    older = off_main(FakeCommands(), listed=[{"tagName": f"v0.8.{n}", "isPrerelease": False, "isDraft": False} for n in range(200)])  # review of 2cdeff9, S3
    older.on(["gh", "api", "repos/o/core/releases/tags/v0.9.100"], Result(0, json.dumps({"draft": False, "prerelease": False})))
    older.on(["gh", "api", "repos/o/core/releases/tags/v0.9.101"], Result(1, "", "HTTP 404"))
    assert stage.off_stable(older, "/core", "o/core") == {"v0.9.101"}
    assert stage.off_stable(off_main(FakeCommands(), listed=None), "/core", "o/core") == {"v0.9.100", "v0.9.101"}  # unread: neither is called a release
    before = off_main(FakeCommands(), tags="v0.9.99rc33\n")
    assert stage.off_stable(before, "/core", "o/core") == frozenset() and not [c for c in before.calls if c[0] == "gh"]  # today: GitHub is not asked


def test_a_new_issue_is_met_on_the_newest_release_not_on_the_candidate(tmp_path):
    def named(listed):
        c = off_main(tracker_world(), listed=listed)
        plain = c.run
        c.run = lambda argv, **k: Result(0, "v0.9.99 1700000000\nv0.9.100 1700001000\nv0.9.101 1700002000\n") if "--format=%(refname:short) %(creatordate:unix)" in argv else plain(argv, **k)
        out = tracker(tmp_path, c, ["work", "add", "Calendar pane shows yesterday after midnight", "-k", "feature", "-p", "2", "--size", "s", "--repo", "core", "--area", "calendar",
                                    "--via", "work", "--source", "owner 2026-12-22", "--accept", "It shows today.", "--dry-run", "--by", "claude",
                                    "-d", "The calendar pane keeps the day before until the next reload, so the first meeting is missing."])
        return out.stdout + out.stderr

    assert "0.9.100" in named(LISTED) and "0.9.101" not in named(LISTED)
    waiting = [{**LISTED[1], "isPrerelease": True}, LISTED[0]]
    assert "0.9.99" in named(waiting) and "0.9.100" not in named(waiting)


def test_the_sweep_names_the_release_that_has_a_change_not_the_candidate_that_had_it_first(tmp_path):
    def shown(contains, listed):
        c = off_main(sweep_world(tags={"abc": contains}, beads=[BEAD]), listed=listed)
        with using(native_runtime(tmp_path, c)):
            return sweep.World(native_runtime(tmp_path, c)).release_of("abc", {})

    waiting = [{**LISTED[0], "tagName": "v0.9.100"}, {**LISTED[1], "tagName": "v0.9.101"}]  # 0.9.100 was passed by, 0.9.101 promoted
    assert shown("v0.9.100\nv0.9.101\n", waiting) == "v0.9.101"
    assert shown("v0.9.100\nv0.9.101\n", LISTED) == "v0.9.100"
    assert shown("v0.9.101\n", LISTED) == "v0.9.101"  # only on Beta so far: named, as an rc is
    assert shown("v0.9.99rc33\nv0.9.99\n", LISTED) == "v0.9.99rc33"


@pytest.mark.parametrize(("release", "at"), [
    ({"isDraft": False, "isPrerelease": True, "publishedAt": "t"}, None), ({"isDraft": False, "isPrerelease": False, "publishedAt": "t"}, "t"), ({"isDraft": True, "publishedAt": "t"}, None)])
def test_a_candidate_stamps_no_issue_as_released(monkeypatch, release, at):
    monkeypatch.setattr(bead_stamp, "run", lambda *a, **k: (0, json.dumps(release)))
    assert bead_stamp.release_facts("v0.9.100") == at


@pytest.mark.parametrize(("prerelease", "cut", "candidate"), [(True, "diverged", True), (False, "diverged", False), (True, "ahead", False)])
def test_the_checklist_after_a_publication_knows_a_plain_candidate(monkeypatch, capsys, prerelease, cut, candidate):
    gh = FakeGh()
    github(gh, "v0.9.100", stable=None if prerelease else D, cut=cut, prerelease=prerelease)
    answers_from(monkeypatch, gh)
    if not candidate and cut == "diverged":
        gh.on("releases/tags/v0.9.100", {"draft": False, "prerelease": False, "tag_name": "v0.9.100", "assets": RECORD})
    assert chores.main(["post-publish", "0.9.100"]) == 0
    assert ("checklist for release candidate v0.9.100" in capsys.readouterr().out) is candidate  # a release held on main is none


def answers_from(monkeypatch, gh):
    def run(argv, **_kw):
        done = gh.run(list(argv))
        return SimpleNamespace(returncode=done.rc, stdout=done.out, stderr=done.err)

    monkeypatch.setattr(chores.wire, "run", run)


@pytest.mark.parametrize(("change", "said", "code"), [
    ({"api repos/": 502}, "cannot be read", 75), ({"git/ref/heads/main": 502}, "cannot be read", 75), ({"api repos/": 404}, "nothing is tagged or published", 1),
    ({"releases/tags/v0.9.100": {"tag_name": "v0.9.100", "draft": False, "prerelease": False, "assets": []}}, "stage unknown", 75)])  # the flag cleared by hand
def test_an_unknown_stage_gets_no_checklist(monkeypatch, capsys, change, said, code):
    """Review of 2cdeff9, B2: GitHub did not answer, and the steps of a release were printed: close the beads, tell the owner it is live."""
    gh = FakeGh()
    if "api repos/" not in change:
        github(gh, "v0.9.100")
    for path, now in change.items():
        gh.on(path, now)
    answers_from(monkeypatch, gh)
    assert chores.main(["post-publish", "0.9.100"]) == code
    out = capsys.readouterr().out
    assert said in out and "stamp-released" not in out and "live on the Mini" not in out and "checklist for" not in out.lower().replace("no checklist for", "")


def test_sm_release_after_waits_when_nobody_can_say_what_the_version_is(tmp_path, monkeypatch):
    gh = FakeGh().on("api repos/", 502)
    done = invoke(make(tmp_path, monkeypatch, gh), ["release", "after", "0.9.100"])
    assert done.exit_code == 75 and "No checklist for v0.9.100: stage unknown" in done.stderr and "sm why 0.9.100" in done.stderr and not done.stdout


def test_the_owner_update_names_a_candidate_as_one(monkeypatch):
    rows = [{"tagName": "v0.9.100", "publishedAt": iso(H), "isPrerelease": True}, {"tagName": "v0.9.99", "publishedAt": iso(2 * H), "isPrerelease": False}]
    found, unknown = owner.releases_since(client(FakeGh().on("release list", rows)), "o", ["core"], NOW - D)
    assert not unknown and [(r.tag, r.candidate) for r in found] == [("v0.9.99", False), ("v0.9.100", True)]
    said = owner.OwnerUpdate(now=iso(0), since=iso(D), releases=found).render()
    at = said.index("Releases since then (1)")
    assert "v0.9.99" in said[at + 1] and said[at + 2] == "Candidates since then, on Beta only (1)" and "v0.9.100" in said[at + 3]


def test_the_story_uses_the_record_name_core_writes():
    assert RECORD[0]["name"] == stage.RECORD == compute.RECORD == "promotion.json"
