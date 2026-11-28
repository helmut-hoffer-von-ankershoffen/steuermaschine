"""zdb2: `sm tools gaps` shows, per partially ported group, how many of its commands exist ("2 of 3")."""

from steuermaschine import toolmap
from steuermaschine.models import ToolGaps, ToolMapRow


def test_a_partial_group_counts_n_of_m_and_stays_missing():
    rows = toolmap.resolve([ToolMapRow(tool="hz-ci-one", path="ci one", requires=["ci one rerun", "ci one watch", "ci one dispatch"]),
                            ToolMapRow(tool="hz-why", path="why"), ToolMapRow(tool="hz-gone", path="gone")],
                           {"ci one rerun", "ci one watch", "why"})
    group, single, gone = rows
    assert (group.status, group.ported, group.of) == ("missing", 2, 3)
    assert (single.status, single.ported, single.of) == ("native", 1, 1)
    assert (gone.status, gone.ported, gone.of) == ("missing", 0, 1)


def test_gaps_render_the_per_command_count():
    rows = toolmap.resolve([ToolMapRow(tool="hz-ci-one", path="ci one", requires=["ci one rerun", "ci one watch", "ci one dispatch"], owner="b")],
                           {"ci one rerun", "ci one watch"})
    lines = ToolGaps(missing=rows, counts=toolmap.counts(rows)).render()
    assert lines[0] == "MISSING hz-ci-one: becomes `sm ci one` (2 of 3 commands)   owner: b"


def test_a_missing_single_command_has_no_count():
    rows = toolmap.resolve([ToolMapRow(tool="hz-x", path="x")], set())
    assert ToolGaps(missing=rows, counts=toolmap.counts(rows)).render()[0] == "MISSING hz-x: becomes `sm x`"
