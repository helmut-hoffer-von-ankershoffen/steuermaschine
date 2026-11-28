"""lb2i: `sm work adr reserve TITLE` hands out the next free Core ADR number under the store lock, once per head."""

import json
import threading
from pathlib import Path

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import adr
from steuermaschine_heinzel.plugin import plugin

TREE = "docs/adr/0001-first.md\ndocs/adr/0148-reminders.md\ndocs/adr/0149-merge-tier.md\ndocs/adr/README.md\n"


def runtime(tmp_path, tree=TREE, branch="feat/x"):
    c = FakeCommands()
    c.on(["git", "-C", "/core", "ls-tree"], Result(0, tree))
    c.on(["git", "rev-parse", "--abbrev-ref", "HEAD"], Result(0, branch + "\n"))
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"core_repo_dir": "/core"}}, Path("."))
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                   _providers=fake_providers(commands=c))


def doc(rt, *args):
    out = invoke(rt, ["--format", "json", "work", "adr", *args])
    assert out.exit_code == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_the_next_number_is_above_core_main_and_the_registry_and_a_head_gets_the_same_one_again(tmp_path):
    rt = runtime(tmp_path)
    first = doc(rt, "reserve", "Scheduler", "--head", "feat/a")
    assert first["number"] == 150 and first["new"]
    assert doc(rt, "reserve", "Scheduler", "--head", "feat/a")["number"] == 150  # idempotent per head and title
    assert doc(rt, "reserve", "Other", "--head", "feat/b")["number"] == 151
    assert doc(rt, "reserve", "Third")["head"] == "feat/x"  # the current branch by default
    listed = doc(rt, "list")
    assert [(r["number"], r["head"]) for r in listed["reservations"]] == [(150, "feat/a"), (151, "feat/b"), (152, "feat/x")]


def test_a_number_already_on_main_is_never_issued(tmp_path):
    rt = runtime(tmp_path)
    doc(rt, "reserve", "A", "--head", "feat/a")
    rt.providers.commands.on(["git", "-C", "/core", "ls-tree"], Result(0, TREE + "docs/adr/0150-a.md\ndocs/adr/0153-b.md\n"))
    assert doc(rt, "reserve", "B", "--head", "feat/b")["number"] == 154


def test_check_refuses_a_number_reserved_for_another_head(tmp_path):
    rt = runtime(tmp_path)
    doc(rt, "reserve", "A", "--head", "feat/a")
    assert invoke(rt, ["work", "adr", "check", "150", "--head", "feat/a"]).exit_code == 0
    other = invoke(rt, ["work", "adr", "check", "150", "--head", "feat/b"])
    assert other.exit_code == 1 and "reserved for feat/a" in other.stdout + other.stderr
    assert invoke(rt, ["work", "adr", "check", "160", "--head", "feat/b"]).exit_code == 0


def test_an_unreadable_core_clone_refuses_and_reserves_nothing(tmp_path):
    rt = runtime(tmp_path)
    rt.providers.commands.on(["git", "-C", "/core", "ls-tree"], Result(128, "", "fatal: not a git repository"))
    assert invoke(rt, ["work", "adr", "reserve", "A", "--head", "feat/a"]).exit_code == 1
    assert doc(rt, "list")["reservations"] == []


def test_concurrent_reserves_get_distinct_numbers(tmp_path):
    from steuermaschine.defaults import FileStore

    store = FileStore(tmp_path / "store")
    got = []

    def one(i):
        got.append(adr.reserve(store, lambda: {1, 149}, f"feat/{i}", f"T{i}", 0.0).number)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(got) == list(range(150, 158))



INTERIM = """# ADR number reservations

| ADR | Title | Branch / head | Status |
|---|---|---|---|
| 0148 | Reminders | feat/reminders | open |
| 0150 | E2E retry | fix/e2e | open |
| 0151 | Generated files | chore/gen | reserved |
| 0152 | next free | | |
"""


def test_the_interim_registry_seeds_the_store_and_numbers_on_main_are_drift(tmp_path):
    rt = runtime(tmp_path)
    (tmp_path / "adr-numbers.md").write_text(INTERIM)
    dry = doc(rt, "import", str(tmp_path / "adr-numbers.md"))
    assert [r["number"] for r in dry["imported"]] == [150, 151] and dry["drift"] == [148] and not dry["applied"]
    assert doc(rt, "list")["reservations"] == []  # a dry run writes nothing
    done = doc(rt, "import", str(tmp_path / "adr-numbers.md"), "--apply")
    assert done["applied"] and [(r["number"], r["head"]) for r in doc(rt, "list")["reservations"]] == [(150, "fix/e2e"), (151, "chore/gen")]
    again = doc(rt, "import", str(tmp_path / "adr-numbers.md"), "--apply")
    assert again["imported"] == [] and len(doc(rt, "list")["reservations"]) == 2  # idempotent
    assert doc(rt, "reserve", "Next", "--head", "feat/n")["number"] == 152


def test_the_management_view_is_generated_from_the_store(tmp_path):
    rt = runtime(tmp_path)
    doc(rt, "reserve", "Scheduler", "--head", "feat/a")
    out = invoke(rt, ["work", "adr", "list", "--markdown"])
    assert out.exit_code == 0
    lines = out.stdout.splitlines()
    assert lines[0].startswith("# ADR number reservations") and "sm work adr list --markdown" in out.stdout
    assert "| 0150 | Scheduler | feat/a | reserved |" in lines and lines[-1] == "| 0151 | next free | | |"


def test_the_views_render_every_shape():
    one = adr.Reservation(number=150, head="feat/x", title="A | b", new=True)
    assert one.render() == ["ADR 0150 reserved for feat/x: A | b"]
    assert adr.Reservation(number=150, head="feat/x", title="t").render() == ["ADR 0150 already reserved for feat/x: t"]
    view = adr.Reservations(reservations=[one], next_free=151, markdown=True).render()
    assert view[:len(adr.VIEW_HEAD)] == adr.VIEW_HEAD and view[-1] == "| 0151 | next free | | |" and "A / b" in view[-2]
    assert adr.Reservations().render() == ["no ADR number is reserved"]
    imported = adr.AdrImport(imported=[one], drift=[149]).render()
    assert imported[0] == "would import 0150 feat/x: A | b" and imported[1].startswith("drift: 0149 is already on Core's main")


def test_a_reservation_waits_for_the_lock_and_gives_up_after_its_wait():
    import contextlib

    import pytest

    from steuermaschine.protocols import Busy

    class Held:
        def __init__(self, busy_for):
            self.busy_for, self.saved = busy_for, None

        @contextlib.contextmanager
        def lock(self, _name):
            if self.busy_for > 0:
                self.busy_for -= 1
                raise Busy("held")
            yield

        def load(self, *_):
            return self.saved

        def save(self, _kind, _key, value):
            self.saved = value

    slept: list[float] = []
    got = adr.reserve(Held(2), lambda: {149}, "feat/x", "t", 1.0, sleep=slept.append)
    assert got.number == 150 and got.new and len(slept) == 2
    with pytest.raises(Busy):
        adr.reserve(Held(10_000), lambda: set(), "feat/x", "t", 1.0, sleep=lambda _s: None)
