"""The one reader of the old word for Dev: hz up to 0.9.99rc32 and Core's variable RELEASE_CHANNELS may still hold it."""

import json
from datetime import UTC, datetime

import pytest

from steuermaschine_heinzel.native import channels
from steuermaschine_heinzel.native.agents_lib import reports
from steuermaschine_heinzel.native.performance_lib import history, probe


@pytest.mark.parametrize(("stored", "shown"), [("edge", "dev"), ("dev", "dev"), ("beta", "beta"), ("stable", "stable"), ("", "")])
def test_a_stored_channel_is_named_as_today(stored, shown):
    assert channels.current(stored) == shown


@pytest.mark.parametrize(("value", "cuts"), [("edge", True), ("rc", True), ("edge,rc", True), ("dev rc", True),
                                             ("dev", False), ("stable", False), ("", False), ("beta", False), ("rc,beta", False)])
def test_the_variable_switches_candidates_to_their_branch_but_dev_alone_and_plain_numbers_do_not(value, cuts):
    ready, why = channels.cuts_candidates(value)
    assert ready is cuts and bool(why) is ("beta" in value)


def test_new_and_kept_samples_say_dev_for_every_version_of_hz(tmp_path):
    assert [probe.parse("mini", f"@@channel {w}\n", "2026-12-22T19:00:00+00:00", 1.0)["channel"] for w in ("edge", "dev", "")] == ["dev", "dev", "stable"]
    kept = tmp_path / history.FILE
    kept.write_text(json.dumps({"time": "2026-12-22T19:00:00+00:00", "host": "mini", "channel": "edge"}) + "\n")
    assert history.read(kept)[0]["channel"] == "dev"


def test_an_old_agent_report_hides_no_other_and_stops_no_new_one(tmp_path):
    path, now = tmp_path / reports.FILE, 1_800_000_000.0
    seen = datetime.fromtimestamp(now - 60, UTC).strftime(reports.STAMP)

    def row(agent, activity, **more):
        return {"agent": agent, "state": "running", "seen": seen, "activity": activity, **more}

    path.write_text(json.dumps([row("/root/builder-1", "ci"), row("/root/edge-1", "edge"), row("/root/ci-2", "ci", parent="/root/edge")]))
    assert [(r.agent, r.activity, r.parent) for r in reports.recent(path, now)] == [("/root/builder-1", "ci", ""), ("/root/dev-1", "dev", ""),
                                                                                     ("/root/ci-2", "ci", "/root/dev")]
    reports.record(path, lambda: now, agent="/root/builder-2", state="done", role="builder")
    assert len(reports.recent(path, now)) == 4 and "edge" not in path.read_text()
    path.write_text(json.dumps([row("/root/edge-1", "edge"), row("/root/dev-1", "ci")]))
    assert [(r.agent, r.activity) for r in reports.recent(path, now)] == [("/root/dev-1", "ci")]
    with pytest.raises(ValueError, match="public role or activity"):
        reports.record(path, lambda: now, agent="/root/builder-2", state="done", activity="edge")
    path.write_text(json.dumps(["no row"]))
    with pytest.raises(ValueError):
        reports.recent(path, now)
