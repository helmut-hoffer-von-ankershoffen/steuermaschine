"""The plugin tests never fall back to this machine's management checkout for queue_records_dir (bead x9i4)."""

from pathlib import Path

import conftest
from steuermaschine_heinzel.native.queue_lib import edge


def test_the_records_fallback_is_a_sandbox_not_the_real_checkout(monkeypatch):
    monkeypatch.setattr(edge, "_records", [])
    found = conftest._records_for_tests()
    assert found == conftest._SANDBOX_RECORDS and found.is_dir()
    assert found != Path("~/Code/heinzel-management").expanduser() and not str(found).startswith(str(Path.home() / "Code"))
