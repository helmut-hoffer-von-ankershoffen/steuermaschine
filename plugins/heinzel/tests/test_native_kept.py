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
JOBS = "repos/o/r/actions/runs/7/attempts/1/jobs?per_page=30&page=1"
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


def paged(*pages, status="completed"):
    job = DONE["jobs"][0]
    return {f"{JOBS.removesuffix('&page=1')}&page={n}": {"total_count": sum(pages), "jobs": [
        job | {"id": 100 * n + i, "status": status if n == len(pages) else "completed"} for i in range(count)]}
        for n, count in enumerate(pages, 1)}


def asked(folder, answers):
    """One process reads every page; how many of them GitHub was asked for."""
    fake = FakeGh()
    for path, answer in answers.items():
        fake.on(f"api {path}", answer)
    reader = kept.Kept(fake, folder)
    assert [json.loads(reader.run(["gh", "api", path]).out) for path in answers] == list(answers.values())
    return len(fake.lines())


@pytest.mark.parametrize("lost", [1, 2, 3])
def test_the_pages_of_a_finished_attempt_are_kept_once_all_were_read(tmp_path, lost):
    pages = paged(30, 30, 1)
    assert [asked(tmp_path / "kept", pages) for _ in range(2)] == [3, 0]
    gone = json.dumps(list(pages.values())[lost - 1])
    next(file for file in (tmp_path / "kept").iterdir() if file.read_text(encoding="utf-8") == gone).unlink()
    # one file lost, whichever: only that page is asked again, and kept again
    assert [asked(tmp_path / "kept", pages) for _ in range(2)] == [1, 0]


def test_no_page_is_kept_while_another_may_change_or_is_missing(tmp_path):
    running = paged(30, 1, status="in_progress")
    assert [asked(tmp_path / "kept", running) for _ in range(2)] == [2, 2]
    first, second = paged(30, 1).items()
    assert [asked(tmp_path / "kept", dict([first])) for _ in range(2)] == [1, 1]
    moved = dict([first, (second[0], second[1] | {"total_count": 32})])
    assert [asked(tmp_path / "kept", moved) for _ in range(2)] == [2, 2]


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
