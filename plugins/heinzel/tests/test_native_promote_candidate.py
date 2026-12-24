"""`sm release promote X.Y.Z`: Core judges and writes, sm asks, starts, follows and says what is missing (beads pmrjg, yrsrz)."""

import json
from itertools import pairwise
from types import SimpleNamespace

import pytest
from test_native_measure import NOW, D
from test_native_plain_candidates import github
from test_native_release_ci import make

from steuermaschine.engine import Refuse
from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeClock, invoke
from steuermaschine_heinzel.native import release_promote as area
from steuermaschine_heinzel.native.tasks_lib import beads

V, RUN = "0.9.100", 77


def bug(name, priority=1, repo="core", notes="", **said):
    """A bug a person reported, unless SAID names another `via`."""
    return {"id": f"heinzel-management-{name}", "priority": priority, "labels": ["bug", repo], "title": "a private title", "notes": notes,
            "metadata": {"via": "owner", **said}}


BUGS = [bug("a1b2c", found_in="0.9.99rc33"), bug("low", 2, found_in=V), bug("tool", 0, "sm", found_in=V), bug("site", 1, "site", found_in=V), bug("old", found_in="0.9.98"),
        bug("older", found_in="0.9.72")]  # Stable is 0.9.98: only a1b2c is new
GOOD = "2026-12-23T01:00:00.1Z ok   files: 9 signed\n2026-12-23T01:00:00.2Z ok   open bugs: none open\n2026-12-23T01:00:00.3Z dry  would clear the flag, unless it is done\n"
BAD = ("2026-12-23T01:00:00.1Z ok   files: 9 signed\n2026-12-23T01:00:00.2Z MISSING time on Beta: 3.0 of 24 h\n2026-12-23T01:00:00.3Z MISSING stable update: no run\n"
       "2026-12-23T01:00:00.4Z MISSING open bugs: open P0 or P1: a1b2c\n2026-12-23T01:00:00.5Z refused: v0.9.100 stays on Beta; missing: time on Beta\n")


@pytest.fixture
def hub(tmp_path, monkeypatch):
    gh = FakeGh()
    github(gh, f"v{V}")
    w = SimpleNamespace(gh=gh, bugs=[], log=GOOD, conclusion="success", status="completed", runs=[], sent=[], drives=True)

    def dispatch(argv):
        words = [str(word) for word in argv]
        w.sent.append(dict(word.split("=", 1) for flag, word in pairwise(words) if flag == "-f"))
        live = w.sent[-1]["apply"] == "true"
        w.runs.insert(0, {"databaseId": RUN, "displayTitle": f"Promote v{V}" + ("" if live else " (dry run)"), "status": "queued"})
        return ""

    gh.on("workflow run promote.yml", dispatch).on("run list", lambda argv: list(w.runs))
    gh.on(f"run view {RUN}", lambda argv: {"databaseId": RUN, "status": w.status, "conclusion": w.conclusion if w.status == "completed" else "", "url": "u", "displayTitle": "t",
                                         "jobs": [{"name": f"Judge the proofs of v{V}", "status": w.status, "conclusion": w.conclusion, "databaseId": 5}]})
    gh.on("actions/jobs/5/logs", lambda argv: w.log)
    gh.on("releases/latest", {"tag_name": "v0.9.98"})
    gh.on("list --type bug", lambda argv: w.bugs if isinstance(w.bugs, Result) else json.dumps(w.bugs))
    monkeypatch.setattr(beads, "tracker_dir", lambda settings: tmp_path)
    rt = make(tmp_path, monkeypatch, gh)
    rt.providers.clock.t = NOW

    def require(what):
        if not w.drives:
            raise Refuse(f"{what} runs on the driver")

    monkeypatch.setattr(area.driver, "require", require)
    w.ask = lambda *args: invoke(rt, ["release", "promote", V, *args])
    return w


def test_without_live_every_proof_is_judged_and_nothing_is_written(hub):
    hub.bugs, hub.drives = BUGS, False  # any Mac may ask, and open bugs stop no question
    done = hub.ask()
    assert done.exit_code == 0 and done.stdout.splitlines() == ["ok      files: 9 signed", "ok      open bugs: none open",
                                                               "open    2 open P1 that Stable 0.9.98 has too: old, older",
                                                               f"every proof is there; nothing was written. NEXT  sm release promote {V} --live"], done
    (sent,) = hub.sent
    said = json.loads(sent["open_bugs"])
    assert (sent["version"], sent["apply"], sent["urgent"]) == (V, "false", "") and (said["version"], said["open"]) == (V, ["a1b2c"])
    assert said["checked_at"] == "2026-12-22T12:00:00+00:00" and said["query"].endswith("Stable 0.9.98 does not have; 2 open P1 that Stable 0.9.98 has too: old, older")
    assert "private" not in json.dumps(sent) and "on Beta since" in done.stderr


def test_live_makes_it_stable_and_says_what_comes_next(hub):
    done = hub.ask("--live", "--urgent", "the updater deletes the user's settings")
    assert done.exit_code == 0 and done.stdout.splitlines()[-1] == f"v{V} is Stable: the files of its Beta. NEXT  sm release after {V}"
    assert (hub.sent[0]["apply"], hub.sent[0]["urgent"]) == ("true", "the updater deletes the user's settings")


def test_a_missing_proof_is_named_with_what_brings_it(hub):
    hub.log, hub.conclusion, hub.bugs = BAD, "failure", BUGS
    done = hub.ask()
    lines = done.stdout.splitlines()
    assert done.exit_code == 1 and "MISSING time on Beta: 3.0 of 24 h" in lines and f"v{V} stays on Beta: 3 proof(s) missing" in lines
    assert any(line.startswith("  stable update: gh workflow run stable-update.yml") and f"version={V} -f apply=true" in line for line in lines)
    assert any("--urgent" in line for line in lines)
    assert any(line.startswith("  open bugs: a1b2c: fix them;") and "sm work set ID found_in=VERSION" in line and "sm work verify ID" in line for line in lines)
    found = json.loads(hub.ask("--format", "json").stdout)
    assert [proof["name"] for proof in found["missing"]] == ["time on Beta", "stable update", "open bugs"] and found["open_bugs"] == ["a1b2c"]


def test_a_run_that_broke_says_how_to_go_on(hub):
    hub.log, hub.conclusion = "", "failure"
    done = hub.ask("--live")
    assert done.exit_code == 1 and f"gh run view {RUN}" in done.stdout and "goes on where it stopped" in done.stdout


def test_live_starts_nothing_while_a_p1_is_open_or_on_another_mac(hub):
    hub.bugs = BUGS
    done = hub.ask("--live")
    assert done.exit_code == 1 and f"1 open P0 or P1 bug(s) hold v{V} back: a1b2c" in done.stderr and not hub.sent
    hub.bugs, hub.drives = [], False
    assert hub.ask("--live").exit_code == 1 and not hub.sent


def test_a_run_that_goes_already_is_followed_and_a_long_one_is_waited_for(hub):
    hub.runs, hub.status = [{"databaseId": RUN, "displayTitle": f"Promote v{V}", "status": "in_progress"}], "in_progress"
    done = hub.ask("--live", "--timeout", "1")
    assert done.exit_code == 75 and not hub.sent and "still in_progress after 1 min; the same command follows it" in done.stdout and "is followed" in done.stderr
    hub.runs[0]["databaseId"], hub.status = 5, "completed"
    assert hub.ask("--timeout", "1").exit_code == 0 and len(hub.sent) == 1  # a dry run is another run: it is started


def test_a_promotion_that_began_goes_on_whatever_bug_was_found_since(hub):
    github(hub.gh, f"v{V}", stable=2 * D, prerelease=False)
    hub.bugs = BUGS
    assert hub.ask("--live").exit_code == 0 and hub.sent[0]["apply"] == "true"


@pytest.mark.parametrize(("version", "change", "code", "said"), [
    ("0.9.99rc33", {}, 2, "stays a candidate for good"), ("0.9", {}, 2, "is no version"), ("0.9.200", {}, 1, "nothing is tagged or published"),
    (V, {"api repos/": 502}, 75, "stage unknown"), (V, {"cut": "ahead"}, 1, "never a candidate"), (V, {"tracker": 1}, 75, "nobody can say that no P0 or P1 is open")])
def test_what_can_never_be_promoted_and_what_nobody_knows_start_nothing(hub, version, change, code, said, tmp_path, monkeypatch):
    if "cut" in change:
        github(hub.gh, f"v{V}", cut="ahead", prerelease=False)
    elif "tracker" in change:
        hub.bugs = Result(1, "", "database is locked")
    elif change:
        for path in (f"git/ref/tags/v{V}", f"releases/tags/v{V}"):
            hub.gh.on(path, 502)
    rt = make(tmp_path, monkeypatch, hub.gh)
    done = invoke(rt, ["release", "promote", version])
    assert done.exit_code == code and said in done.stderr and not hub.sent, done


def judged(monkeypatch, tmp_path, gh, *bugs):
    monkeypatch.setattr(beads, "tracker_dir", lambda settings: tmp_path)
    rt = SimpleNamespace(settings={}, providers=SimpleNamespace(commands=gh.on("list --type bug", list(bugs)), clock=FakeClock(NOW)))
    return area.open_bugs(rt, Gh(gh, repo="o/core"), V, "0.9.98")


@pytest.mark.parametrize(("notes", "contained", "more", "fixed"), [
    ("02:10 PR #1480 merged", {1480: "ahead"}, {}, True), ("02:10 PR #1480 merged", {1480: "identical"}, {}, True), ("merged_in: PR #1480 sha=606df742 at=x", {1480: "ahead"}, {}, True),
    ("02:10 PR #1480 merged", {1480: "diverged"}, {}, False),  # merged after the candidate was cut, and `fixed_in` is the candidate's own number
    ("02:10 PR #1480 merged\n03:10 PR #1481 merged", {1480: "ahead", 1481: "diverged"}, {}, False), ("02:10 PR #1480 merged", {}, {}, False),  # GitHub does not answer
    ("02:10 PR #1480 open", {1480: "ahead"}, {}, False), ("", {}, {}, False),
    ("02:10 PR #1480 merged", {1480: "ahead"}, {"fixed_in": ""}, False),  # still there: verify --still
    ("02:10 PR #1480 merged", {1480: "ahead"}, {"repo": "plugin"}, False)])  # another repository's number
def test_a_fix_counts_only_when_the_candidates_commit_contains_it(monkeypatch, tmp_path, notes, contained, more, fixed):
    gh = FakeGh().on("api repos/", 404)
    for number, status in contained.items():
        gh.on(f"repos/o/core/pulls/{number}", {"merged": True, "merge_commit_sha": str(number) * 10}).on(f"compare/{str(number) * 10}...v{V}", {"status": status})
    said = {"found_in": V, "fixed_in": V, "notes": notes, **more}
    found = judged(monkeypatch, tmp_path, gh, bug("p0", 0, **said))
    assert (found.fixed, found.new) == ((["p0"], []) if fixed else ([], ["p0"]))


@pytest.mark.parametrize(("said", "group"), [
    ({"found_in": "0.9.98"}, "known"), ({"found_in": "0.9.98rc4"}, "known"), ({"found_in": "v0.9.72"}, "known"), ({"found_in": "0.9.99"}, "new"), ({"found_in": "0.9.99rc1"}, "new"),
    ({"found_in": "main"}, "new"), ({"found_in": "main@82735ea"}, "new"), ({}, "new"), ({"found_in": "?"}, "new"),
    ({"found_in": V, "fixed_in": V}, "new"), ({"found_in": V, "fixed_in": "0.9.98"}, "new"),  # a number is no proof of a fix (review of fc39e22, B1)
    # sm fills in the newest release when nobody names one (B2): an agent's bead without `named_in` is not placed
    ({"found_in": "0.9.98", "via": "work"}, "new"), ({"found_in": "0.9.98", "via": "review"}, "new"), ({"found_in": "0.9.98", "via": "ci"}, "new"),
    ({"found_in": "0.9.98", "via": "work", "named_in": "0.9.98"}, "known"), ({"found_in": "0.9.98", "via": "work", "named_in": "0.9.97"}, "new"),
    ({"found_in": "0.9.98", "via": "hz-issues"}, "known"), ({"found_in": "0.9.98", "inferred": "found_in"}, "new"), ({"found_in": "0.9.98", "inferred": "kind"}, "known")])
def test_where_a_bug_was_found_decides_whether_it_is_new(said, group, monkeypatch, tmp_path):
    """Coordinator, 23 Dec 2026: a bug that Stable has too does not make the candidate worse; one that says nothing counts as new."""
    found = judged(monkeypatch, tmp_path, FakeGh(), bug("x", **said), bug("p0", 0, **said))
    assert getattr(found, group) == (["x"] if group == "known" else ["p0", "x"]) and found.urgent == (["p0"] if group == "known" else [])


def test_a_p0_that_stable_has_too_holds_it_back_without_a_written_reason(hub):
    hub.bugs = [bug("p0", 0, found_in="0.9.98"), bug("old", found_in="0.9.98")]
    done = hub.ask("--live")
    assert done.exit_code == 1 and "hold v0.9.100 back: p0" in done.stderr and '--despite-p0 "REASON"' in done.stderr and not hub.sent
    done = hub.ask("--live", "--despite-p0", "the candidate halves it; the rest comes with 0.9.101")
    kept = "1 open P0 that Stable 0.9.98 has too: p0, promoted all the same: the candidate halves it; the rest comes with 0.9.101"
    assert done.exit_code == 0 and f"open    {kept}" in done.stdout.splitlines()
    said = json.loads(hub.sent[0]["open_bugs"])
    assert said["open"] == [] and kept in said["query"] and "1 open P1 that Stable 0.9.98 has too: old" in said["query"]
    hub.gh.on("releases/latest", 502)
    assert hub.ask().exit_code == 75 and len(hub.sent) == 1  # nobody can say which bugs are new


def test_a_short_reason_is_none(hub):
    assert hub.ask("--despite-p0", "please").exit_code == 2
    assert hub.ask("--urgent", "please").exit_code == 2 and not hub.sent


# ----------------------------------------------------------------------------- sm release verify of a candidate
def test_verify_does_not_expect_a_candidate_on_pypi_but_an_unknown_version_everywhere(hub, tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import release_read

    asked = []
    verify = SimpleNamespace(pypi=lambda args: asked.append("pypi") or print("PASS pypi") or True, release=lambda args: asked.append(args.tag) or print(f"PASS {args.tag}") or True)
    monkeypatch.setattr(release_read, "moved", lambda name: verify)
    rt = make(tmp_path, monkeypatch, hub.gh)
    done = invoke(rt, ["release", "verify", V])
    assert done.exit_code == 0 and asked == [f"v{V}", f"app-v{V}"] and f"SKIP pypi heinzel {V}: a candidate on Beta comes to PyPI with its promotion" in done.stdout
    asked.clear()
    assert invoke(rt, ["release", "verify", V, "--surface", "pypi"]).exit_code == 0 and asked == ["pypi"]  # asked for by name
    asked.clear()
    hub.gh.on(f"releases/tags/v{V}", 502)
    invoke(rt, ["release", "verify", V])
    assert asked == ["pypi", f"v{V}", f"app-v{V}"]
