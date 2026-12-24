"""`sm work ...`: the one namespace of the tracker. The old ones (`beads`, `work tasks`, `work focus`) are gone."""

from pathlib import Path

from coord_kit import app_runtime, ok
from test_native_coord_tasks import FULL, bd, world

from steuermaschine.app import command_tree
from steuermaschine.testing import invoke


def test_the_tracker_has_one_namespace(tmp_path):
    tree = command_tree(app_runtime(tmp_path, world()))
    assert set(tree.commands["work"].commands) == {
        "add", "list", "show", "note", "done", "done-batch", "claim", "pr", "brief", "refill", "sweep", "set", "triage", "confirm", "verify",
        "lint", "schema", "backfill", "stats", "sync", "stamp", "stamp-released", "agents"}
    assert set(tree.commands["work"].commands["agents"].commands) == {"add", "list", "report"}
    assert "beads" not in tree.commands and set(tree.commands["focus"].commands) == {"add", "list", "done"}


def test_an_old_name_is_no_command_and_writes_nothing(tmp_path):
    for old, says in ((["beads", "tasks", "add", "a title"], "'beads'. Did you mean: sm work\n"), (["work", "tasks", "add", "a title"], "'tasks'. Did you mean: sm work\n"),
                      (["work", "adr", "list"], "'adr'"), (["work", "focus", "list"], "'focus'. Did you mean: sm focus\n")):
        c = world()
        done = invoke(app_runtime(tmp_path, c), old)
        assert done.exit_code == 2 and f"No such command {says}" in done.stderr and not c.calls, (old, done.stderr)


def test_a_deadline_is_set_with_work_set(tmp_path):
    """What `work tasks due-set ID WHEN` did."""
    c = world([{"id": "heinzel-management-abc", "labels": ["ui"]}])
    c.on(["bd", "show"], ok([{"id": "heinzel-management-abc", "labels": ["ui"]}]))
    assert invoke(app_runtime(tmp_path, c), ["work", "set", "abc", "due=2026-11-13 09:00"]).exit_code == 0
    written = next(call for call in bd(c) if call[1] == "update")
    assert written[2] == "heinzel-management-abc" and written[written.index("--due") + 1].startswith("2026-11-13T")


def test_work_add_creates_the_bead(tmp_path):
    c = world()
    assert invoke(app_runtime(tmp_path, c), ["work", "add", "Logo is cut off on phones", *FULL, "--via", "work", "--source", "#1", "--tag", "a11y,perf"]).stdout.startswith("xy9\n")
    create = next(call for call in bd(c) if call[1] == "create")
    assert create[:4] == ["bd", "create", "--title", "Logo is cut off on phones"] and create[create.index("--labels") + 1].endswith(",a11y,perf")
    assert invoke(app_runtime(tmp_path, world()), ["work", "add", "Logo is cut off on phones", *FULL, "--via", "work", "--source", "#1", "--tag", "nonsense"]).exit_code == 2


def test_the_tracker_sets_beads_dir_so_work_runs_from_any_directory(tmp_path):
    from steuermaschine_heinzel.native.tasks_lib.beads import Tracker

    tracker = Tracker(app_runtime(tmp_path, world()))
    assert tracker.env["BEADS_DIR"] == str(Path(tracker.root) / ".beads")
