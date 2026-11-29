"""yq82: the moved tests' loader fails for a name the move tables do not know, so a rename can never turn tests into skips."""

import pytest
from steuermaschine_heinzel.native.queue_lib import edge

from moved_support import NOT_MOVED, load


def test_an_unknown_tool_name_fails_instead_of_skipping():
    with pytest.raises(pytest.fail.Exception, match="not in the move tables"):
        load("hz-renamed-away")


def test_a_tool_that_never_moved_or_moved_in_part_still_skips():
    with pytest.raises(pytest.skip.Exception, match="has not moved"):
        load(min(NOT_MOVED))
    partial = next(name for table in edge.MAPS.values() for name in table.EXTRACTS if not edge.whole(name))
    with pytest.raises(pytest.skip.Exception, match="has not moved"):
        load(partial)


def test_every_name_in_not_moved_is_really_unknown_to_the_move_tables():
    assert all(edge.module_of(name) is None for name in NOT_MOVED)  # one that moved since must leave the list
