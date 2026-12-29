"""Which of the selected tests run here, and in which commands (check_lib/closest.py): time by Core's own cost tables, never a number of files."""
import pytest

from steuermaschine_heinzel.native.check_lib import closest
from steuermaschine_heinzel.native.check_lib.budget import Budget, OverBudget


def tables(root, unit="", integration=""):
    for level, text in (("unit", unit), ("integration", integration)):
        (root / "tests" / level).mkdir(parents=True, exist_ok=True)
        (root / "tests" / level / "lane_costs.toml").write_text(text)
    return root


def test_the_costs_are_cores_tables_of_this_platform(tmp_path):
    tables(tmp_path, '[linux]\n"unit/a_test.py" = 2\n"unit/b_test.py" = 8.0\n"unit/c_test.py" = 3\n',
           '[linux]\n"integration/i_test.py" = 20\n[macos]\n"integration/i_test.py" = 30\n')
    mac, linux = closest.read(tmp_path, "darwin"), closest.read(tmp_path, "linux")
    assert (mac.of("tests/integration/i_test.py"), linux.of("tests/integration/i_test.py")) == (30, 20)
    assert mac.of("tests/unit/b_test.py") == 8 and mac.of("tests/unit/new_test.py") == 3  # the median, as in Core's lanes
    assert mac.of("tests/integration/new_test.py") == 60 and mac.minutes(["tests/unit/b_test.py"] * 30) == 1


def test_new_files_without_a_number_count_by_their_tests_and_fill_no_command_over_its_limit(tmp_path):
    """40 new files with about 18 tests each counted as 40 small files: one command of 5 s, cut off after 150 s."""
    tables(tmp_path, '[linux]\n"unit/a_test.py" = 0.5\n"unit/b_test.py" = 0.5\n"unit/c_test.py" = 9\n"unit/gone_test.py" = 400\n')
    for name, tests in (("a", 5), ("b", 5), ("c", 30), *((f"new{n}", 18) for n in range(40)), ("small", 1)):
        (tmp_path / f"tests/unit/{name}_test.py").write_text("".join(f"def test_{n}():\n    ...\n\n" for n in range(tests - 1)) + "class TestX:\n    async def test_last(self): ...\n")
    costs, new = closest.read(tmp_path, "darwin"), [f"tests/unit/new{n}_test.py" for n in range(40)]
    assert costs.of(new[0]) == pytest.approx(2 * 18 * 10 / 40) and costs.of("tests/unit/small_test.py") == costs.unit  # a file that is not here has no tests to count
    found = closest.batches(new, costs)
    assert [len(batch) for batch in found] == [13, 13, 13, 1] and all(sum(map(costs.of, batch)) <= closest.BATCH_SECONDS * closest.WORKERS for batch in found)


@pytest.mark.parametrize("text", [None, "no table [", "linux = 3\n", '[linux]\n"unit/a_test.py" = "much"\n'])
def test_without_readable_numbers_forty_unit_files_fill_a_command(tmp_path, text):
    if text is not None:
        tables(tmp_path, text)
    costs = closest.read(tmp_path)
    assert costs.of("tests/unit/a_test.py") == 3 and [len(b) for b in closest.batches([f"tests/unit/{n}_test.py" for n in range(90)], costs)] == [40, 40, 10]


def test_the_closest_run_until_the_time_is_full_and_a_long_one_does_not_shut_out_the_short_ones():
    costs = closest.Costs({"a": 600, "long": 700, "b": 500, "c": 100, "d": 1})
    assert closest.fitting(["a", "long", "b", "c", "d"], costs) == (["a", "b", "c"], ["long", "d"])
    assert closest.fitting(["a", "long", "b", "c", "d"], costs, always={"d"}) == (["a", "b", "d"], ["long", "c"])
    assert closest.fitting(["a", "long"], costs, always={"a", "long"}) == (["a", "long"], [])  # named by a person: they run


def test_a_command_ends_well_before_its_limit_and_integration_tests_come_last():
    costs = closest.Costs({"tests/unit/a": 70, "tests/unit/b": 70, "tests/unit/c": 40, "tests/integration/d": 110, "tests/integration/e": 900})
    files = ["tests/integration/d", "tests/unit/a", "tests/unit/b", "tests/integration/e", "tests/unit/c"]
    assert closest.batches(files, costs) == [["tests/unit/a"], ["tests/unit/b", "tests/unit/c"], ["tests/integration/d"], ["tests/integration/e"]]
    assert closest.batches([], costs) == []


def test_one_line_says_what_is_left_and_how_long_it_would_take():
    costs = closest.Costs({"a": 480, "b": 480, "c": 480, "d": 480})
    assert closest.left_out(["x", "a", "b", "c", "d"], ["a", "b", "c", "d"], costs) == "4 of 5 selected test files, the least related, about 8 min (a, b, c and 1 more)"
    assert closest.left_out(["x", "a"], ["a"], costs).endswith("about 2 min (a)")


def test_the_chosen_tests_bring_their_own_time_and_a_check_still_ends():
    now = [0.0]
    budget = Budget(clock=lambda: now[0])
    now[0] = 100
    budget.allow(300)
    now[0] = 419
    budget.ensure()
    now[0] = 420
    with pytest.raises(OverBudget, match="the local budget of 420 s is spent"):
        budget.ensure()
