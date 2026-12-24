"""`sm status --runners [--host NAME ...]`: the self-hosted runners and their jobs from a fake GitHub API, the VM hosts
from fake answers of `runner-status --host-json`. No process, no network, no lock; the only write is the job cache. The JSON shape is the
contract of docs/status-runners.md."""

import json
import socket
import time
from datetime import UTC, datetime

import pytest
from test_native_status import FIXTURE, runtime_for

from steuermaschine import runners
from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import status as heinzel_status
from steuermaschine_heinzel.native.flow_lib import record as flow_record

NOW = float(FIXTURE["now"])
REPO = "helmut-hoffer-von-ankershoffen/heinzel"
M = 60
SHARED = heinzel_status.RUNNER_LABELS[0]
HOST_COMMAND = runners.host_command(runners.Profile(labels=heinzel_status.RUNNER_LABELS, gate_variable=heinzel_status.RUNNER_GATE))
GATE = heinzel_status.RUNNER_GATE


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
    fake.on(f"api repos/{REPO}/actions/variables/{GATE}", {"name": GATE, "value": "on"})
    fake.on(f"vm-host {HOST_COMMAND}", json.dumps(HOST) + "\n" + str(170 * 1048576) + "\n")
    fake.on(f"-c {HOST_COMMAND}", json.dumps(MINI_HOST) + "\n")  # `localhost`: /bin/sh -c on this Mac
    return fake


def run(tmp_path, *args, fake=None, **settings):
    fake = fake or gh()
    return invoke(runtime_for(tmp_path, fake, **settings), list(args)), fake


def test_json_is_the_documented_contract(tmp_path):
    out, fake = run(tmp_path, "--format", "json", "status", "--runners")
    assert out.exit_code == 0, out.stdout
    data = json.loads(out.stdout)
    assert set(data) == {"runners", "self_hosted_mac", "jobs_now", "jobs_waiting", "jobs_24h", "hosted_macos", "waits", "speed_7d", "unread", "rate_limit",
                         "golden_latest"}  # no host without --host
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


def test_what_was_read_is_kept_for_sm_flow_and_a_failure_to_keep_it_is_none_of_the_command(tmp_path, capsys):
    run(tmp_path, "status", "--runners")
    kept = json.loads((flow_record.folder() / "machines.json").read_text())
    assert [(job["job"], job["repo"], job["host"], job["runner"]) for job in kept["jobs"]] == [("Unit tests (macos-latest, 3.15)", "core", "mini-pro", PRO_VM)]
    assert set(kept) == {"at", "hosts", "jobs"} and (flow_record.folder() / "machines.json").stat().st_mode & 0o777 == 0o600
    (flow_record.folder() / "machines.json").unlink()
    run(tmp_path, "status", "--runners", "--host", "mini-pro")  # a look at one machine is no picture of all
    assert not (flow_record.folder() / "machines.json").exists()
    flow_record.folder().rmdir()
    flow_record.folder().write_text("in the way")
    out, _ = run(tmp_path, "status", "--runners")
    assert out.exit_code == 0 and "the machines were not kept for sm flow" in out.stderr


def test_finished_runs_come_from_the_cache(tmp_path):
    run(tmp_path, "--format", "json", "status", "--runners")
    out, fake = run(tmp_path, "--format", "json", "status", "--runners")
    assert out.exit_code == 0, out.stdout
    jobs = [line for line in fake.lines() if "/jobs" in line]
    assert jobs == [f"api repos/{REPO}/actions/runs/2/jobs?per_page=100&filter=latest -i"]  # only the run still in progress
    assert json.loads(out.stdout)["jobs_24h"]["total"] == 2


def test_each_host_is_read_once_over_ssh_or_locally(tmp_path):
    out, fake = run(tmp_path, "--format", "json", "status", "--runners", "--host", "mini-pro", "--host", "mini",
                    status_runner_hosts={"mini-pro": "vm-host", "mini": "localhost"})
    data = json.loads(out.stdout)
    pro = {"name": "mini-pro", "vms": [{**v, "golden": None, "image": ""} for v in HOST["vms"]],
           "disk_gb": 170.0, "vm_disk_gb": 61.2, "supervisor": "up", "ledger_tail": HOST["ledger_tail"], "error": ""}
    mini = {"name": "mini", "vms": [], "disk_gb": None, "vm_disk_gb": 0.0, "supervisor": "down", "ledger_tail": [], "error": ""}
    assert [{k: h[k] for k in pro} for h in data["hosts"]] == [pro, mini]  # the first contract's fields, unchanged
    assert [h["availability"] for h in data["hosts"]] == ["busy", "offline"]  # its VM runs a job; an older host without the gate line
    assert data["host"] == data["hosts"][0]  # the first --host, for readers of the first contract
    (ssh,) = [c for c in fake.calls if c[0] == "ssh"]
    assert ssh[-2:] == ["vm-host", HOST_COMMAND] and "BatchMode=yes" in ssh
    assert [c for c in fake.calls if c[0] == "/bin/sh"] == [["/bin/sh", "-c", HOST_COMMAND]]


def test_an_unreachable_host_is_reported_not_fatal(tmp_path):
    out, _ = run(tmp_path, "--format", "json", "status", "--runners", "--host", "elsewhere")
    assert out.exit_code == 0
    (host,) = json.loads(out.stdout)["hosts"]
    assert host["error"] and host["supervisor"] == "" and host["disk_gb"] is None
    text, _ = run(tmp_path, "status", "--runners", "--host", "elsewhere", "--jobs")
    assert "Host elsewhere: offline: not read: " in text.stdout
    short, _ = run(tmp_path, "status", "--runners", "--host", "elsewhere")
    assert short.stdout.startswith("elsewhere") and "offline (" in short.stdout.splitlines()[0]


def test_more_than_four_hosts_are_refused(tmp_path):
    out, fake = run(tmp_path, "status", "--runners", *[w for n in "abcde" for w in ("--host", n)])
    assert out.exit_code == 2 and fake.calls == []


def test_text_and_markdown_views(tmp_path):
    out, _ = run(tmp_path, "status", "--runners", "--host", "mini-pro", "--jobs", status_runner_hosts={"mini-pro": "vm-host"})
    text = out.stdout
    assert f"Runners: 1 of 2 online, 1 busy; {GATE}=on" in text
    assert "Self-hosted runners:" in text and PRO_VM in text and "busy" in text
    assert f"Last 24 h on {SHARED}: 2 jobs, 1 succeeded, 1 failed, 0 cancelled" in text
    assert "Hosted macOS now: 1 queued; queue wait over 24 h: median 4.0m, max 6.0m" in text
    assert "Wait for a runner, 7 days, self-hosted: median 6.0m, p90 35.0m over 4 jobs" in text
    assert "Same jobs, 7 days, hosted: median run 14.0m, median wait 6.0m over 1 green jobs" in text
    assert "Host mini-pro: busy, 0 runners online" in text and "  supervisor up, free disk 170.0 GB; 24 h: 0 jobs, 0 failed, 0 min" in text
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
    own = heinzel_status.RUNNER_LABELS
    assert runners.label_of({"labels": ["self-hosted", SHARED]}, own) == SHARED
    assert runners.label_of({"labels": ["self-hosted", "mini-pro"]}, own) == "mini-pro"  # a job that asked for one host
    assert runners.label_of({"labels": ["self-hosted", "heinzel-mac-ci"]}, own) == "heinzel-mac-ci"  # Core's CI jobs
    release = {"labels": ["self-hosted", "heinzel-mac-release"]}  # Core's release jobs since the rename (12-12)
    assert runners.label_of(release, own) == "heinzel-mac-release"
    assert not runners.is_hosted("heinzel-mac-release", own)
    assert not runners.is_hosted("heinzel-mac-ci", own)
    assert runners.host_of("ghr-air-1-20261211-101500") == "air"
    assert runners.label_of({"labels": ["macos-latest"]}, own) == "macos-latest"
    assert runners.label_of({"labels": ["macos-15"]}, own) == "macos-15"  # any hosted macOS image
    assert runners.label_of({"labels": ["self-hosted", "linux"]}, own) == ""
    assert runners.label_of({"labels": ["ubuntu-24.04"]}, own) == ""
    assert (runners.host_of(PRO_VM), runners.host_of(MINI_VM), runners.host_of("some-runner"), runners.host_of(None)) == ("mini-pro", "mini", "", "")


# ----------------------------------------------------------------------------- hosts.toml, gates, availability
GATE_LINE = "gate memory={mem} power_gate={pg} ac={ac} idle={idle} idle_min=300 softnet={sn} drain=no slots=2 label={label} release={rel}"
PRO_GATE = GATE_LINE.format(mem="ok", pg=0, ac="", idle="", sn="ok", label="mini-pro", rel=1)
AIR_GATE = GATE_LINE.format(mem="ok", pg=1, ac="no", idle="40", sn="not-setuid /opt/homebrew/Cellar/softnet/0.1/bin/softnet", label="air", rel=0)
MINI_GATE = GATE_LINE.format(mem="low", pg=0, ac="", idle="", sn="ok", label="mini", rel=1) + " pressure=2 swap_mb=59392 swap_limit_mb=4096"
HOSTS_TOML = """
[[host]]
name = "mini"
ssh = "mini"
hostname = "Build-Mac"
roles = ["sm", "runner-ci", "runner-release"]

[[host]]
name = "pro"
ssh = "pro-alias"
hostname = "Build-Mac-Pro"
roles = ["runner-ci", "runner-release"]

[[host]]
name = "air"
ssh = "air-alias"
hostname = "Laptop"
roles = ["runner-ci"]

[[host]]
name = "desk"
ssh = "desk"
roles = []
"""


def listed(tmp_path, monkeypatch):
    records = tmp_path / "records"
    (records / "config").mkdir(parents=True)
    (records / "config" / "hosts.toml").write_text(HOSTS_TOML)
    monkeypatch.setattr(socket, "gethostname", lambda: "build-mac.local")
    fake = gh()
    fake.on(f"pro-alias {HOST_COMMAND}", json.dumps(HOST) + "\n" + str(170 * 1048576) + "\n" + PRO_GATE + "\n")
    fake.on(f"air-alias {HOST_COMMAND}", json.dumps({**MINI_HOST, "supervisor": "up"}) + "\n" + str(90 * 1048576) + "\n" + AIR_GATE + "\n")
    fake.on(f"-c {HOST_COMMAND}", json.dumps({**MINI_HOST, "supervisor": "up"}) + "\n" + str(50 * 1048576) + "\n" + MINI_GATE + "\n")
    return records, fake


def test_without_host_every_runner_host_of_hosts_toml_is_read_this_mac_locally(tmp_path, monkeypatch):
    records, fake = listed(tmp_path, monkeypatch)
    out, _ = run(tmp_path, "--format", "json", "status", "--runners", fake=fake, queue_records_dir=str(records))
    data = json.loads(out.stdout)
    assert [h["name"] for h in data["hosts"]] == ["mini", "pro", "air"]  # desk has no runner role
    assert [c for c in fake.calls if c[0] == "/bin/sh"] == [["/bin/sh", "-c", HOST_COMMAND]]  # mini is this Mac
    assert sorted(c[-2] for c in fake.calls if c[0] == "ssh") == ["air-alias", "pro-alias"]
    mini, pro, air = data["hosts"]
    assert (mini["availability"], mini["reasons"], mini["label"], mini["roles"]) == (
        "gated", ["memory: pressure level 2, swap used 59392 MB (limit 4096 MB)"], "mini", ["sm", "runner-ci", "runner-release"])
    assert (pro["availability"], pro["busy_slots"], pro["slots"], pro["runners_online"], pro["release_host"]) == ("busy", 1, 2, 1, True)
    assert (air["availability"], air["release_host"]) == ("gated", False)
    assert air["reasons"] == ["AC: on battery", "idle: in use (idle 0 of 5 min)"]
    assert air["warnings"] == ["softnet not-setuid: new VMs fall back to NAT"]
    assert air["gate"] == {"memory": "ok", "power_gate": True, "ac_power": False, "idle_seconds": 40, "idle_min_seconds": 300,
                           "softnet": "not-setuid", "drain": False}
    short, _ = run(tmp_path, "status", "--runners", fake=fake, queue_records_dir=str(records))
    assert [line.split()[0] for line in short.stdout.splitlines()[:3]] == ["mini", "pro", "air"]
    assert "memory: pressure level 2, swap used 59392 MB (limit 4096 MB)" in short.stdout
    assert "air   CI only      2 slots  waiting: AC: on battery · idle: in use (idle 0 of 5 min) · softnet not-setuid: new VMs fall back to NAT" in short.stdout, short.stdout
    assert "waiting: AC: on battery" in short.stdout and "softnet not-setuid" in short.stdout
    text, _ = run(tmp_path, "status", "--runners", "--jobs", fake=fake, queue_records_dir=str(records))
    assert "Host air: gated, 0 of 2 slots busy, 0 runners online; runner-ci" in text.stdout and "  gated: AC: on battery" in text.stdout
    assert "Host pro (mini-pro): busy, 1 of 2 slots busy, 1 runners online; runner-ci, runner-release" in text.stdout


def test_host_overrides_the_list_and_takes_its_ssh_alias(tmp_path, monkeypatch):
    records, fake = listed(tmp_path, monkeypatch)
    out, _ = run(tmp_path, "--format", "json", "status", "--runners", "--host", "pro", fake=fake, queue_records_dir=str(records))
    assert [h["name"] for h in json.loads(out.stdout)["hosts"]] == ["pro"]
    assert [c[-2] for c in fake.calls if c[0] == "ssh"] == ["pro-alias"]


def test_an_idle_host_with_a_waiting_vm_is_idle_and_a_full_one_busy():
    view = runners.RunnersView()
    host = runners.Host(name="pro", supervisor="up", vms=[runners.HostVm(name="ghr-mini-pro-1-x")])
    runners.gates(host, PRO_GATE)
    assert runners.availability(host, view).availability == "idle"
    host.vms = [runners.HostVm(name="a", job="CI / x"), runners.HostVm(name="b", job="CI / y")]
    assert runners.availability(host, view).availability == "busy"
    host.vms = []
    host.gate = runners.HostGate(memory="ok", drain=True)
    assert (runners.availability(host, view).availability, host.reasons) == ("gated", ["drain: the supervisor finishes its jobs for a restart"])


def test_a_slot_is_busy_whichever_of_our_repositories_it_works_for_and_its_job_is_named():
    # 24 December: the second VM of the Mini worked for steuermaschine, and the line named only Core's job
    now = runners.JobNow(run=51607458482, job="macOS tests", repo="o/core", label="self-hosted", branch="main", elapsed_minutes=9.0, runner="ghr-mini-2-20261224-154345", host="mini")
    view = runners.RunnersView(jobs_now=[now])
    host = runners.Host(name="mini", label="mini", supervisor="up", slots=2, vms=[
        runners.HostVm(name="ghr-mini-1-20261224-154331", job="CI / test  push refs/heads/main  by somebody  run 51605381359"),
        runners.HostVm(name="ghr-mini-2-20261224-154345", job="CI / macos-tests  workflow_dispatch refs/heads/main  by somebody  run 51607458482")])
    runners.availability(host, view)
    assert runners.host_state(host, [now]) == "busy 2/2: macOS tests (main) 9 min, CI / test (another repository)"
    host.vms[1].job = ""  # the VM has not written its job yet, GitHub names it already
    assert runners.availability(host, view).busy_slots == 2


def test_a_missing_or_broken_hosts_file_lists_nothing(tmp_path):
    assert runners.listed_hosts(None) == [] and runners.listed_hosts(tmp_path) == []
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "hosts.toml").write_text("[[host]]\nname = 1\n")
    assert runners.listed_hosts(tmp_path) == []


def test_image_versions_of_hosts_and_vms_and_the_latest_and_unknown_stays_unknown(tmp_path):
    config = tmp_path / "config.sh"
    config.write_text("# x\nGOLDEN_VERSION=9   # bump\n")
    assert runners.golden_of(config) == 9
    assert runners.golden_of(tmp_path / "none.sh") is None and runners.golden_of(None) is None
    vms = [{"name": "a", "golden": 8}, {"name": "b"}]
    answers = iter([json.dumps({"vms": vms, "supervisor": "up"}) + "\n1\ngate slots=2 label=mini golden=9\n",
                    json.dumps({"vms": [], "supervisor": "up"}) + "\n1\ngate slots=2 label=air\n"])
    new, old = (runners.read_host(lambda *a, **k: next(answers), name, "localhost") for name in ("n", "o"))
    assert (new.golden, [v.golden for v in new.vms], old.golden) == (9, [8, None], None)
    view = runners.RunnersView(hosts=[new, old], host=new, golden_latest=9)
    text = "\n".join(view.render_hosts())
    assert "image v9, VMs v8 ?" in text and "Latest VM image: v9" in text
    data = view.model_dump(mode="json")
    assert data["golden_latest"] == 9 and data["hosts"][1]["golden"] is None and data["hosts"][0]["vms"][1]["golden"] is None


def test_image_fill_stamps_of_hosts_and_vms_the_latest_fill_and_a_stale_one(tmp_path):
    fresh = time.strftime("%Y%m%dT%H%MZ", time.gmtime(time.time() - 3600))
    old = time.strftime("%Y%m%dT%H%MZ", time.gmtime(time.time() - 50 * 3600))
    vms = [{"name": "a", "golden": 9, "image": f"v9@{fresh}"}, {"name": "b", "golden": 9, "image": ""}]
    answers = iter([json.dumps({"vms": vms, "supervisor": "up", "image": f"v9@{fresh}"}) + "\n1\ngate slots=2 label=mini-pro golden=9\n",
                    json.dumps({"vms": [], "supervisor": "up", "image": f"v9@{old}"}) + "\n1\ngate slots=2 label=air golden=9\n",
                    json.dumps({"vms": [], "supervisor": "up"}) + "\n1\ngate slots=2 label=mini golden=9\n"])
    pro, air, mini = (runners.read_host(lambda *a, **k: next(answers), name, "localhost") for name in ("pro", "air", "mini"))
    assert (pro.image, [v.image for v in pro.vms], air.image, mini.image) == (f"v9@{fresh}", [f"v9@{fresh}", ""], f"v9@{old}", "")
    text = "\n".join(runners.RunnersView(hosts=[pro, air, mini], host=pro, golden_latest=9).render_hosts())
    day, hm = f"{fresh[4:6]}-{fresh[6:8]}", f"{fresh[9:11]}:{fresh[11:13]}"
    assert f"image v9@{day} {hm}, VMs v9@{day} v9" in text  # an unstamped VM shows its version only
    assert f"image v9@{old[4:6]}-{old[6:8]} {old[9:11]}:{old[11:13]} stale" in text  # two days without a refresh
    assert f"Latest VM image: v9@{day} {hm}" in text
    lines = [ln for ln in text.splitlines() if ln.startswith("mini ")]
    assert lines and lines[0].endswith("image v9")  # not stamped yet: as before
    assert runners.shown_image(10, f"v9@{fresh}") == "v10"  # a stamp of another version is not this image's fill
    assert runners.shown_image(None, "garbage") == "?" and runners.latest_fill([mini], 9) == ""
