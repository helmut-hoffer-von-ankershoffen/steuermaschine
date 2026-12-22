"""Core's signed channel file: an ALERT long before its 7 days are over, also when no run ever started."""

import base64
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.alarm_lib import channel_file, watch
from steuermaschine_heinzel.native.queue_lib import release_watch

NOW = 1_800_000_000.0
HOUR = 3600
ON = {"actions/variables/CHANNEL_FILE": {"value": "on"}, "releases/tags/channels": {"assets": [{"name": "channels.json"}]}}


def document(age_hours):
    def iso(at):
        return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    issued = NOW - age_hours * HOUR
    payload = {"format": 1, "issued_at": iso(issued), "expires_at": iso(issued + 7 * 24 * HOUR)}
    return json.dumps({"payload": base64.b64encode(json.dumps(payload).encode()).decode(), "signatures": []})


class Gh:
    def __init__(self, answers, content="", rc=0):
        self.answers, self.done, self.downloads = answers, SimpleNamespace(rc=rc, out=content, err="HTTP 502"), []

    def try_json(self, args, timeout=0):
        found = self.answers.get(args[1].removeprefix("repos/o/r/"), "gh: Not Found (HTTP 404)")
        return (None, found) if isinstance(found, str) else (found, None)

    def run(self, args, timeout=0):
        self.downloads.append(args)
        return self.done


def test_a_fresh_file_is_quiet_and_one_over_two_days_old_alerts_with_the_time_left():
    assert channel_file.check(Gh(ON, document(47)), "o/r", NOW) == [None]
    (found,) = channel_file.check(Gh(ON, document(49)), "o/r", NOW)
    assert (found["cls"], found["key"]) == ("ALERT", "channel-file")
    assert "is 49 h old" in found["text"] and "in 119 h Beta and Dev Macs stop updating" in found["text"]
    assert "gh workflow run channel-file.yml" in found["text"]
    (expired,) = channel_file.check(Gh(ON, document(200)), "o/r", NOW)
    assert "it expired" in expired["text"]


def test_a_file_dated_in_the_future_alerts():
    assert channel_file.check(Gh(ON, document(-0.1)), "o/r", NOW) == [None]  # clocks differ by minutes
    (found,) = channel_file.check(Gh(ON, document(-1)), "o/r", NOW)
    assert "dated in the future" in found["text"]


@pytest.mark.parametrize("release", [{"assets": []}, "gh: Not Found (HTTP 404)"])
def test_a_missing_file_alerts(release):
    (found,) = channel_file.check(Gh({**ON, "releases/tags/channels": release}), "o/r", NOW)
    assert "is not online" in found["text"]


@pytest.mark.parametrize("content", ["", "[]", '{"payload": "x"}', json.dumps({"payload": base64.b64encode(b"{}").decode()}),
                                     json.dumps({"payload": base64.b64encode(b'{"issued_at": "x", "expires_at": "x"}').decode()})])
def test_an_unreadable_file_alerts(content):
    (found,) = channel_file.check(Gh(ON, content), "o/r", NOW)
    assert "is unreadable" in found["text"]


@pytest.mark.parametrize("switch", [{}, {"actions/variables/CHANNEL_FILE": {"value": "off"}}])
def test_nothing_is_watched_until_it_is_switched_on(switch):
    gh = Gh(switch)
    assert channel_file.check(gh, "o/r", NOW) == [] and gh.downloads == []


@pytest.mark.parametrize("answers", [{"actions/variables/CHANNEL_FILE": "HTTP 502"}, {**ON, "releases/tags/channels": "HTTP 502"}, ON])
def test_a_blind_reading_is_named_and_never_read_as_missing(answers, tmp_path):
    with pytest.raises(RuntimeError, match="HTTP 502"):
        channel_file.check(Gh(answers, rc=1), "o/r", NOW)
    world = SimpleNamespace(repo="o/r", state_dir=tmp_path, gh=Gh(answers, rc=1), processes=list, rehearsal={})
    assert "blind:channel-file" in {row["key"] for row in watch.collect(world, NOW)}


def test_a_failed_run_alerts_at_once():
    assert {"channel-file.yml", "promote.yml"} <= set(release_watch.WORKFLOWS)
    run = {"id": 9, "path": ".github/workflows/channel-file.yml", "status": "completed", "conclusion": "failure", "head_branch": "main"}
    raised, _, _ = release_watch.judge([run], {}, release_watch.WORKFLOWS)
    assert list(raised) == ["release-workflow:channel-file.yml"]
