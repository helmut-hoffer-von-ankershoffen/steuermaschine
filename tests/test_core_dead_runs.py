"""A run GitHub never starts (queued for more than a day, no job) is in no listing a command reads. The recorded run is
47899874103: queued since 7 Dec 2026, GitHub refused to cancel it, and `sm self runners apply` waited for it for two weeks."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from steuermaschine.deadruns import DEAD_AFTER, DeadRuns, listing
from steuermaschine.defaults import Subprocess, core_providers
from steuermaschine.github import Gh
from steuermaschine.github.forge import GitHub
from steuermaschine.protocols import Result

REPO = "example-org/heinzel"
SINCE = "2026-12-07T19:16:53Z"
NOW = datetime.fromisoformat("2026-12-23T00:03:00Z").timestamp()
# as `gh api repos/OWNER/NAME/actions/runs/47899874103` answered on 23 Dec 2026, without the people and the links
EDGE = {"id": 47899874103, "name": "Edge release", "head_branch": "main", "head_sha": "1e8ec541fb354e7e87777a51645630ce893f33c5",
        "path": ".github/workflows/edge.yml", "display_title": "Edge release", "event": "workflow_run", "status": "queued", "conclusion": None,
        "workflow_id": 402927602, "created_at": SINCE, "updated_at": SINCE, "run_attempt": 1, "run_started_at": SINCE}
LIVE = {**EDGE, "id": 5, "name": "CI", "created_at": "2026-12-22T23:50:00Z", "run_started_at": "2026-12-22T23:50:00Z", "updated_at": "2026-12-22T23:50:00Z"}
LISTED = {"id": "databaseId", "name": "workflowName", "head_branch": "headBranch", "created_at": "createdAt", "run_started_at": "startedAt", "updated_at": "updatedAt"}


class GitHubProcess:
    """Answers as gh does: `run list` prints exactly the fields asked for."""

    def __init__(self, *rows: dict, jobs: dict[int, str] | None = None, total: int | None = None) -> None:
        self.rows, self.jobs, self.total, self.calls = rows, jobs or {}, total, []

    def run(self, argv, cwd=None, timeout=None, env=None):
        self.calls.append(argv)
        if "/jobs" in argv[-1]:
            text = self.jobs.get(int(argv[-1].split("/runs/")[1].split("/")[0]), '{"total_count": 0, "jobs": []}')
            return Result(0, text) if text else Result(1, "", "HTTP 502")
        if argv[1] == "api":
            status = parse_qs(argv[2].partition("?")[2]).get("status")
            rows = [row for row in self.rows if not status or row["status"] in status]
            return Result(0, json.dumps({"total_count": len(rows) if self.total is None else self.total, "workflow_runs": rows}))
        fields = argv[argv.index("--json") + 1].split(",")
        return Result(0, json.dumps([{k: v for k, v in {LISTED.get(k, k): v for k, v in row.items()}.items() if k in fields} for row in self.rows]))


def runner(github: GitHubProcess) -> tuple[DeadRuns, list[str]]:
    said: list[str] = []
    return DeadRuns(github.run, lambda: NOW, said.append), said


def test_the_recorded_run_is_in_no_listing_and_is_named_once():
    github = GitHubProcess(EDGE, LIVE)
    dead, said = runner(github)
    gh = Gh(dead, REPO)
    assert [run.id for run in GitHub(dead, REPO).active().runs] == ["5"]
    rows, why, truncated = gh.pages("actions/runs", {"status": "queued"}, key="workflow_runs")
    assert ([row["id"] for row in rows], why, truncated) == ([5], "", False)
    assert gh.json(["api", f"repos/{REPO}/actions/runs?status=queued&per_page=100"])["total_count"] == 1  # readers that compare the count
    assert said == ["sm: left out, queued for more than a day without a job, GitHub never starts it: 47899874103 (Edge release on main, since 2026-12-07)"]
    assert len([call for call in github.calls if "/jobs" in call[-1]]) == 1


@pytest.mark.parametrize("status", [["--status", "queued"], ["--status=queued"], ["-s", "queued"], []])
def test_a_reader_that_asks_for_one_field_gets_that_field_without_the_dead_run(status):
    github = GitHubProcess(EDGE, LIVE)
    dead, said = runner(github)
    done = dead.run(["gh", "run", "list", "-R", REPO, *status, "--json", "headBranch", "--limit", "50"])
    assert json.loads(done.out) == [{"headBranch": "main"}] and len(said) == 1
    assert f"repos/{REPO}/actions/runs/47899874103/jobs?per_page=1" in github.calls[1]


@pytest.mark.parametrize(("row", "jobs"), [
    (EDGE, '{"total_count": 1, "jobs": [{}]}'),  # a job waits for a runner of ours: that is a queue, not a corpse
    (EDGE, ""), (EDGE, "[]"),  # not proved
    ({**EDGE, "run_attempt": 2, "run_started_at": "2026-12-22T22:00:00Z"}, '{"total_count": 0}'),  # started again two hours ago
    ({**EDGE, "status": "in_progress"}, '{"total_count": 0}'), ({**EDGE, "created_at": "", "run_started_at": None, "updated_at": "soon"}, '{"total_count": 0}'),
])
def test_what_is_not_proved_dead_stays(row, jobs):
    dead, said = runner(GitHubProcess(row, jobs={EDGE["id"]: jobs}))
    assert Gh(dead, REPO).json(["api", f"repos/{REPO}/actions/runs"])["workflow_runs"] == [row] and not said


def test_a_day_is_the_limit():
    start = datetime.fromisoformat(SINCE).timestamp()
    for age, left in ((DEAD_AFTER, 1), (DEAD_AFTER + 1, 0)):
        dead = DeadRuns(GitHubProcess(EDGE).run, lambda age=age: start + age, lambda _text: None)
        assert len(json.loads(dead.run(["gh", "run", "list", "--json", "databaseId"]).out)) == left


def test_one_page_of_several_stays_as_it_is():
    dead, said = runner(GitHubProcess(EDGE, LIVE, total=140))
    assert Gh(dead, REPO).json(["api", f"repos/{REPO}/actions/runs?status=queued"])["total_count"] == 140 and not said


@pytest.mark.parametrize("argv", [
    ["gh", "run", "list", "--status", "completed", "--json", "databaseId"], ["gh", "run", "list"], ["gh", "run", "list", "--json", "status", "-q", "length"],
    ["gh", "api", f"repos/{REPO}/actions/runs?status=in_progress"], ["gh", "api", f"repos/{REPO}/actions/runs/5"], ["gh", "api", f"repos/{REPO}/actions/runs/5/jobs"],
    ["gh", "api", "-X", "POST", f"repos/{REPO}/actions/runs"], ["gh", "api", "--paginate", f"repos/{REPO}/actions/runs"], ["git", "status", "--json"], ["gh"],
])
def test_every_other_call_is_the_plain_call(argv):
    seen = []
    done = DeadRuns(lambda given, **_kw: seen.append(given) or Result(0, "as it is"), lambda: NOW).run(argv)
    assert listing(argv) == ("", "") and seen == [argv] and done.out == "as it is"


def test_a_failed_or_unreadable_listing_is_handed_on():
    for answer in (Result(1, "", "HTTP 502"), Result(0, "no JSON"), Result(0, '{"message": "x"}'), Result(0, "[1]")):
        dead = DeadRuns(lambda _argv, answer=answer, **_kw: answer, lambda: NOW)
        assert dead.run(["gh", "run", "list", "--json", "databaseId"]) is answer
        assert dead.run(["gh", "api", f"repos/{REPO}/actions/runs"]) is answer


def test_every_command_runs_behind_it(tmp_path: Path, monkeypatch, capsys):
    """The one runner of a command, and it is still the runner that starts processes (some callers ask)."""
    commands = core_providers(tmp_path).commands
    assert isinstance(commands, Subprocess)
    github = GitHubProcess(EDGE)
    monkeypatch.setattr(Subprocess, "run", lambda _self, argv, **kw: github.run(argv, **kw))
    fresh = core_providers(tmp_path).commands
    assert json.loads(fresh.run(["gh", "run", "list", "--status", "queued", "--json", "createdAt"]).out) == []
    assert "47899874103" in capsys.readouterr().err
