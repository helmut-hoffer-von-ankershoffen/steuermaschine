"""The export of the tracker (tasks_lib/export.py): no reading command waits for the tracker's lock.

A stand-in for bd, a real process, waits for a lock that another process holds for 90 seconds, as bd does while a sync runs.
The other tests script bd's answers; the last one runs the real bd, where it is installed."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from coord_kit import NOW, app_runtime, native_runtime, ok
from test_native_bead_schema import P, good
from test_native_coord_tasks import FULL
from test_native_tracker_sync import needs_bd, real, two_macs  # noqa: F401 - the fixture

from steuermaschine.defaults import Subprocess
from steuermaschine.engine import Refuse, Wait
from steuermaschine.native import using
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeClock, FakeCommands, MemoryStore, invoke
from steuermaschine_heinzel.native import daemon, release_promote, status
from steuermaschine_heinzel.native.alarm_lib import asks, beadlint
from steuermaschine_heinzel.native.merges_lib import combine_close
from steuermaschine_heinzel.native.queue_lib import queue_daemon
from steuermaschine_heinzel.native.tasks_lib import beads, export, fields, sync

KV = {"schema_version": 1, "sm.sync.studio": "2027-01-15T07:58:00Z"}


def lines(rows) -> Result:
    return Result(0, "".join(json.dumps({"_type": "issue", **row}) + "\n" for row in rows), "")


class Bd(FakeCommands):
    """A scripted bd that keeps its beads: `update ID --title X` changes one, every reading call shows the change."""

    def __init__(self, rows, remotes: str = ""):
        super().__init__()
        self.rows = [dict(row) for row in rows]
        self.on(["bd"], ok("ok\n"))
        self.on(["bd", "dolt", "remote", "list"], ok(remotes))
        self.on(["bd", "kv", "list"], ok(KV))
        self.on(["bd", "export"], lambda argv: lines(self.rows))
        self.on(["bd", "list"], lambda argv: ok(self.rows))
        self.on(["bd", "ready"], lambda argv: ok([row for row in self.rows if row["status"] == "open"]))
        self.on(["bd", "show"], lambda argv: ok([row for row in self.rows if row["id"] == argv[2]]))
        self.on(["bd", "update"], self.update)

    def update(self, argv):
        row = next(row for row in self.rows if row["id"] == argv[2])
        if "--append-notes" in argv:
            row["notes"] = argv[argv.index("--append-notes") + 1]
        if "--type" in argv:
            row["issue_type"] = argv[argv.index("--type") + 1]
        return ok(f"updated {row['id']}\n")

    def verbs(self) -> list[str]:
        return [call[1] for call in self.calls if call[0] == "bd"]


def syncer(commands, root, clock=None, store=None, said=None) -> sync.TrackerSync:
    return sync.TrackerSync(commands, clock or FakeClock(NOW), root, {}, store or MemoryStore(), mac="studio", say=said.append if said is not None else None)


def taken(tmp_path, rows, at=NOW, commands=None) -> sync.TrackerSync:
    """An export of ROWS in this test's state directory, begun AT."""
    found = syncer(commands or Bd(rows), tmp_path, FakeClock(at))
    assert export.take(found) == ""
    return found


def test_bare_sm_and_status_say_how_many_bugs_are_open(tmp_path):
    rows = [good(priority=0), good(id=P + "two", priority=1), good(id=P + "six"), good(id=P + "end", priority=0, status="closed")]
    line, c = "BUGS     3 open; P0 abc; P1 two; sm work list bugs", Bd(rows)
    rt = app_runtime(tmp_path, c)
    assert "BUGS" not in invoke(rt, []).stdout  # no export yet: bare `sm` asks nobody
    taken(tmp_path, rows)
    assert line in invoke(rt, []).stdout.splitlines()[:2] and not c.calls
    with using(native_runtime(tmp_path, c)):
        assert status.open_bugs() == line
    with using(native_runtime(tmp_path, FakeCommands().on(["bd"], Result(1, "", "held")), coord_tracker_dir=str(tmp_path / "other"))):
        assert status.open_bugs() == ""
    assert status.Status(tracker=["TRACKER  x"], bugs=line).render()[:3] == ["TRACKER  x", line, ""]


# ----------------------------------------------------------------------------- a held tracker
STAND_IN = """#!{python}
import fcntl, json, sys
with open({lock!r}) as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    print("[]")
"""
HOLDER = "import fcntl, sys, time\nhandle = open(sys.argv[1])\nfcntl.flock(handle, fcntl.LOCK_EX)\nprint('held', flush=True)\ntime.sleep(90)\n"


class OnlyBd(FakeCommands):
    """bd is a real process, everything else (git, gh) is scripted: no test asks the real GitHub."""

    def run(self, argv, cwd=None, timeout=None, env=None):
        if argv[0] != "bd":
            return super().run(argv, cwd, timeout, env)
        self.calls.append(list(argv))
        return Subprocess().run(argv, cwd=cwd, timeout=timeout, env=env)


@pytest.fixture
def held(tmp_path):
    """A tracker whose lock another process holds for 90 seconds, and the directory with the bd that waits for it."""
    lock, tools = tmp_path / "db.lock", tmp_path / "tools"
    lock.touch()
    tools.mkdir()
    (tools / "bd").write_text(STAND_IN.format(python=sys.executable, lock=str(lock)))
    (tools / "bd").chmod(0o755)
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(lock)], stdout=subprocess.PIPE, text=True)
    assert holder.stdout is not None and holder.stdout.readline() == "held\n"
    try:
        yield tools
    finally:
        holder.kill()  # this test's own child
        holder.communicate()


def test_while_another_program_holds_the_tracker_every_reader_and_both_alarms_answer_in_under_two_seconds(tmp_path, held):
    asked = good(id=P + "ask", labels=[*good()["labels"], "owner-ask"])
    broken = good(id=P + "bro", labels=["bug", "phase:clarified", "sev:minor", "core", "calendar", "confirmed"])
    taken(tmp_path, [good(), asked, broken])
    commands = OnlyBd()
    over = {"coord_tool_path": [str(held)], "core_repo_dir": str(tmp_path / "core"), "alarm_state_file": str(tmp_path / "alarm.json")}
    rt, inside = app_runtime(tmp_path, commands, **over), native_runtime(tmp_path, commands, **over)

    def command(*args):
        done = invoke(rt, ["work", *args])
        assert done.exit_code == 0, done.stderr
        return done.stdout

    def lint():
        found = beadlint.record(inside, NOW)
        return found and [a["text"] for a in found["alarms"]]

    readers = {
        "list": (lambda: command("list", "all"), "ask"), "ready": (lambda: command("list", "ready"), "ask"), "show": (lambda: command("show", "bro"), "[P2 open]"),
        "stats": (lambda: command("stats"), "3"), "lint": (lambda: invoke(rt, ["work", "lint"]).stdout, "bro"),
        "status": (lambda: str(status.tracker_rows()), P + "bro"), "status, sync": (lambda: str(status.tracker_sync()), ""),
        "ask alarm": (lambda: str(asks.record(inside, ["owner-ask"], NOW)), "1 open owner-ask"), "lint alarm": (lambda: str(lint()), "2 beads: the rule labels fails: ask, bro")}
    with using(inside):
        for name, (read, says) in readers.items():
            began = time.monotonic()
            said = read()
            assert time.monotonic() - began < 2, name
            assert says in said, (name, said)
    assert not [call for call in commands.calls if call[0] == "bd"]


def test_the_stand_in_holds_the_tracker_and_a_read_without_an_export_gives_up_after_its_limit(tmp_path, held):
    rt = app_runtime(tmp_path, OnlyBd(), coord_tool_path=[str(held)], coord_tracker_read_seconds=0.5, coord_tracker_sync=False)
    done = invoke(rt, ["work", "list", "all"])
    assert done.exit_code == 75 and "did not answer within 0.5 s" in done.stderr, done
    old = taken(tmp_path, [good()], NOW - 3600)
    assert old.store.load(export.LOCK, "retry") is None
    done = invoke(rt, ["work", "list", "all"])  # an hour old: one short try to renew it, then what is there, with its age
    assert done.exit_code == 0 and "abc" in done.stdout and "60 minutes ago" in done.stderr, done


# ----------------------------------------------------------------------------- the file
def test_the_file_is_private_whole_and_says_when_it_was_taken(tmp_path):
    rows = [good(id=P + "low", priority=3), good(id=P + "old", created_at="2026-12-01T08:00:00Z"), good(id=P + "new", created_at="2026-12-02T08:00:00Z", status="closed"),
            good(id=P + "pin", priority=4, status="pinned", dependencies=[{"type": "parent-child", "depends_on_id": P + "old"}], comments=[{"text": "said"}])]
    commands = Bd(rows, remotes="origin\tfile:///remote\n")
    taken(tmp_path, rows, NOW + 0.0009, commands)
    place = export.path()
    assert stat.S_IMODE(place.stat().st_mode) == 0o600 and not place.with_name("tracker.json.new").exists()
    data = json.loads(place.read_text())
    assert data["format"] == 1 and data["taken_at"] == "2027-01-15T08:00:00.000Z" and data["tracker"] == str(tmp_path) and "_type" not in data["beads"][0]
    found = export.load(tmp_path)
    assert found is not None and found.remote and found.kv == {"sm.sync.studio": KV["sm.sync.studio"]}
    assert [row["id"][len(P):] for row in found.select("all")] == ["new", "old", "low", "pin"]  # the order of `bd list`: priority, then the newest
    assert [row["id"][len(P):] for row in found.select()] == ["old", "low"] and [row["id"][len(P):] for row in found.select("closed,pinned")] == ["new", "pin"]
    assert found.beads[3]["parent"] == P + "old" and found.beads[3]["comments"] == [{"text": "said"}]
    assert [row["id"][len(P):] for row in found.startable() or []] == ["low", "old"]  # bd's own order and rule
    before = found.digest
    export.take(syncer(commands, tmp_path))
    assert (again := export.load(tmp_path)) and again.digest == before  # the same beads, the same digest


@pytest.mark.parametrize("text", ["", "{", "[]", '{"format": 2}', '{"format": 1, "tracker": "/elsewhere", "taken_at": "2027-01-15T08:00:00Z", "beads": [{"id": "x"}]}'])
def test_a_file_that_cannot_be_used_leaves_today_s_way(tmp_path, text):
    commands = Bd([good()])
    export.path().parent.mkdir(parents=True, exist_ok=True)
    export.path().write_text(text)
    assert export.load(tmp_path) is None
    done = invoke(app_runtime(tmp_path, commands, coord_tracker_sync=False), ["work", "list"])
    assert done.exit_code == 0 and "abc" in done.stdout and "list" in commands.verbs()


@pytest.mark.parametrize(("answer", "why"), [(Result(1, "", "database is locked"), "database is locked"), (Result(124, "", "timed out after 60s"), "timed out"),
                                             (ok("warning\n"), "something else than beads"), (ok(""), "no bead"), (ok('{"id": 1}\n'), "something else")])
def test_a_tracker_that_does_not_answer_leaves_the_last_export(tmp_path, answer, why):
    taken(tmp_path, [good()])
    before = export.path().read_bytes()
    commands = Bd([good()])
    commands.on(["bd", "export"], answer)
    assert why in export.take(syncer(commands, tmp_path)) and export.path().read_bytes() == before


def test_a_link_in_the_place_of_the_draft_is_never_written_through(tmp_path):
    taken(tmp_path, [good()])
    other = tmp_path / "other"
    other.write_text("mine")
    export.path().with_name("tracker.json.new").symlink_to(other)
    assert export.take(syncer(Bd([good()]), tmp_path)) == "" and other.read_text() == "mine" and not export.path().is_symlink()


def test_one_process_at_a_time_takes_one_and_the_others_use_what_is_there(tmp_path):
    store, commands = MemoryStore(), Bd([good()])
    store.held.add(export.LOCK)
    busy = syncer(commands, tmp_path, store=store)
    assert export.take(busy) == "another process is renewing it" and commands.calls == []
    clock = FakeClock(NOW)
    assert export.take(syncer(commands, tmp_path, clock, store), wait=5) != "" and 5 <= clock.t - NOW < 6
    store.held.clear()
    assert export.take(syncer(commands, tmp_path, FakeClock(NOW + 9), store)) == "" and commands.verbs().count("export") == 1
    assert export.take(syncer(commands, tmp_path, FakeClock(NOW + 10), store), after=NOW) == "" and commands.verbs().count("export") == 1  # one begun after the write will do
    assert export.take(syncer(commands, tmp_path, FakeClock(NOW + 10), store), after=NOW + 9) == "" and commands.verbs().count("export") == 2  # one begun at the write will not


def test_a_tick_renews_it_only_when_it_is_older_than_two_minutes(tmp_path):
    commands = Bd([good()])
    for at, count in ((NOW, 1), (NOW + 119, 1), (NOW + 121, 2)):
        assert export.refresh(syncer(commands, tmp_path, FakeClock(at))) == "" and commands.verbs().count("export") == count


def test_a_read_says_the_age_of_an_export_older_than_five_minutes_once(tmp_path):
    for age, said in ((299, []), (301, ["5 minutes ago"])):
        taken(tmp_path, [good()], NOW - age)
        done = invoke(app_runtime(tmp_path, Bd([])), ["work", "list", "all"])
        assert "abc" in done.stdout and all(text in done.stderr for text in said) and done.stderr.count("minutes ago") == len(said), done


def test_an_export_that_no_tick_renews_is_renewed_by_one_read_in_two_minutes(tmp_path):
    taken(tmp_path, [good()], NOW - 1000)
    commands = Bd([good(title="A newer title of this bead")])
    rt = app_runtime(tmp_path, commands)
    assert "A newer title" in invoke(rt, ["work", "list", "all"]).stdout and "export" in commands.verbs()
    taken(tmp_path, [good()], NOW - 1000)
    count = len(commands.calls)
    assert "A newer title" not in invoke(rt, ["work", "list", "all"]).stdout and "export" not in [call[1] for call in commands.calls[count:]]


# ----------------------------------------------------------------------------- writes
def test_a_read_after_the_own_write_shows_it_and_the_tracker_is_asked_before_the_write(tmp_path):
    taken(tmp_path, [good()], NOW - 60)
    commands = Bd([good()], remotes="origin\tfile:///remote\n")
    rt = app_runtime(tmp_path, commands)
    assert invoke(rt, ["work", "note", "abc", "found the cause"]).exit_code == 0
    seen = commands.verbs()
    assert seen.index("show") < seen.index("update") < seen.index("export") and ["bd", "dolt", "push"] not in [call[:3] for call in commands.calls]
    count = len(commands.calls)
    assert "found the cause" in invoke(rt, ["work", "show", "abc"]).stdout and len(commands.calls) == count


def test_a_command_decides_on_the_bead_as_it_is_now_not_as_the_export_has_it(tmp_path):
    taken(tmp_path, [good()])  # the export says open; since then somebody closed it as something else
    commands = Bd([good(id=P + "other")])
    done = invoke(app_runtime(tmp_path, commands), ["work", "done", "abc", "seen live"])
    assert done.exit_code != 0 and "close" not in commands.verbs() and "abc" in done.stderr


def test_the_repair_of_lint_reads_each_bead_again_under_the_lock(tmp_path):
    taken(tmp_path, [good(id=P + "mec", issue_type="task"), good(id=P + "two", issue_type="task")])
    commands = Bd([good(id=P + "mec", issue_type="task"), good(id=P + "two")])  # `two` was repaired since the export
    held: list[bool] = []
    commands.on(["bd", "show"], lambda argv: (held.append(sync.writing()), ok([row for row in commands.rows if row["id"] == argv[2]]))[1])
    rt = native_runtime(tmp_path, commands, core_repo_dir=str(tmp_path / "core"))
    with using(rt):
        report = fields.lint(fields.Schema(rt, by="script", agent="queue", env={}, tty=False), [], [], fix=True)
    assert [line.split()[0] for line in report.fixed] == ["mec"] and held == [True, True] and [call[2] for call in commands.calls if call[1:2] == ["update"]] == [P + "mec"]
    assert (found := export.load(tmp_path)) and (row := found.bead(P + "mec")) and row["issue_type"] == "bug"


def test_the_lint_alarm_is_recorded_while_a_sync_runs_and_the_repair_waits_for_the_next_tick(tmp_path):
    rows = [good(id=P + "mec", issue_type="task"), good(id=P + "bro", labels=["bug", "phase:clarified", "sev:minor", "core", "calendar", "confirmed"])]
    taken(tmp_path, rows)
    commands = Bd(rows)
    rt = native_runtime(tmp_path, commands, core_repo_dir=str(tmp_path / "core"), alarm_state_file=str(tmp_path / "alarm.json"))
    rt.providers.store.held.add(sync.LOCK_NAME)
    with using(rt):
        found = beadlint.record(rt, NOW)
        assert found and [a["text"].partition(";")[0] for a in found["alarms"]] == ["1 bead: the rule labels fails: bro"]
        assert "another sm command" in found["waiting"] and commands.verbs() == []
        rt.providers.store.held.clear()
        found = beadlint.record(rt, NOW + 60)
        assert found and found["fixed"] and "waiting" not in found
        assert beadlint.record(rt, NOW + 120) is None  # nothing changed since


def test_a_failed_renewal_never_fails_the_write_and_is_said(tmp_path):
    commands = Bd([good()])
    commands.on(["bd", "export"], Result(1, "", "disk full"))
    done = invoke(app_runtime(tmp_path, commands), ["work", "note", "abc", "x"])
    assert done.exit_code == 0 and "the export was not renewed (disk full)" in done.stderr


def test_a_write_outside_sm_work_takes_the_lock_and_renews_the_export(tmp_path):
    commands = Bd([good()], remotes="origin\tfile:///remote\n")
    rt = native_runtime(tmp_path, commands)
    with using(rt), beads.Tracker(rt).writing():
        assert sync.writing()
    assert export.load(tmp_path) and not [call for call in commands.calls if call[:2] == ["bd", "dolt"] and call[2] in ("pull", "push")]


def test_the_sync_line_of_status_comes_from_the_export(tmp_path):
    commands = Bd([good()], remotes="origin\tfile:///remote\n")
    clock, store = FakeClock(NOW), MemoryStore()
    taken(tmp_path, [good()], NOW, commands)
    count = len(commands.calls)
    view = syncer(commands, tmp_path, clock, store).view()
    assert [(m.mac, m.age_minutes) for m in view.macs] == [("studio", 2)] and len(commands.calls) == count
    store.save(sync.STATE_KIND, sync.STATE_KEY, sync.SyncState(pushed_at=NOW + 30).model_dump())
    clock.t = NOW + 60
    view = syncer(commands, tmp_path, clock, store).view()
    assert [(m.mac, m.age_minutes) for m in view.macs] == [("studio", 0)] and view.queued == 0


def test_bd_never_reports_its_use_when_sm_calls_it(tmp_path):
    assert beads.Tracker(native_runtime(tmp_path)).env["BD_DISABLE_METRICS"] == "1"


def test_show_prints_a_bead_with_all_its_words(tmp_path):
    row = good(notes="08:00 looked", comments=[{"created_at": "2026-12-01T08:00:00Z", "author": "tester", "text": "seen"}], due_at="2026-12-03T08:00:00Z", close_reason="",
               dependencies=[{"type": "blocks", "depends_on_id": P + "one"}])
    taken(tmp_path, [row])
    shown = invoke(app_runtime(tmp_path, Bd([])), ["work", "show", "abc"]).stdout
    for text in ("[P2 open]", "due 2026-12-03", "links: blocks", "DESCRIPTION", "NOTES\n  08:00 looked", "COMMENTS\n  2026-12-01 08:00 tester: seen"):
        assert text in shown, (text, shown)
    assert "CLOSED" not in shown


def test_a_bead_the_export_does_not_have_yet_is_asked_for(tmp_path):
    taken(tmp_path, [good()])
    commands = Bd([good(), good(id=P + "new")])
    rt = app_runtime(tmp_path, commands)
    assert invoke(rt, ["work", "show", "new"]).exit_code == 0 and commands.verbs() == ["show"]  # one question: no pull, no push
    with pytest.raises(Refuse):
        beads.Tracker(native_runtime(tmp_path, commands)).known("none")


# ----------------------------------------------------------------------------- the ticks and the queue
def test_the_queue_s_tick_renews_the_export_and_logs_why_it_could_not(tmp_path, monkeypatch):
    logged: list[str] = []
    monkeypatch.setattr(queue_daemon, "log", logged.append)
    commands = Bd([good()])
    with using(native_runtime(tmp_path, commands)):
        queue_daemon.renew_beads()
        queue_daemon.renew_beads()  # not two minutes old
        assert commands.verbs().count("export") == 1 and logged == []
        export.path().unlink()
        commands.on(["bd", "export"], Result(1, "", "database is locked"))
        queue_daemon.renew_beads()
    queue_daemon.renew_beads()  # outside a command: a line, never an error
    assert logged[0] == "tracker export not renewed: database is locked" and logged[1].startswith("tracker export failed: ")


def test_the_daemon_s_tick_syncs_and_renews_the_export(tmp_path):
    commands = Bd([good()], remotes="origin\tfile:///remote\n")
    rt, out = native_runtime(tmp_path, commands), daemon.DaemonTick()
    with using(rt):
        daemon._sync(out, rt.settings)
        assert commands.calls == [] and export.load(tmp_path) is None  # this Mac has no copy of the tracker
        (tmp_path / ".beads").mkdir()
        daemon._sync(out, rt.settings)
        assert commands.verbs()[:2] == ["dolt", "dolt"] and commands.calls[1][:3] == ["bd", "dolt", "pull"] and export.load(tmp_path) and out.lines == [] and out.tracker == {"push": "ok"}
        export.path().unlink()
        commands.on(["bd", "export"], Result(1, "", "database is locked"))
        daemon._sync(out, rt.settings)
        assert out.lines == ["tracker export not renewed: database is locked"]


def test_the_queue_reads_beads_from_the_export_and_asks_bd_without_a_fresh_one(tmp_path, monkeypatch):
    asked: list[list[str]] = []
    monkeypatch.setattr(queue_daemon.wire, "run", lambda argv, **_: asked.append(argv) or SimpleNamespace(stdout=json.dumps([good(id=P + "new")])))
    flaky = good(id=P + "fla", labels=["flaky"], notes="tests/test_a.py::test_one")
    with using(native_runtime(tmp_path, Bd([]))):
        taken(tmp_path, [good(), flaky])
        assert queue_daemon.bead_info(P + "abc")["title"] == good()["title"] and asked == []
        assert [row["id"] for row in queue_daemon.wire.beads() or []] == [P + "abc", P + "fla"]
        assert queue_daemon.bead_info(P + "new")["id"] == P + "new" and len(asked) == 1  # not in the export yet
        taken(tmp_path, [good()], NOW - 1000)
        assert queue_daemon.wire.beads() is None
        queue_daemon.wire.renew_beads()
    assert queue_daemon.wire.beads() is None  # outside a command
    queue_daemon.wire.renew_beads()


def test_the_gate_of_a_promotion_never_reads_the_export(tmp_path):
    """The export is a second old and does not have the new P0: `sm work add` could not renew it."""
    taken(tmp_path, [good()], NOW - 1)
    urgent = good(id=P + "new", priority=0, issue_type="bug", labels=["core"])
    rt = native_runtime(tmp_path, Bd([good(), urgent]))
    with using(rt):
        assert release_promote.open_bugs(rt, None, "0.9.99", "0.9.98").new == ["new"]
        rt.providers.commands.on(["bd", "list"], Result(1, "", "database is locked"))
        with pytest.raises(Wait):
            release_promote.open_bugs(rt, None, "0.9.99", "0.9.98")


class Stored(Bd):
    """The scripted bd with a database on disk: every write gives it a new state, no read does."""

    def __init__(self, root, rows, remotes: str = ""):
        super().__init__(rows, remotes)
        self.noms, self.writes = root / ".beads" / "embeddeddolt" / "tt" / ".dolt" / "noms", 0
        self.noms.mkdir(parents=True, exist_ok=True)
        (root / ".beads" / "metadata.json").write_text(json.dumps({"dolt_database": "tt"}))
        self.wrote()
        self.on(["dolt", "sql"], ok({"rows": [{"n": 0}]}))

    def wrote(self) -> None:
        self.writes += 1
        (self.noms / "manifest").write_text(f"5:__DOLT__:lock{self.writes}:root{self.writes}:0")

    def update(self, argv):
        done = super().update(argv)
        self.wrote()
        return done


def test_a_read_finds_what_was_written_after_the_export_by_whatever_program(tmp_path):
    commands = Stored(tmp_path, [good()])
    rt = app_runtime(tmp_path, commands, coord_tracker_sync=False)
    taken(tmp_path, [], NOW - 1, commands)
    commands.rows[0]["title"] = "Written by bd, by hand"
    commands.wrote()  # as after a command that was killed before its renewal, or a write of an older sm
    commands.calls.clear()
    shown = invoke(rt, ["work", "show", "abc"])
    assert "Written by bd, by hand" in shown.stdout and shown.stderr == "" and commands.verbs().count("export") == 1
    rt.providers.clock.t += 7200
    commands.calls.clear()
    assert "Written by bd, by hand" in invoke(rt, ["work", "show", "abc"]).stdout and commands.calls == []  # nothing was written: it is true whatever its age


def test_a_command_that_writes_reads_the_tracker_itself(tmp_path):
    """The export does not have the open bead of the same title yet: somebody filed it a moment ago."""
    title = "Logo is cut off on phones"
    taken(tmp_path, [good()], NOW - 1)
    commands = Bd([good(), good(id=P + "new", title=title)])
    refused = invoke(app_runtime(tmp_path, commands), ["work", "add", title, *FULL, "--via", "work", "--source", "#1"])
    assert refused.exit_code != 0 and "new" in refused.stderr and "create" not in commands.verbs(), refused


def test_an_export_without_a_state_is_renewed_where_the_database_has_one(tmp_path):
    taken(tmp_path, [good()], NOW - 1)
    commands = Stored(tmp_path, [good(title="Newer")])
    assert "Newer" in invoke(app_runtime(tmp_path, commands, coord_tracker_sync=False), ["work", "show", "abc"]).stdout


def test_a_read_that_cannot_have_the_last_write_says_so_and_goes_on(tmp_path):
    commands = Stored(tmp_path, [good()])
    rt = app_runtime(tmp_path, commands, coord_tracker_sync=False)
    taken(tmp_path, [], NOW - 1, commands)
    commands.on(["bd", "export"], Result(1, "", "database is locked"))
    written = invoke(rt, ["work", "note", "abc", "the last word"])
    assert written.exit_code == 0 and "the export was not renewed (database is locked)" in written.stderr
    shown = invoke(rt, ["work", "show", "abc"])
    assert shown.exit_code == 0 and "the last word" not in shown.stdout
    assert "tracker: the last write is missing here: the beads as of " in shown.stderr and "(database is locked)" in shown.stderr


def test_a_renewal_takes_no_word_of_the_beads_into_its_reason(tmp_path):
    commands = Bd([good()])
    commands.on(["bd", "export"], Result(-9, '{"id": "x", "title": "A secret title", "owner": "someone@exam', ""))
    assert export.take(syncer(commands, tmp_path)) == "bd export ended with exit -9"
    commands.on(["bd", "export"], Result(1, "x", "fatal: refused for someone@example.com"))
    assert export.take(syncer(commands, tmp_path)) == "fatal: refused for [address]"


def test_an_export_from_the_future_is_renewed(tmp_path):
    commands = Stored(tmp_path, [good()])
    taken(tmp_path, [], NOW + 86400, commands)  # the clock was set back since
    commands.rows[0]["title"] = "New"
    now = syncer(commands, tmp_path)
    assert export.refresh(now) == "" and (found := export.load(tmp_path)) and found.taken_at == NOW and found.beads[0]["title"] == "New"
    taken(tmp_path, [], NOW + 86400, commands)
    commands.wrote()
    now.renew()  # what a write does at its end
    assert (found := export.load(tmp_path)) and found.taken_at == NOW


def test_the_limit_of_a_renewal_is_for_all_its_calls_together(tmp_path):
    commands, clock, limits = Stored(tmp_path, [good()], "origin\tfile:///remote\n"), FakeClock(NOW), []
    answer = commands.run

    def slow(argv, **options):
        limits.append(options["timeout"])
        clock.t += options["timeout"]  # each call takes what it may, and answers
        return answer(argv, **options)

    commands.run = slow
    export.take(syncer(commands, tmp_path, clock), limit=60)
    assert limits[0] == 60 and len(limits) == 5 and clock.t - NOW <= 64  # then a second each


def test_a_question_without_an_answer_is_kept_as_unknown_and_hides_no_conflict(tmp_path):
    commands = Bd([good()], "origin\tfile:///remote\n")
    commands.on(["bd", "dolt", "remote", "list"], Result(1, "", "workspace gate held"))
    found = syncer(commands, tmp_path)
    assert export.take(found) == "" and (kept := export.load(tmp_path)) and kept.remote is None
    found.save(sync.SyncState(pulled_at=NOW, pushed_at=NOW, conflict="1 row(s) changed on both sides: issues x"))
    assert any(line.startswith("ALARM    tracker conflict: 1 row(s)") for line in found.view().lines())


def test_the_beads_that_name_a_pull_request_come_from_the_export(tmp_path):
    taken(tmp_path, [good(id="management-ab1", title="Calendar pane after #701 is wrong"), good(id="management-ab2")])
    commands = Bd([])
    rt = native_runtime(tmp_path, commands)
    with using(rt):
        assert combine_close.mentioning(beads.Tracker(rt), 701) == ["management-ab1"] and commands.calls == []


@needs_bd
def test_real_the_export_has_what_bd_lists_and_is_ready(two_macs, monkeypatch):  # noqa: F811
    a, _, first = two_macs
    pro = real(a, "pro")
    assert export.take(pro) == ""
    found = export.load(a)
    assert found is not None and found.remote and found.ready == [first] and [row["title"] for row in found.select()] == ["The first bead of the test"]
    with pro.write():
        assert pro.bd("update", first, "--append-notes", "from here", timeout=60)[0] == 0
    assert (after := export.load(a)) and "from here" in str(after.bead(first)) and after.digest != found.digest and after.unpushed == 1
    pro.sync(now=True)
    sent = export.load(a)
    assert sent and sent.kv and any(key.endswith("pro") for key in sent.kv) and sent.unpushed == 0
    for read in (["list", "--all", "--json"], ["show", first, "--json"], ["ready", "--json"], ["kv", "list", "--json"], ["dolt", "remote", "list"], ["export"]):
        assert pro.bd(*read)[0] == 0
    assert pro.ahead() == 0 and sent.state and export.state(a) == sent.state  # no read makes the export look old
    seen = {sent.state}
    for write in (["comment", first, "a word"], ["label", "add", first, "ui"], ["kv", "set", "a", "b"], ["update", first, "--append-notes", "n"]):
        assert pro.bd(*write)[0] == 0 and export.state(a) not in seen  # every write does
        seen.add(export.state(a))
