"""One journal per subject (subjects.py): events appended, the newest wins, repeats skipped; the pipeline runs kept in
them by JournalStore; today's run state files moved in by `sm self migrate-state`, and back for a rollback."""

import json
from pathlib import Path

import pytest

from steuermaschine import subjects
from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.defaults import FileStore, ReadOnlyStore, core_providers, states
from steuermaschine.plugins import Settings, stack_of
from steuermaschine.testing import fake_providers, invoke


def test_events_are_appended_the_newest_wins_and_a_repeat_is_skipped(tmp_path):
    j = subjects.Journals(tmp_path)
    assert j.append("pr", "890", "queue", {"status": "queued"}, 1.0)
    assert not j.append("pr", "890", "queue", {"status": "queued"}, 2.0)
    assert j.append("pr", "890", "queue", {"status": "merged"}, 3.0) and j.append("pr", "890", "queue", {"status": "merged"}, 4.0, repeat=True)
    assert j.latest("pr", "890", "queue") == {"status": "merged"} and j.latest("pr", "890", "other") is None
    assert [e["at"] for e in j.events("pr", "890")] == [1.0, 3.0, 4.0] and j.events("pr", "1") == []
    j.append("branch", "fix/topic", "x", {}, 1.0)
    assert j.keys("branch") == ["fix/topic"] and j.keys("bead") == [] and (tmp_path / "branch" / "fix--topic.jsonl").is_file()
    (tmp_path / "pr" / "890.jsonl").write_text((tmp_path / "pr" / "890.jsonl").read_text() + "broken\n[1]\n")
    assert len(j.events("pr", "890")) == 3
    with pytest.raises(ValueError):
        j.path("nothing", "x")


def test_runs_live_in_the_journal_of_their_subject(tmp_path):
    store = subjects.JournalStore(tmp_path)
    store.save("runs.release.cut", "0.9.55", {"status": "running", "updated": "2026-11-21T10:00:00+0000"})
    store.save("runs.head.admit", "abc123", {"status": "refused", "label": "fix/topic abc123"})
    store.save("runs.head.admit", "abc123", {"status": "finished", "label": "fix/topic abc123"})
    store.save("other", "k", {"plain": True})
    assert store.load("runs.release.cut", "0.9.55")["status"] == "running" and store.load("runs.head.admit", "abc123")["status"] == "finished"
    assert store.keys("runs.head.admit") == ["abc123"] and store.load("other", "k") == {"plain": True} and store.keys("other") == ["k"]
    assert store.kinds() == ["other", "runs.head.admit", "runs.release.cut"]
    assert [e["data"]["state"]["status"] for e in subjects.Journals(tmp_path / "journals").events("branch", "fix/topic")] == ["refused", "finished"]
    store.delete("runs.head.admit", "abc123")
    store.delete("runs.head.admit", "abc123")
    store.delete("other", "k")
    assert store.load("runs.head.admit", "abc123") is None and store.keys("runs.head.admit") == [] and store.load("other", "k") is None
    assert subjects.subject_of("head.admit", "k", None) == ("branch", "k") and store.load("runs.none", "x") is None


def test_states_reads_every_run_of_a_kind_from_one_pass_over_the_journals(tmp_path, monkeypatch):
    store = subjects.JournalStore(tmp_path)
    store.save("runs.head.admit", "b2", {"status": "refused", "label": "fix/b b2"})
    store.save("runs.head.admit", "a1", {"status": "finished", "label": "fix/a a1"})
    store.save("runs.head.admit", "c3", {"status": "running", "label": "fix/c c3"})
    store.delete("runs.head.admit", "c3")
    store.save("other", "k", {"plain": True})
    passes = []
    real = store._runs
    monkeypatch.setattr(store, "_runs", lambda pipeline: passes.append(pipeline) or real(pipeline))
    assert [s["status"] for s in store.states("runs.head.admit")] == ["finished", "refused"] and passes == ["head.admit"]
    assert store.states("other") == [{"plain": True}]
    read_only = ReadOnlyStore(store)
    assert read_only.states("runs.head.admit") == store.states("runs.head.admit")
    plain = FileStore(tmp_path / "files")
    plain.save("runs.x", "k", {"n": 1})
    assert states(plain, "runs.x") == [{"n": 1}] and states(ReadOnlyStore(plain), "runs.x") == [{"n": 1}]


def test_migrate_and_back(tmp_path):
    old = FileStore(tmp_path)
    old.save("runs.release.cut", "0.9.42", {"status": "refused", "updated": "bad"})
    old.save("runs.head.admit", "sha1", {"status": "dry_run", "label": "fix/a sha1"})
    (tmp_path / "state" / "runs.head.admit" / "broken.json").write_text("{")
    lines = subjects.migrate_runs(tmp_path)
    assert lines == ["runs.head.admit/sha1.json -> journals/branch/fix--a.jsonl", "runs.release.cut/0.9.42.json -> journals/version/0.9.42.jsonl"]
    assert not (tmp_path / "state" / "runs.release.cut").exists() and subjects.migrate_runs(tmp_path) == []
    assert subjects.JournalStore(tmp_path).load("runs.release.cut", "0.9.42")["status"] == "refused"
    back = subjects.unmigrate_runs(tmp_path)
    assert sorted(back) == ["journals -> state/runs.head.admit/sha1.json", "journals -> state/runs.release.cut/0.9.42.json"]
    assert json.loads((tmp_path / "state" / "runs.head.admit" / "sha1.json").read_text())["status"] == "dry_run"


def test_the_real_providers_keep_runs_in_journals(tmp_path):
    assert isinstance(core_providers(tmp_path).store, subjects.JournalStore)


def test_migrate_state_moves_the_run_files(tmp_path, monkeypatch):
    from tests.test_core_surface import Boxes

    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path))
    stack = stack_of(Boxes())
    rt = Runtime(Project(name="p", plugin="boxes", root=Path(tmp_path), plugins=["boxes"], allow_unreviewed=True), stack, Settings({}),
                 _providers=fake_providers())
    FileStore(rt.project.home).save("runs.box.run", "1.0.0", {"status": "finished"})
    out = invoke(rt, ["self", "migrate-state"])
    assert out.exit_code == 0 and "runs.box.run/1.0.0.json -> journals/branch/1.0.0.jsonl" in out.stdout
    back = invoke(rt, ["self", "migrate-state", "--back"])
    assert back.exit_code == 0 and "state/runs.box.run/1.0.0.json" in back.stdout


def test_the_focus_list_and_the_alarm_acks_live_in_the_journals(tmp_path):
    store = subjects.JournalStore(tmp_path)
    assert store.load("focus", "list") is None and store.load("alarms", "acks") is None
    store.save("focus", "list", {"/wt/a": {"for": "0.9.55", "branch": "fix/a"}, "0.9.55": {"note": "n"}})
    assert store.load("focus", "list") == {"/wt/a": {"for": "0.9.55", "branch": "fix/a"}, "0.9.55": {"note": "n"}}
    store.save("focus", "list", {"0.9.55": {"note": "n"}})
    assert store.load("focus", "list") == {"0.9.55": {"note": "n"}}
    assert [e["data"]["entry"] for e in store.journals.events("branch", "fix/a")] == [{"for": "0.9.55", "branch": "fix/a"}, None]
    store.save("alarms", "acks", {"stall:801": 1.0})
    assert store.load("alarms", "acks") == {"stall:801": 1.0} and store.journals.latest("branch", "main", "acks") == {"stall:801": 1.0}
    assert subjects.focus_subject("v0.9.55", None) == ("version", "0.9.55") and subjects.focus_subject("/wt/b", None) == ("branch", "/wt/b")


def test_the_focus_list_and_the_acks_are_migrated_and_back(tmp_path):
    old = FileStore(tmp_path)
    old.save("focus", "list", {"/wt/a": {"for": "1.0.0"}})
    old.save("alarms", "acks", {"k": 1})
    (tmp_path / "state" / "focus" / "broken.json").write_text("{")
    assert subjects.migrate_singletons(tmp_path) == ["focus/list.json -> journals", "alarms/acks.json -> journals"]
    assert not (tmp_path / "state" / "focus" / "list.json").exists() and subjects.migrate_singletons(tmp_path) == []
    back = subjects.unmigrate_runs(tmp_path)
    assert "journals -> state/focus/list.json" in back and json.loads((tmp_path / "state" / "alarms" / "acks.json").read_text()) == {"k": 1}


def test_migration_reads_run_locations_once_per_pipeline_in_both_directions(tmp_path, monkeypatch):
    store = subjects.JournalStore(tmp_path)
    files = FileStore(tmp_path)
    kind = "runs.head.admit"
    store.save(kind, "changed", {"label": "fix/old first"})
    store.save(kind, "gone", {"label": "fix/gone"})
    store.delete(kind, "gone")
    files.save(kind, "changed", {"label": "fix/new second"})
    files.save("runs.release.cut", "one", {"status": "active"})
    for key in ("z", "b", "a"):
        files.save(kind, key, {"label": "fix/shared", "key": key})
    reads = []
    real = subjects.JournalStore._runs

    def counted(self, pipeline):
        reads.append(pipeline)
        return real(self, pipeline)

    monkeypatch.setattr(subjects.JournalStore, "_runs", counted)
    moved = subjects.migrate_runs(tmp_path)
    assert reads == ["head.admit", "release.cut"]
    assert "runs.head.admit/changed.json -> journals/branch/fix--old.jsonl" in moved
    assert not store.journals.events("branch", "fix/new")
    assert [row["data"]["key"] for row in store.journals.events("branch", "fix/shared")] == ["a", "b", "z"]
    reads.clear()
    restored = subjects.unmigrate_runs(tmp_path)
    assert reads == ["head.admit", "release.cut"]
    assert restored == [f"journals -> state/{kind}/{key}.json" for key in ("a", "b", "changed", "z")] + [
        "journals -> state/runs.release.cut/one.json"]
    assert files.load(kind, "changed") == {"label": "fix/new second"}
    assert files.load(kind, "gone") is None
    assert files.load("runs.release.cut", "one") == {"status": "active"}
    assert subjects.migrate_runs(tmp_path) == moved
    assert len(store.journals.events("branch", "fix/old")) == 2


def test_a_copy_that_a_switch_left_behind_never_replaces_a_newer_run(tmp_path):
    store, files, kind = subjects.JournalStore(tmp_path), FileStore(tmp_path), "runs.head.admit"
    for key in ("later", "same", "other", "none"):
        store.save(kind, key, {"label": f"fix/{key}", "status": "running", "updated": "2026-12-22T22:03:00+0100"})
    subjects.unmigrate_runs(tmp_path)  # and then the switch gave up: the copies stay
    store.save(kind, "later", {"label": "fix/later", "status": "finished", "updated": "2026-12-22T21:03:01+0000"})
    store.save(kind, "same", {"label": "fix/same", "status": "finished", "updated": "2026-12-22T22:03:00+0100"})  # within one second
    files.save(kind, "other", {"label": "fix/other", "status": "refused", "updated": "2026-12-22T22:04:00+0100"})  # an older release went on with it
    files.save(kind, "none", {"label": "fix/none", "status": "refused"})  # from before a state had its time
    lines = subjects.migrate_runs(tmp_path)
    assert {key: store.load(kind, key)["status"] for key in store.keys(kind)} == {"later": "finished", "same": "finished", "other": "refused", "none": "refused"}
    assert "runs.head.admit/later.json: dropped, journals holds a newer state" in lines and len(lines) == 4
    assert not (tmp_path / "state" / kind).exists()


def test_an_old_copy_of_the_focus_list_or_the_acks_never_replaces_a_newer_one(tmp_path):
    import os

    store, files = subjects.JournalStore(tmp_path), FileStore(tmp_path)
    paths = [tmp_path / "state" / name for name in ("focus/list.json", "alarms/acks.json")]
    store.save("focus", "list", {"0.9.55": {"note": "old"}})
    store.save("alarms", "acks", {"old": 1.0})
    subjects.unmigrate_runs(tmp_path)
    store.save("focus", "list", {"0.9.56": {"note": "new"}})
    store.save("alarms", "acks", {})
    for path in paths:
        os.utime(path, (1.0, 1.0))
    assert subjects.migrate_singletons(tmp_path) == ["focus/list.json: dropped, journals holds a newer one", "alarms/acks.json: dropped, journals holds a newer one"]
    assert store.load("focus", "list") == {"0.9.56": {"note": "new"}} and store.load("alarms", "acks") == {} and not any(path.exists() for path in paths)
    files.save("focus", "list", {"0.9.57": {"note": "an older release"}})  # written after the journal's newest entry: it counts
    os.utime(paths[0], (4e9, 4e9))
    assert subjects.migrate_singletons(tmp_path) == ["focus/list.json -> journals"] and store.load("focus", "list") == {"0.9.57": {"note": "an older release"}}


def test_migration_of_an_empty_or_broken_folder_needs_no_journals(tmp_path, monkeypatch):
    folder = tmp_path / "state" / "runs.head.admit"
    folder.mkdir(parents=True)
    (folder / "bad.json").write_text("{")
    monkeypatch.setattr(subjects.JournalStore, "_runs", lambda *_: pytest.fail("unnecessary scan"))
    assert subjects.migrate_runs(tmp_path) == []
    assert (folder / "bad.json").exists()


def test_admission_and_go_read_candidates_once_and_recheck_a_match_under_lock(tmp_path, monkeypatch):
    from steuermaschine.engine import Engine, Pipeline, Refuse, Subject
    from steuermaschine.go import run_states

    store = subjects.JournalStore(tmp_path)
    kind = "runs.head.admit"
    for key in ("a", "b", "c"):
        store.save(kind, key, {"arg": key, "status": "waiting", "key": key, "lane": "test"})
    store.save(kind, "old", {"arg": "work", "status": "waiting"})
    store.save(kind, "new", {"arg": "work", "status": "waiting"})
    store.save(kind, "gone", {"arg": "work", "status": "waiting"})
    store.delete(kind, "gone")
    passes = []
    real = store._runs
    monkeypatch.setattr(store, "_runs", lambda pipeline: passes.append(pipeline) or real(pipeline))
    assert len(run_states(ReadOnlyStore(store))) == 5
    assert passes == ["head.admit"]
    engine = Engine("demo", fake_providers(store=store), lanes={"test": 2})
    pipeline = Pipeline("head", "admit", "Admit", [], lambda *_: Subject("new", "new"))
    passes.clear()
    with pytest.raises(Refuse, match="lane 'test' is full"):
        engine._lane_check(pipeline, "test", "new")
    assert passes == ["head.admit"]
    # The candidate is finished by a concurrent worker before the old lock is acquired.
    loads = []

    def finished(kind, key):
        loads.append((kind, key))
        return {"arg": "work", "status": "finished"}

    monkeypatch.setattr(store, "load", finished)
    passes.clear()
    engine._supersede(pipeline, Subject("new", "new"), "work", lambda _: pytest.fail("stale write"))
    assert passes == ["head.admit"]
    assert loads == [(kind, "old")]


# ----------------------------------------------------------------------------- a journal is read once
def grown(tmp_path, rows=400):
    """A journal whose size is one event nobody asks for, as the 95 MB of alarms in the journal of main."""
    j = subjects.Journals(tmp_path)
    j.append("branch", "main", "queue", {"n": 1}, 1.0)
    for n in range(rows):
        j.append("branch", "main", "alarms", {"n": n, "text": "x" * 500}, 2.0 + n)
    return j, j.path("branch", "main")


def test_a_look_at_a_journal_reads_only_what_was_appended_since_the_last_one(tmp_path, bytes_read):
    j, path = grown(tmp_path)
    fresh = subjects.Journals(tmp_path)
    size = path.stat().st_size
    assert fresh.latest("branch", "main", "queue") == {"n": 1} and size <= bytes_read.of(path) < 2 * size
    bytes_read.clear()
    for _ in range(60):
        assert fresh.latest("branch", "main", "queue") == {"n": 1} and not fresh.append("branch", "main", "alarms", {"n": 399, "text": "x" * 500}, 9.0)
    assert bytes_read.of(path) == 0
    assert j.append("branch", "main", "queue", {"n": 2}, 10.0)  # another process
    assert fresh.latest("branch", "main", "queue") == {"n": 2} and bytes_read.of(path) < 20_000


def test_a_replaced_cut_or_torn_journal_is_read_again_and_never_guessed(tmp_path):
    j, path = grown(tmp_path, rows=3)
    assert j.latest("branch", "main", "queue") == {"n": 1}
    other = tmp_path / "other"
    other.write_text('{"at": 1, "data": {"n": 7}, "event": "queue"}\n' + "x" * 5000 + "\n")
    other.replace(path)  # a new file, longer than the old one
    assert j.latest("branch", "main", "queue") == {"n": 7}
    path.write_text('{"event": "queue", "at": 1, "data": {"n": 8}}\n')  # shorter, and not written by append
    assert j.latest("branch", "main", "queue") == {"n": 8}
    with path.open("a") as handle:
        handle.write('{"at": 2, "data": {"n": 9}, "ev')  # a crash in the middle of a line
    assert j.latest("branch", "main", "queue") == {"n": 8} and not j.append("branch", "main", "queue", {"n": 8}, 3.0)
    assert j.append("branch", "main", "queue", {"n": 10}, 4.0)  # it lands behind the torn line and cannot be read
    assert j.latest("branch", "main", "queue") == {"n": 8} and j.append("branch", "main", "queue", {"n": 10}, 5.0)
    assert j.latest("branch", "main", "queue") == {"n": 10} == subjects.Journals(tmp_path).latest("branch", "main", "queue")
    assert [row["data"]["n"] for row in j.events("branch", "main", "queue")] == [8, 10]


def test_an_event_named_inside_the_data_is_not_the_event_of_the_line(tmp_path):
    j = subjects.Journals(tmp_path)
    j.append("pr", "1", "queue", {"event": "alarms", "x": {"event": "alarms"}}, 1.0)
    assert j.latest("pr", "1", "alarms") is None and j.latest("pr", "1", "queue")["event"] == "alarms"
    assert j.events("pr", "1", "alarms") == [] and len(j.events("pr", "1", "queue")) == 1


def test_threads_that_look_at_once_miss_nothing(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    grown(tmp_path, rows=200)
    for _ in range(20):
        fresh = subjects.Journals(tmp_path)
        with ThreadPoolExecutor(8) as pool:
            assert set(map(str, pool.map(lambda _n, fresh=fresh: fresh.latest("branch", "main", "queue"), range(16)))) == {"{'n': 1}"}


def test_a_writer_that_waited_through_a_rewrite_writes_into_the_new_file(tmp_path):
    import threading

    j, path = grown(tmp_path, rows=3)
    other, wrote = subjects.Journals(tmp_path), threading.Event()

    def lines():
        writer = threading.Thread(target=lambda: (other.append("branch", "main", "queue", {"n": 2}, 9.0), wrote.set()))
        writer.start()
        assert not wrote.wait(0.3)  # it waits for the lock of the old file
        yield from (line for event, line in j.lines("branch", "main") if event == "queue")

    j.rewrite("branch", "main", lines(), keep="main.before.gz")
    assert wrote.wait(5) and [row["data"]["n"] for row in j.events("branch", "main")] == [1, 2] and j.names("branch", "main") == ["queue"]
    assert sorted(p.name for p in path.parent.iterdir()) == ["main.before.gz", "main.jsonl"]


def test_a_rewrite_that_fails_leaves_the_journal_as_it_was(tmp_path):
    j, path = grown(tmp_path, rows=3)
    before = path.read_bytes()

    def lines():
        yield b"{}\n"
        raise ValueError("no")

    with pytest.raises(ValueError, match="no"):
        j.rewrite("branch", "main", lines(), keep="main.before.gz")
    assert path.read_bytes() == before and not [p for p in path.parent.iterdir() if p.name.startswith(".")]
    assert j.names("pr", "none") == [] == list(j.lines("pr", "none"))


def test_latest_at_says_when_the_newest_event_was_written(tmp_path):
    journals = subjects.Journals(tmp_path)
    assert journals.latest_at("branch", "main", "alarms") is None
    journals.append("branch", "main", "alarms", {"a": 1}, 5.0)
    journals.append("branch", "main", "alarms", {"a": 2}, 7.0)
    assert journals.latest_at("branch", "main", "alarms") == 7.0 and journals.latest_at("branch", "main", "other") is None
