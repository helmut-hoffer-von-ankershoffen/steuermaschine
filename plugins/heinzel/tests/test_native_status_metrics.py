"""`sm status --metrics`: the five acceleration metrics from one merged-PR search and the release list of the fake gh."""

import json
from datetime import UTC, datetime

import pytest
from test_native_status import FIXTURE, runtime_for

from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native.status_lib import activity, goals, metrics

NOW = float(FIXTURE["now"])
OWNER = "helmut-hoffer-von-ankershoffen"
CORE = f"{OWNER}/heinzel"
REAL_PYPI = goals.pypi_upload  # the autouse fixture replaces it
H, M = 3600, 60


def iso(ago):
    return datetime.fromtimestamp(NOW - ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


GATE = "CI OK"  # the test policy's aggregate (conftest kit)


def pypi_none(name, version):
    return ""


def node(repo, number, opened, merged, green=None, suites=("CI",), title=None):
    runs = [{"__typename": "CheckRun", "name": GATE, "conclusion": "SUCCESS", "completedAt": iso(green)}] if green is not None else []
    return {"number": number, "title": title or f"feat: {number}", "createdAt": iso(opened), "mergedAt": iso(merged), "repository": {"nameWithOwner": f"{OWNER}/{repo}"},
            "commits": {"nodes": [{"commit": {"checkSuites": {"nodes": [{"workflowRun": {"workflow": {"name": n}}} for n in suites] + [{"workflowRun": None}]},
                                              "statusCheckRollup": {"contexts": {"nodes": runs}}}}]}}


def release(tag, ago, repo=CORE):
    return activity.Release(repo=repo, tag=tag, published_at=iso(ago))


NODES = [node("heinzel", 1, 3 * H, 2 * H, green=2 * H + 3 * M),            # open 60 min, green 3 min before merge
         node("heinzel", 2, 5 * H, 4 * H, green=4 * H + 1 * M, suites=("CI", "CI")),  # open 60, wait 1, two CI suites
         node("heinzel", 3, 3 * 86400 + H, 3 * 86400, green=3 * 86400 + 5 * M),  # 7-day only
         node("steuermaschine", 4, 2 * H, H),                               # no CI OK, no CI suite
         node("heinzel", 5, 30 * H + 40 * M, 30 * H, title="chore(release): v1.2.0", green=30 * H + 10 * M),
         node("heinzel", 6, 6 * 86400 + 40 * M, 6 * 86400, title="chore(release): v1.1.0", green=6 * 86400 + 30 * M)]
RELEASES = [release("v1.2.0", 30 * H - 5 * M), release("v1.1.0", 6 * 86400 - 10 * M), release("v1.0.0", 20 * 86400), release("v9", H, repo=f"{OWNER}/other")]


def test_the_five_metrics_values_weeks_targets_and_trends():
    got = metrics.build(NODES, RELEASES, CORE, NOW, gate=GATE, pypi=pypi_none)
    by = {m.key: m for m in got.metrics}
    assert [m.label for m in got.metrics] == ["1", "1b", "2", "3", "4", "5", "5b"]
    assert (by["open_to_merge"].value, by["open_to_merge"].n) == (60.0, 3) and by["open_to_merge"].met is False
    assert by["open_to_merge"].week == 60.0 and by["open_to_merge"].trend == "flat"
    assert by["green_to_merged"].value == 2.0 and by["green_to_merged"].met is True and by["green_to_merged"].n == 2
    assert abs(by["ci_runs"].value - 4 / 3) < 1e-9 and by["ci_runs"].met is False and by["ci_runs"].note
    assert (by["merged_per_day"].value, by["merged_per_day"].week, by["merged_per_day"].met) == (3.0, 6 / 7, False)
    assert by["merged_per_day"].trend == "better" and by["rcs_per_hour"].value == 0.0 and by["rcs_per_hour"].week == 2 / 112 and by["rcs_per_hour"].target == 4.0 and by["rcs_per_hour"].per_day == 0.0


def test_lead_time_is_the_release_pr_to_the_published_release_with_stages():
    result = metrics.build(NODES, RELEASES, CORE, NOW, gate=GATE, pypi=pypi_none)
    lead = {m.key: m for m in result.metrics}["lead"]
    assert lead.title == "stable Core release PR open to GitHub publication (last 10 median)"
    assert lead.n == 2 and lead.value == 47.5  # v1.2.0: 45 min, v1.1.0: 50 min
    assert [s.name for s in lead.stages] == ["CI", "wait for merge", "merge to published"]
    assert lead.not_measured and "TestFlight upload" in lead.not_measured and lead.met is False
    assert "2 of the last 3 stable releases" in lead.note
    assert "7-day reference: 2 of 2 stable releases" in lead.note
    assert any("outside this clock:" in line and "TestFlight upload" in line for line in result.render())


def test_stable_lead_week_reference_can_include_more_than_the_last_ten_releases():
    rows = []
    releases = []
    for i, duration in enumerate([10] * 5 + [30] * 5 + [100] * 2):
        published = (i + 1) * H
        tag = f"v1.2.{i}"
        releases.append(release(tag, published))
        rows.append(node("heinzel", i + 1, published + duration * M, published + M, title=f"chore(release): {tag}"))
    releases.insert(0, release("v1.2.0rc1", M))
    rows.append(node("heinzel", 13, H, 5 * M, title="chore(release): v1.2.0rc1"))

    result = metrics.build(rows, releases, CORE, NOW, gate=GATE, pypi=pypi_none)
    lead = result.metrics[0]
    assert (lead.value, lead.week, lead.n) == (20.0, 30.0, 10)
    assert "7-day reference: 12 of 12 stable releases" in lead.note
    assert [r.tag for r in result.releases] == [r.tag for r in releases[1:11]]


def test_publication_rate_combines_stable_releases_and_candidates_in_its_windows():
    releases = [release("v2.0.0", -M), release("v1.3.0rc2", M), release("app-v1.2.0", 2 * M),
                release("v1.2.0.dev1", 3 * M), release("v1.2.0", metrics.DAY),
                release("v1.3.0rc1", metrics.DAY + M), release("v1.1.0", metrics.WEEK), release("v1.0.0", metrics.WEEK + M),
                release("v1.4.0", M, repo=f"{OWNER}/other")]
    result = metrics.build([], releases, CORE, int(NOW), gate=GATE, pypi=pypi_none)
    rate = {m.key: m for m in result.metrics}["rcs_per_hour"]
    assert rate.title.endswith("per working hour (rolling)") and rate.unit == "per working hour" and rate.target == 4.0
    assert (rate.value, rate.week, rate.n, rate.per_day) == (1.0, 4 / 112, 1, 2.0)
    assert "rcs_per_day" not in metrics.TARGETS and rate.met is False and "(24 h: 2)" in rate.line()


def berlin(day, hour, minute=0):
    from zoneinfo import ZoneInfo
    return datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()


def test_the_rolling_working_hour_skips_the_night():
    assert metrics.working_start(berlin(12, 12)) == berlin(12, 11)
    assert metrics.working_start(berlin(12, 23, 30)) == berlin(12, 22)  # after close: the last working hour
    assert metrics.working_start(berlin(12, 7, 20)) == berlin(11, 22, 20)  # 20 min today, 40 min before 23:00
    assert metrics.working_start(berlin(12, 3)) == berlin(11, 22)
    rows = [release("v1.3.0rc1", 0)]
    at_0720 = berlin(12, 7, 20)
    late = [activity.Release(repo=CORE, tag="v1.3.0rc1", published_at=datetime.fromtimestamp(berlin(11, 22, 30), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
            activity.Release(repo=CORE, tag="v1.3.0rc2", published_at=datetime.fromtimestamp(berlin(11, 21, 30), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))]
    got = {m.key: m for m in metrics.build([], rows + late, CORE, int(at_0720), gate=GATE, pypi=pypi_none).metrics}["rcs_per_hour"]
    assert (got.value, got.per_day) == (1.0, 2.0)


def test_release_metrics_keep_the_candidate_and_final_clocks_separate():
    candidates = [node("heinzel", n, H, 5 * M, title=f"chore(release): v1.2.0rc{n}") for n in (10, 1)]
    assert metrics.release_pr(candidates, "v1.2.0") is None
    assert metrics.release_pr(candidates + NODES, "v1.2.0")["number"] == 5
    assert metrics.release_pr(candidates, "v1.2.0rc1")["number"] == 1
    assert metrics.release_pr(candidates, "1.2.0rc10")["number"] == 10


def test_release_metrics_skip_mirror_tags_and_accept_a_bare_version():
    rows = [{"title": f"chore(release): {name}"} for name in ("app-v1.2.0", "v1.2.0.dev1", "1.2.0 (#123)")]
    assert metrics.release_pr(rows, "v1.2.0") == rows[-1]


def test_an_empty_answer_is_not_computable_and_no_release_is_said():
    got = metrics.build([], [], CORE, NOW, gate=GATE, pypi=pypi_none)
    assert all(m.value is None or m.key in ("merged_per_day", "rcs_per_hour") for m in got.metrics)
    lead = got.metrics[0]
    assert lead.value is None and lead.met is None and lead.trend == "unknown" and "no published stable Core release" in lead.note
    assert metrics.trend(10, 20, "lower") == "better" and metrics.trend(30, 20, "lower") == "worse" and metrics.trend(10, 0, "lower") == "unknown"
    assert metrics.release_pr(NODES, "v1.2.0")["number"] == 5 and metrics.release_pr(NODES, "v1.2") is None


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """No PyPI, no runner hosts: the goals read what the test gives them."""
    from steuermaschine_heinzel.native import status

    monkeypatch.setattr(goals, "pypi_upload", lambda name, version: "")
    monkeypatch.setattr(metrics.goals, "pypi_upload", lambda name, version: "")
    monkeypatch.setattr(status, "collect_runners", lambda *a, **k: type("R", (), {"model_dump": lambda self, **kw: runner_data()})())


def page(nodes):
    return {"data": {"search": {"pageInfo": {"hasNextPage": False, "endCursor": ""}, "nodes": nodes}}}


def world():
    fake = FakeGh()
    fake.on("q=is:pr is:merged", page(NODES)).on("run list -R " + CORE, [])
    fake.on(f"repos/{OWNER}/heinzel/releases?per_page=100",
            [{"tag_name": r.tag, "published_at": r.published_at, "draft": False, "html_url": "u"} for r in RELEASES if r.repo == CORE])
    return fake


def run(tmp_path, fake, *args, **settings):
    return invoke(runtime_for(tmp_path, fake, **settings), ["status", "--metrics", *args])


def test_json_text_one_search_and_the_cache(tmp_path):
    fake = world()
    out = run(tmp_path, fake, "--format", "json")
    assert out.exit_code == 0, out.stdout
    data = json.loads(out.stdout)
    assert [m["key"] for m in data["metrics"]][:2] == ["lead", "release_lead"] and data["metrics"][0]["target"] == 20.0
    assert sum("graphql" in line for line in fake.lines()) == 1
    asked = len(fake.calls)
    assert run(tmp_path, fake, "--format", "json").stdout == out.stdout and len(fake.calls) == asked
    run(tmp_path, fake, "--format", "json", status_metrics_cache_seconds=0)
    assert len(fake.calls) > asked
    text = run(tmp_path, world(), status_metrics_cache_seconds=0).stdout
    assert text.startswith("GOALS  due 2026-12-15 15:30") and "G3 VM utilization" in text
    assert "\n1. stable Core release PR open to GitHub publication" in text
    assert "\n5b. stable Core releases and builds published on GitHub per working hour" in text
    assert "outside this clock" in text and data["metrics"][0]["title"] in text
    assert [g["key"] for g in data["goals"]] == ["g1", "g2", "g3"] and data["goals"][2]["window_24h"][-1]["host"] == "total"


def test_recent_legacy_cache_cannot_keep_the_inaccurate_stable_metric_title(tmp_path):
    fake = world()
    assert run(tmp_path, fake).exit_code == 0
    path = next(tmp_path.rglob("status-metrics.json"))
    saved = json.loads(path.read_text())
    del saved["stable_metrics"]
    saved["metrics"]["metrics"][0]["title"] = "request to published build (median of last 10)"
    path.write_text(json.dumps(saved))

    result = run(tmp_path, fake, "--format", "json")
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["metrics"][0]["title"].startswith("stable Core release PR open")


def test_a_failed_read_is_unknown_and_not_cached(tmp_path):
    fake = world()
    fake.on("q=is:pr is:merged", 502)
    data = json.loads(run(tmp_path, fake, "--format", "json").stdout)
    assert data["unknown"] and data["unknown"][0].startswith("merged pull requests:")
    asked = len(fake.calls)
    run(tmp_path, fake, "--format", "json")
    assert len(fake.calls) > asked


def test_metrics_is_a_view_of_its_own(tmp_path):
    assert run(tmp_path, world(), "--prs").exit_code == 2 and run(tmp_path, world(), "--stats").exit_code == 2


# ----------------------------------------------------------------------------- the goals
def test_g1_counts_an_rc_only_when_published_pypi_and_testflight_are_all_there_and_ends_at_the_latest():
    ups = {("heinzel", "1.2.0"): iso(30 * H - 2 * M), ("heinzel", "1.1.0"): iso(6 * 86400 - 20 * M)}
    flight = {"1.2.0": iso(30 * H - 12 * M)}
    got = metrics.build(NODES, RELEASES, CORE, NOW, gate=GATE, pypi=lambda n, v: ups.get((n, v), ""), testflight=lambda v: flight.get(v, ""))
    g1 = got.goals[0]
    assert (g1.label, g1.target, g1.stretch) == ("G1", 30.0, 20.0) and "upload accepted" in g1.notes[0]
    new, old = g1.samples[0], g1.samples[1]
    assert (new.id, new.complete, new.minutes) == ("v1.2.0", True, 52.0)  # opened 30 h 40 min ago, TestFlight (29 h 48 min ago) the latest of the three
    assert old.id == "v1.1.0" and old.complete is False and old.note == "waiting for TestFlight" and old.minutes == 60.0
    assert (g1.latest, g1.median5, g1.n, g1.met) == (52.0, 52.0, 1, False) and g1.stretch_met is False and "NOT MET" in g1.line()


def test_g1_without_any_complete_sample_says_so_and_counts_the_incomplete_ones():
    g1 = metrics.build(NODES, RELEASES, CORE, NOW, gate=GATE, pypi=pypi_none).goals[0]
    assert g1.n == 2 and any("no sample is complete yet" in n for n in g1.notes) and g1.met is False


def test_g2_plugin_merge_to_the_wheel_on_pypi():
    plugin = [node("heinzel-plugins", 7, 3 * H, 2 * H, title="fix(sm): faster tab (0.4.3)"), node("heinzel-plugins", 8, 3 * H, 2 * H, title="fix(ci): no version here"),
              node("heinzel-plugins", 9, 2 * H, H, title="feat(sm): newer (0.4.4)")]
    ups = {("heinzel-sm", "0.4.3"): iso(2 * H - 6 * M), ("heinzel-sm", "0.4.4"): iso(H - 14 * M)}
    got = metrics.build(plugin, [], CORE, NOW, gate=GATE, plugins_repo=f"{OWNER}/heinzel-plugins", pypi=lambda n, v: ups.get((n, v), ""))
    g2 = got.goals[1]
    assert [(s.id, s.minutes) for s in g2.samples] == [("heinzel-sm 0.4.4 (#9)", 14.0), ("heinzel-sm 0.4.3 (#7)", 6.0)]
    assert (g2.latest, g2.median5, g2.target, g2.met) == (14.0, 10.0, 10.0, True) and g2.stretch == 5.0 and g2.stretch_met is False


def runner_data():
    return {"runners": [{"name": "ghr-mini-1-20261201-000000", "status": "online", "busy": False}],
            "jobs_now": [], "jobs_24h": {"jobs": [{"runner": "ghr-air-1-20261201-000000", "host": "air", "started": iso(40 * M), "minutes": 20.0, "hosted": False},
                                                  {"runner": "ghr-air-2-20261201-000000", "host": "air", "started": iso(0), "minutes": 5.0, "hosted": True}]}}


def test_g3_working_hours_clipping_and_the_hourly_store():
    start = datetime(2026, 12, 13, 5, 0, tzinfo=goals_tz()).timestamp()
    segments = goals.working_segments(start, start + 4 * H)
    assert segments == [(start + 2 * H, start + 4 * H)]  # 07:00 Berlin onwards
    assert goals.working_segments(start - 7 * H, start - 3 * H) == [(start - 7 * H, start - 6 * H)]  # 22:00-02:00 the day before: only 22-23 counts
    host, began = goals.runner_start("ghr-mini-pro-2-20261213-150126")
    assert host == "mini-pro" and datetime.fromtimestamp(began, goals_tz()).hour == 15 and goals.runner_start("odd") == ("", None)


def goals_tz():
    return goals.BERLIN


def test_g3_utilization_per_host_total_idle_cores_and_samples_kept():
    noon = datetime(2026, 12, 13, 12, 0, tzinfo=goals.BERLIN).timestamp()
    runners = {"runners": [{"name": "ghr-mini-1-20261213-110000", "status": "online"}], "jobs_now": [{"runner": "ghr-mini-1-20261213-110000", "elapsed_minutes": 10.0}],
               "jobs_24h": {"jobs": [{"runner": "ghr-air-1-20261213-110000", "started": "2026-12-13T10:10:00Z", "minutes": 30.0, "hosted": False},
                                     {"runner": "ghr-air-1-20261213-110000", "started": "2026-12-13T10:50:00Z", "minutes": 10.0, "hosted": True}]}}
    store: dict = {}
    goal = goals.g3(runners, noon, 4, store)
    air, mini, total = goal.window_24h
    assert (air.host, air.up_minutes, air.job_minutes, air.utilization) == ("air", 40.0, 30.0, 75.0)  # created 11:00 Berlin = 10:00Z, last job ends 10:40Z
    assert (mini.up_minutes, mini.job_minutes) == (60.0, 10.0) and mini.idle_core_minutes == 200.0
    assert total.host == "total" and total.up_minutes == 100.0 and total.job_minutes == 40.0 and total.utilization == 40.0
    assert goal.met is False and goal.latest == 40.0 and goal.target == 70.0 and "NOT MET" in goal.line()
    assert any(s.id.startswith("hour ") for s in goal.samples) and store
    kept = dict(store)
    assert goals.g3(None, noon, 4, store).met is None and store == kept  # unreadable runners: no figure, the history stays
    empty = goals.g3({"runners": [], "jobs_now": [], "jobs_24h": {"jobs": []}}, noon, 4, {})
    assert empty.latest is None and empty.met is None


def test_the_sample_file_survives_a_restart_and_a_broken_file_is_empty(tmp_path):
    path = tmp_path / "samples.json"
    assert goals.load(path) == {"g1": {}, "g2": {}, "g3": {}}
    path.write_text("not json")
    assert goals.load(path) == {"g1": {}, "g2": {}, "g3": {}}
    goals.save(path, {"g1": {"v1": {"order": "2026-12-13T00:00:00Z", "pypi": "x"}}, "g2": {}, "g3": {}})
    assert goals.load(path)["g1"]["v1"]["pypi"] == "x"
    many = {f"t{i}": {"order": f"2026-12-13T00:{i:02d}:00Z"} for i in range(goals.KEPT + 5)}
    goals.save(path, {"g1": many, "g2": {}, "g3": {}})
    assert len(goals.load(path)["g1"]) == goals.KEPT and "t64" in goals.load(path)["g1"]


def test_pypi_upload_takes_the_latest_file_time_and_says_nothing_when_pypi_has_none(monkeypatch):
    import io
    import urllib.error

    body = json.dumps({"urls": [{"upload_time_iso_8601": "2026-12-13T07:22:44.051378Z"}, {"upload_time_iso_8601": "2026-12-13T07:22:45.371518Z"}]})
    monkeypatch.setattr(goals.urllib.request, "urlopen", lambda url, timeout: io.StringIO(body))
    assert REAL_PYPI("heinzel-sm", "0.4.2") == "2026-12-13T07:22:45.371518Z"

    def missing(url, timeout):
        raise urllib.error.URLError("404")

    monkeypatch.setattr(goals.urllib.request, "urlopen", missing)
    assert REAL_PYPI("heinzel-sm", "9.9.9") == ""


def test_runner_names_with_an_impossible_date_and_vms_without_a_start_are_skipped():
    assert goals.runner_start("ghr-air-1-20261399-250000") == ("air", None)
    assert goals.vm_intervals({"jobs_24h": {"jobs": [{"runner": "weird", "started": iso(H), "minutes": 5.0}]}, "runners": []}, NOW) == []
    assert goals.minutes_between("2026-12-13T10:00:00Z", "2026-12-13T09:00:00Z") is None


def test_the_stable_release_lead_and_the_range_medians_of_the_goals():
    got = metrics.build(NODES, RELEASES, CORE, NOW, gate=GATE, pypi=pypi_none)
    stable = {m.key: m for m in got.metrics}["release_lead"]
    assert stable.target == 60.0 and stable.label == "1b" and stable.unit == "min"
    assert stable.n == 0 and stable.value is None  # the two merges of the last 24 h are in no release yet
    assert stable.week == 10.0  # 7 days: #6 -> v1.1.0 in 10 min, #5 -> v1.2.0 in 5 min, #3 -> v1.2.0 in about 42 h
    ups = {("heinzel", "1.2.0"): iso(30 * H - 2 * M), ("heinzel", "1.1.0"): iso(6 * 86400 - 20 * M)}
    flight = {"1.2.0": iso(30 * H - 12 * M), "1.1.0": iso(6 * 86400 - 30 * M)}
    g1 = metrics.build(NODES, RELEASES, CORE, NOW, gate=GATE, pypi=lambda n, v: ups.get((n, v), ""), testflight=lambda v: flight.get(v, "")).goals[0]
    assert g1.medians["7d"] == 61.0 and g1.medians["30d"] == 61.0 and set(g1.medians) == {"7d", "30d", "90d"}  # 52 and 70 min


def test_g3_counts_only_the_slots_a_host_offered_and_shows_the_raw_figure():
    noon = datetime(2026, 12, 13, 12, 0, tzinfo=goals.BERLIN).timestamp()
    quarters = [f"2026-12-13T10:{m:02d}:00Z" for m in (0, 15, 30, 45)]  # the hour before noon Berlin
    mini = {"name": "mini", "label": "mini", "slots": 2, "availability": "idle", "reasons": [],
            "history": [{"at": q, "slots": 2, "available": 2, "used": 1, "busy": 1} for q in quarters]}
    air = {"name": "air", "label": "air", "slots": 2, "availability": "gated", "reasons": ["AC: on battery"],
           "history": [{"at": q, "slots": 2, "available": 0, "used": 0, "busy": 0} for q in quarters]}
    jobs = [{"runner": "ghr-mini-1-20261213-110000", "started": "2026-12-13T10:00:00Z", "minutes": 30.0, "hosted": False}]
    runners = {"runners": [], "jobs_now": [], "jobs_24h": {"jobs": jobs}, "hosts": [mini, air]}
    rows = {r.host: r for r in goals.g3(runners, noon, 4, {}).window_1h}
    assert (rows["mini"].offered_minutes, rows["mini"].raw_minutes, rows["mini"].job_minutes) == (120.0, 120.0, 30.0)
    assert rows["mini"].utilization == 25.0 and rows["mini"].utilization_raw == 25.0
    assert (rows["air"].offered_minutes, rows["air"].raw_minutes, rows["air"].utilization, rows["air"].utilization_raw) == (0.0, 120.0, None, 0.0)
    assert rows["total"].utilization == 25.0 and rows["total"].raw_minutes == 240.0 and rows["total"].utilization_raw == 12.5  # air's gated hour is out of the main figure only
    goal = goals.g3(runners, noon, 4, {})
    assert "raw, all slots" in goal.raw_line() and goal.window_1h[-1].host == "total"


def test_g3_gaps_count_as_offered_unless_a_reason_is_logged():
    noon = datetime(2026, 12, 13, 12, 0, tzinfo=goals.BERLIN).timestamp()  # the host has no sample in the hour
    segments = goals.working_segments(noon - 3600, noon)
    free = {"label": "air", "slots": 2, "availability": "idle", "reasons": [], "history": []}
    down = {**free, "availability": "offline", "reasons": ["supervisor down"]}
    assert goals.offered_of(free, noon - 3600, noon, noon, segments) == (120.0, 120.0)  # no reason logged: offered (the number is not flattered)
    assert goals.offered_of(down, noon - 3600, noon, noon, segments) == (0.0, 120.0)  # a logged reason: not offered
    assert goals.offered_of({"label": "x"}, noon - 3600, noon, noon, segments) is None  # slots unknown: the up-minutes stay


# ----------------------------------------------------------------------------- G1 rc samples and upload accepted, job wait for a runner
def test_g1_includes_rc_samples_and_a_second_line_for_the_upload_accepted():
    rc_tag = "v1.3.0rc1"
    releases = [release(rc_tag, 10 * M), *RELEASES]
    ups = {("heinzel", "1.3.0rc1"): iso(30 * M)}
    flight = {"1.3.0rc1": iso(12 * M)}
    got = metrics.build(NODES, releases, CORE, NOW, gate=GATE, pypi=lambda n, v: ups.get((n, v), ""), testflight=lambda v: flight.get(v, ""),
                        accepted=lambda v: iso(40 * M) if v == "1.3.0rc1" else "", started=lambda tag, published: iso(84 * M) if tag == rc_tag else "")
    g1 = got.goals[0]
    first = g1.samples[0]
    assert (first.id, first.complete, first.minutes, first.accepted) == (rc_tag, True, 74.0, iso(40 * M))  # request 84 min ago; the release published 10 min ago is the latest
    text = "\n".join(got.render())
    assert "(upload accepted)" in text and "   44.0 min" in text and "v1.3.0rc1" in text
    assert "build in the TestFlight internal group" in g1.title
    store = {rc_tag: {"start": iso(93 * M)}}  # an older kept start is replaced by the RC clock
    again = goals.g1([], [releases[0]], store, lambda n, v: iso(30 * M), lambda v: iso(12 * M), lambda nodes, tag: None, 5, NOW, started=lambda t, p: iso(84 * M))
    assert again.samples[0].start == iso(84 * M)


def test_the_rc_view_names_each_time_by_what_it_measures():
    from steuermaschine_heinzel.native.release_lib import ios, rc

    assert ios.accepted_at({"phases": {"upload_end": "a", "listed": "b"}}) == "b" and ios.accepted_at({"phases": {"upload_end": "a"}}) == "a"
    assert ios.accepted_at({}) == "" and ios.accepted_at(None) == ""
    view = rc.RcView(newest=rc.Rc(tag="v1.3.0rc1", version="1.3.0rc1", start=iso(84 * M), start_kind="request", end=iso(12 * M), minutes=72.0, published=True,
                                  upload_accepted=iso(40 * M), stages=[rc.Stage(name="TestFlight build in internal group", done=True, at=iso(12 * M))]))
    text = "\n".join(view.render())
    assert "TestFlight accepted the upload" in text and "(44.0 min after the start)" in text and "TestFlight upload accepted" not in text
    assert "TestFlight build in internal group" in text


def test_job_wait_for_a_runner_median_and_p90_for_one_and_24_hours():
    jobs = [{"started": iso(10 * M), "wait_minutes": 0.5, "hosted": False}, {"started": iso(20 * M), "wait_minutes": 2.5, "hosted": False},
            {"started": iso(30 * M), "wait_minutes": 0.5, "hosted": False}, {"started": iso(5 * H), "wait_minutes": 10.0, "hosted": False},
            {"started": iso(M), "wait_minutes": 50.0, "hosted": True}, {"started": iso(M), "wait_minutes": None, "hosted": False},
            {"started": iso(30 * H), "wait_minutes": 99.0, "hosted": False}]
    wait = goals.runner_wait({"jobs_24h": {"jobs": jobs}}, NOW)
    assert wait.hour == {"n": 3, "median": 0.5, "p90": 2.5} and wait.day == {"n": 4, "median": 1.5, "p90": 10.0}
    line = wait.line()
    assert "last 1 h median 0.5, p90 2.5 min (n=3)" in line and "last 24 h median 1.5, p90 10.0 min (n=4)" in line and "target median <= 1 min" in line and line.endswith("NOT MET")
    assert goals.runner_wait(None, NOW) is None
    empty = goals.runner_wait({"jobs_24h": {"jobs": []}}, NOW)
    assert empty.line().endswith("NO DATA") and "median -, p90 -" in empty.line()
    ok = goals.runner_wait({"jobs_24h": {"jobs": jobs[:1]}}, NOW)
    assert ok.line().endswith("MET") and not ok.line().endswith("NOT MET")
    got = metrics.build(NODES, RELEASES, CORE, NOW, gate=GATE, pypi=pypi_none, runners={"runners": [], "jobs_now": [], "jobs_24h": {"jobs": jobs}})
    assert got.runner_wait == wait and any(line.startswith("job wait for a runner") for line in got.render())


def test_g1_retains_only_version_bound_requests_across_a_journal_outage(tmp_path):
    from steuermaschine_heinzel.native.release_lib import rc

    candidate = release("v1.3.0rc1", 10 * M)
    tags = [(candidate.tag, candidate.published_at)]
    samples = tmp_path / "samples.json"
    store = {"g1": {candidate.tag: {"start": iso(12 * M), "request_start": iso(40 * M)}}, "g2": {}, "g3": {}}

    def collect(requests):
        goals.retain_requests(store["g1"], requests, tags)
        view = goals.g1([], [candidate], store["g1"], lambda *_: iso(12 * M), lambda _: iso(11 * M),
                        lambda *_: None, 10, NOW, started=lambda tag, published: rc.requested_at(requests, goals.parse(published), tag))
        goals.save(samples, store)
        return view

    # Neither a bare old start nor a receipt estimate can turn into a verified request on reload.
    assert collect([]).latest is None
    assert collect([{"version": "1.3.0rc1", "at": iso(30 * M), "estimated": True}]).latest == 20
    store = goals.load(samples)
    assert collect([]).latest is None
    assert collect([{"version": "1.3.0rc1", "at": iso(60 * M)}]).latest == 50
    store = goals.load(samples)
    requests = []
    after = collect(requests)
    assert after.latest == 50 and after.met is False
    assert rc.requested_at(requests, NOW, candidate.tag) == iso(60 * M)
    assert goals.load(samples)["g1"][candidate.tag]["start"] == iso(60 * M)

    # Republishing the same tag invalidates the old start before retention can rebind it.
    candidate = release(candidate.tag, 5 * M)
    tags = [(candidate.tag, candidate.published_at)]
    store = goals.load(samples)
    stale = [{"version": "1.3.0rc1", "at": iso(minutes * M)} for minutes in (60, 10)]
    # Even outside the newly fetched G1 stages, the retained sample must lose its old start immediately.
    goals.retain_requests(store["g1"], stale.copy(), tags)
    assert not store["g1"][candidate.tag].get("start")
    store = goals.load(samples)
    for _ in range(2):
        assert collect(stale.copy()).latest is None
        store = goals.load(samples)
        assert "request_start" not in store["g1"][candidate.tag]
    assert collect([*stale, {"version": "1.3.0rc1", "at": iso(9 * M)}]).latest == 4
    store = goals.load(samples)
    assert collect(stale.copy()).latest == 4
