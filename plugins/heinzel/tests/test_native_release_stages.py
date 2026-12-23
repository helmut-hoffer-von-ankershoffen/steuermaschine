"""The stage table of `sm why VERSION`: pure rows from facts, the recorded rows that outlive expired runs, the LIVE-OK mark."""

import contextlib
import inspect
import json

import pytest

from steuermaschine.testing import FakeCommands
from steuermaschine_heinzel.native import release_stages as st


def run(a, b, conclusion="success", jobs=None):
    return {"createdAt": f"2026-11-22T{a}Z", "updatedAt": f"2026-11-22T{b}Z", "conclusion": conclusion, **({"jobs": jobs} if jobs else {})}


FACTS = st.Facts(
    ci=[run("03:00:00", "03:20:00"), run("03:01:00", "03:30:00")],
    merged_at="2026-11-22T03:35:00Z",
    released_at="2026-11-22T04:13:00Z",
    pypi=run("04:15:00", "04:16:00"),
    compose=run("04:15:30", "04:20:00"),
    acceptance=run(
        "04:20:00",
        "04:46:00",
        jobs=[
            {"name": "web", "startedAt": "2026-11-22T04:21:00Z", "completedAt": "2026-11-22T04:40:00Z", "conclusion": "success"},
            {"name": "core", "startedAt": "2026-11-22T04:21:00Z", "completedAt": "2026-11-22T04:46:00Z", "conclusion": "success"},
        ],
    ),
    live_at="2026-11-22T04:50:00Z",
    ios={"started": 1795322400.0, "at": "2026-11-22T05:10:00+00:00", "clean": True},
)


def test_every_stage_has_its_row_with_durations_and_one_row_per_shard():
    rows = {r.name: r for r in st.stage_rows(FACTS)}
    assert rows["candidate CI"].seconds == 30 * 60 and rows["merge"].seconds == 5 * 60 and rows["tag and release"].seconds == 38 * 60
    assert rows["PyPI"].seconds == 60 and rows["compose"].seconds == 270 and rows["acceptance"].seconds == 26 * 60
    assert rows["  shard web"].seconds == 19 * 60 and rows["  shard core"].seconds == 25 * 60
    assert rows["Mini follow"].seconds == 4 * 60 and rows["Mini follow"].result == "LIVE-OK" and rows["iOS (TestFlight)"].result == "clean"


def test_the_total_runs_from_the_first_start_to_live_ok_and_renders_in_the_table():
    rows = st.stage_rows(FACTS)
    assert st.total_seconds(rows) == 110 * 60  # 03:00 to 04:50
    assert st.render(rows)[-1].startswith("TOTAL cut to LIVE-OK") and "110m00s" in st.render(rows)[-1]
    assert any("shard core" in line and "25m00s" in line for line in st.render(rows))


def test_hosted_acceptance_does_not_supply_a_missing_live_timestamp():
    rows = [st.Stage(name="candidate CI", start="2026-11-27T23:55:47Z"),
            st.Stage(name="acceptance", end="2026-11-28T02:52:50Z", result="success"),
            st.Stage(name="Mini follow", start="2026-11-28T02:52:50Z"),
            st.Stage(name="iOS (TestFlight)", end="2026-11-28T05:00:00Z", result="clean")]
    out = st.render(rows)
    assert out[-2].startswith("TOTAL cut to hosted acceptance") and out[-2].endswith("177m03s")
    assert out[-1].startswith("TOTAL cut to LIVE-OK") and out[-1].endswith("?")
    assert st.total_seconds(rows) is None
    rows[1].result = "in_progress"
    assert not any("TOTAL cut to hosted acceptance" in line for line in st.render(rows))
    assert st.total_seconds(rows[1:]) is None


def test_a_missing_fact_is_a_dash_not_a_failure():
    rows = st.stage_rows(st.Facts(ci=[], merged_at="", released_at="", pypi=None, compose=None, acceptance=None, live_at="", ios=None))
    assert all(r.seconds is None for r in rows) and st.total_seconds(rows) is None
    assert all("-" in line for line in st.render(rows)[:-1])


def test_the_record_keeps_rows_and_the_live_mark(tmp_path):
    rows = st.stage_rows(FACTS)
    st.mark_live(tmp_path, "0.9.54", 1795320000.0)
    saved = st.read_record(tmp_path, "0.9.54")
    assert saved["live_at"].endswith("Z")
    st.mark_live(tmp_path, "0.9.54", 1795321000.0)
    st.record(tmp_path, "0.9.54", rows, "")  # a concurrent status read may have started before LIVE-OK
    again = st.read_record(tmp_path, "0.9.54")
    assert [r["name"] for r in again["stages"]] == [r.name for r in rows] and again["live_at"] == saved["live_at"]


def test_why_version_prints_the_stage_table(monkeypatch):
    from steuermaschine_heinzel.native import why_subject
    from steuermaschine_heinzel.native.release_read import ReleaseStatus

    out = why_subject.WhyRelease(version="0.9.54", status=ReleaseStatus(active=False), stages=st.stage_rows(FACTS)).render()
    assert "STAGES" in out and any("candidate CI" in line for line in out) and out[-1].lstrip().startswith("TOTAL")
    monkeypatch.setattr(why_subject, "world", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert why_subject.stage_table("0.9.54") == []


def test_the_core_release_window_opens_at_the_cut_and_closes_only_for_its_version(tmp_path):
    st.open_window("0.9.56", 1795320000.0, tmp_path)
    path = st.window_path(tmp_path)
    opened = json.loads(path.read_text())
    assert opened == {"version": "0.9.56", "opened": "2026-11-22T04:00:00Z"}
    st.open_window("0.9.56", 1795329999.0, tmp_path)  # a later resume keeps the time of the cut
    assert json.loads(path.read_text()) == opened
    st.close_window("0.9.55", tmp_path)
    assert path.is_file()
    st.close_window("0.9.56", tmp_path)
    assert not path.exists()


def test_the_driver_holds_the_window_from_an_unfinished_resume_to_live_ok(monkeypatch, tmp_path):
    from steuermaschine_heinzel.native import release

    params = inspect.signature(release.release_resume).parameters
    options = {n: getattr(p.default, "default", p.default) for n, p in params.items() if n not in ("version", "live")}
    seen: list[str] = []
    monkeypatch.setattr(st, "open_window", lambda v, now, home=None: seen.append(f"open {v}"))
    monkeypatch.setattr(st, "close_window", lambda v, home=None: seen.append(f"close {v}"))
    monkeypatch.setattr(st, "mark_live", lambda *a: seen.append("live"))
    monkeypatch.setattr(release, "runner", lambda: type("Runner", (), {})())
    monkeypatch.setattr(release.wire, "require_records", lambda: None)  # a records checkout is set elsewhere; alone this test has none
    monkeypatch.setattr(release, "run", lambda module, argv, *, before_actions: before_actions() or (0, [], []))
    monkeypatch.setattr(release, "world", lambda: type("W", (), {"now": lambda self: 1.0, "state_dir": tmp_path, "commands": FakeCommands()})())
    monkeypatch.setattr(release.release_ios, "stage", lambda w, v: [])
    monkeypatch.setattr(release.mini, "held_back", lambda gh, version: "")  # a release, not a candidate
    monkeypatch.setattr(release.mini, "update", lambda w, v: type("P", (), {"render": lambda self: ["LIVE-OK " + v], "exit_code": 0, "live": True})())
    receipts = {"finished": False}
    monkeypatch.setattr(release, "receipt_of", lambda module, v: ("candidate", dict(receipts)))
    done = release.ReleaseRun(action="resume", version="0.9.56", exit=0, stopped="", steps=[], stands="tail", finished=True, accepted=True)
    monkeypatch.setattr(release, "outcome", lambda *a: done)
    release.release_resume("0.9.56", **options, live=True)
    assert seen == ["open 0.9.56", "live", "close 0.9.56"]
    seen.clear()
    receipts["finished"] = True  # resuming a finished release opens nothing
    done.accepted = False
    release.release_resume("0.9.56", **options, live=False)
    assert seen == ["close 0.9.56"]  # finished without an acceptance: no LIVE-OK will come
    seen.clear()
    receipts["finished"], done.finished = False, False
    paused = {"pause": True}
    monkeypatch.setattr(release, "run", lambda module, argv, *, before_actions: before_actions() or (0 if paused["pause"] else 1, [], []))
    release.release_resume("0.9.56", **(options | paused), live=False)
    assert seen == ["close 0.9.56"]  # paused: the follower may swap the tool, a resume opens the window again
    seen.clear()
    paused["pause"] = False
    release.release_resume("0.9.56", **(options | {"pause": True}), live=False)
    assert seen == []  # a refused pause keeps the window


def test_a_corrupt_window_file_is_rewritten_and_never_stops_a_resume(tmp_path):
    path = st.window_path(tmp_path)
    path.parent.mkdir(parents=True)
    for junk in ("{not json", "[1, 2]", ""):
        path.write_text(junk)
        assert st.open_window("0.9.60", 1_000_000.0, tmp_path) is True
        assert json.loads(path.read_text())["version"] == "0.9.60"
    assert st.open_window("0.9.60", 2_000_000.0, tmp_path) is False  # a resume of the same release keeps its time


class FakeWorld:
    """gh_json answers by the subcommand; a value that is an exception is raised."""

    repo = "owner/core"

    def __init__(self, state_dir, answers):
        self.state_dir, self.answers = state_dir, answers

    def gh_json(self, argv, timeout=0):
        answer = self.answers.get(argv[0], None)
        if isinstance(answer, Exception):
            raise answer
        return answer(argv) if callable(answer) else answer


def test_a_bad_timestamp_is_unknown_not_a_crash():
    assert st.parse("not a time") is None and st.parse("") is None
    assert st.Stage(name="x", start="bad", end="2026-11-22T03:00:00Z").seconds is None


def test_run_view_reads_only_integer_run_ids_and_survives_a_failed_call(tmp_path):
    good = FakeWorld(tmp_path, {"run": {"conclusion": "success"}})
    assert st.run_view(good, "o/r", None) is None and st.run_view(good, "o/r", "7") is None
    assert st.run_view(good, "o/r", 7) == {"conclusion": "success"}
    assert st.run_view(FakeWorld(tmp_path, {"run": RuntimeError("down")}), "o/r", 7) is None
    assert st.run_view(FakeWorld(tmp_path, {"run": ["not", "a", "dict"]}), "o/r", 7) is None


def test_pull_request_facts_pick_the_ci_runs_of_the_release_pr_head(tmp_path):
    def answer(argv):
        if argv[0] == "pr":
            return [{"title": "chore: v0.9.54", "headRefOid": "abc", "mergedAt": "2026-11-22T03:35:00Z"}]
        return [{"workflowName": "CI", "createdAt": "x"}, {"workflowName": "CodeQL"}]

    w = FakeWorld(tmp_path, {"pr": answer, "run": answer})
    runs, merged = st.pull_request_facts(w, "0.9.54")
    assert runs == [{"workflowName": "CI", "createdAt": "x"}] and merged == "2026-11-22T03:35:00Z"
    assert st.pull_request_facts(FakeWorld(tmp_path, {"pr": []}), "0.9.54") == ([], "")
    assert st.pull_request_facts(FakeWorld(tmp_path, {"pr": RuntimeError("down")}), "0.9.54") == ([], "")


def test_released_at_reads_the_publish_time_or_nothing(tmp_path):
    assert st.released_at(FakeWorld(tmp_path, {"release": {"publishedAt": "2026-11-22T04:13:00Z"}}), "0.9.54") == ("2026-11-22T04:13:00Z", "")
    assert st.released_at(FakeWorld(tmp_path, {"release": RuntimeError("none")}), "0.9.54") == ("", "")


def test_gather_keeps_the_recorded_row_of_an_expired_run(tmp_path):
    recorded = [r for r in st.stage_rows(FACTS)]
    st.record(tmp_path, "0.9.54", recorded, "2026-11-22T04:50:00Z")
    rows = st.gather(FakeWorld(tmp_path, {}), "0.9.54", {"pypi_run_id": 5})
    by_name = {r.name: r for r in rows}
    assert by_name["PyPI"].start == "2026-11-22T04:15:00Z" and by_name["candidate CI"].end.endswith("03:30:00Z")
    assert st.read_record(tmp_path, "0.9.54")["live_at"] == "2026-11-22T04:50:00Z"


def test_read_only_gather_does_not_create_stage_record(tmp_path):
    st.gather(FakeWorld(tmp_path, {}), "0.9.54", {}, persist=False)
    assert not st.record_path(tmp_path, "0.9.54").exists()


def test_a_withdrawal_closes_the_window_and_clears_what_a_fresh_cut_must_not_find(monkeypatch):
    from steuermaschine_heinzel.native import release

    params = inspect.signature(release.release_resume).parameters
    options = {n: getattr(p.default, "default", p.default) for n, p in params.items() if n not in ("version", "live")}
    options |= {"withdraw": True, "reason": "the owner holds this release"}
    seen: list[str] = []
    busy = {"on": False}

    class Store:
        @contextlib.contextmanager
        def lock(self, name):
            if busy["on"]:
                raise release.Busy(name)
            seen.append(f"lock {name}")
            yield

    code = {"exit": 0}
    monkeypatch.setattr(release, "runtime", lambda: type("R", (), {"providers": type("P", (), {"store": Store()})()})())
    monkeypatch.setattr(st, "close_window", lambda v, home=None: seen.append(f"close {v}"))
    monkeypatch.setattr(release, "runner", lambda: type("Runner", (), {})())
    monkeypatch.setattr(release, "run", lambda module, argv, *, before_actions: seen.append(" ".join(argv)) or (code["exit"], [], []))
    monkeypatch.setattr(release, "receipt_of", lambda module, v: ("none", {}))
    monkeypatch.setattr(release, "after_drop", lambda v, lines: [*lines, f"note: cut state of {v} archived"])
    done = release.release_resume("0.9.77", **options, live=False)
    assert seen == ["lock release.cut.0.9.77", "0.9.77 --withdraw --reason the owner holds this release", "close 0.9.77"]
    assert done.action == "withdraw" and done.lines == ["note: cut state of 0.9.77 archived"]
    seen.clear()
    code["exit"] = 1  # refused: the window and the cut state stay
    assert release.release_resume("0.9.77", **options, live=False).lines == [] and not any(line.startswith("close") for line in seen)
    busy["on"] = True
    with pytest.raises(release.Refuse, match="nothing was withdrawn"):
        release.release_resume("0.9.77", **options, live=False)


def part(name, a, b, conclusion="success", **more):
    return {"name": name, "startedAt": f"2026-12-11T{a}Z", "completedAt": f"2026-12-11T{b}Z" if b else "0001-01-01T00:00:00Z",
            "conclusion": conclusion, **more}


def hosted(status="completed", extra=(), shard=None):
    """The shape of release-tail.yml's run 48790264924 (0.9.83): one run, PyPI and compose are steps of its first job."""
    steps = [part("Publish the exact GitHub release bytes to PyPI", "13:15:56", "13:17:44"),
             part("Verify PyPI serves the tag's exact Core wheel before composition", "13:17:44", "13:17:45"),
             part("Compose the standard app from the verified Core wheel", "13:17:46", "13:17:49"),
             part("Bind the bytes acceptance proves (GitHub wheel equal to PyPI)", "13:17:49", "13:23:24")]
    jobs = [part("Publish Core and compose v0.9.83", "13:15:47", "13:23:27", steps=steps),
            part("Published-build acceptance / Acceptance pins", "13:23:40", "13:23:50"),
            shard or part("Published-build acceptance / Acceptance shard (macos-latest, public)", "13:27:18", "13:32:24"), *extra]
    return {"status": status, "jobs": jobs}


def hosted_world(tmp_path, view, listed=None):
    def runs(argv):
        if argv[1] == "list":
            return listed if listed is not None else [
                {"databaseId": 1, "displayTitle": "Release tail v0.9.83", "createdAt": "2026-12-11T01:00:00Z"},
                {"databaseId": 2, "displayTitle": "Release tail v0.9.83", "createdAt": "2026-12-11T13:15:43Z"},
                {"databaseId": 3, "displayTitle": "Release tail v0.9.84", "createdAt": "2026-12-12T00:00:00Z"}]
        return view if argv[2] == "2" else None

    return FakeWorld(tmp_path, {"run": runs, "pr": [], "release": {}})


@pytest.mark.parametrize("receipt", [{}, {"hosted_tail": True, "hosted_tail_run": 2, "acceptance_run": 2}])
def test_the_stages_of_a_hosted_tail_come_from_its_one_run(tmp_path, receipt):
    rows = {r.name: r for r in st.gather(hosted_world(tmp_path, hosted()), "0.9.83", receipt, persist=False)}
    assert (rows["PyPI"].result, rows["PyPI"].seconds) == ("success", 109)
    assert (rows["compose"].result, rows["compose"].seconds) == ("success", 338)
    assert (rows["acceptance"].result, rows["acceptance"].seconds) == ("success", 524)
    assert rows["  shard Acceptance pins"].seconds == 10 and rows["Mini follow"].start == "2026-12-11T13:32:24Z"


def test_a_running_or_failed_hosted_tail_claims_no_finish_it_does_not_have(tmp_path):
    def acceptance(run):
        return next(r for r in st.gather(hosted_world(tmp_path, run), "0.9.83", {}, persist=False) if r.name == "acceptance")

    between = acceptance(hosted("in_progress"))  # the listed jobs are done, later shards are not listed yet
    assert (between.result, between.end) == ("in_progress", "")
    recorded = hosted("in_progress", extra=[part("Record release/acceptance", "13:32:47", "13:32:54")])
    assert acceptance(recorded).result == "success"
    name = "Published-build acceptance / Acceptance shard (macos-latest, public)"
    assert acceptance(hosted(shard=part(name, "13:27:18", "13:32:24", "failure"))).result == "failure"
    running = acceptance(hosted("in_progress", shard=part(name, "13:27:18", "", "")))
    assert (running.result, running.end) == ("in_progress", "")


def test_no_hosted_tail_run_leaves_the_stages_empty(tmp_path):
    for world in (hosted_world(tmp_path, hosted(), listed=[]), FakeWorld(tmp_path, {"run": RuntimeError("down"), "pr": [], "release": {}})):
        rows = {r.name: r for r in st.gather(world, "0.9.83", {}, persist=False)}
        assert all(not rows[n].start and not rows[n].result for n in ("PyPI", "compose", "acceptance"))
    assert st.hosted_stages({"jobs": [part("Publish Core and compose v1", "13:00:00", "13:01:00", steps=[])]})["pypi"] is None


def test_the_ios_row_has_one_row_per_receipt_phase():
    """zh04n: 0.9.95's 17 minutes before its submission file was written are explained by the phases next time."""
    phases = {"requested": "2026-11-22T05:00:00+00:00", "lock": "2026-11-22T05:00:00+00:00", "checkout": "2026-11-22T05:00:05+00:00",
              "archive_start": "2026-11-22T05:00:06+00:00", "archive_end": "2026-11-22T05:01:06+00:00", "upload_start": "2026-11-22T05:01:10+00:00",
              "upload_end": "2026-11-22T05:02:10+00:00", "listed": "2026-11-22T05:17:10+00:00"}
    rows = {r.name: r for r in st.stage_rows(st.Facts(**{**FACTS.__dict__, "ios": {**FACTS.ios, "phases": phases}}))}
    assert rows["  ios archive"].seconds == 60 and rows["  ios ASC listing"].seconds == 15 * 60 and rows["  ios lock wait"].seconds == 0
    assert rows["  ios ASC listing"].start == "2026-11-22T05:02:10Z" and rows["  ios ASC processing"].end == "" and "  ios notes" not in rows
    assert any(line.startswith("  ios ASC listing") and "15m00s" in line for line in st.render(list(rows.values())))
    assert not any(name.startswith("  ios ") for name in (r.name for r in st.stage_rows(FACTS)))  # an old receipt: no phase rows
