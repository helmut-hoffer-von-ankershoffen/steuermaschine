"""The pin of Core's focused-job workflow: lanes complete, the refresh tool finds drift and rewrites exactly the pin."""

import base64
import hashlib
import importlib.util
import re
from pathlib import Path

import pytest

from steuermaschine_heinzel.native.dispatch_lib import focused, rules

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("focused_pin", ROOT / "bin" / "focused_pin.py")
pin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pin)


def test_every_core_e2e_lane_is_a_suite():
    assert rules.LANES == ("cli", "supervised", "web-1", "web-2", "web-3", "web-4")
    for lane in rules.LANES:
        assert rules.selection(lane) == ("e2e", lane, "")


def test_pin_constants_are_found_where_the_tool_rewrites_them():
    blob, digest = pin.pinned(Path(focused.__file__).read_text())
    assert (blob, digest) == (focused.EXACT_WORKFLOW_BLOB, focused.EXACT_RUNNER_SHA256)


def test_stale_pin_message_names_the_refresh_command(monkeypatch, capsys):
    monkeypatch.setattr(pin, "core_main", lambda: ("a" * 40, "b" * 64))
    assert pin.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert "STALE" in out and "bin/focused_pin.py --write" in out


def test_equal_and_unreadable_pins_pass_the_check(monkeypatch, capsys):
    monkeypatch.setattr(pin, "core_main", lambda: (focused.EXACT_WORKFLOW_BLOB, focused.EXACT_RUNNER_SHA256))
    assert pin.main(["--check"]) == 0
    monkeypatch.setattr(pin, "core_main", lambda: None)
    assert pin.main(["--check"]) == 0 and pin.main(["--write"]) == 1


def test_write_sets_only_the_two_constants(monkeypatch, tmp_path):
    target = tmp_path / "focused.py"
    target.write_text(Path(focused.__file__).read_text())
    monkeypatch.setattr(pin, "TARGET", target)
    monkeypatch.setattr(pin, "core_main", lambda: ("c" * 40, "d" * 64))
    assert pin.main(["--write"]) == 0
    new = target.read_text()
    assert f'EXACT_WORKFLOW_BLOB = "{"c" * 40}"' in new and f'EXACT_RUNNER_SHA256 = "{"d" * 64}"' in new
    assert len(new.splitlines()) == len(Path(focused.__file__).read_text().splitlines())


def test_refusal_names_the_refresh_command():
    source = Path(focused.__file__).read_text()
    assert len(re.findall(r"bin/focused_pin\.py --write", source)) == 2


def test_core_main_reads_blob_and_digest(monkeypatch):
    raw = b"print(1)\n"
    answers = {"commits/main": {"sha": "f" * 40}}
    monkeypatch.setattr(pin, "gh", lambda path: answers.get(path) or (
        {"sha": "e" * 40} if pin.WORKFLOW in path else {"content": base64.b64encode(raw).decode()}))
    assert pin.core_main() == ("e" * 40, hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(pin, "gh", lambda path: None)
    assert pin.core_main() is None
    with pytest.raises(SystemExit):
        pin.pinned("nothing")


def test_missing_gh_preserves_the_pin(monkeypatch, tmp_path):
    target = tmp_path / "focused.py"
    target.write_text(Path(focused.__file__).read_text())
    original = target.read_bytes()
    monkeypatch.setattr(pin, "TARGET", target)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert pin.main(["--check"]) == 0
    assert pin.main(["--write"]) == 1
    assert target.read_bytes() == original


@pytest.mark.parametrize("blob", [None, "bad", "a" * 41])
def test_write_refuses_malformed_workflow_identity(monkeypatch, tmp_path, blob):
    target = tmp_path / "focused.py"
    target.write_text(Path(focused.__file__).read_text())
    original = target.read_bytes()
    monkeypatch.setattr(pin, "TARGET", target)
    replies = {"commits/main": {"sha": "a" * 40}, f"contents/{pin.WORKFLOW}?ref={'a' * 40}": {"sha": blob},
               f"contents/{pin.RUNNER}?ref={'a' * 40}": {"content": "YQ=="}}
    monkeypatch.setattr(pin, "gh", replies.get)
    assert pin.main(["--write"]) == 1
    assert target.read_bytes() == original
