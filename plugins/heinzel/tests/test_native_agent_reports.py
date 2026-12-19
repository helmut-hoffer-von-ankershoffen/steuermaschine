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
    report = invoke(rt, [*REPORT, "--parent", "/root", "--activity", "queue", "--branch", "release/v1.2.3rc4",
                         "--repo", "core", "--pr", "42"])
    assert report.exit_code == 0, report.stdout
    row = json.loads(report.stdout)
    assert row == dict(agent="/root/worker", parent="/root", state="running", role="builder", activity="queue",
                       branch="release/v1.2.3rc4", repo=reports.REPOS["core"], pr=42, seen="2027-01-15T08:00:00Z")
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
    assert invoke(rt, [*REPORT[:8], "done", "--activity", "testing"]).exit_code == 0
    active = json.loads(invoke(rt, LIST).stdout)
    assert not active["rows"] and [r["state"] for r in active["agents"]] == ["done"]
    assert not table.exists()


@pytest.mark.parametrize(("flag", "value"), [
    ("--activity", "first\nsecond"), ("--role", "x" * 111), ("--activity", "/private/data"), ("--branch", "../other"),
    ("--agent", "/home/user"), ("--parent", "/root/worker"), ("--repo", "/Users/person/project"), ("--pr", "0"),
    ("--agent", "/root/othername"), ("--parent", "/root/othername"), ("--activity", "Unlisted task"), ("--role", "Unlisted person"),
    ("--repo", "org/private"), ("--branch", "fix/product"), ("--pr", "22"), ("--state", "unknown"), ("--role", "secret"), ("--activity", "Bearer hidden"),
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
        reports.record(path, lambda: NOW, agent=f"/root/worker-{n + 1}", state="running", role="tester")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, range(6)))
    assert {r.agent for r in reports.recent(path, NOW)} == {f"/root/worker-{n + 1}" for n in range(6)}
    assert not reports.recent(path, NOW - 1)
    monkeypatch.setattr(reports, "LIMIT", 6)
    write(7)
    assert len(reports.recent(path, NOW)) == 6 and reports.recent(path, NOW)[0].agent == "/root/worker-8"
    reports.record(path, lambda: NOW + reports.TTL, agent="/root", state="waiting", role="tester")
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


@pytest.mark.parametrize(("field", "value"), [
    ("role", "Unlisted person"), ("activity", "Unlisted task"), ("repo", "org/private"), ("branch", "feat/product"),
    ("agent", "/root/othername"), ("parent", "/root/othername"), ("bead", "abc"),
])
def test_unapproved_values_in_journal_block_display_and_rewrite(local, field, value):
    rt, _ = local
    assert invoke(rt, REPORT).exit_code == 0
    path = rt.project.home / reports.FILE
    rows = json.loads(path.read_text())
    rows[0][field] = value
    bad = json.dumps(rows)
    path.write_text(bad)
    assert "agents" not in json.loads(invoke(rt, LIST).stdout)
    assert invoke(rt, REPORT).exit_code == 2 and path.read_text() == bad


def test_free_text_legacy_reports_are_never_imported(local):
    rt, _ = local
    old = rt.project.home / "agent-reports.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text('[{"activity":"Unlisted task"}]')
    assert invoke(rt, REPORT).exit_code == 0
    assert "Unlisted task" not in invoke(rt, LIST).stdout
    assert "Unlisted task" in old.read_text()
