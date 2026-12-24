"""The state files of the scripted era that `go` adopts read-only (go_lib/legacy.py): absent, readable, malformed."""

import os

from steuermaschine_heinzel.native.go_lib import legacy


def test_release_holds_and_the_freeze(tmp_path):
    assert legacy.release_holds(tmp_path) == [] and not legacy.incident_frozen(tmp_path) and not legacy.merge_frozen(tmp_path)
    holds = tmp_path / "release-holds"
    holds.mkdir()
    (holds / "0.9.40").write_text("")
    assert legacy.release_holds(tmp_path) == ["0.9.40"] and legacy.merge_frozen(tmp_path)
    (tmp_path / "merge-freeze").write_text("")
    assert legacy.incident_frozen(tmp_path)
    (tmp_path / "gate.hold").write_text("")
    assert sorted(legacy.hold_files(tmp_path)) == ["0.9.40", "gate.hold", "merge-freeze"]


def test_a_dangling_freeze_link_blocks_and_a_hold_path_that_is_a_file_holds_nothing_it_can_name(tmp_path):
    (tmp_path / "release-holds").write_text("not a directory")
    assert legacy.release_holds(tmp_path) == [] and legacy.merge_frozen(tmp_path)
    os.symlink(tmp_path / "gone", tmp_path / "merge-freeze")
    assert legacy.incident_frozen(tmp_path)
