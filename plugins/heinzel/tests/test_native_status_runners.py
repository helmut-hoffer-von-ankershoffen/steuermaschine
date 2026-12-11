"""`sm status --runners [--host NAME ...]`: the self-hosted runners and their jobs from a fake GitHub API, the VM hosts
from fake answers of `runner-status --host-json`. No process, no network, no lock; the only write is the job cache. The JSON shape is the
contract of docs/status-runners.md."""

import json
from datetime import UTC, datetime

import pytest
from test_native_status import FIXTURE, runtime_for

from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native.status_lib import runners

NOW = float(FIXTURE["now"])
REPO = "helmut-hoffer-von-ankershoffen/heinzel"
M = 60
SHARED = runners.LABEL


def iso(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(name, labels, status="completed", conclusion="success", created=40 * M, started=38 * M, completed=20 * M, runner=""):
    return {"name": name, "labels": labels, "status": status, "conclusion": conclusion if status == "completed" else None,
            "created_at": iso(created), "started_at": iso(started) if started is not None else None,
            "completed_at": iso(completed) if status == "completed" else None, "runner_name": runner}


ROUTED = ["self-hosted", SHARED]
PRO_VM, MINI_VM = "ghr-mini-pro-1-20261112-114500", "ghr-mini-1-20261112-110000"
RUNS = {"workflow_runs": [
    {"id": 1, "name": "CI", "head_branch": "feat/x", "created_at": iso(41 * M), "status": "completed", "pull_requests": [{"number": 7}], "triggering_actor": {"login": "owner"}},
    {"id": 2, "name": "CI macOS main", "head_branch": "main", "created_at": iso(10 * M), "status": "in_progress", "pull_requests": [], "actor": {"login": "github-actions[bot]"}},
    {"id": 3, "name": "CI", "head_branch": "old", "created_at": iso(30 * 3600), "status": "completed", "pull_requests": []},
]}
JOBS = {
    1: {"jobs": [job("macOS smoke", ROUTED, runner="ghr-mini-pro-2-20261112-111000"),
                 job("macOS-specific tests", ROUTED, conclusion="failure", started=30 * M, completed=10 * M, runner=MINI_VM),
                 job("Test (ubuntu-24.04)", ["ubuntu-24.04"]), job("macOS smoke", ["macos-latest"], created=40 * M, started=34 * M)]},
    2: {"jobs": [job("Unit tests (macos-latest, 3.15)", ROUTED, status="in_progress", started=5 * M, runner=PRO_VM),
                 job("Quarantine (macos-latest)", ["macos-latest"], status="queued", started=None),
                 job("Electron", ["macos-latest"], created=9 * M, started=7 * M, conclusion="cancelled")]},
    3: {"jobs": [job("macOS smoke", ROUTED, created=29 * 3600 + 60, started=29 * 3600, completed=28 * 3600)]},  # older than 24 h
}
RUNNERS = {"runners": [{"name": PRO_VM, "status": "online", "busy": True,
                        "labels": [{"name": n} for n in ("self-hosted", "macOS", "ARM64", SHARED, "mini-pro")]},
                       {"name": MINI_VM, "status": "offline", "busy": False, "labels": [{"name": SHARED}, {"name": "mini"}]}]}
HOST = {"vms": [{"name": PRO_VM, "age_minutes": 15, "job": "CI macOS main / unit"}], "disk_gb": 61.2, "supervisor": "up",
        "ledger_tail": [{"time": iso(20 * M), "vm": "ghr-mini-pro-2-x", "result": "success"}]}
MINI_HOST = {"vms": [], "disk_gb": 0.0, "supervisor": "down", "ledger_tail": []}


def gh(runners_answer=RUNNERS):
    fake = FakeGh()
    fake.on(f"api repos/{REPO}/actions/runners?per_page=100", runners_answer)
    fake.on(f"api repos/{REPO}/actions/runs?per_page=100&page=1", RUNS)
    for run_id, answer in JOBS.items():
        fake.on(f"api repos/{REPO}/actions/runs/{run_id}/jobs", answer)
    fake.on(f"api repos/{REPO}/actions/variables/{runners.GATE}", {"name": runners.GATE, "value": "on"})
    fake.on(f"vm-host {runners.HOST_COMMAND}", json.dumps(HOST) + "\n" + str(170 * 1048576) + "\n")
    fake.on(f"-c {runners.HOST_COMMAND}", json.dumps(MINI_HOST) + "\n")  # `localhost`: /bin/sh -c on this Mac
    return fake


def run(tmp_path, *args, fake=None, **settings):
    fake = fake or gh()
    return invoke(runtime_for(tmp_path, fake, **settings), list(args)), fake


def test_json_is_the_documented_contract(tmp_path):
    out, fake = run(tmp_path, "--format", "json", "status", "--runners")
    assert out.exit_code == 0, out.stdout
    data = json.loads(out.stdout)
    assert set(data) == {"runners", "self_hosted_mac", "jobs_now", "jobs_24h", "hosted_macos", "waits", "speed_7d", "unread"}  # no host without --host
    assert data["runners"][0] == {"name": PRO_VM, "labels": ["self-hosted", "macOS", "ARM64", SHARED, "mini-pro"], "status": "online", "busy": True,
                                  "host": "mini-pro"}
    assert (data["runners"][1]["status"], data["runners"][1]["host"]) == ("offline", "mini")
    assert data["self_hosted_mac"] == "on"
    (now,) = data["jobs_now"]
    assert {k: now[k] for k in ("run", "job", "repo", "label", "started", "runner")} == {
        "run": 2, "job": "Unit tests (macos-latest, 3.15)", "repo": REPO, "label": SHARED, "started": iso(5 * M), "runner": PRO_VM}
    assert (now["workflow"], now["branch"], now["pr"], now["actor"], now["elapsed_minutes"], now["host"]) == (
        "CI macOS main", "main", None, "github-actions[bot]", 5.0, "mini-pro")
    day = data["jobs_24h"]
    assert (day["total"], day["succeeded"], day["failed"], day["cancelled"]) == (2, 1, 1, 0)  # self-hosted only; run 3 is older than 24 h
    assert [(j["job"], j["conclusion"], j["label"], j["hosted"], j["wait_minutes"], j["runner"]) for j in day["jobs"]] == [
        ("Electron", "cancelled", "macos-latest", True, 2.0, ""),
        ("macOS-specific tests", "failure", SHARED, False, 10.0, MINI_VM),
        ("macOS smoke", "success", "macos-latest", True, 6.0, ""),
        ("macOS smoke", "success", SHARED, False, 2.0, "ghr-mini-pro-2-20261112-111000")]
    assert day["jobs"][1]["minutes"] == 20.0 and day["jobs"][1]["host"] == "mini"
    assert data["hosted_macos"] == {"queued": 1, "wait_minutes_median": 4.0, "wait_minutes_max": 6.0}
    assert data["waits"] == {"hosted": {"median_minutes": 4.0, "p90_minutes": 6.0, "jobs": 2},
                             "self_hosted": {"median_minutes": 6.0, "p90_minutes": 35.0, "jobs": 4}}
    # like against like: only "macOS smoke" ran green on both sides (self-hosted 18 and 60 min, hosted 14 min)
    assert data["speed_7d"] == {"hosted": {"wait_median_minutes": 6.0, "run_median_minutes": 14.0, "runs": 1},
                                "self_hosted": {"wait_median_minutes": 1.5, "run_median_minutes": 39.0, "runs": 2}}
    assert data["unread"] == []
    assert fake.writes() == []
    assert not any(c[0] in ("ssh", "/bin/sh") for c in fake.calls)


def test_finished_runs_come_from_the_cache(tmp_path):
    run(tmp_path, "--format", "json", "status", "--runners")
    out, fake = run(tmp_path, "--format", "json", "status", "--runners")
    assert out.exit_code == 0, out.stdout
    jobs = [line for line in fake.lines() if "/jobs" in line]
    assert jobs == [f"api repos/{REPO}/actions/runs/2/jobs?per_page=100&filter=latest"]  # only the run still in progress
    assert json.loads(out.stdout)["jobs_24h"]["total"] == 2


def test_each_host_is_read_once_over_ssh_or_locally(tmp_path):
    out, fake = run(tmp_path, "--format", "json", "status", "--runners", "--host", "mini-pro", "--host", "mini",
                    status_runner_hosts={"mini-pro": "vm-host", "mini": "localhost"})
    data = json.loads(out.stdout)
    pro = {"name": "mini-pro", "vms": HOST["vms"], "disk_gb": 170.0, "vm_disk_gb": 61.2, "supervisor": "up", "ledger_tail": HOST["ledger_tail"], "error": ""}
    assert data["hosts"] == [pro, {"name": "mini", "vms": [], "disk_gb": None, "vm_disk_gb": 0.0, "supervisor": "down", "ledger_tail": [], "error": ""}]
    assert data["host"] == pro  # the first --host, for readers of the first contract
    (ssh,) = [c for c in fake.calls if c[0] == "ssh"]
    assert ssh[-2:] == ["vm-host", runners.HOST_COMMAND] and "BatchMode=yes" in ssh
    assert [c for c in fake.calls if c[0] == "/bin/sh"] == [["/bin/sh", "-c", runners.HOST_COMMAND]]


def test_an_unreachable_host_is_reported_not_fatal(tmp_path):
    out, _ = run(tmp_path, "--format", "json", "status", "--runners", "--host", "elsewhere")
    assert out.exit_code == 0
    (host,) = json.loads(out.stdout)["hosts"]
    assert host["error"] and host["supervisor"] == "" and host["disk_gb"] is None
    text, _ = run(tmp_path, "status", "--runners", "--host", "elsewhere")
    assert "Host elsewhere: not read: " in text.stdout


def test_more_than_four_hosts_are_refused(tmp_path):
    out, fake = run(tmp_path, "status", "--runners", *[w for n in "abcde" for w in ("--host", n)])
    assert out.exit_code == 2 and fake.calls == []


def test_text_and_markdown_views(tmp_path):
    out, _ = run(tmp_path, "status", "--runners", "--host", "mini-pro", status_runner_hosts={"mini-pro": "vm-host"})
    text = out.stdout
    assert f"Runners: 1 of 2 online, 1 busy; {runners.GATE}=on" in text
    assert "Self-hosted runners:" in text and PRO_VM in text and "busy" in text
    assert f"Last 24 h on {SHARED}: 2 jobs, 1 succeeded, 1 failed, 0 cancelled" in text
    assert "Hosted macOS now: 1 queued; queue wait over 24 h: median 4.0m, max 6.0m" in text
    assert "Wait for a runner, 7 days, self-hosted: median 6.0m, p90 35.0m over 4 jobs" in text
    assert "Same jobs, 7 days, hosted: median run 14.0m, median wait 6.0m over 1 green jobs" in text
    assert "Host mini-pro: supervisor up, free disk 170.0 GB" in text
    md, _ = run(tmp_path, "status", "--runners", "--md")
    assert f"### Running now on {SHARED}" in md.stdout and "| 2 | mini-pro | CI macOS main |" in md.stdout


def test_a_runner_list_github_refuses_is_named_and_the_rest_still_shows(tmp_path):
    out, _ = run(tmp_path, "--format", "json", "status", "--runners", fake=gh(runners_answer=403))
    data = json.loads(out.stdout)
    assert data["runners"] == [] and data["jobs_24h"]["total"] == 2
    assert data["unread"][0].startswith("runners: ")


@pytest.mark.parametrize("args", [["--host", "x"], ["--runners", "--prs"], ["--runners", "--stats"], ["--runners", "--write"]])
def test_refused_combinations_exit_2(tmp_path, args):
    out, fake = run(tmp_path, "status", *args)
    assert out.exit_code == 2
    assert fake.calls == []


def test_labels_and_hosts():
    assert runners.label_of({"labels": ["self-hosted", SHARED]}) == SHARED
    assert runners.label_of({"labels": ["self-hosted", "mini-pro"]}) == "mini-pro"  # a job that asked for one host
    assert runners.label_of({"labels": ["self-hosted", "heinzel-mac-ci"]}) == "heinzel-mac-ci"  # Core's CI jobs
    assert not runners.is_hosted("heinzel-mac-ci")
    assert runners.host_of("ghr-air-1-20261211-101500") == "air"
    assert runners.label_of({"labels": ["macos-latest"]}) == "macos-latest"
    assert runners.label_of({"labels": ["macos-15"]}) == "macos-15"  # any hosted macOS image
    assert runners.label_of({"labels": ["self-hosted", "linux"]}) == ""
    assert runners.label_of({"labels": ["ubuntu-24.04"]}) == ""
    assert (runners.host_of(PRO_VM), runners.host_of(MINI_VM), runners.host_of("some-runner"), runners.host_of(None)) == ("mini-pro", "mini", "", "")
