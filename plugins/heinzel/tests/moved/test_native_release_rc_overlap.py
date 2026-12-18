"""Bead bq0vx: the next release candidate may be cut while the previous release's tail still runs.

A release candidate's `previous release accepted` gate passes once every release since the last resolved one is
published and its tail is not red; a rejected, NOT ACCEPTED or failed tail still blocks. A final is unchanged: it
waits for the previous release's verdict (ACCEPTED or absorbed). The gate writes nothing: a running tail is never
recorded as ACCEPTED, so a final after it still waits."""

import json

import pytest


@pytest.fixture
def rel(tool, home):
    return tool("hz-release")


def write_tail(rel, version, **fields):
    rel.tail_dir().mkdir(parents=True, exist_ok=True)
    rel.tail_receipt(version).write_text(json.dumps({"version": version} | fields))


def run(rid, version, status="completed", conclusion="success"):
    return {"databaseId": rid, "status": status, "conclusion": conclusion, "displayTitle": f"Release tail v{version}",
            "createdAt": f"2026-12-18T0{rid % 10}:00:00Z"}


def live(rel, monkeypatch, runs=(), releases=None, marker=None, calls=None):
    """GitHub as the gate sees it: `releases` maps a tag to its release JSON (absent: not published)."""
    releases = {} if releases is None else releases

    def ghj(*args, default=None):
        if calls is not None:
            calls.append(args[:2])
        if args[:2] == ("run", "list"):
            assert "release-tail.yml" in args
            return default if runs is None else list(runs)
        if args[0] == "api" and "/releases/tags/" in args[1]:
            return releases.get(args[1].rsplit("/", 1)[1], default)
        raise AssertionError(args)

    monkeypatch.setattr(rel.hzlib, "ghj", ghj)
    monkeypatch.setattr(rel, "hosted_marker", lambda tag: marker)


def published(tag, *assets):
    return {tag: {"tag_name": tag, "draft": False, "prerelease": True, "assets": [{"name": name} for name in assets]}}


RUNNING = {"hosted_tail": True}


def test_rc_after_rc_proceeds_while_the_previous_tail_runs(rel, home, monkeypatch):
    live(rel, monkeypatch, runs=[run(1, "1.3.0rc1", status="in_progress", conclusion="")],
         releases=published("v1.3.0rc1", "heinzel-1.3.0rc1.tar.gz"))
    write_tail(rel, "1.2.9", finished=True, accepted=True)
    write_tail(rel, "1.3.0rc1", **RUNNING)
    before = rel.tail_receipt("1.3.0rc1").read_text()
    assert rel.previous_ok("1.3.0rc2") is True
    assert rel.tail_receipt("1.3.0rc1").read_text() == before, "the gate writes nothing"


def test_rc_waits_until_the_previous_release_is_published(rel, home, monkeypatch):
    live(rel, monkeypatch, runs=[], releases={})
    write_tail(rel, "1.3.0rc1")
    assert rel.previous_ok("1.3.0rc2") is False
    live(rel, monkeypatch, runs=[], releases={"v1.3.0rc1": {"tag_name": "v1.3.0rc1", "draft": True, "assets": []}})
    assert rel.previous_ok("1.3.0rc2") is False, "a draft is not published"


RED = {
    "tail run failed": dict(runs=[run(1, "1.3.0rc1", conclusion="failure")]),
    "retry after a failure still running": dict(runs=[run(2, "1.3.0rc1", status="in_progress", conclusion=""),
                                                     run(1, "1.3.0rc1", conclusion="failure")]),
    "tail run cancelled": dict(runs=[run(1, "1.3.0rc1", conclusion="cancelled")]),
    "run list unreadable": dict(runs=None),
    "run list malformed": dict(runs=["x"]),
}


@pytest.mark.parametrize("case", sorted(RED))
def test_rc_waits_on_a_red_or_unreadable_previous_tail(rel, home, monkeypatch, case):
    live(rel, monkeypatch, releases=published("v1.3.0rc1"), **RED[case])
    write_tail(rel, "1.3.0rc1", **RUNNING)
    assert rel.previous_ok("1.3.0rc2") is False


def test_rc_proceeds_when_a_retry_succeeded(rel, home, monkeypatch):
    live(rel, monkeypatch, releases=published("v1.3.0rc1"),
         runs=[run(2, "1.3.0rc1"), run(1, "1.3.0rc1", conclusion="failure")])
    write_tail(rel, "1.3.0rc1", **RUNNING)
    assert rel.previous_ok("1.3.0rc2") is True


@pytest.mark.parametrize("fields", [
    {"rejection": {"version": "1.3.0rc1"}, "release_status": "REJECTING", "finished": False, "accepted": False},
    {"release_status": "REJECTED"},
])
def test_rc_waits_while_the_previous_tail_is_being_rejected(rel, home, monkeypatch, fields):
    live(rel, monkeypatch, runs=[], releases=published("v1.3.0rc1"))
    write_tail(rel, "1.3.0rc1", **fields)
    assert rel.previous_ok("1.3.0rc2") is False


def test_rc_stops_on_a_rejected_or_not_accepted_previous_tail(rel, home, monkeypatch):
    live(rel, monkeypatch, runs=[], releases=published("v1.3.0rc1"))
    write_tail(rel, "1.3.0rc1", **RUNNING, rejection={"version": "1.3.0rc1"}, release_status="REJECTED",
               finished=True, accepted=False, acceptance_run=42)
    with pytest.raises(rel.Stop, match=r"previous release 1\.3\.0rc1 NOT ACCEPTED \(run 42\)"):
        rel.previous_ok("1.3.0rc2")
    write_tail(rel, "1.3.0rc1", **RUNNING, finished=True, accepted=False, absorbed_by="1.3.0rc2")
    assert rel.previous_ok("1.3.0rc2") is True, "an absorbed release no longer blocks"


def test_an_older_red_tail_below_a_running_one_still_blocks(rel, home, monkeypatch):
    """rc2 was cut while rc1 ran; rc1 then failed: rc3 is not cut while that tail is red."""
    live(rel, monkeypatch, runs=[run(2, "1.3.0rc2", status="in_progress", conclusion="")],
         releases=published("v1.3.0rc1") | published("v1.3.0rc2"))
    write_tail(rel, "1.2.9", finished=True, accepted=True)
    write_tail(rel, "1.3.0rc1", **RUNNING, finished=True, accepted=False, acceptance_run=7)
    write_tail(rel, "1.3.0rc2", **RUNNING)
    with pytest.raises(rel.Stop, match=r"previous release 1\.3\.0rc1 NOT ACCEPTED"):
        rel.previous_ok("1.3.0rc3")
    live(rel, monkeypatch, runs=[run(2, "1.3.0rc2", status="in_progress", conclusion=""),
                                 run(1, "1.3.0rc1", conclusion="failure")],
         releases=published("v1.3.0rc1") | published("v1.3.0rc2"))
    write_tail(rel, "1.3.0rc1", **RUNNING)
    assert rel.previous_ok("1.3.0rc3") is False, "rc1's failed hosted tail blocks rc3 too"


def test_a_resolved_release_ends_the_chain(rel, home, monkeypatch):
    calls = []
    live(rel, monkeypatch, runs=[], calls=calls)
    write_tail(rel, "1.2.8", finished=True, accepted=False)  # older than the last resolved: never read
    write_tail(rel, "1.2.9", finished=True, accepted=True)
    assert rel.previous_ok("1.3.0rc1") is True and calls == [], "nothing open: no GitHub read"


def test_final_after_rc_with_an_unaccepted_previous_still_blocks(rel, home, monkeypatch):
    calls = []
    live(rel, monkeypatch, runs=[run(1, "1.3.0rc2", status="in_progress", conclusion="")],
         releases=published("v1.3.0rc2"), calls=calls)
    write_tail(rel, "1.3.0rc2", **RUNNING)
    assert rel.previous_ok("1.3.0rc3") is True, "an rc may go on"
    assert rel.previous_ok("1.3.0") is False, "the final waits for the verdict"
    write_tail(rel, "1.3.0rc2", **RUNNING, finished=True, accepted=False, acceptance_run=9)
    with pytest.raises(rel.Stop, match=r"previous release 1\.3\.0rc2 NOT ACCEPTED \(run 9\)"):
        rel.previous_ok("1.3.0")
    write_tail(rel, "1.3.0rc2", **RUNNING, finished=True, accepted=True)
    calls.clear()
    assert rel.previous_ok("1.3.0") is True and calls == [], "a final reads only the receipt (unchanged)"


def test_a_stale_verdict_never_turns_a_running_tail_into_a_pass(rel, home, monkeypatch):
    """The driver once acted on a stale verdict until a resume refreshed it. The rc gate reads live on every call and
    records nothing, so a marker left on the release never makes the running tail ACCEPTED for a final."""
    live(rel, monkeypatch, runs=[run(2, "1.3.0rc1", status="in_progress", conclusion="")],
         releases=published("v1.3.0rc1", "acceptance.json"), marker={"version": "1.3.0rc1", "accepted": True})
    write_tail(rel, "1.3.0rc1", **RUNNING)
    before = rel.tail_receipt("1.3.0rc1").read_text()
    assert rel.previous_ok("1.3.0rc2") is True
    assert rel.previous_ok("1.3.0") is False, "an ACCEPTED marker is not a recorded verdict: the final still waits"
    assert rel.tail_receipt("1.3.0rc1").read_text() == before
    live(rel, monkeypatch, runs=[run(2, "1.3.0rc1", status="in_progress", conclusion="")],
         releases=published("v1.3.0rc1", "acceptance.json"), marker={"version": "1.3.0rc1", "accepted": False})
    with pytest.raises(rel.Stop, match="release marker holds no ACCEPTED verdict"):
        rel.previous_ok("1.3.0rc2")
    live(rel, monkeypatch, runs=[], releases=published("v1.3.0rc1", "acceptance.json"), marker=None)
    with pytest.raises(rel.Stop, match="release marker holds no ACCEPTED verdict"):
        rel.previous_ok("1.3.0rc2")


def test_the_wait_says_what_an_rc_needs(rel, home, monkeypatch, capsys):
    live(rel, monkeypatch, runs=[])
    write_tail(rel, "1.3.0rc1")
    announce, _ = rel.previous_gate("1.3.0rc2")
    announce()
    assert "merges only after 1.3.0rc1 is published and its tail is not red (release candidate)" in capsys.readouterr().out
    announce, _ = rel.previous_gate("1.3.0")
    announce()
    assert "merges only after 1.3.0rc1 is ACCEPTED or absorbed" in capsys.readouterr().out
