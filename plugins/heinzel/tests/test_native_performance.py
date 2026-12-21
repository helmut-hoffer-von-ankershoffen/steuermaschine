"""`sm performance measure` and `sm status --performance`: the probe's answer read back, null with a reason instead of 0,
gaps for hosts that are off, bounded history, and a queue loop that never waits. Hosts and figures are fictional."""

import contextlib
import io
import json
import socket
import subprocess
from types import SimpleNamespace

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import performance, queue
from steuermaschine_heinzel.native.performance_lib import history, probe
from steuermaschine_heinzel.plugin import plugin

HOSTS = """
driver = "build-a"
[[host]]
name = "build-a"
ssh = "build-a.example"
hostname = "Build-A"
[[host]]
name = "build-b"
ssh = "build-b.example"
hostname = "Build-B"
"""
NOW = 1_800_000_000.0


def answer(version="1.4.2", start=NOW, web_cpu="0:30.00", pid=501, load="2.00", api="401 0.0020", ops="0", calls=probe.API_CALLS):
    lines = [f"@@load {{ {load} 3.00 3.00 }}", "@@cores 10", "@@channel edge",
             f"@@web {pid} {int(start)} 204800 {web_cpu} Mon Jan  5 09:00:00 2026    ",
             "@@web_footprint 314572800",
             f"@@daemon 502 {int(start)} 51200 1-02:03:04.50 Mon Jan  5 09:00:00 2026    ",
             "@@daemon_footprint 78643200",
             "@@start 0", f"hz {version}", "real 1.50", "user 0.90", "sys 0.20", "@@start 0", f"hz {version}", "real 1.20", "user 0.80", "sys 0.10",
             f"@@op {ops}", "real 2.00", "user 1.00", "sys 0.50", *[f"@@api {api}"] * calls, "@@end"]
    return "\n".join(lines) + "\n"


@pytest.fixture
def commands():
    return FakeCommands()


@pytest.fixture
def rt(tmp_path, monkeypatch, commands):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: pytest.fail(f"a real process was started: {argv}"))
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-A.local")
    records = tmp_path / "records" / "config"
    records.mkdir(parents=True)
    (records / "hosts.toml").write_text(HOSTS)
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"repo": "example-org/heinzel", "queue_state_file": str(tmp_path / "state" / "queue.json"),
                                              "queue_records_dir": str(records.parent)}}, tmp_path)
    runtime = Runtime(Project(name="t", plugin="heinzel", root=tmp_path, plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                      _providers=fake_providers(commands=commands))
    runtime.providers.clock.t = NOW
    return runtime


def run(rt, *words):
    out = invoke(rt, ["--format", "json", *words])
    assert out.exit_code == 0, out
    return json.loads(out.stdout)


def test_a_sample_holds_every_figure_and_the_faster_run_counts():
    got = probe.parse("build-a", answer(), "2026-01-05T10:00:00+00:00", 1.0)
    assert {k: got[k] for k in probe.METRICS} == {"cli_start_ms": 1200, "cli_start_cpu_ms": 900, "cli_op_ms": 2000, "api_p50_ms": 2.0, "api_p95_ms": 2.0,
                                                  "web_rss_mb": 200.0, "daemon_rss_mb": 50.0, "web_footprint_mb": 300.0, "daemon_footprint_mb": 75.0, "web_cpu_pct": None, "daemon_cpu_pct": None}
    assert (got["hz_version"], got["channel"], got["load_1m"], got["cores"], got["high_load"]) == ("1.4.2", "edge", 2.0, 10, False)
    assert got["processes"]["daemon"]["cpu_seconds"] == 86400 + 2 * 3600 + 3 * 60 + 4.5
    assert probe.parse("build-a", answer(load="12.5"), "t", 1.0)["high_load"] is True


def test_what_cannot_be_read_is_null_with_a_reason_never_zero():
    text = "@@load { 1.00 1 1 }\n@@cores 10\n@@channel \n@@start 142\n@@end\n"
    got = probe.parse("build-a", text, "t", 1.0)
    assert all(got[k] is None for k in probe.METRICS) and got["channel"] == "stable" and got["hz_version"] == ""
    assert got["missing"]["cli_start_ms"] == f"hz --version: no answer within {probe.COMMAND_SECONDS} s"
    assert got["missing"]["cli_op_ms"] == "hz system daemon status: not measured"
    assert got["missing"]["api_p50_ms"] == "the hz web service is not running" == got["missing"]["web_rss_mb"]
    assert set(got["missing"]) == set(probe.METRICS)
    no_tool = probe.parse("a", answer().replace("@@web_footprint 314572800", "@@web_footprint "), "t", 1.0)
    assert (no_tool["web_rss_mb"], no_tool["web_footprint_mb"], no_tool["daemon_footprint_mb"]) == (200.0, None, 75.0)
    assert "gave no answer" in no_tool["missing"]["web_footprint_mb"]
    assert probe.parse("a", answer(ops="3"), "t", 1.0)["missing"]["cli_op_ms"].endswith("exit 3")
    refused = probe.parse("a", answer(api="000 0.0001", calls=1), "t", 1.0)
    assert refused["api_p50_ms"] is None and refused["missing"]["api_p95_ms"] == "0 of 1 API requests were answered"
    garbled = probe.parse("a", "noise\n@@load\n@@start 0\nhz 1.4.2\nreal x\n@@web 1 2\n@@end\n", "t", 1.0)
    assert (garbled["load_1m"], garbled["high_load"], garbled["hz_version"]) == (None, None, "1.4.2")
    assert garbled["missing"]["cli_start_ms"].endswith("its time could not be read")


def test_cpu_is_the_mean_since_the_previous_sample_of_the_same_process():
    before = probe.parse("a", answer(), "t", 1.0)
    now = probe.parse("a", answer(start=NOW + 1800, web_cpu="1:06.00"), "t", 1.0)
    probe.cpu_since(now, before)
    assert (now["web_cpu_pct"], now["daemon_cpu_pct"]) == (2.0, 0.0)  # 36 CPU seconds in 30 minutes; a measured 0 is a 0
    restarted = probe.parse("a", answer(start=NOW + 1800, pid=777), "t", 1.0)
    probe.cpu_since(restarted, before)
    assert restarted["web_cpu_pct"] is None and "restarted" in restarted["missing"]["web_cpu_pct"]
    first = probe.parse("a", answer(), "t", 1.0)
    probe.cpu_since(first, None)
    assert "no previous sample" in first["missing"]["web_cpu_pct"]
    back = probe.parse("a", answer(web_cpu="0:01.00", start=NOW + 60), "t", 1.0)
    probe.cpu_since(back, before)
    assert back["web_cpu_pct"] is None and "backwards" in back["missing"]["web_cpu_pct"]
    assert probe.seconds("nonsense") is None and probe.rank([3.0, 1.0, 2.0], 0.95) == 3.0


def test_measure_reads_this_host_directly_the_other_over_ssh_and_an_offline_host_is_a_gap(rt, commands):
    commands.on(["sh", "-c"], Result(0, answer(), ""))
    commands.on(["ssh"], Result(255, "", "ssh: connect to host build-b.example port 22: Operation timed out"))
    got = run(rt, "performance", "measure")
    assert [s["host"] for s in got["samples"]] == ["build-a"] and "processes" not in got["samples"][0]
    assert [(h["host"], h["error"]) for h in got["hosts"]] == [("build-a", ""), ("build-b", "not reachable over ssh")]
    remote = next(c for c in commands.calls if c[0] == "ssh")
    assert "BatchMode=yes" in remote and remote[-2] == "build-b.example" and "io.github.example-org.heinzel.web" in remote[-1]
    for word in ("kickstart", "bootout", "kill", "restart", "update "):  # the probe changes nothing on a host
        assert word not in probe.SCRIPT
    shown = run(rt, "status", "--performance")
    assert [s["host"] for s in shown["samples"]] == ["build-a"] and shown["interval_minutes"] == 30 and shown["source"] == "build-a"
    assert {h["host"]: h["error"] for h in shown["hosts"]} == {"build-a": "", "build-b": "not reachable over ssh"}
    text = invoke(rt, ["status", "--performance"]).stdout
    assert "start 1200 ms (CPU 900 ms)" in text and "build-b  no sample in 30 days" in text


def test_due_measures_a_host_at_most_once_per_interval_and_by_hand_always(rt, commands):
    commands.on(["sh", "-c"], Result(0, answer(), ""))
    commands.on(["ssh"], Result(124, "", "timed out"))
    assert len(run(rt, "performance", "measure", "--due")["samples"]) == 1
    rt.providers.clock.t += 600
    again = run(rt, "performance", "measure", "--due")
    assert again["samples"] == [] and again["skipped"] == ["build-a", "build-b"]  # the host that is off is not asked again either
    assert len(run(rt, "performance", "measure", "--host", "build-a")["samples"]) == 1
    rt.providers.clock.t += 1800
    assert len(run(rt, "performance", "measure", "--due")["samples"]) == 1
    assert invoke(rt, ["performance", "measure", "--host", "nowhere"]).exit_code == 2


def test_history_is_bounded_and_skips_what_it_cannot_read(tmp_path):
    path = tmp_path / "state" / history.FILE

    def sample(days):
        return {"time": performance._iso(NOW - days * history.DAY), "host": "build-a"}

    history.append(path, [sample(200), sample(80)], NOW - 80 * history.DAY, 90)
    with path.open("a") as handle:
        handle.write('half a li\n[]\n{"host":"x","time":"never"}\n')
    assert len(history.read(path)) == 2
    history.append(path, [sample(0)], NOW, 90)
    kept = history.read(path)
    assert [round((NOW - history.at(s)) / history.DAY) for s in kept] == [80, 0] and "half" not in path.read_text()
    assert history.newest(kept, "build-b") is None and history.read(tmp_path / "none") == []


def test_the_queue_loop_starts_one_detached_measurement_per_interval_and_never_waits(rt, commands):
    commands.on(["sh", "-c"], Result(0, "", ""))
    said = []
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        performance.start_due(said.append, 1)
        performance.start_due(said.append, 1)
        assert len(commands.calls) == 1 and said == ["performance: measurement started detached"]
        words = commands.calls[0]
        assert words[2].startswith("nohup") and words[2].endswith("&") and words[-3:] == ["performance", "measure", "--due"]
        rt.providers.clock.t += 1800
        commands.on(["sh", "-c"], Result(1, "", ""))
        performance.start_due(said.append, 1)
        performance.start_due(said.append, 1)  # a failed start is not repeated before the next interval
        assert len(commands.calls) == 2 and said[-1].endswith("could not start the measurement (exit 1)")


def test_interval_zero_starts_nothing_and_ten_minutes_is_the_least(rt, commands):
    assert performance._interval({"performance_interval_minutes": 0}) == 0
    assert performance._interval({"performance_interval_minutes": 1}) == 10 and performance._interval({}) == 30
    with using(NativeRuntime(rt.providers, {"performance_interval_minutes": 0}, rt.project)):
        performance.start_due(lambda line: pytest.fail(line), 1)
    assert commands.calls == []


def test_a_failing_start_never_ends_the_tick(monkeypatch):
    lines = []
    module = SimpleNamespace(log=lines.append)

    def broken(log, words):
        raise OSError("disk full")

    monkeypatch.setattr(performance, "start_due", broken)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        queue._performance(module, out)
    assert "disk full" in lines[0]


def test_another_host_shows_the_controllers_history(rt, commands, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-B")
    document = {"read_at": "2026-01-05T10:00:00+00:00", "source": "build-a", "hosts": [], "samples": [{"time": "2026-01-05T10:00:00+00:00", "host": "build-a"}]}
    commands.on(["ssh"], Result(0, json.dumps(document), ""))
    assert run(rt, "status", "--performance")["samples"][0]["host"] == "build-a"
    assert commands.calls[-1][-2] == "build-a.example" and "status --performance" in commands.calls[-1][-1]
    for result, why in ((Result(2, "", "No such option: --performance"), "too old"), (Result(255, "", "x"), "not reachable"), (Result(1, "{}", ""), "exit 1")):
        commands.on(["ssh"], result)
        got = run(rt, "status", "--performance")
        assert got["samples"] == [] and why in got["problem"] and got["source"] == "build-a"
    monkeypatch.setenv(performance.ON_CONTROLLER, "1")  # the controller asked: this host answers from its own file
    assert "no performance sample yet" in run(rt, "status", "--performance")["problem"]


def test_performance_is_a_view_of_its_own(rt):
    assert invoke(rt, ["status", "--performance", "--runners"]).exit_code == 2


def test_without_a_hosts_file_this_host_alone_is_measured(rt, commands, tmp_path):
    (tmp_path / "records" / "config" / "hosts.toml").write_text("not = [toml")
    commands.on(["sh", "-c"], Result(0, "@@start 0\n", ""))
    got = run(rt, "performance", "measure")
    assert got["samples"] == [] and got["hosts"][0] | {"attempted_at": ""} == {"host": "this host", "attempted_at": "", "error": "the probe ended early (exit 0)"}
    assert "no sample" in invoke(rt, ["performance", "measure"]).stdout
