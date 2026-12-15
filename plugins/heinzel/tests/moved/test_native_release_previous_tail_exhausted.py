"""Bead 8i1tz: a published release whose hosted tail used its run cap without a verdict never finishes by itself.

N+1's `previous release accepted` wait names N and stops at once on that state; `--absorb` accepts exactly that state
(receipt AND live GitHub agree) and refuses every other unfinished one. Any doubt or API error fails closed."""

import json

import pytest


@pytest.fixture
def rel(tool, home):
    return tool("hz-release")


def write_tail(rel, version, **fields):
    rel.tail_dir().mkdir(parents=True, exist_ok=True)
    rel.tail_receipt(version).write_text(json.dumps({"version": version} | fields))


def run(rid, status="completed", conclusion="failure", version="1.2.4"):
    return {"databaseId": rid, "status": status, "conclusion": conclusion, "displayTitle": f"Release tail v{version}",
            "createdAt": f"2026-12-14T2{rid % 10}:00:00Z"}


EXHAUSTED_RUNS = [run(3), run(2), run(1), run(9, version="1.2.3", conclusion="success")]
PUBLISHED = {"draft": False, "assets": [{"name": "heinzel-1.2.4.tar.gz"}]}


def live(rel, monkeypatch, runs=EXHAUSTED_RUNS, release=PUBLISHED, pypi=True, calls=None):
    def ghj(*args, default=None):
        if calls is not None:
            calls.append(args[:2])
        if args[:2] == ("run", "list"):
            assert "release-tail.yml" in args
            return default if runs is None else runs
        if args[0] == "api" and "releases/tags/v1.2.4" in args[1]:
            return default if release is None else release
        if args[:2] == ("pr", "list"):
            return [{"headRefName": "release/v1.2.5"}]
        raise AssertionError(args)

    monkeypatch.setattr(rel.hzlib, "ghj", ghj)
    monkeypatch.setattr(rel, "pypi_has", lambda name, version: pypi)
    monkeypatch.setattr(rel, "never_published", lambda version: False)
    monkeypatch.setattr(rel, "rejection_guard", lambda version: None)


HOSTED = {"hosted_tail": True, "freeze_lifted_at": "x", "release_pr_opened": {"pr": 1}}
REASON = "fixed in 1.2.5 by #1259"


def test_absorb_takes_a_published_release_whose_hosted_tail_is_exhausted(rel, home, monkeypatch):
    live(rel, monkeypatch)
    write_tail(rel, "1.2.4", **HOSTED)
    assert rel.main(["--absorb", "1.2.4", "--reason", REASON]) == 0
    tail = json.loads(rel.tail_receipt("1.2.4").read_text())
    assert tail["finished"] is True and tail["accepted"] is False
    assert tail["absorbed_by"] == "1.2.5" and tail["absorb_reason"] == REASON and tail["absorbed_at"]
    assert tail["hosted_tail_exhausted"]["runs"] == [1, 2, 3] and tail["hosted_tail_exhausted"]["cap"] == 3
    assert rel.previous_accepted("1.2.5") is True, "the next release may now merge"
    assert rel.main(["--absorb", "1.2.4", "--reason", REASON]) == 0, "idempotent"
    assert rel.main(["--absorb", "1.2.4", "--reason", "fixed in 1.2.6 by #1"]) == 1, "never absorbed twice"


def test_absorb_of_an_exhausted_tail_still_needs_a_fix_pr_or_review_line(rel, home, monkeypatch):
    live(rel, monkeypatch)
    write_tail(rel, "1.2.4", **HOSTED)
    assert rel.main(["--absorb", "1.2.4", "--reason", "it never worked anyway"]) == 1
    assert "absorbed_by" not in json.loads(rel.tail_receipt("1.2.4").read_text())


REFUSED = {
    "tail running": dict(runs=[run(4, status="in_progress", conclusion=""), run(3), run(2), run(1)]),
    "tail queued": dict(runs=[run(4, status="queued", conclusion=""), run(3), run(2), run(1)]),
    "runs left": dict(runs=[run(2), run(1)]),
    "a run succeeded": dict(runs=[run(3, conclusion="success"), run(2), run(1)]),
    "run without ID": dict(runs=[run(3), run(2), run(1) | {"databaseId": None}]),
    "run list unreadable": dict(runs=None),
    "run list malformed": dict(runs=[run(3), run(2), run(1), "x"]),
    "release unreadable": dict(release=None),
    "release is a draft": dict(release={"draft": True, "assets": []}),
    "release without assets": dict(release={"draft": False}),
    "verdict marker on the release": dict(release={"draft": False, "assets": [{"name": "acceptance.json"}]}),
    "malformed asset": dict(release={"draft": False, "assets": ["acceptance.json"]}),
    "not on PyPI": dict(pypi=False),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_absorb_refuses_every_other_unfinished_state(rel, home, monkeypatch, case):
    live(rel, monkeypatch, **REFUSED[case])
    write_tail(rel, "1.2.4", **HOSTED)
    before = rel.tail_receipt("1.2.4").read_text()
    assert rel.main(["--absorb", "1.2.4", "--reason", REASON]) == 1
    assert rel.tail_receipt("1.2.4").read_text() == before, "a refusal writes nothing"


@pytest.mark.parametrize("fields", [
    {},  # never verified: the driver never followed a hosted tail for it
    {"hosted_tail": "yes"},
    {"hosted_tail": True, "accepted": False},
    {"hosted_tail": True, "absorbed_by": "1.2.5", "absorb_reason": REASON},
])
def test_absorb_refuses_a_receipt_that_is_not_an_open_hosted_tail(rel, home, monkeypatch, fields):
    live(rel, monkeypatch)
    write_tail(rel, "1.2.4", **fields)
    before = rel.tail_receipt("1.2.4").read_text()
    assert rel.main(["--absorb", "1.2.4", "--reason", REASON]) == 1
    assert rel.tail_receipt("1.2.4").read_text() == before


def test_exhausted_needs_the_receipt_version_to_match(rel, home, monkeypatch):
    live(rel, monkeypatch)
    assert rel.hosted_tail_exhausted("1.2.4", {"version": "1.2.3", "hosted_tail": True})[0] is False


def test_the_wait_names_the_previous_release_once(rel, home, monkeypatch, capsys):
    live(rel, monkeypatch)
    write_tail(rel, "1.2.4", **HOSTED)
    announce, _ = rel.previous_gate("1.2.5")
    announce()
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "previous release 1.2.4" in out and "ACCEPTED or absorbed" in out


def test_the_wait_stops_at_once_on_an_exhausted_hosted_tail(rel, home, monkeypatch, capsys):
    live(rel, monkeypatch)
    write_tail(rel, "1.2.4", **HOSTED)
    monkeypatch.setattr(rel.hzlib, "sleep", lambda s: pytest.fail("never waits on an exhausted tail"))
    announce, check = rel.previous_gate("1.2.5")
    with pytest.raises(rel.Stop) as stop:
        rel.step("previous release accepted", lambda: rel.previous_accepted("1.2.5"), announce, 7200, check)
    text = str(stop.value)
    assert "1.2.4" in text and "1, 2, 3" in text and "--absorb" in text and "gh workflow run release-tail.yml" in text
    assert "wait previous release 1.2.4" in capsys.readouterr().out


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_the_wait_keeps_waiting_on_any_doubt(rel, home, monkeypatch, case):
    live(rel, monkeypatch, **REFUSED[case])
    write_tail(rel, "1.2.4", **HOSTED)
    _, check = rel.previous_gate("1.2.5")
    check()  # no Stop: only the exhausted state stops the wait early


@pytest.mark.parametrize("fields", [{}, {"finished": True, "accepted": True}])
def test_the_check_reads_no_live_state_without_an_open_hosted_tail(rel, home, monkeypatch, fields):
    calls = []
    live(rel, monkeypatch, calls=calls)
    write_tail(rel, "1.2.4", **fields)
    _, check = rel.previous_gate("1.2.5")
    check()
    assert calls == []


def test_the_live_check_is_throttled(rel, home, monkeypatch):
    calls = []
    live(rel, monkeypatch, runs=[run(1)], calls=calls)
    write_tail(rel, "1.2.4", **HOSTED)
    clock = {"t": 10_000.0}
    monkeypatch.setattr(rel.time, "time", lambda: clock["t"])
    _, check = rel.previous_gate("1.2.5")
    check()
    assert len(calls) == 1
    clock["t"] += rel.POLL
    check()
    assert len(calls) == 1, "not every poll reads GitHub"
    clock["t"] += rel.PREVIOUS_CHECK_EVERY
    check()
    assert len(calls) == 2


def test_no_previous_release_means_no_line_and_no_check(rel, home, monkeypatch, capsys):
    calls = []
    live(rel, monkeypatch, calls=calls)
    announce, check = rel.previous_gate("1.2.5")
    announce()
    check()
    assert capsys.readouterr().out == "" and calls == []
