"""`--for` mapping (dbd0): a failing job name may contain commas; entries split on ';' or before the next JOB=."""

import pytest

from steuermaschine_heinzel.native.queue_lib import queue_daemon


def jobs(value):
    return [(r["job"], r["bead"], r["pr"]) for r in queue_daemon.parse_mapping([value])]


def test_a_job_name_with_commas_maps_to_one_bead():
    assert jobs("Lint, contracts and types=dbd0") == [("Lint, contracts and types", "heinzel-management-dbd0", "")]


def test_comma_and_semicolon_lists_of_mapped_jobs_still_split():
    want = [("web-2", "heinzel-management-bph", ""), ("Lint, contracts and types", "heinzel-management-k2", "602")]
    assert jobs("web-2=bph,Lint, contracts and types=k2@602") == want
    assert jobs("web-2=bph; Lint, contracts and types=k2@602") == want


def test_bare_beads_keep_their_comma_list():
    assert jobs("bph,k2@602") == [("", "heinzel-management-bph", ""), ("", "heinzel-management-k2", "602")]


def test_a_bad_entry_is_still_refused():
    with pytest.raises(ValueError):
        queue_daemon.parse_mapping(["Lint, contracts=not a bead"])


@pytest.mark.parametrize("value", ["web-2=bph,junk", "web-2=bph=k2", "=bph"])
def test_text_outside_a_job_entry_is_refused_not_dropped(value):
    with pytest.raises(ValueError):
        queue_daemon.parse_mapping([value])
