"""steuermaschine.runners: a fictional organisation's runners from a fake GitHub API and fake answers of each host's
`runner-status --host-json` and gate line. No process, no network; the only write is the job cache in a temporary
directory. Every name here is made up."""

import json
from datetime import UTC, datetime

import pytest

from steuermaschine import runners as view
from steuermaschine.github.client import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import fake_providers

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC).timestamp()
REPO = "example-org/widget"
LABELS = ["example-mac", "example-mac-ci", "build-a", "build-b"]
PROFILE = view.Profile(labels=tuple(LABELS), gate_variable="EXAMPLE_GATE")
COMMAND = view.host_command(PROFILE)
VM_A = "ghr-build-a-1-20260302-113000"
M = 60


def iso(ago: float) -> str:
    return datetime.fromtimestamp(NOW - ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(name, labels, conclusion="success", started=30 * M, completed=10 * M, runner=VM_A, status="completed"):
    return {"name": name, "labels": labels, "status": status, "conclusion": conclusion if status == "completed" else None,
            "created_at": iso(started + 60), "started_at": iso(started), "completed_at": iso(completed) if status == "completed" else None,
            "runner_name": runner}


HOSTS = """
[[host]]
name = "build-a"
ssh = "build-a.example"
hostname = "Build-A"
roles = ["runner-ci", "runner-release"]

[[host]]
name = "build-b"
ssh = "build-b.example"
hostname = "Build-B"
roles = ["runner-ci"]

[[host]]
name = "desk"
ssh = "desk.example"
hostname = "Desk"
roles = ["driver-only"]

[[host]]
name = "gone"
ssh = "gone.example"
roles = ["runner-ci"]
"""
GATE = "gate memory={mem} power_gate={pg} ac={ac} idle={idle} idle_min=300 softnet=ok drain=no slots=2 label={label} release={rel}"


def gh() -> FakeGh:
    fake = FakeGh()
    fake.on(f"api repos/{REPO}/actions/runners?per_page=100", {"runners": [
        {"name": VM_A, "status": "online", "busy": True, "labels": [{"name": n} for n in ("self-hosted", "example-mac-ci", "build-a")]}]})
    fake.on(f"api repos/{REPO}/actions/runs?per_page=100&page=1", {"workflow_runs": [
        {"id": 11, "name": "CI", "head_branch": "feat/x", "created_at": iso(31 * M), "status": "in_progress", "pull_requests": [{"number": 5}]}]})
    fake.on(f"api repos/{REPO}/actions/runs/11/jobs", {"jobs": [job("unit", ["self-hosted", "example-mac-ci"]),
                                                               job("ui", ["self-hosted", "example-mac-ci"], status="in_progress", started=5 * M),
                                                               job("lint", ["ubuntu-latest"])]})
    fake.on("api repos/example-org/widget/actions/variables/EXAMPLE_GATE", {"name": "EXAMPLE_GATE", "value": "on"})
    host_a = {"vms": [{"name": VM_A, "age_minutes": 6, "job": "CI / ui"}], "disk_gb": 40.0, "supervisor": "up", "ledger_tail": []}
    host_b = {"vms": [], "disk_gb": 20.0, "supervisor": "up", "ledger_tail": []}
    fake.on(f"-c {COMMAND}", json.dumps(host_a) + "\n" + str(100 * 1048576) + "\n" + GATE.format(mem="ok", pg=0, ac="", idle="", label="build-a", rel=1) + "\n")
    fake.on(f"build-b.example {COMMAND}", json.dumps(host_b) + "\n" + str(50 * 1048576) + "\n"
            + GATE.format(mem="ok", pg=1, ac="yes", idle="20", label="build-b", rel=0) + "\n")
    return fake


def sh_of(fake: FakeGh):
    def sh(argv: list[str], timeout: float = 12) -> str:
        res = fake.run(argv, timeout=timeout)
        if res.rc:
            raise RuntimeError(f"{argv[0]} exited {res.rc}")
        return res.out
    return sh


@pytest.fixture
def gather(tmp_path):
    hosts = tmp_path / "hosts.toml"
    hosts.write_text(HOSTS)

    def make(fake: FakeGh, *, hosts_file=hosts, only=None, markdown=False):
        clock = fake_providers(commands=fake).clock
        clock.t = NOW
        found = view.gather(Gh(fake, repo=REPO, timeout=12.0, clock=clock), sh_of(fake), REPO, NOW, cache=tmp_path / "jobs.json", profile=PROFILE,
                            hosts_file=hosts_file, hosts=only, here="Build-A.local")
        found.markdown = markdown
        return found
    return make


def test_every_runner_host_of_the_hosts_file_with_its_availability(gather):
    fake = gh()
    data = gather(fake).model_dump(mode="json")
    assert [h["name"] for h in data["hosts"]] == ["build-a", "build-b", "gone"]  # desk has no runner role
    a, b, gone = data["hosts"]
    assert (a["availability"], a["busy_slots"], a["slots"], a["runners_online"], a["release_host"]) == ("busy", 1, 2, 1, True)
    assert (a["jobs_24h"], a["minutes_24h"]) == (1, 20.0)
    assert (b["availability"], b["reasons"]) == ("gated", ["idle: in use (idle 0 of 5 min)"])
    assert (gone["availability"], gone["reasons"][0].startswith("not read: ")) == ("offline", True)
    assert data["self_hosted_mac"] == "on" and [j["job"] for j in data["jobs_now"]] == ["ui"]
    assert [c for c in fake.calls if c[0] == "/bin/sh"] == [["/bin/sh", "-c", COMMAND]]  # build-a is this machine
    assert sorted(c[-2] for c in fake.calls if c[0] == "ssh") == ["build-b.example", "gone.example"]
    assert fake.writes() == []


def test_the_jobs_that_wait_for_a_machine_of_ours_are_listed_the_oldest_first_without_another_call(gather, tmp_path):
    plain = gh()
    assert gather(plain).model_dump()["jobs_waiting"] == []
    (tmp_path / "jobs.json").unlink()  # the second read asks as much as the first
    fake, own = gh(), ["self-hosted", "example-mac-ci"]
    fake.on(f"api repos/{REPO}/actions/runs/11/jobs", {"jobs": [
        job("young", own, status="queued", started=3 * M, runner=None), job("old", own, status="queued", started=11 * M, runner=None),
        job("ui", own, status="in_progress", started=5 * M), job("hosted", ["macos-latest"], status="queued", started=20 * M, runner=None),
        job("another's", ["self-hosted", "other"], status="queued", started=30 * M, runner=None), job("lint", ["ubuntu-latest"], status="queued", runner=None)]})
    data = gather(fake).model_dump(mode="json")
    assert [(j["job"], j["elapsed_minutes"]) for j in data["jobs_waiting"]] == [("old", 12.0), ("young", 4.0)]
    first = data["jobs_waiting"][0]
    assert set(first) == set(data["jobs_now"][0]) and (first["pr"], first["repo"], first["label"], first["run"]) == (5, REPO, "example-mac-ci", 11)
    assert (first["started"], first["runner"], first["host"]) == ("", "", "")  # it has not started
    assert [j["job"] for j in data["jobs_now"]] == ["ui"] and data["hosted_macos"]["queued"] == 1
    assert sorted(fake.calls) == sorted(plain.calls)


def test_the_default_text_is_one_line_per_mac_then_what_runs_and_the_summaries(gather):
    lines = gather(gh()).render()
    assert [line.split()[0] for line in lines[:3]] == ["build-a", "build-b", "gone"]
    assert "busy 1/2" in lines[0] and "CI+release" in lines[0] and "2 slots" in lines[0]
    assert lines[1].startswith("build-b") and "CI only" in lines[1] and "waiting: idle: in use" in lines[1]
    assert lines[2].startswith("gone") and "offline (" in lines[2]
    text = "\n".join(lines)
    assert "Running now:\n  build-a: ui" in text and "Last 24 h: " in text and "7 days, wait for a runner, self-hosted:" in text
    assert "Self-hosted runners:" not in text and text.endswith("sm status --runners --jobs")  # the tables come with --jobs


def test_text_names_each_host_and_why_it_is_gated(gather):
    full = gather(gh())
    full.jobs = True
    text = "\n".join(full.render())
    assert "Runners: 1 of 1 online, 1 busy; EXAMPLE_GATE=on" in text
    assert "Host build-a: busy, 1 of 2 slots busy, 1 runners online; runner-ci, runner-release" in text
    assert "Host build-b: gated, 0 of 2 slots busy, 0 runners online; runner-ci\n  gated: idle: in use (idle 0 of 5 min)" in text
    assert "Host gone: offline: not read: " in text
    assert "### Running now on example-mac" in "\n".join(gather(gh(), markdown=True).render())


def test_hosts_override_the_file_and_no_file_means_no_host(gather):
    fake = gh()
    assert [h.name for h in gather(fake, only=["build-b"]).hosts or []] == ["build-b"]
    assert [c[-2] for c in fake.calls if c[0] == "ssh"] == ["build-b.example"]
    data = gather(gh(), hosts_file=None).model_dump(mode="json")
    assert "hosts" not in data and "host" not in data


def test_without_a_gate_variable_none_is_read():
    fake = gh()
    clock = fake_providers(commands=fake).clock
    found = view.collect(Gh(fake, repo=REPO, timeout=12.0, clock=clock), REPO, NOW, None, view.Profile(labels=tuple(LABELS)))
    assert found.self_hosted_mac is None and not any("variables" in line for line in fake.lines())
    assert "Runners: 1 of 1 online, 1 busy\n" in "\n".join(found.render()) + "\n"


def test_a_skipped_job_is_no_job_and_does_not_pull_the_wait_down():
    fake = gh()
    own = ["self-hosted", "example-mac-ci"]
    fake.on(f"api repos/{REPO}/actions/runs/11/jobs", {"jobs": [job("unit", own), job("docs", own, conclusion="skipped", started=30 * M)]})
    clock = fake_providers(commands=fake).clock
    found = view.collect(Gh(fake, repo=REPO, timeout=12.0, clock=clock), REPO, NOW, None, view.Profile(labels=tuple(LABELS)))
    day = found.jobs_24h
    assert (day.total, day.succeeded, [j.job for j in day.jobs]) == (1, 1, ["unit"])
    assert (found.waits.self_hosted.jobs, found.waits.self_hosted.median_minutes) == (1, 1.0)


def test_gates_and_availability_of_one_host():
    host = view.Host(name="h", supervisor="up", vms=[view.HostVm(name="v")])
    view.gates(host, GATE.format(mem="low", pg=1, ac="no", idle="900", label="h", rel=0))
    assert host.gate == view.HostGate(memory="low", power_gate=True, ac_power=False, idle_seconds=900, idle_min_seconds=300, softnet="ok")
    assert view.availability(host, view.RunnersView()).availability == "idle"  # a VM waits for a job: it takes one
    host.vms = [view.HostVm(name="v"), view.HostVm(name="w")]
    assert "memory: supervisor gate closed, measurements unavailable" not in view.availability(host, view.RunnersView()).reasons  # both VMs are up
    host.vms = []
    assert (view.availability(host, view.RunnersView()).availability, host.reasons) == (
        "gated", ["memory: supervisor gate closed, measurements unavailable", "AC: on battery"])
    host.gate = None
    assert view.availability(host, view.RunnersView()).availability == "online"  # an older host: up, gates unknown
    host.supervisor = "down"
    assert (view.availability(host, view.RunnersView()).availability, host.reasons) == ("offline", ["supervisor down"])


def test_sizes_and_the_last_24_hours_from_the_samples():
    def sample(ago, vms=0, busy=0, gate="open", cores=18):
        return {"ts": iso(ago), "slots": 2, "vms": vms, "busy": busy, "gate": gate, "cores": cores, "mem_mb": 49152, "vm_cpu": 6, "vm_mem_mb": 7168}

    start = int(NOW) // 900 * 900
    host = view.Host(name="h")
    view.sizes_and_history(host, [sample(NOW - start + 1800, vms=1, gate="memory"), sample(NOW - start, vms=2, busy=1),
                                  sample(NOW - start - 60, vms=1), sample(2 * 86400, vms=2, cores=4), {"ts": "torn"}])
    assert (host.cores, host.mem_gb, host.vm_cpu, host.vm_mem_gb) == (18, 48.0, 6, 7.0)
    assert [(p.at, p.slots, p.available, p.used, p.busy) for p in host.history] == [
        (view.iso(start - 1800), 2, 1, 1, 0), (view.iso(start), 2, 2, 1.5, 0.5)]
    empty = view.Host(name="h")
    view.sizes_and_history(empty, [])
    assert (empty.cores, empty.history) == (None, [])
    assert view.host_command(PROFILE).startswith("SAMPLE_TAIL=1500 ")


def test_host_cpu_busy_and_memory_pressure_ride_on_the_same_quarter_hours():
    def sample(ago, **extra):
        return {"ts": iso(ago), "slots": 2, "vms": 2, "busy": 1, "gate": "open", "cores": 10, **extra}

    start = int(NOW) // 900 * 900
    host = view.Host(name="h")
    view.sizes_and_history(host, [sample(NOW - start + 1800, load1=5.0, pressure=1), sample(NOW - start + 1740, load1=20.0, pressure=2),
                                  sample(NOW - start, cpu_idle=70.0, pressure=4), sample(NOW - start - 60, cpu_idle=10.0, pressure=1)], NOW)
    older, newer = host.history
    assert (older.cpu_busy, older.cpu_from, older.pressure_warn, older.pressure_critical) == (75.0, "load", 0.5, 0.0)  # 50 % and 200 % capped
    assert (newer.cpu_busy, newer.cpu_from, newer.pressure_warn, newer.pressure_critical) == (60.0, "idle", 0.0, 0.5)
    usage = host.usage
    assert usage is not None and (usage.samples, usage.cpu_from, usage.cpu_busy_avg, usage.cpu_busy_p95) == (4, "mixed", 67.5, 100.0)
    assert (usage.pressure_normal, usage.pressure_warn, usage.pressure_critical) == (0.5, 0.25, 0.25)
    assert usage.line() == ("24 h: 2.0 slots open, 2.0 VMs up, 1.0 in a job; CPU busy (partly from load) avg 68 %, p95 100 %; "
                            "memory pressure normal 50 %, warn 25 %, critical 25 %")
    bare = view.Host(name="b")
    view.sizes_and_history(bare, [sample(60)], NOW)  # an old sampler: neither CPU nor pressure
    assert (bare.history[0].cpu_busy, bare.history[0].pressure_warn) == (None, None)
    assert bare.usage is not None and bare.usage.line() == "24 h: 2.0 slots open, 2.0 VMs up, 1.0 in a job"
    shown = view.RunnersView(hosts=[host], host=host).render_hosts()
    stopped = view.Host(name="s")
    view.sizes_and_history(stopped, [sample(3 * 3600)], NOW)  # the sampler stopped 3 h ago: no figures pretend to be the last 24 h
    assert stopped.usage is None and stopped.warnings == ["sampler: newest sample 180 min old; no 24 h figures"] and len(stopped.history) == 1
    assert shown[0].startswith("h ") and shown[1].strip().startswith("24 h: 2.0 slots open") and "critical 25 %" in shown[1]


def test_the_24_hour_figures_take_every_sample_of_the_window_and_only_it():
    def sample(ago, idle, level=1, gate="open", vms=2):
        return {"ts": iso(ago), "slots": 2, "vms": vms, "busy": 1, "gate": gate, "cores": 10, "cpu_idle": idle, "pressure": level}

    rows = [sample(60 * (i + 1), idle=100.0 - 5 * i) for i in range(20)]  # busy 0, 5, ..., 95 %
    rows[0]["pressure"], rows[1]["pressure"], rows[2]["pressure"] = 3, 2, 4  # level 3 counts as warn
    rows[3].update(gate="memory", vms=1)  # gated: only the VM up is open
    rows.append(sample(86400 + 120, idle=0.0, level=4))  # older than the 24 h before the newest sample: left out
    host = view.Host(name="w")
    view.sizes_and_history(host, rows, NOW)
    usage = host.usage
    assert usage is not None and usage.samples == 20
    assert (usage.cpu_busy_avg, usage.cpu_busy_p95) == (47.5, 90.0)  # nearest rank round(0.95 * 19) = 18: not the max (95)
    assert (usage.pressure_warn, usage.pressure_critical, usage.pressure_normal) == (0.1, 0.05, 0.85)
    assert usage.slots_open == 1.95 and usage.vms_up == 1.95
    clamped = view.Host(name="c")
    view.sizes_and_history(clamped, [sample(60, idle=120.0, level=2)] + [sample(120 + i, idle=-5.0, level=4) for i in range(399)], NOW)
    assert clamped.usage is not None and clamped.usage.pressure_normal == 0.0 and "normal 0 %" in clamped.usage.line()
    assert clamped.usage.cpu_busy_avg == 99.8  # 100 - idle, clamped to 0 to 100 both ways


def test_labels_decide_what_counts():
    own = PROFILE.labels
    assert view.label_of({"labels": ["self-hosted", "example-mac-ci"]}, own) == "example-mac-ci"
    assert view.label_of({"labels": ["self-hosted", "linux"]}, own) == ""
    assert view.label_of({"labels": ["macos-15"]}, own) == "macos-15" and view.is_hosted("macos-15", own)
    assert not view.is_hosted("build-a", own)
    assert view.listed_hosts(None) == [] and view.listed_hosts("/nonexistent/hosts.toml") == []


def test_a_conditional_read_sends_the_etag_and_a_304_reuses_the_body():
    from steuermaschine.protocols import Result

    class Gh:
        def __init__(self, *answers):
            self.answers, self.calls = list(answers), []

        def run(self, args, timeout=None, retry=True):
            self.calls.append(args)
            return self.answers.pop(0)

        @staticmethod
        def why(res):
            return res.err

    view.MEMO.clear()
    first = Result(0, 'HTTP/2.0 200 OK\r\nEtag: W/"abc"\r\nContent-Type: application/json\r\n\r\n{"runners": [1]}', "")
    again = Result(1, "HTTP/2.0 304 Not Modified\r\nEtag: W/\"abc\"\r\n\r\n", "gh: HTTP 304")
    gh = Gh(first, again)
    assert view.conditional(gh, "repos/o/r/actions/runners") == ({"runners": [1]}, "")
    assert view.conditional(gh, "repos/o/r/actions/runners") == ({"runners": [1]}, "")  # from the kept body
    assert "-H" not in gh.calls[0] and gh.calls[1][-2:] == ["-H", 'If-None-Match: W/"abc"']
    assert view.STATS["not_modified"] >= 1
    assert view.conditional(Gh(Result(1, "HTTP/2.0 403 Forbidden\r\n\r\n{}", "gh: HTTP 403")), "repos/o/r/other")[1] == "gh: HTTP 403"
    view.MEMO.clear()


def test_a_low_budget_makes_a_spare_mac_read_the_cache_and_says_so(tmp_path):
    fake = gh()
    fake.on("api rate_limit", {"resources": {"core": {"limit": 5000, "remaining": 300, "reset": int(NOW) + 600}}})
    clock = fake_providers(commands=fake).clock
    clock.t = NOW
    client = Gh(fake, repo=REPO, timeout=12.0, clock=clock)
    args = (client, sh_of(fake), REPO, NOW)
    spare = view.gather(*args, cache=tmp_path / "jobs.json", profile=PROFILE, spare=True)
    assert spare.rate_limit is not None and spare.rate_limit.low() and "300 of 5000 left" in spare.rate_limit.line()
    assert any("budget low" in why for why in spare.unread)
    assert not [line for line in fake.lines() if "/actions/runs" in line]  # no run was listed, no job read
    driver = view.gather(*args, cache=tmp_path / "jobs.json", profile=PROFILE, spare=False)
    assert [line for line in fake.lines() if "/actions/runs?" in line]  # the driver still refreshes
    assert not any("budget low" in why for why in driver.unread)


def test_image_fill_uses_the_matching_version_and_does_not_hide_host_usage():
    sample = {"ts": iso(60), "slots": 2, "vms": 1, "busy": 1, "gate": "open", "cores": 10, "cpu_idle": 70.0}
    stamp = "v9@20260228T1200Z"
    data = {"image": stamp, "samples": [sample], "supervisor": "up", "vms": [{"name": "a", "golden": 8, "image": None}]}
    host = view.read_host(lambda *a, **k: json.dumps(data) + "\n1\ngate slots=2 golden=9\n", "a", "localhost", now=NOW)
    assert host.usage is not None and host.usage.cpu_busy_avg == 30.0
    assert host.image == stamp and host.vms[0].image == ""
    assert view.shown_image(9, stamp, now=NOW - 1) == "v9@02-28 12:00"
    assert view.shown_image(9, stamp, now=NOW) == "v9@02-28 12:00 stale"
    bad_date = view.Host(name="b", golden=9, image="v9@20260229T1200Z")
    wrong_version = view.Host(name="c", golden=8, image="v9@20260301T1200Z")
    hosts = [host, bad_date, wrong_version]
    assert view.latest_fill(hosts, 9) == stamp and view.latest_fill(hosts, None) == ""
    assert view.shown_image(9, bad_date.image) == "v9" and view.shown_image(None, stamp) == "?"
    result = view.RunnersView(hosts=hosts, host=host, golden_latest=9)
    assert result.render_hosts()[1].strip() == host.usage.line()
    assert "latest v9@02-28 12:00" in "\n".join(result.render_full())


@pytest.mark.parametrize(("readings", "reason"), [
    ("pressure=2 swap_mb=59392 swap_limit_mb=4096", "memory: pressure level 2, swap used 59392 MB (limit 4096 MB)"),
    ("pressure=1 swap_mb=4096 swap_limit_mb=4096", "memory: pressure level 1, swap used 4096 MB (limit 4096 MB)"),
    ("pressure=1 swap_mb=0 min_available_mb=8192", "memory: pressure level 1, swap used 0 MB, available memory floor 8192 MB"),
    ("pressure=1 swap_mb=0 min_available_mb=8192 avail_mb=6246",
     "memory: pressure level 1, swap used 0 MB, available memory 6246 MB (floor 8192 MB)"),
    ("pressure=1 swap_mb=0 min_available_mb=8192 avail_mb=0",
     "memory: pressure level 1, swap used 0 MB, available memory 0 MB (floor 8192 MB)"),
    ("pressure=1 swap_mb=0 min_available_mb=8192 avail_mb=", "memory: pressure level 1, swap used 0 MB, available memory floor 8192 MB"),
    ("pressure=2 swap_mb=0 min_available_mb=0 avail_mb=6246", "memory: pressure level 2, swap used 0 MB"),
    ("pressure=4 swap_mb=? swap_limit_mb=", "memory: pressure level 4"),
    ("pressure=? swap_mb=4321 swap_limit_mb=", "memory: swap used 4321 MB"),
])
def test_a_closed_memory_gate_shows_only_measured_pressure_and_swap(readings, reason):
    host = view.Host(name="builder", supervisor="up")
    view.gates(host, f"gate memory=low slots=2 {readings}")
    assert view.availability(host, view.RunnersView()).reasons == [reason]
