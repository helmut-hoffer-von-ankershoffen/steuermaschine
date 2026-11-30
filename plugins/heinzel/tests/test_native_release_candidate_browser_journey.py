"""Core's Xvfb browser journey is a non-blocking candidate lane, as in Core's own scripts/release_candidate.py."""

import pytest

from steuermaschine_heinzel.native.queue_lib import release_candidate as rc

HEAD = "a" * 40


def job(name: str, conclusion: str = "success", **extra: object) -> dict[str, object]:
    return {"name": name, "run_id": 7, "run_attempt": 1, "head_sha": HEAD, "status": "completed", "conclusion": conclusion, **extra}


@pytest.mark.parametrize("conclusion", ["success", "failure", "skipped", "cancelled"])
def test_the_journey_leaves_the_inventory_whatever_it_concluded(conclusion):
    jobs = [job("Build"), job(rc.BROWSER_JOURNEY, conclusion)]
    assert rc.browser_journey_lane(jobs, 7, HEAD) == [jobs[0]]


def test_a_workflow_without_the_journey_is_unchanged():
    jobs = [job("Build"), job("CI OK")]
    assert rc.browser_journey_lane(jobs, 7, HEAD) == jobs


@pytest.mark.parametrize("changed", [{"run_attempt": 2}, {"run_id": 8}, {"head_sha": "b" * 40}, {"status": "in_progress"}])
def test_a_rerun_or_foreign_journey_refuses(changed):
    with pytest.raises(rc.CandidateError, match=r"non-blocking job Browser journey \(Xvfb\) changed or reran"):
        rc.browser_journey_lane([job(rc.BROWSER_JOURNEY, **changed)], 7, HEAD)


def test_two_journeys_refuse():
    with pytest.raises(rc.CandidateError, match="duplicated non-blocking job Browser journey"):
        rc.browser_journey_lane([job(rc.BROWSER_JOURNEY), job(rc.BROWSER_JOURNEY)], 7, HEAD)
