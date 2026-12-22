"""The one reader of the old word for Dev: hz up to 0.9.99rc32 and Core's variable RELEASE_CHANNELS may still hold it."""

import json

import pytest

from steuermaschine_heinzel.native import channels
from steuermaschine_heinzel.native.performance_lib import history, probe


@pytest.mark.parametrize(("stored", "shown"), [("edge", "dev"), ("dev", "dev"), ("beta", "beta"), ("stable", "stable"), ("", "")])
def test_a_stored_channel_is_named_as_today(stored, shown):
    assert channels.current(stored) == shown


@pytest.mark.parametrize(("value", "cuts"), [("edge", True), ("rc", True), ("beta", True), ("edge,rc", True), ("dev beta", True),
                                             ("dev", False), ("stable", False), ("", False)])
def test_the_variable_switches_candidates_to_their_branch_but_dev_alone_does_not(value, cuts):
    assert channels.cuts_candidates(value) is cuts


def test_new_and_kept_samples_say_dev_for_every_version_of_hz(tmp_path):
    assert [probe.parse("mini", f"@@channel {w}\n", "2026-12-22T19:00:00+00:00", 1.0)["channel"] for w in ("edge", "dev", "")] == ["dev", "dev", "stable"]
    kept = tmp_path / history.FILE
    kept.write_text(json.dumps({"time": "2026-12-22T19:00:00+00:00", "host": "mini", "channel": "edge"}) + "\n")
    assert history.read(kept)[0]["channel"] == "dev"
