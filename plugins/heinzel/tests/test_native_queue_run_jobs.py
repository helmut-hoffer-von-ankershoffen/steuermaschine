"""The jobs of a run are read in small pages, and only a complete list is a list."""

import re

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib, run_jobs, runner_lost
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd
from steuermaschine_heinzel.native.release_lib import candidate_capacity, rejection

RUN = "repos/o/r/actions/runs/7/attempts/2"


class GitHub:
    """A run of COUNT jobs; a page of more than 30 is answered with nothing, as the 502 is."""

    def __init__(self, count, **changed):
        self.jobs = [{"id": n, "name": f"job {n}", "run_attempt": 2} for n in range(1, count + 1)]
        self.changed, self.asked = changed, []

    def __call__(self, path):
        self.asked.append(path)
        size, page = (int(n) for n in re.findall(r"page=(\d+)", path))
        if size > 30:
            return None
        whole = {"total_count": len(self.jobs), "jobs": self.jobs[(page - 1) * size : page * size]}
        return self.changed.get(f"page{page}", whole)


@pytest.mark.parametrize(("count", "pages"), [(1, 1), (30, 1), (31, 2), (90, 3), (1000, 34)])
def test_every_page_is_read_once_and_the_answer_is_one_list(count, pages):
    github = GitHub(count)
    assert run_jobs.read(github, RUN) == {"total_count": count, "jobs": github.jobs}
    assert github.asked == [f"{RUN}/jobs?per_page=30&page={n}" for n in range(1, pages + 1)]


JOB = {"id": 31, "name": "x", "run_attempt": 2}
REST = [JOB | {"id": n} for n in range(31, 61)]


@pytest.mark.parametrize("second", [
    None,  # the 502
    [], {}, {"total_count": 60}, {"total_count": "60", "jobs": REST},
    {"total_count": 60, "jobs": []},  # cut short
    {"total_count": 61, "jobs": REST},  # the count moved
    {"total_count": 60, "jobs": [*REST, JOB | {"id": 61}]},  # more than counted
    {"total_count": 60, "jobs": [JOB | {"id": n} for n in range(1, 31)]},  # the first page again
    {"total_count": 60, "jobs": [job | {"run_attempt": 3} for job in REST]},  # repeated between the pages
])
def test_a_page_that_is_missing_or_does_not_fit_makes_the_list_unknown(monkeypatch, second):
    github = GitHub(60, page2=second)
    assert run_jobs.read(github, RUN) is None
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: github(a[1]))
    assert hzlib.jobs_payload("o/r", 7, 2) is None and qd.attempt_jobs(7, 2) is None and hzlib._attempt_jobs(7, 2) is None
    assert runner_lost.attempt_jobs("o/r", 7, 2, github) is None


def test_more_jobs_than_the_bound_are_unknown():
    assert run_jobs.read(GitHub(run_jobs.MOST + 21), RUN) is None


def test_the_release_readers_ask_in_the_same_pages(monkeypatch):
    github = GitHub(90)
    monkeypatch.setattr(candidate_capacity, "get", github)
    monkeypatch.setattr(rejection, "api", github)
    assert candidate_capacity.paged("actions/runs/7/attempts/2/jobs", "jobs") == github.jobs
    assert rejection.paginated(RUN + "/jobs", "jobs") == github.jobs
    assert len(github.asked) == 6
