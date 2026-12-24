"""The net under the bead schema (alarm_lib/beadlint.py): the queue tick lints the beads created since the cut-over,
repairs the mechanical findings, and records one WARN for those still failing. It reads
the tracker only when bd's last-touched mark changed. Lint and stats judge the same beads, pinned ones included."""

import json
import os

from coord_kit import NOW, app_runtime, native_runtime, ok
from test_native_bead_schema import P, bd, good, world

from steuermaschine.native import using
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native.alarm_lib import beadlint


def setup(tmp_path, rows):
    (tmp_path / ".beads").mkdir(exist_ok=True)
    (tmp_path / ".beads" / "last-touched").write_text(P + "abc\n")
    c = world(rows)
    rt = native_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"), alarm_state_file=str(tmp_path / "alarm.json"))
    return rt, c


def touch(tmp_path, bead):
    path = tmp_path / ".beads" / "last-touched"
    path.write_text(P + bead + "\n")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def recorded(tmp_path):
    return {k: v for k, v in json.loads((tmp_path / "alarm.json").read_text()).items() if k.startswith(beadlint.KEY)}


def test_a_new_failing_bead_is_named_in_one_line_and_a_mechanical_one_is_repaired(tmp_path):
    broken = good(id=P + "bro", labels=["bug", "phase:clarified", "sev:minor", "core", "calendar", "confirmed"])  # no size: needs a person
    mechanical = good(id=P + "mec", issue_type="task")  # kind bug, bd type task: lint --fix repairs it
    old = good(id=P + "old", labels=["bug"], created_at="2026-11-01T08:00:00Z")  # before the cut-over date: not this net's
    rt, c = setup(tmp_path, [good(), broken, mechanical, old])
    with using(rt):
        done = beadlint.record(rt, NOW, since="2026-11-29")
    assert done is not None and done["fixed"] and done["fixed"][0].startswith("mec ")
    fixes = bd(c, "update")
    assert any(call[2] == P + "mec" and "--type" in call for call in fixes) and not any(call[2] == P + "old" for call in fixes)
    alarms = recorded(tmp_path)
    assert (alarms["lint:labels"]["cls"], alarms["lint:labels"]["text"]) == ("WARN", "1 bead: the rule labels fails: bro; sm work lint --rule labels names each fix")


def test_the_tick_reads_bd_only_when_it_was_touched_and_a_passing_bead_drops_its_alarm(tmp_path):
    broken = good(id=P + "bro", labels=["bug", "phase:clarified", "sev:minor", "core", "calendar", "confirmed"])
    rt, c = setup(tmp_path, [good(), broken])
    with using(rt):
        assert beadlint.record(rt, NOW) is not None
        reads = len(bd(c, "list"))
        assert reads == 1  # one read: nothing to repair
        assert beadlint.record(rt, NOW + 60) is None and len(bd(c, "list")) == reads  # untouched: no read at all
        assert list(recorded(tmp_path)) == ["lint:labels"]
        c.on(["bd", "list"], ok([good(), good(id=P + "bro")]))  # somebody fixed it
        touch(tmp_path, "bro")
        assert beadlint.record(rt, NOW + 120) == {"alarms": [], "fixed": []}
    assert recorded(tmp_path) == {}


def test_an_unreadable_last_touched_mark_lints_on_every_tick(tmp_path):
    rt, c = setup(tmp_path, [good()])
    (tmp_path / ".beads" / "last-touched").unlink()
    with using(rt):
        assert beadlint.record(rt, NOW) is not None and beadlint.record(rt, NOW + 1) is not None
    assert len(bd(c, "list")) == 2


def test_each_kind_of_finding_is_one_line_with_the_oldest_three():
    from steuermaschine_heinzel.native.tasks_lib.schema import Finding

    ideas = [f"i{n:02}" for n in range(57)]  # 24 December: 57 lines at once, one for each idea older than seven days
    created = {bead: f"2026-12-{16 - n % 16:02}T08:00:00Z" for n, bead in enumerate(ideas)}
    found = [Finding(bead=bead, rule="unclear", message="old") for bead in ideas] + [Finding(bead="i05", rule="labels", message="no size"), Finding(bead="i05", rule="labels", message="no area")]
    assert beadlint.build([Finding(bead="w", rule="stale", message="gap", level="warn")], created) == []
    alarms = beadlint.build(found, created)
    assert [(a["key"], a["cls"], a["text"]) for a in alarms] == [
        ("lint:labels", "WARN", "1 bead: the rule labels fails: i05; sm work lint --rule labels names each fix"),
        ("lint:unclear", "WARN", "57 beads: an idea nobody clarified for 7 days: i15, i31, i47 and 54 more; sm work lint --rule unclear names each fix")]


def test_lint_and_stats_judge_the_same_beads_pinned_included_and_a_pinned_bead_keeps_its_status(tmp_path):
    pinned = good(id=P + "pin", status="pinned", labels=["chore", "phase:clarified", "management", "process"], issue_type="chore",
                  description="Standing goals", acceptance_criteria="")  # no size: an error both must count
    closed = good(id=P + "cl", status="closed", labels=["bug"])
    c = world([good(), pinned, closed])
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    lint = json.loads(invoke(rt, ["--format", "json", "work", "lint", "--errors"]).stdout)
    stats = json.loads(invoke(rt, ["work", "stats", "--json"]).stdout)
    errors = [f for f in lint["findings"] if f["level"] == "error"]
    assert {f["bead"] for f in errors} == {"pin"} and stats["failing"] == 1 and stats["lint_errors"] == len(errors) and lint["beads"] == stats["open"] == 2
    assert not any(f["rule"] == "phase" for f in errors)  # pinned keeps any phase, like deferred
    invoke(rt, ["work", "lint", "--fix"])
    assert not any("--status" in call for call in bd(c, "update"))  # --fix never unpins it
    assert all(call[:3] == ["bd", "list", "--all"] for call in bd(c, "list"))


def test_the_queue_tick_lints_with_the_setting_logs_repairs_and_never_fails_on_the_net(monkeypatch):
    from steuermaschine.testing import fake_providers
    from steuermaschine_heinzel.native.queue_lib import queue_daemon

    seen, logged = [], []
    monkeypatch.setattr(queue_daemon, "log", logged.append)
    monkeypatch.setattr(beadlint, "record", lambda rt, now, since: seen.append((now, since)) or {"alarms": [], "fixed": ["mec type"]})

    class Rt:
        settings = {"alarm_lint_since": "2026-12-01"}
        providers = fake_providers()

    monkeypatch.setattr("steuermaschine.native.runtime", lambda: Rt)
    queue_daemon.record_beadlint(NOW)
    assert seen == [(NOW, "2026-12-01")] and logged == ["bead lint fixed mec type"]
    monkeypatch.setattr(beadlint, "record", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    queue_daemon.record_beadlint(NOW + 1)
    assert "bead lint alarm failed" in logged[-1]
