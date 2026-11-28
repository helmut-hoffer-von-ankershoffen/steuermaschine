"""Timeout diagnostics from the default process provider."""

import locale
import subprocess

import pytest

from steuermaschine.defaults import Subprocess
from steuermaschine.protocols import Result


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected_stdout", "expected_stderr"),
    [
        (b"partial \xe2\x98\x83\n", b"warning \xe2\x98", "partial ☃\n", "warning �\n"),
        ("partial\n", "warning\n", "partial\n", "warning\n"),
        (None, None, "", ""),
    ],
)
def test_text_timeout_preserves_partial_output(monkeypatch, stdout, stderr, expected_stdout, expected_stderr):
    def timed_out(argv, **kwargs):
        assert kwargs["text"] is True
        assert kwargs["timeout"] == 2
        raise subprocess.TimeoutExpired(argv, 2, output=stdout, stderr=stderr)

    monkeypatch.setattr(locale, "getpreferredencoding", lambda _do_setlocale: "utf-8")
    monkeypatch.setattr(subprocess, "run", timed_out)

    assert Subprocess().run(["fixture"], timeout=2) == Result(
        124, expected_stdout, f"{expected_stderr}timed out after 2s: fixture"
    )


def test_bytes_timeout_discards_partial_output(monkeypatch, tmp_path):
    def timed_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 2, output=b"partial", stderr=b"warning")

    monkeypatch.setattr(subprocess, "run", timed_out)

    assert Subprocess().run_bytes(["fixture"], str(tmp_path), 2, {}) == (124, b"")
