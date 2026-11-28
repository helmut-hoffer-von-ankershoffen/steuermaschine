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


def test_callers_of_an_old_tool_are_found_in_a_fake_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    (repo / "bin" / "run.sh").write_text("#!/bin/sh\nhz-ci-one rerun 12\n")
    (repo / "README.md").write_text("nothing here\n")
    (repo / ".git").mkdir()
    (repo / ".git" / "log").write_text("hz-ci-one\n")  # never read: .git is skipped
    rows = toolmap.resolve([ToolMapRow(tool="hz-ci-one", path="ci one"), ToolMapRow(tool="hz-why", path="why")], set())
    found = toolmap.with_callers(rows, [repo])
    assert found[0].callers == [f"{repo}/bin/run.sh:2"]
    assert found[1].callers == []
    lines = ToolGaps(missing=found, counts=toolmap.counts(found)).render()
    assert lines[0] == f"MISSING hz-ci-one: becomes `sm ci one`   callers: {repo}/bin/run.sh:2"
    assert lines[1] == "MISSING hz-why: becomes `sm why`   callers: none"


def test_a_tool_name_inside_a_longer_name_is_not_a_caller(tmp_path):
    (tmp_path / "x.py").write_text("hz-ci-one-more\nmy-hz-ci-one\n")
    rows = toolmap.with_callers(toolmap.resolve([ToolMapRow(tool="hz-ci-one", path="ci one")], set()), [tmp_path])
    assert rows[0].callers == []


def test_the_caller_search_reads_at_most_the_cap(tmp_path):
    for i in range(5):
        (tmp_path / f"f{i}.sh").write_text("hz-x\n")
    rows = toolmap.with_callers(toolmap.resolve([ToolMapRow(tool="hz-x", path="x")], set()), [tmp_path], max_files=2)
    assert len(rows[0].callers or []) == 2


def test_without_a_search_no_callers_are_printed():
    rows = toolmap.resolve([ToolMapRow(tool="hz-x", path="x")], set())
    assert rows[0].callers is None
    assert "callers" not in ToolGaps(missing=rows, counts=toolmap.counts(rows)).render()[0]
