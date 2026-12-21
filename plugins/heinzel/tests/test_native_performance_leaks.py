"""The leak watch on the performance history (bead af122): synthetic histories of a leak, a plateau, a restart, a version
change, gaps and high load are replayed sample by sample, as the queue loop would have seen them."""

import json
import math
import random
import socket
import subprocess
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import performance
from steuermaschine_heinzel.native.performance_lib import history, leaks, probe
from steuermaschine_heinzel.plugin import plugin

T0 = 1_800_000_000.0
HALF = 1800


def row(hour, web, *, daemon=50.0, pid=501, version="1.4.2", load=False, host="build-b", rss=None, footprint=True):
    return {"time": performance._iso(T0 + hour * 3600), "host": host, "hz_version": version, "high_load": load,
            "web_rss_mb": web if rss is None else rss, "daemon_rss_mb": daemon,
            **({"web_footprint_mb": web, "daemon_footprint_mb": daemon} if footprint else {}),
            "processes": {} if web is None else {"web": {"id": f"{pid} Mon Jan 5 09:00:00 2026", "at": 0, "cpu_seconds": 0.0},
                                                    "daemon": {"id": "502 Mon Jan 5 09:00:00 2026", "at": 0, "cpu_seconds": 0.0}}}


def series(hours, value, noise=0.0, seed=1, **more):
    """One sample per half hour."""
    rng = random.Random(seed)
    return [row(n / 2, max(1.0, value(n / 2) + rng.gauss(0, noise)), **more) for n in range(int(hours * 2) + 1)]


def replay(rows):
    """What each sample's judgement found: [(hour, leaks)] of the ones that found any."""
    out = []
    for n in range(1, len(rows) + 1):
        now = history.at(rows[n - 1])
        if found := leaks.find(rows[:n], now):
            out.append(((now - T0) / 3600, found))
    return out


def test_a_steady_leak_is_named_with_host_process_rate_and_start():
    seen = replay(series(30, lambda h: 200 + 30 * h, noise=6))
    assert seen and seen[0][0] <= 12, "found within hours, not days"
    assert not [h for h, _ in seen if h < 8], "and never before eight measured hours"
    assert {(f["host"], f["service"]) for _, found in seen for f in found} == {("build-b", "web")}, "the steady daemon is not named"
    last = seen[-1][1][0]
    assert 29 <= last["mb_per_hour"] <= 31 and last["measure"] == "footprint" and last["hz_version"] == "1.4.2"
    assert T0 + 3600 <= last["since"] <= T0 + 8 * 3600 and last["to_mb"] > last["from_mb"]
    assert seen[-1][0] == 30


def test_a_slow_leak_shows_over_days():
    seen = replay(series(100, lambda h: 150 + 1.6 * h, noise=4))
    assert seen and seen[0][0] > 40 and seen[-1][1][0]["hours"] > 60


@pytest.mark.parametrize("value", [
    lambda h: 200,
    lambda h: 200 + 150 * (1 - math.exp(-h / 2)),  # a cache that fills
    lambda h: 200 if h < 6 else 420,  # one step: a feature was used
    lambda h: 200 + min(h, 5) * 40,  # grows for five hours, then stays
    lambda h: 260 + 60 * math.sin(h / 24 * 2 * math.pi),  # a daily wave
    lambda h: 200 + (h * 25) % 150,  # a sawtooth: memory is given back
    lambda h: 200 + 1.5 * h if h < 20 else 230,  # real growth, too small to matter
])
@pytest.mark.parametrize("noise", [0.0, 12.0])
def test_a_plateau_a_step_a_wave_and_noise_are_no_leak(value, noise):
    for seed in range(3):
        assert replay(series(80, value, noise=noise, seed=seed)) == []


def test_random_noise_and_a_random_walk_rarely_accuse():
    accused = 0
    for seed in range(40):
        rng, level, values = random.Random(seed), 250.0, []
        for _ in range(161):
            level = max(150.0, level + rng.gauss(0, 4))
            values.append(level)
        accused += bool(replay([row(n / 2, v) for n, v in enumerate(values)]))
    assert accused <= 4


def test_a_restart_and_an_update_end_the_judgement():
    leaking = series(14, lambda h: 200 + 30 * h)
    assert leaks.find(leaking, history.at(leaking[-1]))
    after = [row(14.5 + n / 2, 200 + 15 * n, pid=777) for n in range(10)]
    assert leaks.find([*leaking, after[0]], history.at(after[0])) == [], "a new process"
    assert replay([*leaking, *after])[-1][0] <= 14
    updated = [row(14.5 + n / 2, 620 + 15 * n, version="1.4.3") for n in range(10)]
    assert replay([*leaking, *updated])[-1][0] <= 14, "the same pid on another version (the web restarts in place)"
    unknown = row(14.5, 635, version="")
    assert leaks.find([*leaking, unknown], history.at(unknown)), "a version that could not be read is no update"
    stopped = row(14.5, None)
    assert leaks.find([*leaking, stopped], history.at(stopped)) == [], "nothing runs"


def test_restarts_every_few_hours_never_add_up():
    rows = [row(n / 2, 200 + 30 * ((n / 2) % 6), pid=int(n / 2 // 6)) for n in range(160)]
    assert replay(rows) == []


def test_the_footprint_counts_under_high_load_and_resident_memory_does_not():
    for load in (True, None):
        assert replay(series(30, lambda h: 200 + 30 * h, load=load)), "a busy Mac is watched"
        assert replay(series(30, lambda h: 200 + 30 * h, load=load, footprint=False)) == []
    spikes = [row(n / 2, 200 + (150 if n % 3 else 0), load=bool(n % 3)) for n in range(100)]  # more in use while the Mac is busy
    assert replay(spikes) == []
    assert replay([row(n / 2, 200 if n < 50 else 350, load=n >= 50) for n in range(150)]) == [], "work begins and stays: one step"


def test_a_host_nobody_watches_is_named():
    def named(rows, now=None):
        return leaks.blind(rows, history.at(rows[-1]) if now is None else now, ["build-b", "never-seen"])

    flat = series(30, lambda h: 200)
    assert named(flat) == {} == named(series(30, lambda h: 200, load=True)), "the footprint is read under load"
    assert "say nothing about the hz" in named(series(30, lambda h: 200, load=True, footprint=False))["build-b"]
    assert named([row(n / 2, 200, footprint=False, load=n % 40 >= 20) for n in range(80)]) == {}, "half of the day is enough"
    assert named([row(n / 2, 200, footprint=False, load=n % 40 >= 4) for n in range(80)]), "two hours of a day are not"
    assert named(series(5, lambda h: 200, load=True, footprint=False)) == {}, "only just started"
    assert named([row(n / 2, None) for n in range(60)]) == {}, "no hz runs there"
    assert named(flat, history.at(flat[-1]) + 25 * 3600) == {"build-b": "no sample for 24 hours"}


def test_a_jump_across_a_gap_is_no_evidence_and_its_hours_are_not_measured():
    steps = [row(day * 24 + n / 2, 200 + 80 * day) for day in range(6) for n in range(8)]  # four flat hours a day, asleep between, higher each day
    assert replay(steps) == []
    short = [row(h, 200 + 30 * h) for h in (*[n / 2 for n in range(10)], *[30 + n / 2 for n in range(3)])]
    assert replay(short) == [], "31 hours old, under eight of them measured"
    leaking = [row(h, 200 + 30 * h) for h in (*[n / 2 for n in range(16)], *[20 + n / 2 for n in range(16)])]
    found = leaks.find(leaking, history.at(leaking[-1]))
    assert found and found[0]["hours"] < 16, "a real leak on both sides of a gap is found, by its measured hours"


def test_a_long_interval_is_no_gap():
    rows = [row(3 * n, 200 + 30 * 3 * n) for n in range(30)]
    assert leaks.find(rows, history.at(rows[-1]), 30) == []
    assert leaks.find(rows, history.at(rows[-1]), 180)


def test_the_footprint_decides_and_resident_memory_only_without_one():
    hidden = [row(n / 2, 200 + 15 * n, rss=180) for n in range(40)]  # compressed: resident memory looks flat
    assert leaks.find(hidden, history.at(hidden[-1]))[0]["measure"] == "footprint"
    waking = [row(n / 2, 200, rss=60 + 15 * n) for n in range(40)]  # decompressed: resident memory grows, nothing leaks
    assert leaks.find(waking, history.at(waking[-1])) == []
    old = [row(n / 2, 200 + 15 * n, footprint=False) for n in range(40)]
    assert leaks.find(old, history.at(old[-1]))[0]["measure"] == "resident memory"


def test_a_silent_host_and_an_empty_history_give_no_verdict():
    rows = series(20, lambda h: 200 + 30 * h)
    assert leaks.find(rows, history.at(rows[-1]) + 23 * 3600) and leaks.find(rows, history.at(rows[-1]) + 25 * 3600) == []
    assert leaks.find([], T0) == [] and leaks.life([], "web") == [] and leaks.points([], "web")[1] == [] and leaks.slope([]) == 0.0
    assert leaks.points([{"time": rows[0]["time"], "host": "x"}], "web")[1] == []


# ----------------------------------------------------------------------------- the commands
@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: pytest.fail(f"a real process was started: {argv}"))
    monkeypatch.setattr(socket, "gethostname", lambda: "Build-A.local")
    records = tmp_path / "records" / "config"
    records.mkdir(parents=True)
    (records / "hosts.toml").write_text('driver = "build-a"\n[[host]]\nname = "build-a"\nssh = "a.example"\nhostname = "Build-A"\n')
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"repo": "example-org/heinzel", "queue_state_file": str(tmp_path / "state" / "queue.json"), "alarm_notify": "off",
                                              "alarm_state_file": str(tmp_path / "alarm.json"), "queue_records_dir": str(records.parent)}}, tmp_path)
    commands = FakeCommands()
    runtime = Runtime(Project(name="t", plugin="heinzel", root=tmp_path, plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                      _providers=fake_providers(commands=commands))
    runtime.providers.clock.t = T0 + 14.5 * 3600
    runtime.alarms = lambda: json.loads((tmp_path / "alarm.json").read_text()) if (tmp_path / "alarm.json").exists() else {}
    runtime.hosts = records / "hosts.toml"
    commands.on(["sh", "-c"], Result(0, sample(635), ""))
    with using(NativeRuntime(runtime.providers, settings, runtime.project)):
        runtime.path = performance._path(performance._settings())
    history.append(runtime.path, series(14, lambda h: 200 + 30 * h, host="build-a"), T0, 90)
    return runtime


def sample(web, pid=501):
    return "\n".join(["@@load { 1.00 1 1 }", "@@cores 10", f"@@web {pid} 1 204800 0:30.00 Mon Jan  5 09:00:00 2026", f"@@web_footprint {int(web * 1024 * 1024)}",
                      "@@start 0", "hz 1.4.2", "real 1", "user 1", "sys 0", "@@end"]) + "\n"


def run(rt, *words):
    out = invoke(rt, ["--format", "json", *words])
    assert out.exit_code == 0, out
    return json.loads(out.stdout)


def test_a_measurement_raises_the_alarm_and_a_restart_clears_it(rt):
    got = run(rt, "performance", "measure")
    assert [(leak["host"], leak["service"], leak["mb_per_hour"]) for leak in got["leaks"]] == [("build-a", "web", 30.0)] and got["alarm_error"] == ""
    alarm = rt.alarms()["memory-leak:build-a:web"]
    assert alarm["cls"] == "ALERT" and "MEMORY LEAK build-a hz web: +30 MB per hour since " in alarm["text"] and "before any restart" in alarm["text"]
    assert run(rt, "status", "--performance")["leaks"] == got["leaks"]
    assert "MEMORY LEAK build-a hz web" in invoke(rt, ["status", "--performance"]).stdout
    rt.providers.clock.t += HALF
    rt.providers.commands.on(["sh", "-c"], Result(0, sample(200, pid=777), ""))
    assert run(rt, "performance", "measure")["leaks"] == [] and KEY not in rt.alarms()


KEY = "memory-leak:build-a:web"


def judge(rt, *rows):
    """One judgement per sample, as the measurements make them."""
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        for new in rows:
            rt.providers.clock.t = history.at(new)
            history.append(rt.path, [new], T0, 90)
            performance._judge(history.read(rt.path), history.at(new), performance._settings(), {new["host"]})


def acks(rt, key=None):
    if key:
        rt.providers.store.save("alarms", "acks", {key: rt.providers.clock.t})
    return rt.providers.store.load("alarms", "acks") or {}


def at_a(hour, web, **more):
    return row(hour, web, host="build-a", **more)


def test_an_alarm_does_not_flap_and_keeps_its_acknowledgement(rt):
    judge(rt, at_a(14.5, 635))
    first = rt.alarms()[KEY]["first"]
    acks(rt, KEY)
    judge(rt, at_a(15, None), at_a(15.5, None))  # the process could not be read twice
    assert rt.alarms()[KEY]["first"] == first and "MEMORY LEAK" in rt.alarms()[KEY]["text"]
    judge(rt, at_a(16, 680), at_a(16.5, None), at_a(17, None))
    assert rt.alarms()[KEY]["first"] == first and KEY in acks(rt), "seen again: the count starts again"
    judge(rt, at_a(17.5, None))
    assert KEY not in rt.alarms(), "the third in a row clears it"
    judge(rt, *[at_a(18 + n / 2, 740 + 15 * n) for n in range(18)])
    assert KEY in rt.alarms() and KEY in acks(rt), "the same process, the same incident"


def test_a_new_process_clears_at_once_and_its_own_leak_needs_a_new_acknowledgement(rt):
    judge(rt, at_a(14.5, 635))
    acks(rt, KEY)
    judge(rt, at_a(15, 200, pid=777))
    assert KEY not in rt.alarms()
    judge(rt, *[at_a(15 + n / 2, 200 + 15 * n, pid=777) for n in range(1, 24)])
    assert KEY in rt.alarms() and KEY not in acks(rt)


def test_other_hosts_samples_never_clear_an_alarm(rt):
    judge(rt, at_a(14.5, 635), *[row(15 + n / 2, 200) for n in range(8)])
    assert KEY in rt.alarms()


def test_an_acknowledged_alarm_is_not_pushed_again(rt, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import stall

    pushed = []
    monkeypatch.setattr(stall, "push", lambda text: pushed.append(text) or True)
    monkeypatch.setattr(stall, "quiet_hours", lambda now: False)
    judge(rt, at_a(14.5, 635))
    assert len(pushed) == 1
    acks(rt, KEY)
    judge(rt, *[at_a(15 + n / 2, 650 + 15 * n) for n in range(12)])
    assert KEY in rt.alarms() and len(pushed) == 1


def test_a_blind_host_is_a_warning_that_clears_after_three_good_looks(rt):
    name = f"{performance.WATCH_KEY}:build-a"
    judge(rt, *[at_a(20 + n / 2, 200, footprint=False, load=True) for n in range(50)])
    assert rt.alarms()[name]["cls"] == "WARN" and "MEMORY WATCH BLIND build-a" in rt.alarms()[name]["text"]
    acks(rt, name)
    judge(rt, *[at_a(45 + n / 2, 200) for n in range(16)])
    assert name in rt.alarms()
    judge(rt, *[at_a(53 + n / 2, 200) for n in range(4)])
    assert name not in rt.alarms()


def test_only_the_controller_records_and_a_failing_alarm_keeps_the_sample(rt, monkeypatch):
    rt.hosts.write_text(rt.hosts.read_text().replace('driver = "build-a"', 'driver = "elsewhere"'))
    assert run(rt, "performance", "measure")["leaks"] and rt.alarms() == {}
    rt.hosts.write_text(rt.hosts.read_text().replace("elsewhere", "build-a"))

    def broken(*_):
        raise OSError("disk full")

    monkeypatch.setattr(performance, "_judge", broken)
    rt.providers.clock.t += HALF
    rt.providers.commands.on(["sh", "-c"], Result(0, sample(650), ""))
    out = invoke(rt, ["performance", "measure"])
    assert "the leak alarm was not recorded: OSError: disk full" in out.stdout and out.exit_code == 0
    assert history.at(history.read(rt.path)[-1]) == rt.providers.clock.t


def test_measurements_that_add_nothing_raise_the_blind_watch(rt):
    def start():
        rt.providers.clock.t += HALF
        with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
            performance.start_due(lambda line: None, 1)

    for _ in range(performance.SILENT_STARTS):
        start()
        assert rt.alarms() == {}
    start()
    assert "MEMORY WATCH BLIND" in rt.alarms()[performance.WATCH_KEY]["text"]
    rt.providers.clock.t += 60
    run(rt, "performance", "measure")
    start()
    assert performance.WATCH_KEY not in rt.alarms()


def test_the_probe_reads_the_footprint_with_its_own_limit():
    line = probe.command("a.daemon", "a.web")
    assert "footprint -f bytes -p" in line and line.rstrip().endswith(str(probe.FOOTPRINT_SECONDS))
    assert Path(leaks.__file__).name == "leaks.py"
