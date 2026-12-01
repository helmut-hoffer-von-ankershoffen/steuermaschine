"""The candidate verdict reads Core's non-blocking jobs from the policy at the candidate commit (L6, release 0.9.59).

A policy with `nonblocking_jobs` names them; one that predates the field keeps sm #117's browser journey fallback.
"""

import policy_kit as kit
import pytest

from steuermaschine_heinzel.native.queue_lib import core_policy
from steuermaschine_heinzel.native.queue_lib import release_candidate as rc
from steuermaschine_heinzel.native.queue_lib.release_candidate import CandidateError

C = "c" * 40
HEAD = "a" * 40


def job(name: str, conclusion: str = "success", **extra: object) -> dict[str, object]:
    return {"name": name, "run_id": 7, "run_attempt": 1, "head_sha": HEAD, "status": "completed", "conclusion": conclusion, **extra}


def parsed(**override) -> core_policy.Policy:
    return core_policy.parse(kit.encode(kit.manifest(**override)), C)


def test_a_policy_without_the_field_keeps_the_browser_journey_fallback():
    data = kit.manifest()
    data.pop("nonblocking_jobs", None)
    assert core_policy.parse(kit.encode(data), C).nonblocking == {rc.BROWSER_JOURNEY}


def test_the_policy_names_the_nonblocking_jobs():
    policy = parsed(nonblocking_jobs=["Browser journey (Xvfb)", "macOS e2e (Xvfb)"])
    assert policy.nonblocking == {"Browser journey (Xvfb)", "macOS e2e (Xvfb)"}
    jobs = [job("Build"), job("macOS e2e (Xvfb)", "failure"), job(rc.BROWSER_JOURNEY, "cancelled")]
    assert rc.nonblocking_lane(jobs, 7, HEAD, policy.nonblocking) == [jobs[0]]


def test_an_empty_list_makes_the_journey_a_counted_job_again():
    policy = parsed(nonblocking_jobs=[])
    assert policy.nonblocking == frozenset()
    jobs = [job("Build"), job(rc.BROWSER_JOURNEY, "failure")]
    assert rc.nonblocking_lane(jobs, 7, HEAD, policy.nonblocking) == jobs  # left for the exact inventory to judge


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("Browser journey (Xvfb)", "non-blocking jobs is not a list"),
        (["A", "A"], "non-blocking jobs is not a list"),
        ([" A"], "non-blocking jobs is not a list"),
        (["CI OK"], "non-blocking job in inventory"),
        (["Quarantine plan"], "non-blocking job is a quarantine lane job"),
    ],
)
def test_a_malformed_or_overlapping_field_refuses(value, message):
    with pytest.raises(CandidateError, match=message):
        parsed(nonblocking_jobs=value)


def test_the_overlap_error_names_the_job():
    with pytest.raises(CandidateError, match=r"quarantine section only\): \['Quarantine plan'\]"):
        parsed(nonblocking_jobs=["Quarantine plan"])


def test_a_rerun_nonblocking_job_refuses():
    with pytest.raises(CandidateError, match="non-blocking job macOS e2e changed or reran"):
        rc.nonblocking_lane([job("macOS e2e", run_attempt=2)], 7, HEAD, {"macOS e2e"})
