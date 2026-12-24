"""`sm status --releases`: the seven results and the levers from fixed rows, gaps as gaps, finished days read once."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_native_status import runtime_for
from test_native_status_metrics import offline  # noqa: F401  (an autouse fixture)

from steuermaschine.github.testing import FakeGh
from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import measure, status
from steuermaschine_heinzel.native.check_lib import suite as evidence
from steuermaschine_heinzel.native.flakes_lib import first_try, ledger
from steuermaschine_heinzel.native.measure_lib import compute, model, sources
from steuermaschine_heinzel.native.status_lib import metrics

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC).timestamp()  # 13:00 in Berlin
DAYS = sources.days("2026-12-13", NOW, 14)
H, M, D = 3600, 60, 86400
T1 = "tests/unit/x_test.py::test_a"


def iso(ago):
    return datetime.fromtimestamp(NOW - ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def rel(tag, ago, base, pre=True, assets=1, draft=False, promoted=None, stamp=True):
    """Published AGO seconds ago; its newest change was merged BASE seconds ago: its parent, or without STAMP the tagged commit itself."""
    return {"tagName": tag, "isPrerelease": pre, "isDraft": draft, "createdAt": iso(ago + 8 * M), "publishedAt": iso(ago), "url": f"u/{tag}",
            "releaseAssets": {"nodes": [{"createdAt": iso(ago + assets * M)}, {"createdAt": iso(ago - 20 * M)},
                                        *([] if promoted is None else [{"name": "promotion.json", "createdAt": iso(promoted)}])]},  # acceptance adds files after the publication
            "tagCommit": {"oid": "a" * 40, "messageHeadline": f"chore(release): {tag}" if stamp else "fix: the change itself (#4)", "committedDate": iso(ago + M if stamp else base),
                          "parents": {"nodes": [{"oid": "b" * 40, "committedDate": iso(base if stamp else base + 9 * H)}]}}}


def pr(number, opened, merged, green, title=None):
    return {"number": number, "title": title or f"fix: {number}", "url": f"u/{number}", "createdAt": iso(opened), "mergedAt": iso(merged), "commits": {"nodes": [{"commit": {
        "statusCheckRollup": {"contexts": {"nodes": [{"__typename": "CheckRun", "name": "CI OK", "conclusion": "SUCCESS", "completedAt": iso(green)}]}}}}]}}


RELEASES = [rel("v0.9.99rc3", 1 * H, 2 * H), rel("v0.9.99rc2", 5 * H, 6 * H), rel("v0.9.99rc1", 4 * D, 4 * D + H), rel("v0.9.98", 6 * D, 6 * D + 3 * H, pre=False)]
MERGED = [pr(5, 3 * H, 10 * M, 20 * M), pr(4, 4 * H, 2 * H, 2 * H + 5 * M), pr(3, 8 * H, 6 * H, 6 * H + 5 * M), pr(2, 5 * D, 4 * D + H, 4 * D + 2 * H), pr(1, 7 * D, 6 * D + 3 * H, 6 * D + 4 * H),
          pr(9, 3 * H, 90 * M, 95 * M, "chore(release): v0.9.99rc3")]


def versions(rows=RELEASES, candidates=()):
    return compute.versions(rows, set(candidates))


def changes(rows=MERGED):
    return compute.merges(rows, "CI OK")


def values(m):
    return {d.date[5:]: d.value for d in m.days}


# -- the results ------------------------------------------------------------------------------------------------------

def test_lead_time_to_dev_is_merge_to_the_first_build_that_contains_the_change():
    m = compute.lead_time(changes(), versions(), DAYS, NOW, stable=False, missing=())
    assert (m.value, m.n, m.window, m.met, m.target, m.unit) == (60.0, 2, "24 h", False, 15.0, "min")  # #3: 1 h to rc2, #4: 1 h to rc3
    assert "1 merged change waits, the oldest for 10 min" in m.note and [c.id for c in m.cases][:2] == ["#4", "#3"] and m.cases[0].note == "in 0.9.99rc3"
    assert values(m)["12-22"] == 60.0 and values(m)["12-19"] is None  # a day without a build is a gap
    assert values(compute.lead_time(changes(), versions(), DAYS, NOW, stable=False, missing=["2026-12-22"]))["12-22"] is None  # unread is a gap too
    lost = compute.lead_time(changes(), versions(), DAYS, NOW, stable=False, missing=["2026-12-21"])
    assert (lost.value, lost.met, lost.n) == (None, None, 0) and "2026-12-21 could not be read" in lost.gap
    assert compute.lead_time([], [], DAYS, NOW, stable=False, missing=()).gap == "no build in the last 14 days"


def test_lead_time_to_stable_is_late_when_a_change_waits_longer_than_the_target():
    m = compute.lead_time(changes(), versions(), DAYS, NOW, stable=True, missing=())
    assert (m.value, m.n, m.unit, m.window) == (3.0, 1, "h", "7 days") and m.met is False and "4 merged changes wait, the oldest for 4.0 days" in m.note
    assert compute.lead_time(changes()[-1:], versions(), DAYS, NOW, stable=True, missing=()).met is True


def test_builds_per_working_hour_count_what_was_cut_from_main():
    m = compute.builds_per_hour(versions(), DAYS, NOW)
    assert values(m)["12-22"] == round(2 / 6, 2) and values(m)["12-20"] == 0.0 and m.value == round(2 / 6, 2) and m.met is False and m.better == "higher"
    assert values(m)["12-16"] == round(1 / 16, 2)  # an old release was itself cut from main
    early = datetime(2026, 12, 22, 5, 0, tzinfo=UTC).timestamp()  # 06:00: today says nothing yet
    m = compute.builds_per_hour(versions(), DAYS, early)
    assert values(m)["12-22"] is None and m.window == "yesterday"


def test_the_goal_of_builds_per_hour_is_one_number_on_every_surface_and_in_the_docs():
    goal = compute.builds_per_hour(versions(), DAYS, NOW).target
    assert goal == model.ReleaseMeasurements().builds_target == metrics.TARGETS["rcs_per_hour"] == 2.0
    docs = Path(__file__).parents[3] / "docs"
    for page, key in (("status-releases.md", "builds_per_hour"), ("status-metrics.md", "rcs_per_hour")):
        row = next(line for line in (docs / page).read_text().splitlines() if line.startswith("|") and f"`{key}`" in line)
        assert row.split("|")[-2].strip().startswith(f">= {goal:g}"), row


def test_words_build_candidate_and_release():
    rows = [rel("v0.9.100", H, 2 * H), rel("v0.9.99", D, D + H, pre=False), rel("v0.9.100-dev.4", 2 * H, 3 * H), rel("nonsense", H, H)]
    found = {v.version: (v.kind, v.from_main) for v in versions(rows, {"v0.9.99"})}
    assert found == {"0.9.100": ("candidate", False), "0.9.99": ("release", False), "0.9.100-dev.4": ("build", True)}
    assert [(c.name, c.version) for c in compute.channels(versions(rows, {"v0.9.99"}), NOW)] == [("Dev", "0.9.100-dev.4"), ("Beta", "0.9.100"), ("Stable", "0.9.99")]
    assert compute.channels(versions(), NOW)[1].note == "no release candidate under a plain number yet"


def test_a_withdrawn_release_is_on_no_channel_and_ends_no_lead_time_to_stable():
    """Review of 00a7a3e3: set back to a draft, 0.9.100 was still shown as Stable."""
    found = versions([rel("v0.9.100", H, 2 * H, pre=False, draft=True), *RELEASES])
    assert {c.name: c.version for c in compute.channels(found, NOW)}["Stable"] == "0.9.98"
    assert [c.note for c in compute.lead_time(changes(), found, DAYS, NOW, stable=True, missing=()).cases] == ["in 0.9.98"]
    assert compute.bugs_on_stable([bug("b", 5 * H, 3 * H)], found, DAYS, NOW, meta)[1].value is None
    assert sum(v.from_main for v in found) == 5  # it was built all the same
    rows = [rel("v0.9.101", H, H, pre=False, promoted=M), rel("v0.9.100", D, D, pre=False, promoted=20 * H, draft=True)]
    tags = {"v0.9.100", "v0.9.101"}
    assert compute.candidates_released(versions(rows, tags), tags, DAYS).value == 50


def test_a_dev_build_contains_the_change_it_is_tagged_on():
    """Review of 00a7a3e3: its parent was taken as its newest change, so the build did not count for the change that caused it."""
    found = versions([rel("v0.9.100.dev4", 1 * H, 2 * H, stamp=False)])
    m = compute.lead_time(changes(MERGED[1:2]), found, DAYS, NOW, stable=False, missing=())
    assert (m.value, m.n, m.note) == (60.0, 1, "")
    unknown = rel("v0.9.100.dev4", H, 2 * H, stamp=False)
    unknown["tagCommit"] = None
    assert versions([unknown])[0].base_at is None


def test_a_promoted_candidate_reaches_stable_with_its_promotion_not_with_beta():
    """Review of 00a7a3e3: 1.5 h instead of 50 h, because the publication time of a promoted candidate is that of its Beta."""
    change = [pr(4, 60 * H, 52 * H, 53 * H)]
    found = versions([rel("v0.9.100", 50 * H, 51 * H, pre=False, promoted=2 * H)])
    assert [(v.kind, v.from_main) for v in found] == [("release", False)]  # its record says it was a candidate
    m = compute.lead_time(changes(change), found, DAYS, NOW, stable=True, missing=())
    assert (m.value, m.met, m.window) == (50.0, False, "24 h")
    assert compute.channels(found, NOW)[2].age_hours == 2.0
    fixed = compute.bugs_on_stable([bug("a", 60 * H, 52 * H)], found, DAYS, NOW, meta)[1]
    assert fixed.value == 58.0
    late = compute.bugs_on_stable([bug("a", 60 * H, 10 * H)], found, DAYS, NOW, meta)[1]
    assert late.value is None and "1 still without" in late.note  # built before the fix, only promoted after it
    undated = versions([rel("v0.9.100", 50 * H, 51 * H, pre=False)], {"v0.9.100"})
    m = compute.lead_time(changes(change), undated, DAYS, NOW, stable=True, missing=())
    assert (m.value, m.met, m.note) == (None, None, "") and "when 0.9.100 was promoted is not known" in m.gap
    assert (compute.channels(undated, NOW)[2].age_hours, compute.channels(undated, NOW)[2].version) == (None, "0.9.100")


def test_candidates_that_became_a_release():
    rows = [rel("v0.9.102", H, H), rel("v0.9.101", D, D, pre=False), rel("v0.9.100", 2 * D, 2 * D)]
    m = compute.candidates_released(versions(rows, {"v0.9.100", "v0.9.101", "v0.9.102"}), {"v0.9.100", "v0.9.101", "v0.9.102"}, DAYS)
    assert (m.value, m.n) == (50, 2)  # .100 was passed by, .102 is not decided
    assert compute.candidates_released(versions(), set(), DAYS).gap == "no release candidate under a plain number yet"


def bug(name, created, closed=None, priority=1, found="0.9.98", via="owner", labels=("bug", "core")):
    return {"id": f"x-{name}", "title": name, "issue_type": "bug", "priority": priority, "labels": list(labels), "created_at": iso(created), "closed_at": closed and iso(closed),
            "status": "closed" if closed else "open", "metadata": {"found_in": found, "via": via}}


def meta(row):
    return row["metadata"]


BUGS = [bug("a", 7 * D, 6 * D + H), bug("b", 5 * H), bug("c", 5 * H, via="work"), bug("d", 5 * H, priority=2), bug("e", 5 * H, found="main@abc"), bug("f", 5 * H, labels=("bug", "sm")),
        bug("g", 5 * H, labels=("bug", "core", "ci")), bug("h", 5 * H, found="0.9.99rc2")]


def test_bugs_on_stable_are_what_a_person_met_on_a_release():
    reached, hours = compute.bugs_on_stable(BUGS, versions(), DAYS, NOW, meta)
    assert (reached.value, reached.met) == (2.0, False) and values(reached)["12-22"] == 1.0 and values(reached)["12-20"] == 0.0 and {c.id for c in reached.cases} == {"a", "b"}
    assert {c.unit for c in reached.cases if c.value is not None} == {"h"} and {c.unit for c in reached.cases if c.value is None} <= {""}
    assert (hours.value, hours.met) == (24.0, False) and "1 still without a release" in hours.note  # a: found 7 days ago, 0.9.98 came a day later
    for m in compute.bugs_on_stable(None, versions(), DAYS, NOW, meta):
        assert m.value is None and m.gap and set(values(m).values()) == {None}
    assert compute.bugs_on_stable(BUGS[1:2], versions(), DAYS, NOW, meta)[1].met is False  # nothing fixed, one open


def test_open_bugs_per_day_and_the_oldest_urgent_one():
    m = compute.open_bugs(BUGS, DAYS, NOW)
    assert m.value == 7.0 and values(m)["12-15"] == 1.0 and values(m)["12-17"] == 0.0 and "7 new, 0 closed" in m.note and "oldest P0 or P1: 0.2 days" in m.note and m.met is None
    assert compute.open_bugs(None, DAYS, NOW).gap and "no P0 or P1 open" in compute.open_bugs(BUGS[3:4], DAYS, NOW).note


def sample(version, host="pro", ago=H, high=False, **figures):
    return {"time": iso(ago), "host": host, "hz_version": version, "high_load": high, **figures}


def test_hz_is_compared_with_the_last_release_on_the_same_host_only():
    rows = [sample("0.9.98", cli_start_ms=1000, web_rss_mb=100), sample("0.9.99rc3", cli_start_ms=1300, web_rss_mb=105), sample("0.9.99rc3", high=True, cli_start_ms=9000, web_rss_mb=105)]
    m = compute.hz_performance(rows, versions(), DAYS)
    assert (m.value, m.window, m.met, m.n) == (1300.0, "0.9.99rc3 on pro", False, 1) and "worse than 0.9.98: cli_start_ms" in m.note and m.cases[0].worse == ["cli_start_ms"]
    m = compute.hz_performance([sample("0.9.98", "mini", cli_start_ms=1000), sample("0.9.99rc3", cli_start_ms=1300)], versions(), DAYS)
    assert m.met is None and "0.9.98 was not measured on pro" in m.note
    assert compute.hz_performance([], versions(), DAYS).gap


# -- the levers -------------------------------------------------------------------------------------------------------

def test_where_the_time_of_a_build_goes():
    receipts = {"0.9.99rc3": {"candidate_ci": {"created_at": iso(2 * H - 30 * M), "updated_at": iso(2 * H - 45 * M)}}}
    parts = {p.name: p.minutes for p in compute.time_parts(versions(RELEASES[:1]), changes(MERGED[1:2]), receipts, NOW)}
    assert parts == {"PR checks": 115.0, "waiting for merge": 5.0, "cut": 30.0, "focused checks": 15.0, "signing": 14.0, "publishing": 1.0}
    assert all(p.minutes is None for p in compute.time_parts([], [], {}, NOW))


def ci(rid, sha, start, took=10, conclusion="success", event="pull_request", title="x"):
    return {"databaseId": rid, "headSha": sha, "event": event, "status": "completed", "conclusion": conclusion, "attempt": 1, "headBranch": "f", "createdAt": iso(start), "startedAt": iso(start),
            "updatedAt": iso(start - took * M), "displayTitle": title}


def test_minutes_that_test_the_same_tree_twice():
    trees = {"p": "t1", "m": "t1", "q": "t2"}
    rows = [ci(1, "p", 5 * H), ci(2, "m", 4 * H, 20, event="push"), ci(3, "m", 4 * H, 30, event="workflow_dispatch", title="CI macOS main m"),
            ci(4, "q", 3 * H, conclusion="failure"), ci(5, "q", 2 * H), ci(6, "z", H, conclusion="cancelled")]
    m = compute.tested_twice(rows, trees, DAYS, NOW, ["2026-12-14"])
    assert (m.value, m.n) == (20.0, 1) and m.cases[0].id == "2" and values(m)["12-20"] == 0.0 and values(m)["12-14"] is None  # the Mac lane is another set; a red run proves nothing


def test_a_run_whose_files_are_unknown_leaves_no_zero_and_no_met():
    """Review of 00a7a3e3: with unreadable trees the answer was `0 minutes, MET`."""
    rows = [ci(1, "p", 5 * H), ci(2, "p", 4 * H), ci(3, "z", 5 * D)]
    m = compute.tested_twice(rows, {}, DAYS, NOW, [])
    assert (m.value, m.met, m.n) == (None, None, 0) and m.gap and values(m)["12-22"] is None and values(m)["12-17"] is None and values(m)["12-19"] == 0.0
    known = compute.tested_twice(rows, {"p": "t"}, DAYS, NOW, [])
    assert known.value == 10.0 and values(known)["12-17"] is None  # an old unread day leaves today's value alone
    assert compute.tested_twice([], {}, DAYS, NOW, []).met is True  # read, and nothing ran twice
    assert compute.tested_twice([], {}, DAYS, NOW, ["2026-12-22"]).value is None


def tries():
    red = first_try.FirstTryCase(run_id=7, branch="f", cause="own", tests=[T1], suite_left_to_ci="hotfix now")
    return [first_try.FirstTryDay(day="2026-12-22", runs=4, green=3, causes={"own": 1}, cases=[red], suite_left_to_ci=1),
            first_try.FirstTryDay(day="2026-12-21", runs=2, green=1, causes={"unread": 1})]


def test_first_try_flaky_and_faults():
    m = compute.first_try(tries(), DAYS)
    assert (m.value, m.target, m.n) == (75.0, 90.0, 4) and "suite left to CI: 1" in m.note and "hotfix now" in m.cases[0].note and values(m)["12-20"] is None and compute.first_try(None, DAYS).gap
    began = NOW - D
    top = [ledger.FlakyTest(test=T1, count=2, last_at=NOW - H, max_load=40, issue="abc12")]
    m = compute.flaky_tests(top, [(NOW - H, T1), (NOW - 2 * H, T1)], tries(), DAYS, began)
    assert m.value == 1.0 and values(m)["12-22"] == 2.0 and values(m)["12-19"] is None and m.cases[0].id == "abc12"  # no zero before the ledger began
    assert "not begun" in compute.flaky_tests([], [], None, DAYS, None).gap
    m = compute.faults_before(BUGS, tries(), [(NOW - H, "k")], DAYS, meta)
    assert values(m)["12-22"] == round(100 * 2 / 7) and values(m)["12-21"] is None and "2 before" in m.note  # a day with unread causes has no share
    assert compute.faults_before(None, tries(), [], DAYS, meta).gap
    m = compute.faults_before(BUGS, [], [], DAYS, meta, DAYS)
    assert m.value is None and set(values(m).values()) == {None}  # no runs read: the bugs alone are no 0 %


def test_the_runner_wait_comes_from_the_kept_metrics_answer():
    saved = {"runner_wait": {"target": 1.0, "day": {"median": 0.4, "p90": 8.0, "n": 12}}, "goals": [{"key": "g3", "window_24h": [{"host": "pro", "utilization": 36.0}]}]}
    m = compute.runner_wait(saved, DAYS, NOW - M, NOW)
    assert (m.value, m.slowest_tenth, m.met, m.note) == (0.4, 8.0, True, "busy: pro 36 %")
    assert [(c.id, c.value, c.unit) for c in m.cases] == [("pro", 36.0, "%")]  # a share, not minutes
    assert values(m)["12-22"] == 0.4 and values(m)["12-21"] is None and compute.runner_wait(None, DAYS, None, NOW).gap
    evening = compute.runner_wait(saved, DAYS, NOW - 20 * H, NOW)
    assert evening.value == 0.4 and values(evening)["12-21"] == 0.4 and values(evening)["12-22"] is None and "read at 17:00" in evening.note  # the day it was read
    for at in (NOW - 25 * H, None, NOW + H):
        old = compute.runner_wait(saved, DAYS, at, NOW)
        assert (old.value, old.met, set(values(old).values())) == (None, None, {None}) and "last read" in old.gap


def test_a_trend_needs_three_days_on_each_side():
    def of(*vals):
        return [model.DayValue(date=str(n), value=v) for n, v in enumerate(vals)]

    before, after = [10.0] * 7, [5.0] * 7
    assert compute.trend(of(*before, *after), "lower") == "better" and compute.trend(of(*before, *after), "higher") == "worse"
    assert compute.trend(of(*before, *before), "lower") == "flat" and compute.trend(of(*[None] * 5, 1.0, 1.0, *after), "lower") == "unknown"


# -- the reads --------------------------------------------------------------------------------------------------------

def github():
    gh = FakeGh()
    page = {"pageInfo": {"hasNextPage": False, "endCursor": ""}}
    gh.on("releases(first", {"data": {"repository": {"releases": {**page, "nodes": RELEASES}}}})

    def span(argv):
        text = next(a for a in argv if "+01:00.." in a)
        return tuple(sources.epoch(t) for t in re.findall(r"[0-9-]+T[0-9:]+\+[0-9:]+", text))

    def merged(argv):
        a, b = span(argv)
        return Result(0, json.dumps({"data": {"search": {**page, "nodes": [p for p in MERGED if a <= sources.epoch(p["mergedAt"]) <= b]}}}))

    runs = [ci(1, "c" * 40, 5 * H), ci(2, "d" * 40, 4 * H, 20, event="push"), ci(3, "e" * 40, 5 * D)]
    gh.on("search(query", merged).on("run list", lambda argv: Result(0, json.dumps([r for r in runs if span(argv)[0] <= sources.epoch(r["createdAt"]) <= span(argv)[1]])))
    gh.on("object(oid", {"data": {"repository": {f"c{n}": {"tree": {"oid": "t"}} for n in range(3)}}})
    return gh


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "tracker_rows", lambda: (BUGS, ""))
    gh = github()

    def go(*args, **settings):
        rt = runtime_for(tmp_path, gh, **settings)
        rt.providers.clock.t = NOW
        return rt, invoke(rt, ["--format", "json", "status", "--releases", *args])

    return SimpleNamespace(gh=gh, go=go)


def test_one_answer_with_every_result_and_lever_and_finished_days_are_read_once(world, tmp_path):
    rt, out = world.go()
    data = json.loads(out.stdout)
    assert [m["key"] for m in data["results"]] == ["lead_time_dev", "builds_per_hour", "lead_time_stable", "candidates_released", "bugs_on_stable", "stable_fix_hours", "open_bugs", "hz_performance"]
    assert [m["key"] for m in data["levers"]] == ["first_try", "tested_twice", "runner_wait", "flaky_tests", "faults_before_build"] and data["unknown"] == [] and data["contract"] == 1
    assert data["channels"][0]["version"] == "0.9.99rc3" and data["builds_last_hour"] == 1 and data["longest_part"] == "PR checks" and data["levers"][1]["value"] == 30.0
    asked = len(world.gh.calls)
    assert world.go()[1].stdout == out.stdout and len(world.gh.calls) == asked  # kept for status_metrics_cache_seconds
    world.go(status_metrics_cache_seconds=0)
    again = world.gh.lines()[asked:]
    assert sum("run list" in line for line in again) == sum("search(query" in line for line in again) == 2 and not any("object(oid" in line for line in again)  # today and yesterday
    text = invoke(rt, ["status", "--releases"]).stdout
    assert text.startswith("Builds last hour: 1 (target 2)   Last candidate: none yet   Last release: 0.9.98, 6.0 days ago") and "WHERE THE TIME GOES" in text and "NEXT  Lead time to Dev:" in text
    assert "(sm status --releases)" in measure.headline(next(tmp_path.rglob(measure.ANSWER)).parent)
    assert measure.headline(tmp_path / "nowhere") == ""


def test_what_cannot_be_read_is_a_gap_and_named(world, monkeypatch):
    monkeypatch.setattr(status, "tracker_rows", lambda: ([], "bd timed out"))
    world.gh.on("releases(first", Result(1, "", "HTTP 502")).on("run list", Result(1, "", "HTTP 502"))
    data = json.loads(world.go()[1].stdout)
    assert len(data["results"]) == 8 and data["builds_last_hour"] is None and [c["note"] for c in data["channels"]] == ["could not be read"] * 3
    for m in [*data["results"], *data["levers"]]:
        assert m["value"] is None and m["met"] is None and m["gap"], m["key"]  # what could not be read is no data, never a zero, never met
    first, twice = data["levers"][:2]
    assert first["gap"] and {d["value"] for d in twice["days"]} == {None} and any("bd timed out" in u for u in data["unknown"]) and any("CI runs of 2026-12-22" in u for u in data["unknown"])
    asked = len(world.gh.calls)
    world.go()
    assert len(world.gh.calls) > asked  # an answer without the releases is not kept


def test_a_commit_without_an_answer_is_asked_again(world, tmp_path):
    world.gh.on("object(oid", {"data": {"repository": {"c0": None, "c1": {"tree": {"oid": "t"}}, "c2": None}}})
    data = json.loads(world.go()[1].stdout)
    assert data["levers"][1]["value"] is None and data["levers"][1]["met"] is None
    assert json.loads(next(tmp_path.rglob("trees.json")).read_text()) == {"d" * 40: "t"}
    world.gh.on("object(oid", {"data": {"repository": {"c0": {"tree": {"oid": "t"}}, "c1": {"tree": {"oid": "u"}}}}})
    assert json.loads(world.go(status_metrics_cache_seconds=0)[1].stdout)["levers"][1]["value"] == 20.0


def test_days_that_left_the_window_stay_in_the_history(world, tmp_path):
    world.go()
    path = next(tmp_path.rglob("history.json"))
    kept = json.loads(path.read_text())
    kept["builds_per_hour"]["2026-12-01"] = {"value": 0.5, "n": 8}
    path.write_text(json.dumps(kept))
    data = json.loads(world.go(status_metrics_cache_seconds=0)[1].stdout)
    assert data["results"][1]["days"][0] == {"date": "2026-12-01", "value": 0.5, "n": 8}


def test_the_marks_come_from_the_file_and_a_broken_file_is_named(tmp_path):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config/process-marks.toml"
    assert measure.marks({"queue_records_dir": str(tmp_path)}, "2026-12-13") == ([], "") == measure.marks({}, "2026-12-13")
    path.write_text('[[mark]]\ndate = "2026-12-22"\ntext = "b"\n[[mark]]\ndate = "2026-12-01"\ntext = "old"\n')
    assert [m.text for m in measure.marks({"queue_records_dir": str(tmp_path)}, "2026-12-13")[0]] == ["b"]
    path.write_text('[[mark]]\ndate = "2026-12-22"\ntime = "14:03"\ntext = "c"\n')
    assert [m.at for m in measure.marks({"queue_records_dir": str(tmp_path)}, "2026-12-13")[0]] == ["2026-12-22T13:03:00Z"]
    path.write_text('[[mark]]\ndate = "2026-12-22"\ntime = "noon"\ntext = "c"\n')
    assert "process marks" in measure.marks({"queue_records_dir": str(tmp_path)}, "2026-12-13")[1]
    path.write_text("[[mark]]\ntext = 1\n")
    assert "process marks" in measure.marks({"status_process_marks_file": str(path)}, "2026-12-13")[1]


def test_releases_is_a_view_of_its_own(tmp_path):
    assert invoke(runtime_for(tmp_path, FakeGh()), ["status", "--releases", "--md"]).exit_code == 2


def test_the_ledger_of_flaky_tests_begins_with_the_first_suite(tmp_path):
    rt = runtime_for(tmp_path, FakeGh())
    assert evidence.began(rt.providers.store) is None
    rt.providers.store.save(evidence.BEGAN, "at", {"at": 5.0})
    assert evidence.began(rt.providers.store) == 5.0
