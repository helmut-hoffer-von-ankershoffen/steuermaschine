"""The flow record: a step is one line, a crash costs at most one, and no step fails because it is noted."""

import json
import os

import pytest
from coord_kit import app_runtime

from steuermaschine.testing import invoke
from steuermaschine_heinzel.native.flow_lib import catch_up, places, queue_steps, record, seen

T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(record.statedir, "root", lambda: tmp_path)
    return tmp_path


def test_a_line_has_only_what_is_known_and_goes_to_the_file_of_its_month(home):
    assert record.write("review", T0, repo="core", pr=7, bead="heinzel-management-abc12", branch="", title=None, sha="none")
    assert record.write("checks", T0 + 40 * 86400, repo="core", pr=7, bead="none")
    assert sorted(p.name for p in (home / "flow").iterdir()) == ["2027-01.jsonl", "2027-02.jsonl"]
    assert record.lines() == [{"at": T0, "step": "review", "repo": "core", "pr": 7, "bead": "abc12", "sha": "none"},
                              {"at": T0 + 40 * 86400, "step": "checks", "repo": "core", "pr": 7}]
    assert [row["step"] for row in record.lines(T0 + 1)] == ["checks"]
    assert (home / "flow" / "2027-01.jsonl").stat().st_mode & 0o777 == 0o600


def test_a_crash_in_the_middle_of_a_line_costs_that_line_only(home):
    record.write("checks", T0, repo="core", pr=1)
    with record.file_of(T0).open("a") as file:
        file.write('{"at":1800000001,"step":"que')
    record.write("main", T0 + 2, repo="core", pr=1)
    assert [row["step"] for row in record.lines()] == ["checks", "main"]
    record.file_of(T0).write_text('[1]\n{"at":"x","step":"main"}\n{"at":1,"step":"no such"}\n')
    assert record.lines() == []


def test_the_oldest_months_go_when_the_record_is_too_large(home):
    for month in range(4):
        record.write("checks", T0 + month * 31 * 86400, repo="core", pr=1)
    size = record.file_of(T0).stat().st_size
    record.trim(4 * size + 9)
    assert len(record.lines()) == 4
    record.trim(3 * size + 9)
    assert len(record.lines()) == 3 and not record.file_of(T0).exists()
    record.trim(1)
    assert len(record.lines()) == 2


def test_a_step_that_cannot_be_noted_goes_on_and_says_so_in_one_line(home, capsys):
    (home / "flow").write_text("a file where the folder should be")
    assert record.write("checks", T0, repo="core", pr=1) is False
    assert record.write("nonsense", T0) is False
    said = capsys.readouterr().err.splitlines()
    assert len(said) == 2 and all(line.startswith("sm: the flow record misses the step") for line in said)


def test_the_queue_notes_a_move_and_nothing_else():
    entry = {"key": "sm #9", "repo": "Example/heinzel-tools", "pr": "9", "status": "queued", "guarded_head": "a" * 40, "bead": "abc12"}
    assert queue_steps.moved(None, entry)
    assert not queue_steps.moved(entry, {**entry, "detail": "checks pending"})
    green = {**entry, "green_waiting_since": T0 + 60}
    assert queue_steps.moved(entry, green) and not queue_steps.moved(green, {**green, "ready_since": T0 + 70})
    assert queue_steps.moved(green, red := {**entry, "status": "needs work"})
    assert queue_steps.moved(red, {**red, "status": "merged", "merge_sha": "b" * 40})
    assert not queue_steps.moved(None, {**entry, "pr": "no number"})
    assert sorted(row["step"] for row in record.lines()) == ["checks", "checks", "main", "queue"]
    assert next(row for row in record.lines() if row["step"] == "queue")["at"] == T0 + 60
    assert {row["repo"] for row in record.lines()} == {"tools"} and next(row for row in record.lines() if row["step"] == "main")["sha"] == "b" * 40


# -- who works where

def worktree(home, name="tree", branch="fix/clock"):
    git = home / "repo" / ".git" / "worktrees" / name
    git.mkdir(parents=True)
    (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    (home / name / "src").mkdir(parents=True)
    (home / name / ".git").write_text(f"gitdir: {git}\n")
    return home / name


def hook(command="ls", cwd="/", **more):
    return {"session_id": "made-up", "cwd": str(cwd), "tool_input": {"command": command}, **more}


def test_an_agent_is_seen_once_a_minute_with_its_folder_and_branch_and_never_its_command(home):
    tree = worktree(home)
    assert seen.note(hook(f"cd {tree}/src && echo made-up-secret", agent_id="a1", agent_type="builder"), T0)
    assert not seen.note(hook("ls", tree, agent_id="a1"), T0 + 59)
    assert seen.note(hook("ls", tree, agent_id="a1"), T0 + 61)
    assert [(row["folder"], row["branch"], row["since"], row["seen"]) for row in seen.agents(T0 + 61)] == [(str(tree), "fix/clock", T0, T0 + 61)]
    [line] = record.lines()
    assert (line["step"], line["branch"], line["role"]) == ("agent", "fix/clock", "builder")
    assert "made-up-secret" not in "".join(p.read_text() for p in (home / "flow").rglob("*") if p.is_file())


def test_a_new_folder_and_a_break_are_a_new_piece_of_work(home):
    one, two = worktree(home), worktree(home, "other", "feat/map")
    seen.note(hook("ls", one), T0)
    seen.note(hook(f'git -C "{two}" status', one), T0 + 120)
    seen.note(hook("ls", two), T0 + 180)
    seen.note(hook("ls", two), T0 + 180 + seen.BREAK + 1)
    assert [(row["branch"], row.get("before")) for row in record.lines()] == [("fix/clock", None), ("feat/map", T0), ("feat/map", T0 + 180)]
    seen.note(hook("ls", one, agent_id="b"), T0 + 5)
    assert len(seen.agents(T0 + 1200)) == 2 and len(seen.agents(T0 + 1200, 600)) == 1


def test_only_a_worktree_on_this_disk_is_named(home, tmp_path):
    tree = worktree(home)
    plain = tmp_path / "a-private-name"
    plain.mkdir()
    for number, (command, cwd) in enumerate((("ls", plain), ("echo 'cd made-up-secret'", plain), ("echo cd /made-up-secret/x", tree), (f"cd {plain} && ls", tree),
                                             ("cd made-up-secret && ls", tree))):
        assert seen.note(hook(command, cwd, agent_id=str(number)), T0 + number)
    assert [row["folder"] for row in record.lines()] == ["outside a worktree"] * 4 + [str(tree)]
    kept = "".join(p.read_text() for p in (home / "flow").rglob("*") if p.is_file())
    assert "made-up-secret" not in kept and "a-private-name" not in kept


def test_a_helper_is_where_it_works_and_not_where_its_session_began(home, tmp_path):
    """Each command of a helper starts in the folder of its session again: that folder says nothing about the helper."""
    start, tree, other = worktree(home, "start", "feat/session"), worktree(home), worktree(home, "other", "feat/map")
    trunk = worktree(home, "trunk", "main")

    def place(command, at, **more):
        assert seen.note(hook(command, start, **{"agent_id": "a1", **more}), T0 + at)
        row = seen.agents(T0 + at)[0]
        return row["branch"], row["since"] - T0

    assert place(f"python3 {trunk}/run.py '{tree}/src/clock.py'", 0) == ("fix/clock", 0)  # no `cd`: the first path on a branch
    assert place("ls", 61) == ("fix/clock", 0)
    assert place(f"cd {trunk} && ls", 122) == ("fix/clock", 0)  # a look at main or a scratch folder is part of the same work
    assert place(f"cd {tmp_path} && ls", 183) == ("fix/clock", 0)
    assert place(f"cat {other}/src/map.py", 244) == ("fix/clock", 0)  # it reads what another one builds
    assert place(f"cd {other} && ls", 305) == ("feat/map", 305)
    assert place("ls", 305 + seen.HOLDS + 1)[0] == "feat/session"  # too long ago: nothing better is known
    assert len({row["branch"] for row in record.lines()}) == 3
    assert place("ls", 9000, agent_id="") == ("feat/session", 9000)  # a session is where it is
    assert place(f"cat {tree}/src/clock.py", 9061, agent_id="") == ("feat/session", 9000)


def moves(*rows):
    return "".join(f"{'a' * 40} {'b' * 40} Mira <mira@example.org> 1700000000 +0100\t{row}\n" for row in rows)


@pytest.mark.parametrize(("rows", "said"), [
    ((), ""),
    (("checkout: moving from main to fix/clock", "commit: fix(ui): the clock is right", "commit: test: a slow one"), "fix(ui): the clock is right"),
    (("checkout: moving from main to fix/clock", "commit: docs: how it works", "commit (amend): docs: how the clock works"), "docs: how the clock works"),
    (("commit: fix: the clock", "commit: feat: a second hand", "commit: test: both"), "fix: the clock"),  # the branch is named for a fix
    (("commit: feat: a second hand", "commit: test: it moves"), "feat: a second hand"),
    (("commit: feat: another piece", "checkout: moving from feat/other to fix/clock"), ""),  # that was on the other branch
    (("commit: fix: the clock", "checkout: moving from fix/clock to main", "commit: feat: no", "checkout: moving from main to fix/clock"), "fix: the clock"),
    (("commit: fix: the clock", "rebase (start): checkout origin/main", "rebase (finish): returning to refs/heads/fix/clock"), "fix: the clock"),
])
def test_what_a_worktree_does_is_said_by_its_newest_commit(home, rows, said):
    tree = worktree(home)
    log = home / "repo" / ".git" / "worktrees" / "tree" / "logs"
    log.mkdir()
    (log / "HEAD").write_text(moves(*rows))
    (home / "repo" / ".git" / "config").write_text('[remote "origin"]\n\turl = https://github.com/example-org/heinzel-atlas.git\n')
    row = {"folder": str(tree), "branch": "fix/clock"}
    assert places.work(row) == {**row, "repo": "atlas", "subject": said}


def test_what_is_no_worktree_on_a_branch_is_left_as_it_is(home):
    for row in ({"folder": seen.OUTSIDE, "branch": "fix/clock"}, {"folder": str(home), "branch": "main"}, {"folder": str(home), "branch": ""}):
        assert places.work(row) == row
    assert places.work({"folder": str(home / "gone"), "branch": "fix/x"}) == {"folder": str(home / "gone"), "branch": "fix/x", "repo": "", "subject": ""}


def test_agents_that_go_to_and_fro_do_not_fill_the_record(home):
    one, two = worktree(home), worktree(home, "other", "feat/map")
    file = record.file_of(T0)
    file.parent.mkdir(parents=True)
    file.write_text("\n" * record.AGENT_BYTES)
    for minute in range(4):
        assert seen.note(hook("ls", (one, two)[minute % 2]), T0 + 61 * minute)
    assert record.lines() == [] and [row["branch"] for row in seen.agents(T0 + 300)] == ["feat/map"]  # who works where stays known
    assert record.write("checks", T0, repo="core", pr=1) and len(record.lines()) == 1  # a step always has room
    assert 2 * record.AGENT_BYTES < record.MOST_BYTES


def test_an_unknown_hook_or_folder_never_stops_the_guard(home, tmp_path):
    assert not seen.note({}, T0) and not seen.note([], T0) and not seen.note({"session_id": "x", "tool_input": 3}, T0)
    assert seen.note(hook("cd $SOMEWHERE && ls", "/nowhere/at/all"), T0)
    assert record.lines()[0]["folder"] == "outside a worktree" and "branch" not in record.lines()[0]
    (home / "flow" / "agents" / "torn.json").write_text("{")
    assert len(seen.agents(T0)) == 1
    os.utime(home / "flow" / "agents" / "torn.json", (T0 - 9 * 86400,) * 2)
    seen.tidy(T0)
    assert [p.name for p in (home / "flow" / "agents").iterdir()] != ["torn.json"] and len(list((home / "flow" / "agents").iterdir())) == 1


def test_the_guard_answers_the_same_with_and_without_the_note(tmp_path, home):
    rt = app_runtime(tmp_path)
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps(hook("git status")))
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(hook("git push --no-verify", agent_id="b")))
    assert invoke(rt, ["guard", "git", "--input", str(ok)]).exit_code == 0
    assert invoke(rt, ["guard", "git", "--input", str(bad)]).exit_code == 2
    assert len(seen.agents(rt.providers.clock.now())) == 2
    for path in (home / "flow" / "agents").iterdir():
        path.unlink()
    (home / "flow" / "agents").rmdir()
    (home / "flow" / "agents").write_text("in the way")
    assert invoke(rt, ["guard", "git", "--input", str(ok)]).exit_code == 0
    assert invoke(rt, ["guard", "git", "--input", str(bad)]).exit_code == 2


# -- lines that are there already

def test_what_the_record_has_is_not_added_twice():
    have = [record.line_of("checks", T0, {"repo": "core", "pr": 1}), record.line_of("main", T0 + 900, {"repo": "core", "pr": 1, "sha": "a" * 40})]
    found = [record.line_of("checks", T0 + 60, {"repo": "core", "pr": 1}), record.line_of("checks", T0 + 2000, {"repo": "core", "pr": 1}),
             record.line_of("main", T0 + 890, {"repo": "core", "pr": 1, "sha": "a" * 40, "title": "fix: a clock"}),
             record.line_of("cut", T0, {"repo": "core", "version": "1.0.0rc1"}), record.line_of("cut", T0 + 9000, {"repo": "core", "version": "1.0.0rc1"})]
    new = catch_up.missing(found, have)
    assert [(row["step"], row["at"]) for row in new] == [("cut", T0), ("main", T0 + 890), ("checks", T0 + 2000)]  # git names what the queue merged
    assert catch_up.missing(found, [*have, *new]) == []
