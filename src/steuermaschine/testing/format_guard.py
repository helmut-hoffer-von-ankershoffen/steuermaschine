"""A pytest plugin (loaded by the repository's conftest.py): every test starts with the text output format.

The format is process state (`steuermaschine.app.OUT`). A test that leaves it on json turns the text assertions of
whichever test runs next in the same process red; sharded and xdist runs order tests differently from a serial run.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from ..app import OUT


@pytest.fixture(autouse=True)
def _text_format() -> Iterator[None]:
    before = OUT["format"]
    OUT["format"] = "text"
    yield
    OUT["format"] = before
