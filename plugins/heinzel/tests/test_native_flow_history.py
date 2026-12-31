"""`sm flow --history`: every number day by day and hour by hour, by the same functions as now; what is not known is a gap."""

import json
import os
from datetime import datetime

import flow_kit
import pytest
from coord_kit import app_runtime
from flow_kit import HOUR, MIN, NOW, ago, core, iso, line

from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native.flow_lib import at_work, catch_up, facts, history, picture, record, text
from steuermaschine_heinzel.native.status_lib.goals import BERLIN

DAY = 24 * HOUR
MEASURES = ["lead_time", "ask_to_candidate", "candidates_per_hour", "first_try_green", "bugs_open", "bugs_found_by_owner", "agents_busy", "vms_busy"]


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    folder.mkdir()
    monkeypatch.setattr(record.statedir, "root", lambda: folder)
    monkeypatch.setattr(record.statedir, "path", lambda *parts: folder.joinpath(*parts))
    return folder


def run(tmp_path, *args, code=0):
    commands = FakeCommands()
    done = invoke(app_runtime(tmp_path, commands), [*args])
    assert done.exit_code == code, done.stderr
    assert commands.calls == []  # it asks nobody
    return done


def berlin(day, clock="00:00"):
    return datetime.fromisoformat(f"2027-01-{day:02d}T{clock}").replace(tzinfo=BERLIN).timestamp()


def past(lines, days=7, beads=(), now=NOW, **more):
    rows = sorted(lines, key=lambda row: row["at"])
    return history.draw(facts.Facts(now=now, lines=rows, beads=list(beads), beads_at=now if beads else None, **more), days)


def ship(pr, begun, released, version):
    """One change of the core: its work began at BEGUN, a candidate with it was published at RELEASED."""
    return [record.line_of("checks", begun, {"repo": "core", "pr": pr}), record.line_of("main", released - 20 * MIN, {"repo": "core", "pr": pr, "title": "fix: x"}),
            record.line_of("cut", released - 10 * MIN, {"repo": "core", "version": version, "tagged": released - 9 * MIN, "holds": [pr]}),
            record.line_of("published", released, {"repo": "core", "version": version})]


OLD = line("agent", 24 * 100, agent="old", folder="/work/old", branch="fix/old")  # the record reaches back that far
OLD_RC = line("published", 24 * 99, repo="core", version="0.1.0rc1")  # and knows the candidates since then


@pytest.mark.parametrize("days", [1, 7, 30, 90])
def test_the_last_value_of_everything_is_the_one_sm_flow_shows(tmp_path, state, days):
    flow_kit.fill(state, tmp_path)
    record.append([OLD, core(30, "building", 24 * 40, branch="fix/slow"), core(30, "checks", 24 * 20), core(30, "main", 7)])
    card = json.loads(run(tmp_path, "--format", "json", "flow").stdout)
    found = json.loads(run(tmp_path, "--format", "json", "flow", "--history", "--days", str(days)).stdout)
    assert (found["format"], found["as_of"], found["days"], found["bucket"]) == (1, card["as_of"], days, "hour" if days == 1 else "day")
    assert sorted(found["measures"]) == sorted(MEASURES)  # a measure nobody measures is left out
    size = len(found["slots"])
    assert size == (24 if days == 1 else days + 1) and found["slots"][-1]["until"] == card["as_of"]
    assert all(a["until"] == b["since"] for a, b in zip(found["slots"][:-2], found["slots"][1:-1], strict=True))
    for name, row in found["measures"].items():
        assert len(row["values"]) == len(row["cases"]) == size
        assert (row["values"][-1], row["cases"][-1], row["unit"], row["target"]) == tuple(card["measures"][name][key] for key in ("now", "cases", "unit", "target")), name
    for row, station in zip(found["stations"], card["stations"], strict=True):
        assert len(row["counts"]) == len(row["minutes"]) == len(row["left"]) == size
        assert (row["id"], row["title"], row["counts"][-1], row["minutes"][-1]) == (station["id"], station["title"], station["count"], station["median_minutes"])


def test_a_day_begins_at_midnight_in_berlin():
    parts = history.slots(NOW, 7)
    assert parts[0] == (berlin(8), berlin(9)) and parts[-2] == (berlin(14), berlin(15)) and parts[-1] == (NOW - DAY, NOW)
    late, early = berlin(13, "23:30"), berlin(14, "00:30")  # the first is still the 13th there, in UTC both are
    found = past([OLD, OLD_RC, *ship(1, late - HOUR, late, "1.0.0rc1"), *ship(2, early - 2 * HOUR, early, "1.0.0rc2")]).measures["lead_time"]
    assert found.values == [None] * 5 + [60, 120, None] and found.cases == [0] * 5 + [1, 1, 0]
    winter = datetime(2026, 10, 28, 12, tzinfo=BERLIN).timestamp()
    assert [round((until - since) / HOUR) for since, until in history.slots(winter, 7)[:-1]] == [24, 24, 24, 24, 25, 24, 24]


def test_the_hours_say_what_the_card_said_then():
    at = NOW - 5.5 * HOUR
    found = past([OLD, OLD_RC, *ship(1, at - 90 * MIN, at, "1.0.0rc1")], days=1)
    assert found.bucket == "hour" and [slot.until for slot in found.slots] == [iso(NOW - n * HOUR) for n in range(23, -1, -1)]  # NOW is a full hour
    assert found.measures["lead_time"].values == [None] * 18 + [90] * 6
    assert len(history.slots(NOW + 20 * MIN, 1)) == 25


def test_nothing_is_known_before_the_record_begins_and_a_day_with_nothing_is_no_zero():
    begins = berlin(12, "10:00")
    old = record.line_of("published", begins, {"repo": "core", "version": "0.9.0rc1"})
    found = past([old, *ship(1, berlin(14, "09:00"), berlin(14, "12:00"), "1.0.0rc1")])
    assert found.since == iso(begins) == found.measures["lead_time"].since
    assert found.measures["lead_time"].values == [None] * 6 + [180, 180]  # on the 13th nothing could be installed first: no time, not 0
    assert found.measures["candidates_per_hour"].values[:-1] == [None] * 5 + [0, round(1 / 16, 2)]  # the 12th is known in part only
    assert found.measures["bugs_open"].values == [None] * 8 and found.measures["bugs_open"].since is None  # there is no copy of the tracker
    released = next(s for s in found.stations if s.id == "released")
    assert released.counts[:6] == [None] * 5 + [0]


def test_what_needs_a_candidate_begins_with_the_first_one_the_record_knows():
    """The record is older than its first candidate: that nobody noted one before is no zero."""
    merged = record.line_of("main", berlin(9, "12:00"), {"repo": "core", "pr": 7, "title": "fix: y"})
    released = record.line_of("promoted", berlin(10, "12:00"), {"repo": "sm", "version": "2.0.0", "holds": []})
    lines = [OLD, merged, released, *ship(1, berlin(12, "09:00"), berlin(12, "12:00"), "1.0.0rc1")]
    found = past(lines)
    assert found.since == iso(ago(24 * 100))
    for name in ("lead_time", "ask_to_candidate", "candidates_per_hour"):
        assert found.measures[name].since == iso(berlin(12, "11:50")), name  # its cut, ten minutes before
    assert found.measures["candidates_per_hour"].values == [None] * 5 + [0, 0, 0]
    stations = {row.id: row for row in found.stations}
    assert stations["main"].counts[:6] == [None] * 5 + [1] and stations["candidate"].counts[:5] == [None] * 5
    assert None not in stations["released"].counts and None not in stations["review"].counts  # they need none
    none = past([OLD, merged, released])
    assert none.measures["candidates_per_hour"].since is None and set(none.measures["candidates_per_hour"].values[:-1]) == {None}
    assert none.measures["lead_time"].since == iso(ago(24 * 100))  # then a release is the first that can be installed


def test_without_any_record_everything_is_a_gap(tmp_path, state):
    found = json.loads(run(tmp_path, "--format", "json", "flow", "--history").stdout)
    assert found["since"] is None and found["days"] == 7
    assert all(row["values"] == [None] * 8 and row["since"] is None for row in found["measures"].values())
    assert all(row[name] == [None] * 8 for row in found["stations"] for name in ("counts", "minutes", "left"))


def test_bugs_are_counted_at_the_end_of_a_day_and_from_the_first_that_says_who_asked():
    def bug(name, asked, closed=None, **meta):
        return {"id": name, "title": name, "issue_type": "bug", "status": "closed" if closed else "open", "created_at": iso(asked), "metadata": meta,
                **({"closed_at": iso(closed)} if closed else {})}

    beads = [bug("aaa11", berlin(7, "12:00"), berlin(13, "12:00")), bug("bbb22", berlin(10, "12:00"), via="owner"), bug("ccc33", berlin(12, "12:00"), berlin(12, "13:00"), via="work"),
             bug("ddd44", berlin(14, "23:59"), via="owner")]
    found = past([], beads=beads).measures
    assert found["bugs_open"].values == [1, 1, 2, 2, 2, 1, 2, 2] and found["bugs_open"].since == iso(berlin(7, "12:00"))
    assert found["bugs_found_by_owner"].values == [None, None, None, 0, 0, 0, 1, 1] and found["bugs_found_by_owner"].since == iso(berlin(10, "12:00"))


def test_what_was_given_up_waited_until_then():
    asked, closed = berlin(12), berlin(13, "12:00")
    beads = [{"id": "aaa11", "title": "Not needed", "issue_type": "task", "status": "closed", "created_at": iso(asked), "closed_at": iso(closed), "metadata": {}},
             {"id": "bbb22", "title": "Later", "issue_type": "task", "status": "deferred", "created_at": iso(asked), "metadata": {}}]
    pull = [record.line_of("review", berlin(14), {"repo": "core", "pr": 9}), record.line_of("closed", berlin(14, "06:00"), {"repo": "core", "pr": 9})]
    stations = {row.id: row for row in past([OLD, *pull], beads=beads).stations}
    assert stations["asked"].counts == [0, 0, 0, 0, 1, 0.5, 0, 0]  # what is put off counts at no time: since when it is, nobody says
    assert stations["review"].counts == [0, 0, 0, 0, 0, 0, 0.2, 0]


def test_a_pull_request_that_was_found_closed_later_counts_nowhere_after_its_last_step():
    """The backfill only knows that it was closed by then: it may have been so for days."""
    issue = {"id": "aaa11", "title": "A wish", "issue_type": "task", "status": "open", "created_at": iso(berlin(9)), "metadata": {}}
    steps = [record.line_of("review", berlin(11), {"repo": "core", "pr": 9}), record.line_of("checks", berlin(12), {"repo": "core", "pr": 9}),
             record.line_of("review", berlin(11), {"repo": "core", "pr": 8, "bead": "aaa11"})]
    closed = [record.line_of("closed", berlin(14), {"repo": "core", "pr": pr}) for pr in (8, 9)]
    seen, found = ({row.id: row.counts[:7] for row in past([OLD, *steps, *ends], beads=[issue]).stations} for ends in (closed, [{**row, "from": "backfill"} for row in closed]))
    assert seen["review"] == [0, 0, 0, 2, 1, 1, 0] and seen["checks"] == [0, 0, 0, 0, 1, 1, 0]
    assert found["review"] == [0, 0, 0, 1, 0, 0, 0] and found["checks"] == [0] * 7  # its review ended when its checks began
    assert seen["asked"] == found["asked"] == [0, 1, 1, 0, 0, 0, 1]


def test_history_resumes_a_checking_sibling_at_each_close():
    beads = [flow_kit.issue("aaa11", "A", 30, status="in_progress")]
    first = [core(1, "review", 18, bead="aaa11"), core(1, "checks", 17)]
    second = [core(2, "review", 8, bead="aaa11"), core(2, "checks", 7), core(2, "closed", 3)]
    third = [core(3, "review", 2.5, bead="aaa11"), core(3, "queue", 2), core(3, "closed", 1)]
    lines = [*first, *second, *third]
    answer = picture.Picture(facts.Facts(now=NOW, lines=lines, beads=beads, beads_at=NOW))
    frames = [(ago(6), ago(5)), (ago(3), ago(2.5)), (ago(2), ago(1)), (ago(1), NOW)]
    history_by_station = answer.there(frames)
    assert history_by_station["checks"] == [1, 1, 0, 1]
    assert history_by_station["queue"] == [0, 0, 1, 0]
    assert history_by_station["building"] == [0, 0, 0, 0]


def test_history_keeps_the_release_and_surviving_work_after_a_sibling_closes():
    beads = [flow_kit.issue("aaa11", "A", 30, status="in_progress")]
    before = [
        core(1, "review", 18, bead="aaa11"), core(1, "main", 14),
        line("promoted", 11, repo="core", version="1.0", holds=[1]),
    ]
    open_pr = [core(2, "review", 8, bead="aaa11"), core(2, "checks", 7)]
    closed_pr = [core(3, "review", 6, bead="aaa11"), core(3, "queue", 5), core(3, "closed", 3)]
    lines = [*before, *open_pr, *closed_pr]
    answer = picture.Picture(facts.Facts(now=NOW, lines=lines, beads=beads, beads_at=NOW))
    assert answer.released((ago(11.5), ago(10.5))) == 1
    assert answer.released((ago(3.5), NOW)) == 0
    assert answer.there([(ago(5), ago(4)), (ago(3), ago(2)), (ago(2), ago(1))])["checks"] == [0, 1, 1]


def test_history_resumes_a_sibling_after_an_inferred_closure():
    beads = [flow_kit.issue("aaa11", "A", 30)]
    lines = [
        core(1, "review", 10, bead="aaa11"), core(1, "checks", 9),
        core(2, "review", 8, bead="aaa11"), core(2, "queue", 7),
        core(2, "closed", 3, **{"from": "backfill"}),
    ]
    answer = picture.Picture(facts.Facts(now=NOW, lines=lines, beads=beads, beads_at=NOW))
    by_station = answer.there([(ago(6), ago(4)), (ago(2), ago(1))])
    assert by_station["queue"] == [0, 0] and by_station["checks"] == [0, 1]
    assert answer.spent("queue", ago(24), NOW) == []
    assert next(s for s in answer.stations() if s.id == "queue").median_minutes is None


def test_history_does_not_count_a_pull_request_between_close_and_reopen():
    lines = [
        core(1, "checks", 9), core(1, "closed", 6),
        core(1, "queue", 3), core(1, "checks", 2), core(1, "queue", 1),
    ]
    answer = picture.Picture(facts.Facts(now=NOW, lines=lines))
    assert answer.there([(ago(8), ago(7)), (ago(5), ago(4)), (ago(2), ago(1))])["checks"] == [1, 0, 1]
    assert answer.spent("checks", ago(24), NOW) == [60]


def test_the_count_of_a_moment_and_the_average_up_to_it_are_the_same():
    lines = [OLD, *ship(1, ago(30), ago(26), "1.0.0rc1"), core(2, "review", 3), core(3, "checks", 2), core(4, "main", 5, last=True), core(5, "main", 30, last=True),
             line("promoted", 8, repo="core", version="1.0.0", holds=[1])]
    seen = picture.Picture(facts.Facts(now=NOW, lines=sorted(lines, key=lambda row: row["at"]), beads=[flow_kit.issue("ddd44", "A wish", 5)], beads_at=NOW))
    there = seen.there([(NOW - 1, NOW)])
    assert {name: values[0] for name, values in there.items()} == {row.id: row.count for row in seen.stations()}
    assert (there["asked"], there["main"], there["released"]) == ([1], [1], [1])


def test_older_days_of_the_first_try_come_from_the_runs_sm_keeps(tmp_path, state):
    flow_kit.fill(state, tmp_path)
    good, red, again = ({"event": "pull_request", "attempt": n, "status": "completed", "conclusion": how} for n, how in ((1, "success"), (1, "failure"), (2, "success")))
    kept = {"2027-01-11": [good, good, good, red], "2027-01-12": [red], "2027-01-10": [again, {**good, "event": "push"}, {**good, "conclusion": "cancelled"}], "nonsense": [good]}
    (state / "measurements").mkdir()
    for day, runs in kept.items():
        (state / "measurements" / f"runs-{day}.json").write_text(json.dumps(runs))
    row = json.loads(run(tmp_path, "--format", "json", "flow", "--history").stdout)["measures"]["first_try_green"]
    assert row["values"] == [None, None, 0, 0.75, 0.9, None, 0.5, 0.6]  # the last week is what `sm status --metrics` counted; the last value: yesterday and today
    assert row["cases"] == [None, None, 1, 4, 10, None, 6, 10] and row["since"] == iso(berlin(10))
    hours = json.loads(run(tmp_path, "--format", "json", "flow", "--history", "--days", "1").stdout)["measures"]["first_try_green"]
    assert set(hours["values"][:-1]) == {None} and hours["values"][-1] == 0.6  # nobody counts it by the hour


# -- who was at work

def agent(state, name, seen):
    record.keep(state / "flow" / "agents" / f"{name}.json", {"id": name, "since": seen - 60, "seen": seen, "folder": "", "branch": ""})


def test_who_is_at_work_is_noted_when_it_changed_and_else_once_an_hour(state):
    agent(state, "a", NOW)
    assert at_work.note(NOW) and not at_work.note(NOW + 120)
    agent(state, "b", NOW + 240)
    assert not at_work.note(NOW + 240)  # changed, but five minutes are not over
    assert at_work.note(NOW + 360) and not at_work.note(NOW + 600)
    record.keep(state / "flow" / "machines.json", {"at": NOW + 1000, "jobs": [{"job": "tests"}, "odd"]})
    agent(state, "a", NOW + 1000)
    agent(state, "b", NOW + 1000)
    assert at_work.note(NOW + 1000) and not at_work.note(NOW + 1500)
    for at in range(1100, 4700, 100):
        agent(state, "a", NOW + at)
        agent(state, "b", NOW + at)
    record.keep(state / "flow" / "machines.json", {"at": NOW + 4600, "jobs": [{"job": "tests"}]})
    assert not at_work.note(NOW + 4500) and at_work.note(NOW + 4601)
    assert at_work.lines(NOW) == [{"at": NOW, "agents": 1, "vms": None}, {"at": NOW + 360, "agents": 2, "vms": None}, {"at": NOW + 1000, "agents": 2, "vms": 1},
                                  {"at": NOW + 4601, "agents": 2, "vms": 1}]
    assert at_work.file_of(NOW).stat().st_mode & 0o777 == 0o600 and record.lines() == []  # the record of the changes has only steps


def test_a_crash_costs_one_line_and_old_months_go(state):
    agent(state, "a", NOW)
    for month in range(-6, 0):
        at_work.file_of(NOW + month * 31 * DAY).parent.mkdir(parents=True, exist_ok=True)
        at_work.file_of(NOW + month * 31 * DAY).write_text(json.dumps({"at": NOW + month * 31 * DAY, "agents": 3, "vms": 1}))
    path = at_work.file_of(NOW)
    path.write_text('{"at":1800000000,"agents":')
    assert at_work.note(NOW)
    assert [row["at"] for row in at_work.lines(NOW)] == [NOW] and len(list((state / "flow").glob("at-work-*"))) == at_work.MONTHS
    path.write_text('[1]\n{"at":"x"}\n{"at":1800000000,"agents":true,"vms":1}\n')
    assert at_work.lines(NOW) == []


def test_the_look_goes_on_when_it_cannot_be_noted(tmp_path, state, monkeypatch, capsys):
    (state / "flow").mkdir()
    looked = []
    monkeypatch.setattr(catch_up, "fill", lambda *args: looked.append(1) or ([], ""))
    at_work.file_of(NOW).mkdir()
    catch_up.tick(app_runtime(tmp_path))
    assert looked == [1] and capsys.readouterr().err.startswith("sm: who is at work is not noted")
    os.rmdir(at_work.file_of(NOW))
    agent(state, "a", NOW)
    rt = app_runtime(tmp_path)
    rt.providers.clock.t = NOW + 121
    catch_up.tick(rt)
    assert [row["agents"] for row in at_work.lines(NOW)] == [1]


def test_an_average_needs_half_of_the_time_and_silence_is_a_gap():
    rows = [{"at": NOW, "agents": 4, "vms": None}, {"at": NOW + 30 * MIN, "agents": 1, "vms": None}]
    assert at_work.average(rows, "agents", NOW, NOW + HOUR) == 2.5
    assert at_work.average(rows, "agents", NOW + 30 * MIN, NOW + HOUR) == 1
    assert at_work.average(rows, "vms", NOW, NOW + HOUR) is None
    assert at_work.average(rows, "agents", NOW - HOUR, NOW + 20 * MIN) is None  # a third of it
    assert at_work.average(rows[1:], "agents", NOW, NOW + 10 * HOUR) is None  # one line speaks for 70 minutes at most
    assert at_work.average([], "agents", NOW, NOW + HOUR) is None


def test_agents_and_machines_have_a_history_from_the_first_note_on():
    notes = [{"at": berlin(14) + n * HOUR, "agents": 3 if n < 12 else 6, "vms": 2} for n in range(24)]
    found = past([OLD], at_work=notes).measures
    assert found["agents_busy"].values == [None] * 6 + [4.5, None] and found["agents_busy"].since == iso(berlin(14))
    assert found["vms_busy"].values == [None] * 6 + [2, None]


# -- for people

def test_the_text_has_a_bar_per_day_and_a_dot_for_a_gap(tmp_path, state):
    flow_kit.fill(state, tmp_path)
    lines = run(tmp_path, "flow", "--history").stdout.splitlines()
    assert lines[0].startswith("The last 7 days, a bar a day (Berlin)")
    [found] = [row for row in lines if row.strip().startswith("Work begun until it can be installed")]
    assert found.endswith("1 h 30 min now") and "·" in found and not any("None" in row for row in lines)
    assert run(tmp_path, "flow", "--history", "--days", "1").stdout.startswith("The last 24 hours, a bar an hour")
    assert text.bars([0, None, 2, 4]) == "▁·▅█" and text.bars([None]) == "·" and text.amount(0.5, "share") == "50 %"


def test_days_without_history_are_refused(tmp_path, state):
    assert "--days belongs to --history" in run(tmp_path, "flow", "--days", "7", code=1).stderr
