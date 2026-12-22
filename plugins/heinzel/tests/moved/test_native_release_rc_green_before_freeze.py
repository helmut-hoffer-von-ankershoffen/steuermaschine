"""New, not moved: bead zpp4m. A release candidate waits with main OPEN until main's tip is green including the macOS
lane, and only then takes the merge freeze; a tip that moved before the freeze held is never cut (the freeze is lifted
and the wait starts over on the new tip). A final keeps the old order: freeze first, then `main tip green`. The
previous release is read every 30 s for a release candidate, every 300 s for a final."""

import itertools

import pytest

RELEASE = "hz-" + "release"
A, B = "a" * 40, "b" * 40


def scripted(rel, monkeypatch, version, order, tips, green=lambda tip: True, lanes=lambda tip: None):
    """release_core up to its `main tip green` step: GitHub's main tip read from `tips`, the push-run verdict from
    `green`, the base_lanes verdict from `lanes`. Every read records whether a freeze was held at that moment."""
    freeze = rel.paths()[0]
    tips = iter(tips)

    def frozen():
        return freeze.exists() or (bool(rel.state().get("freeze_token")) and rel.snapshot_hold_path().exists())

    def tip_sha():
        tip = next(tips)
        order.append(("tip", tip[:1], frozen()))
        return tip

    def tip_green(tip=None):
        order.append(("green", (tip or "?")[:1], frozen()))
        return green(tip)

    def lanes_check(tip, api):
        order.append(("lanes", tip[:1], frozen()))
        return lanes(tip)

    monkeypatch.setattr(rel, "next_version", lambda request: (version, "patch"))
    monkeypatch.setattr(rel, "has_tag", lambda repo, tag: False)
    monkeypatch.setattr(rel, "require_fresh_prices", lambda: None)
    monkeypatch.setattr(rel, "disarm_core_auto_merge", lambda: order.append(("disarm", "", frozen())))
    monkeypatch.setattr(rel, "main_tip_sha", tip_sha)
    monkeypatch.setattr(rel, "main_tip_green", tip_green)
    monkeypatch.setattr(rel.base_lanes, "check", lanes_check)
    monkeypatch.setattr(rel.hzlib, "sleep", lambda seconds: None)
    monkeypatch.setattr(rel.wire, "hint_release", lambda: order.append(("hint", "", frozen())))
    real_step = rel.step

    def step(name, *a, **kw):
        order.append((name, "", frozen()))
        if name == "freeze":
            return real_step(name, *a, **kw)
        raise rel.Stop(f"stopped at {name}")  # the test ends at the first step after the freeze

    monkeypatch.setattr(rel, "step", step)
    return frozen


@pytest.mark.parametrize("owned", [False, True])
def test_rc_waits_for_the_green_tip_with_main_open(tool, home, monkeypatch, owned):
    rel = tool(RELEASE)
    order = []
    verdicts = iter(["main's macOS lane 1 on the release base aaaaaaaaa is in_progress", None])
    frozen = scripted(rel, monkeypatch, "0.9.16rc1", order, [A, A, A, A],
                      green=lambda tip: True, lanes=lambda tip: next(verdicts))
    with pytest.raises(rel.Stop, match="stopped at main tip green"):
        rel.release_core("0.9.16rc1", "", 60, snapshot_acceptance=owned)
    waits = [entry for entry in order if entry[0] in ("green", "lanes")]
    assert [entry[:2] for entry in waits] == [("green", "a"), ("lanes", "a"), ("green", "a"), ("lanes", "a")]
    assert not any(entry[2] for entry in waits), "no freeze is held while the tip's lanes run"
    first_frozen = next(i for i, entry in enumerate(order) if entry[2])
    assert first_frozen > order.index(("lanes", "a", False)) + 1, "the freeze comes after the last green read"
    assert order[-5:-3] == [("lanes", "a", False), ("hint", "", False)]
    assert order[-3:] == [("disarm", "", True), ("tip", "a", True), ("main tip green", "", True)]
    assert frozen(), "the freeze is held on the green tip"


@pytest.mark.parametrize("owned", [False, True])
def test_a_moved_tip_lifts_the_freeze_and_retries_on_the_new_tip(tool, home, monkeypatch, owned):
    rel = tool(RELEASE)
    order = []
    # a is green; main moves to b before the freeze holds; b is then green and stays the tip.
    frozen = scripted(rel, monkeypatch, "0.9.16rc1", order, [A, B, B, B])
    lifted = []
    real_release = rel.release_snapshot_freeze
    monkeypatch.setattr(rel, "release_snapshot_freeze", lambda: lifted.append(frozen()) or real_release())
    with pytest.raises(rel.Stop, match="stopped at main tip green"):
        rel.release_core("0.9.16rc1", "", 60, snapshot_acceptance=owned)
    tips = [entry for entry in order if entry[0] == "tip"]
    assert [entry for entry in order if entry[0] == "hint"] == [("hint", "", False)]
    assert tips == [("tip", "a", False), ("tip", "b", True), ("tip", "b", False), ("tip", "b", True)]
    assert [entry[:2] for entry in order if entry[0] == "green"] == [("green", "a"), ("green", "b")]
    assert ("green", "b", False) in order, "the new tip is judged with main open again"
    assert frozen(), "the freeze ends held on the green tip b, never on the stale a"
    if owned:
        assert lifted == [True]


def test_a_moved_tip_never_lifts_a_hold_the_cut_did_not_create(tool, home, monkeypatch):
    rel = tool(RELEASE)
    freeze = rel.paths()[0]
    freeze.parent.mkdir(parents=True, exist_ok=True)
    freeze.touch()  # another hold (an incident) froze main already
    seen = []
    tips = iter([A, B, B, B])
    monkeypatch.setattr(rel, "main_tip_sha", lambda: next(tips))
    monkeypatch.setattr(rel, "green_tip", lambda: rel.main_tip_sha())
    monkeypatch.setattr(rel.hzlib, "sleep", lambda seconds: None)

    def lift():
        seen.append(freeze.exists())

    took = []

    def take():
        took.append(True)

    assert rel.freeze_on_green_tip(take, lift, 60) == B
    assert took == [True, True] and seen == [True]
    assert freeze.exists()


def test_rc_stops_on_a_red_lane_with_no_freeze(tool, home, monkeypatch):
    rel = tool(RELEASE)
    order = []

    def red(tip):
        raise rel.base_lanes.Red("main's macOS lane 7 on the release base aaaaaaaaa ended failure")

    frozen = scripted(rel, monkeypatch, "0.9.16rc1", order, [A], lanes=red)
    with pytest.raises(rel.Stop, match="main tip aaaaaaaa: main's macOS lane 7"):
        rel.release_core("0.9.16rc1", "", 60)
    assert not any(entry[0] == "hint" for entry in order)
    assert not frozen() and not any(entry[2] for entry in order)


def test_rc_wait_times_out_with_main_open(tool, home, monkeypatch):
    rel = tool(RELEASE)
    order = []
    frozen = scripted(rel, monkeypatch, "0.9.16rc1", order, [A] * 3, green=lambda tip: False)
    clock = itertools.count(0.0, 50.0)  # every read 50 s later: the 60 s budget runs out on the first wait
    monkeypatch.setattr(rel.time, "time", lambda: next(clock))
    with pytest.raises(rel.Stop, match=r"main tip green incl\. macOS lane \(main open\): timed out"):
        rel.release_core("0.9.16rc1", "", 60)
    assert not frozen()


def test_a_final_keeps_the_old_order_freeze_first(tool, home, monkeypatch):
    """Mutation guard: a final that took the RC's green-before-freeze path would read main's tip before the freeze."""
    rel = tool(RELEASE)
    order = []
    scripted(rel, monkeypatch, "0.9.16", order, [A])
    with pytest.raises(rel.Stop, match="stopped at main tip green"):
        rel.release_core("0.9.16", "", 60)
    assert order == [("freeze", "", False), ("disarm", "", True), ("main tip green", "", True)]


def test_previous_release_poll_interval_is_pinned(tool, home, monkeypatch):
    rel = tool(RELEASE)
    assert (rel.RC_PREVIOUS_CHECK_EVERY, rel.PREVIOUS_CHECK_EVERY) == (30, 300)
    assert rel.previous_check_every("1.3.0rc2") == 30
    assert rel.previous_check_every("1.3.0") == 300
    for version, reads in (("1.3.0rc2", [0.0, 31.0, 299.0]), ("1.3.0", [0.0])):
        seen = []
        monkeypatch.setattr(rel, "open_tails_below", lambda v: seen.append(now[0]) or [])
        _, check = rel.previous_gate(version)
        now = [0.0]
        monkeypatch.setattr(rel.time, "time", lambda: now[0] + 1_000_000)
        for at in (0.0, 29.0, 31.0, 299.0):
            now[0] = at
            check()
        assert seen == reads, version


def test_the_cut_never_removes_a_sentinel_another_agent_created(tool, home, monkeypatch):
    """Review of PR 240, finding 1: release_core's own lift, with main frozen by another hold before the cut. Main moves
    once (a, then b): the retry must leave that sentinel in place at every read, not only at the end."""
    rel = tool(RELEASE)
    order = []
    freeze = rel.paths()[0]
    freeze.parent.mkdir(parents=True, exist_ok=True)
    freeze.write_text("incident")
    scripted(rel, monkeypatch, "0.9.16rc1", order, [A, B, B, B])
    with pytest.raises(rel.Stop, match="stopped at main tip green"):
        rel.release_core("0.9.16rc1", "", 60)
    tips = [entry for entry in order if entry[0] == "tip"]
    assert [entry[:2] for entry in tips] == [("tip", "a"), ("tip", "b"), ("tip", "b"), ("tip", "b")]
    assert all(entry[2] for entry in order), "the other agent's sentinel is held at every read"
    assert freeze.read_text() == "incident", "never removed nor re-created by the cut"


@pytest.mark.parametrize("owned", [False, True])
def test_an_error_after_the_freeze_lifts_it_before_anything_is_cut(tool, home, monkeypatch, owned):
    """Finding 3: the tip re-read fails (or an interrupt arrives) after take(): main is left open again."""
    rel = tool(RELEASE)
    order = []
    tips = [A]
    frozen = scripted(rel, monkeypatch, "0.9.16rc1", order, tips)
    reads = iter([A])

    def tip_sha():
        tip = next(reads, None)
        if tip is None:
            raise KeyboardInterrupt
        return tip

    monkeypatch.setattr(rel, "main_tip_sha", tip_sha)
    with pytest.raises(KeyboardInterrupt):
        rel.release_core("0.9.16rc1", "", 60, snapshot_acceptance=owned)
    assert ("disarm", "", True) in order, "the freeze was taken"
    assert not frozen(), "and lifted again on the error"


def test_an_error_after_the_freeze_keeps_another_agents_sentinel(tool, home, monkeypatch):
    rel = tool(RELEASE)
    freeze = rel.paths()[0]
    freeze.parent.mkdir(parents=True, exist_ok=True)
    freeze.write_text("incident")
    scripted(rel, monkeypatch, "0.9.16rc1", [], [A])
    reads = iter([A])
    monkeypatch.setattr(rel, "main_tip_sha", lambda: next(reads))  # the second read raises StopIteration
    with pytest.raises(StopIteration):
        rel.release_core("0.9.16rc1", "", 60)
    assert freeze.read_text() == "incident"


def test_a_tip_that_keeps_moving_stops_at_the_deadline(tool, home, monkeypatch):
    """Finding 4: every green tip has moved once the freeze holds; the loop ends at its deadline with main open."""
    rel = tool(RELEASE)
    tips = itertools.cycle([A, B])  # green_tip reads a, the re-read sees b; next round b, then a; never the same
    monkeypatch.setattr(rel, "main_tip_sha", lambda: next(tips))
    monkeypatch.setattr(rel, "green_tip", lambda: rel.main_tip_sha())
    monkeypatch.setattr(rel.hzlib, "sleep", lambda seconds: None)
    clock = itertools.count(0.0, 10.0)
    monkeypatch.setattr(rel.time, "time", lambda: next(clock))
    held, takes = [], []

    def take():
        takes.append(True)
        if len(takes) > 20:
            pytest.fail("the retry loop ran past its deadline")
        held.append(True)

    with pytest.raises(rel.Stop, match=r"timed out; main kept moving"):
        rel.freeze_on_green_tip(take, lambda: held.pop(), 60)
    assert held == [], "no freeze is held at the stop"


def test_prices_are_checked_again_before_every_freeze(tool, home, monkeypatch):
    """Finding 5: the price table can expire during a long wait; the freeze is taken only on a fresh table."""
    rel = tool(RELEASE)
    order = []
    frozen = scripted(rel, monkeypatch, "0.9.16rc1", order, [A, A])
    checks = []

    def prices():
        checks.append(frozen())
        if len(checks) == 2:
            raise rel.Stop("Core's AI price review window ended")

    monkeypatch.setattr(rel, "require_fresh_prices", prices)
    with pytest.raises(rel.Stop, match="price review window ended"):
        rel.release_core("0.9.16rc1", "", 60)
    assert checks == [False, False] and not frozen()


def test_the_final_checks_prices_once_as_before(tool, home, monkeypatch):
    rel = tool(RELEASE)
    scripted(rel, monkeypatch, "0.9.16", [], [A])
    checks = []
    monkeypatch.setattr(rel, "require_fresh_prices", lambda: checks.append(True))
    with pytest.raises(rel.Stop, match="stopped at main tip green"):
        rel.release_core("0.9.16", "", 60)
    assert checks == [True]


def test_release_hint_uses_the_configured_gate_and_needs_no_command(tmp_path):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine.testing import fake_providers
    from steuermaschine_heinzel.native.release_lib import wire

    providers = fake_providers()
    settings = {"lock_directory": tmp_path, "lock_prefix": "cut", "lock_history": tmp_path / "history"}
    with using(NativeRuntime(providers, settings, None)):
        wire.hint_release()
    assert float((tmp_path / "cut.exclusive.lock").read_text()) == providers.clock.now()
    wire.hint_release()  # a moved function called without a native runtime still works
