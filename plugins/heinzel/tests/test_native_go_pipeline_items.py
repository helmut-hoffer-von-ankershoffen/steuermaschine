"""`sm go` items for the engine pipeline runs (`sm ship`): one item per state of a run."""

from __future__ import annotations

import pytest

from steuermaschine_heinzel.native.go_lib import decide as rules
from steuermaschine_heinzel.native.go_lib.decide import pipeline_items
from steuermaschine_heinzel.native.go_lib.words import Words

MAIN = "a" * 40
MOVED_MAIN = "bb56886" + "1" * 33
HEAD = "e9c943810ea75cfad155a431a2f168b2a9559828"
BRANCH = "fix/chat-voice-scroll"


def item(kind, phase, nxt=None, rank=None, waiting=None):
    return {"kind": kind, "phase": phase, "next": nxt, "rank": rank, "waiting": waiting}


def one(**run):
    base = {"pipeline": "head.admit", "key": "k" * 40, "label": "fix/x", "arg": "/wt", "status": "waiting", "phase": "pr"}
    (found,) = pipeline_items({**base, **run}, MAIN, Words(), item)
    return found


def test_a_running_step_with_a_live_process_says_to_start_nothing_else():
    found = one(status="running", pid=7, running="pr", alive=True)
    assert found["kind"] == "pipeline-running" and "Start nothing else on fix/x" in found["trap"]


def test_a_running_step_whose_process_is_gone_is_interrupted():
    assert one(status="running", pid=7, running="pr", alive=False)["kind"] == "pipeline-interrupted"


def test_a_head_run_for_an_older_head_is_stale():
    found = one(worktree_head="b" * 40)
    assert found["kind"] == "pipeline-stale" and "moved on to bbbbbbbbb" in found["phase"]


def test_a_run_bound_to_another_main_is_stale_until_an_external_step_is_done():
    stale = one(fingerprint={"main": "c" * 40})
    assert stale["kind"] == "pipeline-stale" and "main moved cccccccc" in stale["phase"]
    assert one(fingerprint={"main": "c" * 40}, external_done=True)["kind"] == "pipeline-waiting"


@pytest.mark.parametrize(("run", "kind"), [
    ({"status": "refused", "next": "sm ship /wt"}, "pipeline-refused"),
    ({"status": "review", "review": {"brief": "b.md", "file": "f", "sha256": "s"}}, "pipeline-review"),
    ({"status": "dry_run", "next": "sm ship /wt --live"}, "pipeline-ready"),
    ({"status": "waiting", "waiting_on": "the push check"}, "pipeline-waiting"),
])
def test_every_other_state_has_its_own_item(run, kind):
    found = one(**run)
    assert found["kind"] == kind
    if kind == "pipeline-refused":
        assert found["next"] == "sm ship /wt"
    if kind == "pipeline-ready":
        assert found["next"] == "sm ship /wt --live"


# ----------------------------------------------------------------------------- bare `sm go` from the pipeline states
def go_state(main: str, *runs: dict) -> dict:
    """What the probes of `go` collected, quiet everywhere but the pipeline runs (as in test_native_go.state)."""
    return {"main": {"sha": main}, "remote_heads": {"main": main}, "runs": [], "prs": [], "releases": {"latest": "0.9.39"},
            "queue": {"queued": [], "freeze": False, "verdict": "nothing queued", "main_runs": [], "added": {}}, "train": {"trains": [], "tails": []},
            "release": {"active": None, "dropped": []}, "holds": {"files": [], "prs": {}}, "procs": [], "receipts": [], "packets": [],
            "slots": {}, "mini": {"cli": "0.9.39", "live": None, "live_ok": None}, "tools": {}, "since_tag": {"count": 0}, "pipelines": list(runs)}


def run_state(**over) -> dict:
    base = {"pipeline": "head.admit", "key": HEAD, "label": f"{BRANCH} {HEAD[:9]}", "arg": "/wt", "status": "review", "phase": "apply review: waiting",
            "next": f"sm head admit /wt --approved {'a' * 64}", "trap": "The digest is of canonical JSON.", "fingerprint": {"head": HEAD, "main": MAIN},
            "review": {"brief": "brief:reviewer:x", "file": "/r/prepare.out", "sha256": "a" * 64, "record": "sm review verdict aaa --approve --reviewer NAME"},
            "external_done": False, "worktree_head": HEAD}
    return {**base, **over}


@pytest.mark.parametrize("case, kind, next_, trap", [
    ("running prepare", "pipeline-running", "", "Start nothing else"),
    ("waiting review", "pipeline-review", "", "canonical JSON"),
    ("stale plan", "pipeline-stale", "sm head admit /wt", "binds one head and one main"),
    ("interrupted", "pipeline-interrupted", "sm head admit /wt", "continues from the saved state"),
])
def test_go_names_phase_next_and_trap_from_the_pipeline_state(case, kind, next_, trap):
    run = {"running prepare": run_state(status="running", running="prepare", pid=4242, alive=True, phase="prepare: running (pid 4242)"),
           "waiting review": run_state(),
           "stale plan": run_state(fingerprint={"head": HEAD, "main": MAIN}),
           "interrupted": run_state(status="running", running="prepare", pid=4242, alive=False)}[case]
    main = MOVED_MAIN if case == "stale plan" else MAIN
    d = rules.decide(go_state(main, run), 0)
    assert d["kind"] == kind and (d["next"] or "") == next_ and trap in d["trap"], d
    if case == "waiting review":
        assert "brief:reviewer:x" in d["waiting"] and "/r/prepare.out" in d["waiting"] and d["then"].endswith("--approved " + "a" * 64)
    if case == "running prepare":
        assert "pid 4242" in d["waiting"]


# ----------------------------------------------------------------------------- the probe that feeds them
def test_the_probe_keeps_unfinished_runs_with_their_process_and_worktree_facts(monkeypatch, tmp_path):
    import os
    from types import SimpleNamespace

    from steuermaschine_heinzel.native.go_lib import probes

    unreadable = str(tmp_path)  # the folder is there, git says nothing
    heads = {"/wt": "b" * 40}

    def sh(argv, timeout=5):
        if argv[2] not in heads:
            raise RuntimeError("no worktree")
        return heads[argv[2]] + "\n"

    runs = [
        {"pipeline": "head.admit", "key": "k", "status": "finished"},  # done: not listed
        {"pipeline": "head.admit", "key": "a" * 40, "arg": "/wt", "status": "running", "pid": os.getpid(), "steps": {"pr": {"status": "done"}}},
        {"pipeline": "head.admit", "key": "c" * 40, "arg": unreadable, "status": "waiting"},
        {"pipeline": "head.admit", "key": "f" * 40, "status": "running", "pid": 99999999},
        {"pipeline": "head.admit", "key": "d" * 40, "status": "running", "running": "packet", "pid": 1},  # the deleted admission's steps
        {"pipeline": "head.admit", "key": "e" * 40, "status": "waiting", "steps": {"prepare": {"status": "done"}}},
        "not a run",
    ]
    rows = probes.probe_pipelines(SimpleNamespace(runs=runs, sh=sh))
    assert [r["key"] for r in rows] == ["a" * 40, "c" * 40, "f" * 40]
    assert rows[0]["alive"] is True and rows[0]["worktree_head"] == "b" * 40 and rows[0]["external_done"] is True
    assert rows[1]["worktree_head"] == "" and rows[2]["alive"] is False
    monkeypatch.setattr(os, "kill", lambda pid, sig: (_ for _ in ()).throw(PermissionError()))
    assert probes._alive(1) is True


@pytest.mark.parametrize("run", [{"status": "refused"}, {"status": "waiting"}, {"status": "running", "pid": 99999999}])
def test_a_ship_whose_worktree_is_gone_is_no_next_step(tmp_path, run):
    from types import SimpleNamespace

    from steuermaschine_heinzel.native.go_lib import probes

    there, gone = tmp_path / "there", tmp_path / "gone"
    there.mkdir()
    runs = [{"pipeline": "head.admit", "key": where.name, "arg": str(where), **run} for where in (there, gone)]
    rows = probes.probe_pipelines(SimpleNamespace(runs=runs, sh=lambda *_args, **_kwargs: "a\n"))
    assert [row["key"] for row in rows] == ["there"]


def test_a_running_ship_is_shown_even_without_its_worktree(tmp_path):
    import os
    from types import SimpleNamespace

    from steuermaschine_heinzel.native.go_lib import probes

    runs = [{"pipeline": "head.admit", "key": "k", "arg": str(tmp_path / "gone"), "status": "running", "pid": os.getpid()}]
    assert probes.probe_pipelines(SimpleNamespace(runs=runs, sh=lambda *_args, **_kwargs: "a\n"))[0]["alive"] is True


def test_a_run_at_any_step_of_todays_pipeline_is_seen():
    """The probe's list lacked two steps: a run in its suite or at the protected review was taken for one of the deleted admission."""
    from types import SimpleNamespace

    from steuermaschine_heinzel.native.go_lib import probes
    from steuermaschine_heinzel.pipelines.head_admit import pipeline

    names = [step.name for step in pipeline().steps]
    assert tuple(names) == probes.ADMIT_STEPS
    runs = [{"pipeline": "head.admit", "key": name, "status": "waiting", "running": name, "steps": {name: {"status": "waiting"}}} for name in names]
    assert [row["key"] for row in probes.probe_pipelines(SimpleNamespace(runs=runs, sh=None))] == names
