"""wjbsq: one standard-tier builder per red main run, capped at 3M tokens, beside the auto-revert (never instead of it)."""

import json
from types import SimpleNamespace

from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers
from steuermaschine_heinzel.native import agent_tiers
from steuermaschine_heinzel.native.queue_lib import red_builder as rb

RED = {"run": 900, "sha": "a" * 40}
MERGE = {"pr": "801"}


def world(tmp_path, **settings):
    store = fake_providers().store
    commands = FakeCommands()
    commands.on(["git"], Result(0, "", ""))
    spawned = []
    tiers = {k: agent_tiers.AgentTier(**v) for k, v in agent_tiers.DEFAULT_TIERS.items()}

    def start():
        return rb.maybe_start(store, {"red_builder_worktrees": str(tmp_path), **settings}, RED, MERGE, "Tests", core="/core", run=commands.run,
                              spawn=lambda argv, cwd, log: spawned.append((argv, cwd, log)) or 4242,
                              argv_of=lambda brief: agent_tiers.agent_argv(tiers, "standard", brief), now=1.0)
    return SimpleNamespace(store=store, commands=commands, spawned=spawned, start=start)


def test_one_start_per_run_id_on_the_standard_tier(tmp_path):
    w = world(tmp_path)
    assert "started for run 900" in w.start()
    assert w.start() == "" and len(w.spawned) == 1  # one attempt per run id
    argv, cwd, _log = w.spawned[0]
    assert argv[:4] == ["claude", "-p", "--model", "sonnet"] and "Fix or revert red main" in argv[-1] and cwd.endswith("heinzel-red-900")
    assert ["git", "-C", "/core", "worktree", "add", "-b", "fix/red-main-900", f"{tmp_path}/heinzel-red-900", RED["sha"]] in w.commands.calls


def test_the_switch_off_means_revert_only(tmp_path):
    w = world(tmp_path, red_builder=False)
    assert w.start() == "" and w.spawned == [] and not w.commands.calls


def test_a_paid_standard_tier_is_refused_and_nothing_starts(tmp_path):
    w = world(tmp_path)
    paid = {"standard": agent_tiers.AgentTier(command=["claude", "-p", "--", "{prompt}"], model="sonnet", paid=True)}
    text = rb.maybe_start(w.store, {"red_builder_worktrees": str(tmp_path)}, RED, MERGE, "Tests", core="/core", run=w.commands.run,
                          spawn=lambda *a: 1, argv_of=lambda brief: agent_tiers.agent_argv(paid, "standard", brief), now=1.0)
    assert "not started" in text and "paid" in text


def test_the_cap_stops_the_builders_own_pid(tmp_path):
    w = world(tmp_path)
    w.start()
    killed, notes = [], []
    rb.watch(w.store, {}, tokens_of=lambda log: 3_000_001, is_alive=lambda pid: True, kill=killed.append, note=notes.append)
    assert killed == [4242] and "stopped at 3000001 tokens" in notes[0]
    assert w.store.load(rb.KIND, "900")["state"] == "capped"
    rb.watch(w.store, {}, tokens_of=lambda log: 9, is_alive=lambda pid: True, kill=killed.append, note=notes.append)
    assert killed == [4242]  # never again


def test_an_ended_builder_without_ready_leaves_the_revert_path(tmp_path):
    w = world(tmp_path)
    w.start()
    (tmp_path / "heinzel-red-900.log").write_text(json.dumps({"type": "assistant"}) + "\nI could not fix it\n")
    notes = []
    rb.watch(w.store, {}, tokens_of=lambda log: 10, is_alive=lambda pid: False, kill=lambda pid: None, note=notes.append)
    assert "ended without READY; the revert path stands" in notes[0] and w.store.load(rb.KIND, "900")["state"] == "ended"


def test_a_ready_builder_is_reported_for_review(tmp_path):
    w = world(tmp_path)
    w.start()
    (tmp_path / "heinzel-red-900.log").write_text("work\nREADY " + "b" * 40 + "\n")
    notes = []
    rb.watch(w.store, {}, tokens_of=lambda log: 10, is_alive=lambda pid: False, kill=lambda pid: None, note=notes.append)
    assert notes[0].startswith("red builder of main run 900: READY " + "b" * 40)


def test_auto_revert_starts_the_builder_and_still_reverts(monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import auto_revert

    started, reverted = [], []
    monkeypatch.setattr(auto_revert, "watch_red_builders", lambda q: None)
    monkeypatch.setattr(auto_revert, "turned_red", lambda q: RED)
    monkeypatch.setattr(auto_revert, "unknown_failures", lambda q, red: ["Tests"])
    monkeypatch.setattr(auto_revert, "merge_of", lambda sha: {"pr": "801", "title": "fix: x"})
    monkeypatch.setattr(auto_revert, "start_red_builder", lambda q, red, merge, jobs: started.append(red["run"]))
    monkeypatch.setattr(auto_revert, "revert_exists", lambda branch: reverted.append(branch) or True)
    monkeypatch.setattr(auto_revert, "finish", lambda q, red, key, text, record: text)
    q = SimpleNamespace(load=lambda: {})
    assert "has a PR already" in auto_revert.check(q)
    assert started == [900] and reverted == ["revert/pr-801"]


def test_the_agents_session_transcripts_of_the_worktree_count(tmp_path, monkeypatch):
    monkeypatch.setattr(rb.Path, "home", lambda: tmp_path / "home")
    w = world(tmp_path)
    w.start()
    folder = tmp_path / "home" / ".claude" / "projects" / str(tmp_path / "heinzel-red-900").replace("/", "-").replace("_", "-").replace(".", "-")
    folder.mkdir(parents=True)
    (folder / "s.jsonl").write_text("x\n")
    seen, killed = [], []
    rb.watch(w.store, {}, tokens_of=lambda p: seen.append(p.name) or 2_000_000, is_alive=lambda pid: True, kill=killed.append, note=lambda t: None)
    assert "s.jsonl" in seen and killed == [4242]  # 2M of the log + 2M of the transcript pass the 3M cap


def test_an_unset_worktree_root_or_a_failed_worktree_add_starts_nothing_and_is_recorded(tmp_path):
    store = fake_providers().store
    text = rb.maybe_start(store, {"red_builder_worktrees": None}, RED, MERGE, "Tests", core="/core", run=lambda *a, **k: Result(0, "", ""),
                          spawn=lambda *a: 1, argv_of=lambda brief: ["x"], now=1.0)
    assert text == "red builder not started: set red_builder_worktrees" and store.load(rb.KIND, "900")["state"] == "not-started"
    w = world(tmp_path)
    w.commands.on(["git"], Result(128, "", "fatal: branch exists"))
    assert w.start() == "red builder not started: git worktree add failed for run 900" and w.spawned == []
    assert w.store.load(rb.KIND, "900")["why"] == "fatal: branch exists"


def test_a_running_builder_under_its_cap_is_left_alone_and_the_pid_check_is_real(tmp_path):
    import os

    store = fake_providers().store
    store.save(rb.KIND, "900", {"state": "running", "pid": 7, "log": str(tmp_path / "x.log"), "worktree": str(tmp_path)})
    store.save(rb.KIND, "901", {"state": "ready"})
    assert rb.watch(store, {}, tokens_of=lambda path: 1, is_alive=lambda pid: True, note=lambda text: None) == []
    assert rb.alive(os.getpid()) and not rb.alive(2**22 + 12345)
