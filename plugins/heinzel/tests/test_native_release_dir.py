"""Where a release PR is prepared: the setting, the old variable, else a private folder of the state directory."""

import stat

import pytest

from steuermaschine_heinzel.native.release_lib import wire


@pytest.fixture(autouse=True)
def bare(monkeypatch, tmp_path):
    monkeypatch.setattr(wire, "_conf", {})
    monkeypatch.setattr(wire.statedir, "root", lambda: tmp_path / "state")
    monkeypatch.delenv("HZ_RELEASE_DIR", raising=False)


def test_the_default_is_a_private_folder_that_only_this_account_may_open(tmp_path):
    folder = tmp_path / "state" / "release-work"
    folder.mkdir(parents=True, mode=0o755)
    folder.chmod(0o755)  # made with the usual rights by something else: tightened
    assert wire.release_dir() == str(folder / "heinzel")
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700 and list(folder.iterdir()) == []  # the clone is a person's step


def test_the_setting_wins_over_the_old_variable_and_neither_makes_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HZ_RELEASE_DIR", str(tmp_path / "old"))
    assert wire.release_dir() == str(tmp_path / "old")
    wire.configure_release(release_dir=tmp_path / "set")
    assert wire.release_dir() == str(tmp_path / "set") and not (tmp_path / "state").exists()
