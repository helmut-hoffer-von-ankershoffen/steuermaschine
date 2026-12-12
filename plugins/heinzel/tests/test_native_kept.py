"""Answers that cannot change are read from disk; everything that can still change is asked again."""

import json
import os
import time

import pytest
from test_native_status import runtime_for

from steuermaschine.github.testing import FakeGh
from steuermaschine.native import runtime, using
from steuermaschine_heinzel.native import kept, readmemo

SHA = "a" * 40
JOBS = "repos/o/r/actions/runs/7/attempts/1/jobs?per_page=100"
DONE = {"total_count": 1, "jobs": [{"status": "completed", "completed_at": "2026-01-01T10:00:00Z"}]}


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["gh", "api", JOBS], True),
        (["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "GET", JOBS], True),
        (["gh", "api", "--allow-escape-sequences", "repos/o/r/actions/jobs/9/logs"], True),
        (["gh", "api", f"repos/o/r/compare/{SHA}...{SHA}?per_page=1"], True),
        (["gh", "api", f"repos/o/r/contents/a/b.py?ref={SHA}"], True),
        (["gh", "api", "repos/o/r/contents/a/b.py?ref=main"], False),
        (["gh", "api", f"repos/o/r/compare/{SHA}...main"], False),
        (["gh", "api", "repos/o/r/actions/runs/7/jobs?per_page=100"], False),
        (["gh", "api", JOBS, "--jq", ".jobs"], False),
        (["gh", "api", "-X", "POST", JOBS], False),
        (["gh", "run", "view", "7"], False),
    ],
)
def test_only_reads_of_fixed_things_are_candidates(argv, expected):
    assert kept.candidate(argv) is expected


@pytest.mark.parametrize(
    "answer",
    [
        {"total_count": 1, "jobs": [{"status": "in_progress", "completed_at": None}]},
        {"total_count": 2, "jobs": DONE["jobs"]},
        {"total_count": 0, "jobs": []},
        {"message": "Not Found"},
    ],
)
def test_an_attempt_that_may_still_change_is_not_permanent(answer):
    assert not kept.permanent(["gh", "api", JOBS], json.dumps(answer), time.time())


def test_a_young_finished_attempt_waits_until_no_further_job_can_appear():
    ended = 1767261600.0  # 2026-01-01T10:00:00Z
    assert not kept.permanent(["gh", "api", JOBS], json.dumps(DONE), ended + kept.SETTLED - 1)
    assert kept.permanent(["gh", "api", JOBS], json.dumps(DONE), ended + kept.SETTLED)


def test_a_permanent_answer_is_asked_once_across_runners_and_old_files_go(tmp_path):
    fake = FakeGh().on(f"api {JOBS}", DONE).on("api repos/o/r/actions/jobs/9/logs", 502)
    folder = tmp_path / "kept"
    for _ in range(2):  # a second process finds the file of the first
        assert json.loads(kept.Kept(fake, folder).run(["gh", "api", JOBS]).out) == DONE
    for _ in range(2):  # a failure is never kept
        assert kept.Kept(fake, folder).run(["gh", "api", "repos/o/r/actions/jobs/9/logs"]).rc
    assert len(fake.lines()) == 3
    assert len(list(folder.iterdir())) == 1
    os.utime(next(folder.iterdir()), (0, 0))
    kept.prune(folder, time.time())
    assert not list(folder.iterdir())


def test_inside_a_command_the_runner_is_wrapped_once_and_restored(tmp_path):
    fake = FakeGh().on(f"api {JOBS}", DONE)
    with using(runtime_for(tmp_path, fake)):
        with kept.kept(), kept.kept():
            assert runtime().providers.commands.real is fake
            runtime().providers.commands.run(["gh", "api", JOBS])
        assert runtime().providers.commands is fake
        with readmemo.memo():  # `sm why` uses the same files
            runtime().providers.commands.run(["gh", "api", JOBS])
    assert len(fake.lines()) == 1
