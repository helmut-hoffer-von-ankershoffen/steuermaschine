"""The plugin tests never fall back to this machine's management checkout for queue_records_dir (bead x9i4)."""

from pathlib import Path

from steuermaschine_heinzel.native.queue_lib import edge


def _plugin_conftest(request):
    """This directory's conftest as pytest loaded it: `import conftest` can name the repository root's one instead."""
    here = Path(__file__).with_name("conftest.py").resolve()
    return next(p for p in request.config.pluginmanager.get_plugins() if Path(getattr(p, "__file__", "") or "/").resolve() == here)


def test_the_records_fallback_is_a_sandbox_not_the_real_checkout(monkeypatch, request):
    conftest = _plugin_conftest(request)
    monkeypatch.setattr(edge, "_records", [])
    found = conftest._records_for_tests()
    assert found == conftest._SANDBOX_RECORDS and found.is_dir()
    assert found != Path("~/Code/heinzel-management").expanduser() and not str(found).startswith(str(Path.home() / "Code"))
