"""The merge queue's ETA and stats (`sm queue list`, `sm queue why`): an estimate from 7 days of local history.

Fixtures (fictional, made for these tests, `now` = 2026-12-10T12:00:00Z):
- fixtures/queue/eta-runner-jobs.json: the runner jobs cache `sm status --runners` keeps. PR runs of 30, 40 and 50
  minutes (two of them at once, so four self-hosted jobs ran at once with two jobs per run), main runs of 20 and 30
  minutes, one main run older than 7 days, one PR run still running and one whose jobs were all skipped.
- fixtures/queue/eta-queue.log: merges of Core PRs 45, 50 and 30 minutes apart, one plugin merge two days ago and one
  Core merge eight days ago (outside the window), in the queue log's own line format (local time; the tests run in UTC).
"""

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from steuermaschine_heinzel.native.queue_lib import eta

FIXTURES = Path(__file__).parent / "fixtures" / "queue"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp()
H = 3600
MERGED = [("2001", NOW - 11 * H), ("2002", NOW - 11 * H), ("2003", NOW - 10 * H), ("2005", NOW - 10 * H), ("plugins #80", NOW - 2 * 24 * H - 1800)]


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.delenv("TZ")
    time.tzset()


def row(key: str, status: str, added: float, repo: str = "example-org/heinzel") -> dict:
    return {"key": key, "repo": repo, "pr": key.split("#")[-1].strip(), "status": status, "added": added}


def history() -> list[dict]:
    return [row(k, "merged", t, "example-org/heinzel-plugins" if k.startswith("plugins") else "example-org/heinzel") for k, t in MERGED]


def queued() -> list[dict]:
    return [row("2041", "queued", NOW - 600), row("2042", "queued", NOW - 300), row("plugins #87", "queued", NOW - 60, "example-org/heinzel-plugins"),
            row("2043", "needs work", NOW - 900)]


def runs() -> list[dict]:
    return list(json.loads((FIXTURES / "eta-runner-jobs.json").read_text())["runs"].values())


def merges() -> list[tuple[float, str]]:
    return eta.merges(eta.log_lines(FIXTURES / "eta-queue.log"))


def test_the_estimate_uses_the_ci_model_without_a_cadence_floor_when_a_lane_has_too_few_samples():
    found, stats = eta.estimate(history() + queued(), merges(), runs(), [], NOW)
    assert (found.pr_ci_minutes, found.pr_ci_runs, found.main_ci_minutes, found.main_ci_runs) == (40.0, 3, 25.0, 2)
    assert (found.merge_cadence_minutes, found.cadence_gaps, found.parallel_runs) == (45.0, 3, 2)
    assert found.cycle_minutes == 40.0  # two runs at once: max(PR 40, main 25); the 45 min cadence is shown, not a floor
    assert [(i.key, i.position, i.minutes) for i in found.items] == [("2041", 1, 40.0), ("2042", 2, 80.0), ("plugins #87", 1, 40.0)]
    assert "too few samples" in found.items[0].how
    assert found.total_minutes == 80.0 and found.done_at == "2026-12-10T13:20:00Z" and found.items[0].at == "2026-12-10T12:40:00Z"
    assert found.estimate and found.basis.startswith("estimate from the last 7 days: PR CI macOS lane median 40m over 3 runs")
    assert (stats.queued, stats.needs_work, stats.merged_24h, stats.merged_7d) == (3, 1, 4, 5)
    assert stats.queued_to_merged_median_minutes == 95.0 and stats.blockers == []


def test_one_runner_slot_puts_the_pr_run_and_main_run_one_after_the_other():
    one_at_once = [r for r in runs() if r["run"]["id"] != 9100000002]  # no overlap: two jobs at once, two jobs per run
    found, _ = eta.estimate(queued(), [], one_at_once, [], NOW)
    assert (found.parallel_runs, found.pr_ci_minutes, found.main_ci_minutes, found.merge_cadence_minutes) == (1, 40.0, 25.0, None)
    assert found.cycle_minutes == 65.0 and found.total_minutes == 130.0


def test_a_blocker_keeps_the_minutes_but_no_clock_time_and_says_so():
    found, stats = eta.estimate(history() + queued(), merges(), runs(), ["merge freeze (incident)"], NOW)
    assert found.after_blockers and found.done_at == "" and all(i.at == "" for i in found.items) and found.total_minutes == 80.0
    assert stats.blockers == ["merge freeze (incident)"]
    assert "from when the blockers clear" in eta.render(found, stats)[0]


def test_one_pull_request_held_under_two_keys_counts_once():
    twice = [row("2043", "needs work", NOW - 900), {**row("core #2043", "needs work", NOW - 800), "pr": "2043"}]
    _, stats = eta.estimate(twice, [], [], [], NOW)
    assert (stats.queued, stats.needs_work) == (0, 1)


def test_no_history_uses_the_default_per_pr_and_says_so():
    found, stats = eta.estimate(queued(), [], [], [], NOW)
    assert [i.minutes for i in found.items] == [15.0, 30.0, 15.0] and "default 15m" in found.items[0].how
    assert "default per PR" in found.basis
    assert "[default 15m, too few samples]" in eta.render(found, stats)[1]


def test_an_empty_queue_is_done_now():
    found, _ = eta.estimate(history(), merges(), runs(), [], NOW)
    assert found.total_minutes == 0.0 and found.items == []


def test_the_text_names_the_estimate_each_pr_the_basis_and_the_stats():
    lines = eta.render(*eta.estimate(history() + queued(), merges(), runs(), [], NOW))
    assert lines[0] == "eta (estimate): all 3 queued merged in ~1h20m (about 13:20)"
    how = "[40m macOS CI model, too few samples of its own]"
    assert lines[1:4] == [f"eta 2041: #1 in its lane, ~40m (about 12:40) {how}", f"eta 2042: #2 in its lane, ~1h20m (about 13:20) {how}",
                          f"eta plugins #87: #1 in its lane, ~40m (about 12:40) {how}"]
    assert lines[4].startswith("eta based on: estimate from the last 7 days")
    assert lines[5:] == ["stats: queued 3, needs work 1, merged 24h 4, 7d 5, queued to merged median 1h35m", "blockers: none"]


SM_NOW = datetime(2026, 12, 17, 8, 0, tzinfo=UTC).timestamp()


def sm_lane() -> tuple[list[str], list[dict]]:
    """The sm repo's queue log of 16-17 Dec (9 PRs merged, 3 re-queued after "behind main") and three PRs queued now."""
    lines = eta.log_lines(FIXTURES / "eta-sm-lane.log")
    items = [{"key": k, "repo": "sm", "pr": k.split("#")[1], "status": "merged", "added": t - 600} for t, k in eta.merges(lines)]
    items += [{"key": f"sm #{n}", "repo": "sm", "pr": str(n), "status": "queued", "added": SM_NOW - 60} for n in (230, 231, 232)]
    return lines, items


def test_the_sm_lane_shows_its_own_twelve_minutes_per_pr_not_the_gap_between_merges():
    lines, items = sm_lane()
    found, _ = eta.estimate(items, eta.merges(lines), [], [], SM_NOW, eta.lane_samples(lines, SM_NOW))
    assert found.merge_cadence_minutes == 75.2  # the old floor: before this change the lane showed 75, 150 and 226 minutes
    assert [(i.position, i.minutes) for i in found.items] == [(1, 11.7), (2, 23.4), (3, 35.1)]
    assert found.items[0].how == "own last 9 PRs: 6m to armed + 6m to merged"
    assert "[own last 9 PRs: 6m to armed + 6m to merged]" in eta.render(found, eta.QueueStats(queued=3))[1]


def test_lane_samples_count_from_the_first_pending_line_after_a_reset_and_skip_unarmed_merges():
    lines, _ = sm_lane()
    samples = eta.lane_samples(lines, SM_NOW)["sm"]
    assert len(samples) == 9
    assert (round(samples[0][0], 1), round(samples[0][1], 1)) == (5.6, 5.7)  # sm #209: 09:17:12 pending, 09:22:47 armed, 09:28:26 merged
    assert any(wait is None for wait, _ in samples)  # sm #213 was armed with no pending line
    assert eta.lane_samples(lines, SM_NOW + 8 * 24 * H) == {}  # older than 7 days


def test_a_lane_with_four_samples_falls_back_and_each_lane_uses_only_its_own():
    lines, items = sm_lane()
    four = {"sm": eta.lane_samples(lines, SM_NOW)["sm"][:4], "plugins": [(1.0, 1.0)] * 5}
    items.append({"key": "plugins #9", "repo": "plugins", "pr": "9", "status": "queued", "added": SM_NOW})
    found, _ = eta.estimate(items, [], [], [], SM_NOW, four)
    by = {i.key: i for i in found.items}
    assert by["sm #230"].minutes == 15.0 and "default 15m" in by["sm #230"].how
    assert by["plugins #9"].minutes == 2.0 and by["plugins #9"].how == "own last 5 PRs: 1m to armed + 1m to merged"
