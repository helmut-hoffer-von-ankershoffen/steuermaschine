"""Explicit, short-lived worker reports are independent of durable agent routing."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from coord_kit import NOW, app_runtime

from steuermaschine.testing import invoke
from steuermaschine_heinzel import state
from steuermaschine_heinzel.native.agents_lib import reports

LIST = ["--format", "json", "work", "agents", "list"]
REPORT = ["--format", "json", "work", "agents", "report", "--agent", "/root/worker", "--state", "running", "--role", "builder"]


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    table = tmp_path / "routes.md"
    table.write_text("| abc | PR #4 review | old | model |\n")
    rt = app_runtime(tmp_path, agents_table=str(table))
    monkeypatch.setattr(state, "root", lambda: rt.project.home)
    return rt, table


def test_reports_expire_without_hiding_routes(local):
    rt, table = local
    before = table.read_text()
    legacy = {"file": str(table), "rows": [before.strip()]}
    assert json.loads(invoke(rt, LIST).stdout) == legacy
    report = invoke(rt, [*REPORT, "--parent", "/root", "--activity", "Testing queue", "--bead", "abc", "--branch", "fix/updater",
                         "--repo", "org/core", "--pr", "42"])
    assert report.exit_code == 0, report.stdout
    row = json.loads(report.stdout)
    assert row == dict(agent="/root/worker", parent="/root", state="running", role="builder", activity="Testing queue", bead="abc",
                       branch="fix/updater", repo="org/core", pr=42, seen="2027-01-15T08:00:00Z")
    rt.providers.clock.sleep(reports.TTL - 1)
    assert json.loads(invoke(rt, LIST).stdout) == {**legacy, "agents": [row]}
    rt.providers.clock.sleep(1)
    assert json.loads(invoke(rt, LIST).stdout) == legacy
    assert table.read_text() == before and not rt.providers.commands.calls


def test_terminal_report_replaces_old_worker_without_a_tracker(local):
    rt, table = local
    table.unlink()
    assert invoke(rt, LIST).exit_code == 2
    assert invoke(rt, REPORT).exit_code == 0
    assert invoke(rt, [*REPORT[:8], "done", "--activity", "Tests passed"]).exit_code == 0
    active = json.loads(invoke(rt, LIST).stdout)
    assert not active["rows"] and [r["state"] for r in active["agents"]] == ["done"]
    assert not table.exists()


@pytest.mark.parametrize(("flag", "value"), [
    ("--activity", "first\nsecond"), ("--role", "x" * 111), ("--activity", "/private/data"), ("--branch", "../other"),
    ("--agent", "/home/user"), ("--parent", "/root/worker"), ("--repo", "/Users/person/project"), ("--pr", "0"),
    ("--bead", "bad id"), ("--state", "unknown"), ("--role", "secret"), ("--activity", "Bearer hidden"),
    ("--activity", "password: abc"), ("--activity", "ghp_fakevalue"), ("--activity", "sk-fakevalue"),
])
def test_bad_input_is_never_echoed_or_recorded(local, flag, value):
    rt, _ = local
    argv = REPORT.copy()
    if flag in argv:
        argv[argv.index(flag) + 1] = value
    else:
        argv.extend([flag, value])
    result = invoke(rt, argv)
    assert result.exit_code == 2
    if len(value) > 3:
        assert value not in result.stdout
    assert not (rt.project.home / reports.FILE).exists()


def test_bounded_concurrent_updates_and_clock_skew(tmp_path, monkeypatch):
    path = tmp_path / reports.FILE

    def write(n):
        reports.record(path, lambda: NOW, agent=f"agent{n}", state="running", role="tester")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, range(6)))
    assert {r.agent for r in reports.recent(path, NOW)} == {f"agent{n}" for n in range(6)}
    assert not reports.recent(path, NOW - 1)
    monkeypatch.setattr(reports, "LIMIT", 6)
    write(7)
    assert len(reports.recent(path, NOW)) == 6 and reports.recent(path, NOW)[0].agent == "agent7"
    reports.record(path, lambda: NOW + reports.TTL, agent="new", state="waiting", role="tester")
    assert len(json.loads(path.read_text())) == 1


def test_untrusted_file_neither_leaks_nor_overwrites(local):
    rt, _ = local
    assert invoke(rt, REPORT).exit_code == 0
    path = rt.project.home / reports.FILE
    text = path.read_text().replace("builder", "/private/location")
    path.write_text(text)
    assert "agents" not in json.loads(invoke(rt, LIST).stdout)
    assert invoke(rt, REPORT).exit_code == 2 and path.read_text() == text


def test_reports_without_a_tracker_config(tmp_path, monkeypatch):
    rt = app_runtime(tmp_path, coord_tracker_dir=None, coord_document=None)
    monkeypatch.setattr(state, "root", lambda: tmp_path)
    assert invoke(rt, LIST).exit_code == 2
    assert invoke(rt, REPORT).exit_code == 0
    data = json.loads(invoke(rt, LIST).stdout)
    assert data["agents"][0]["agent"] == "/root/worker" and data["rows"] == [] and data["file"] == ""
