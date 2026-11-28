"""The owner waiver names its KNOWN flake's bead by any bead id the KNOWN registry accepts (bead et9a)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "moved"))
import test_native_release_candidate_policy as case

from steuermaschine_heinzel.native.queue_lib import release_candidate
from steuermaschine_heinzel.native.release_lib import candidate_policy as policy

reviewed_policy = case.reviewed_policy  # the release policy fixture of the waiver cases


@pytest.mark.parametrize("bead", ["es8j", "4naa3", "heinzel-management-es8j"])
def test_a_waiver_accepts_the_bead_ids_the_known_registry_accepts(bead):
    known = lambda run, attempt: ("known", f"{case.JOB}=KNOWN({bead}) via 1 failing test(s)")  # noqa: E731
    _, record = policy.waived_view(case._world(), case.HEAD, case.WAIVER | {"bead": bead}, known, aggregate="CI OK", runs=case.RUNS)
    assert record["bead"] == bead


@pytest.mark.parametrize("bead", ["", "x", "ES8J", "abcdefg", "es8j; rm", "es8j\n"])
def test_a_waiver_still_refuses_what_is_no_bead_id(bead):
    known = lambda run, attempt: ("known", f"{case.JOB}=KNOWN({bead}) via 1 failing test(s)")  # noqa: E731
    with pytest.raises(release_candidate.CandidateError, match="bead id"):
        policy.waived_view(case._world(), case.HEAD, case.WAIVER | {"bead": bead}, known, aggregate="CI OK", runs=case.RUNS)
