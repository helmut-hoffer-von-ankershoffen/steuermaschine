"""What `sm flow --backfill` and the queue's tick find: git says what merged and what a candidate holds, twice adds nothing.

Small real repositories in the test's folder; no network, their origin is only a name."""

import json
import os
import subprocess

import pytest
from coord_kit import app_runtime
from flow_kit import CORE, HOUR, NOW, ago, core, iso

from steuermaschine.defaults import Subprocess
from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native.flow_lib import catch_up, holds, places, record
from steuermaschine_heinzel.native.queue_lib import hzlib, queue_daemon


class Repo:
    def __init__(self, path, slug):
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", f"https://github.com/{slug}.git")

    def git(self, *args, at=NOW):
        who = {f"GIT_{role}_{name}": value for role in ("AUTHOR", "COMMITTER") for name, value in
               (("NAME", "made up"), ("EMAIL", "made-up@example.invalid"), ("DATE", f"@{int(at)} +0000"))}
        env = {**os.environ, **who, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(["git", "-C", str(self.path), *args], env=env, check=True, capture_output=True, text=True).stdout.strip()

    def merge(self, title, hours, file="src/a"):
        (self.path / file).parent.mkdir(parents=True, exist_ok=True)
        with (self.path / file).open("a") as out:
            out.write(title + "\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", title, at=ago(hours))
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        return self.git("rev-parse", "HEAD")

    def tag(self, name, hours):
        self.git("tag", "-a", name, "-m", name, at=ago(hours))


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    folder.mkdir()
    monkeypatch.setattr(record.statedir, "root", lambda: folder)
    return folder


def put(state, name, data):
    path = state / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


@pytest.fixture
def world(tmp_path, state):
    main = Repo(tmp_path / "core", CORE)
    main.merge("fix: before all this (#1)", 60)
    main.tag("v1.0.0rc1", 59)
    main.merge("fix: a clock (#2)", 30)
    main.merge("fix: combine of 2 queued changes: #3, #4 (#5)\n\nCombines #3 fix(web): a pane that\ncloses\nCombines #4 docs: a word\n\nMembers at their heads:\n- #3", 29)
    main.git("checkout", "-q", "-b", "release")  # a version's own commit is not on main
    main.git("commit", "-q", "--allow-empty", "-m", "chore(release): v1.0.0rc2", at=ago(28))
    main.tag("v1.0.0rc2", 28)
    main.git("checkout", "-q", "main")
    main.merge("chore(release): v1.0.0rc2 (#6)", 27)
    main.merge("feat: a map (#7)", 26)
    main.tag("v1.0.0rc3", 25)
    main.tag("tools-1", 25)
    more = Repo(tmp_path / "more", hzlib.PLUGINS)
    more.merge("fix: old (#10)", 90, "plugins/alpha/a")
    more.tag("alpha/v1.0.0", 89)
    more.merge("ci: a faster check (#11)", 20, "tools/x")
    more.merge("feat: alpha sings (#12)", 19, "plugins/alpha/a")
    more.merge("fix: beta (#13)", 18, "plugins/beta/b")
    more.tag("alpha/v1.1.0", 17)
    Repo(tmp_path / "elsewhere", "example/heinzel-unborn")

    put(state, "state/release.rc/requests.json", {"value": {"requests": [{"version": "1.0.0rc2", "at": iso(ago(28.5)), "state": "failed", "ended": ago(27.5)}]}})
    put(state, "status-metrics-samples.json", {"g1": {"v1.0.0rc3": {"start": iso(ago(25.2)), "published": iso(ago(24.5)), "accepted": iso(ago(24))}}})
    put(state, "status-releases.json", {CORE: {"rows": [{"tag_name": "v1.0.0rc3", "published_at": iso(ago(24.6))}]},
                                        hzlib.PLUGINS: {"rows": [{"tag_name": "alpha/v1.1.0", "published_at": iso(ago(16.9))}, {"tag_name": "beta/v9", "draft": True}]}})
    entry = {"key": "2", "repo": CORE, "pr": "2", "status": "queued", "added": ago(31.5), "bead": "heinzel-management-aaa11"}
    rows = [{"event": "queue", "at": ago(31.4), "data": entry}, {"event": "note"}, {"event": "queue", "at": ago(31), "data": {**entry, "detail": "x"}},
            {"event": "queue", "at": ago(30.5), "data": {**entry, "green_waiting_since": ago(30.6)}},
            {"event": "queue", "at": ago(29.9), "data": {**entry, "status": "merged", "merge_sha": "c" * 40}}]
    put(state, "journals/pr/2.jsonl", "".join(json.dumps(r) + "\n" for r in rows) + '{"torn')
    os.utime(state / "journals/pr/2.jsonl", (NOW, NOW))
    put(state, "queue.json", {"items": [{"repo": CORE, "pr": "7", "bead": "heinzel-management-bbb22"}]})
    put(state, "status-activity.json", {"at": NOW, "activity": {"prs": {
        "merged_list": [{"repo": CORE, "number": 2, "opened_at": iso(ago(32)), "title": "fix: a clock"}], "repos": [{"repo": CORE, "ready": 1}],
        "open_list": [{"repo": CORE, "number": 8, "opened_at": iso(ago(3)), "title": "fix: open"}]}}})
    put(state, f"pr-opened/{CORE.lower().replace('/', '--')}-2.json", {"branch": "fix/clock"})
    return main


def sources(tmp_path, state, days=14, commands=None):
    rt = app_runtime(tmp_path)
    return catch_up.Sources(state, commands or Subprocess(), rt.settings, NOW, days)


def steps(rows, **want):
    return [(row["step"], round((NOW - row["at"]) / HOUR, 1)) for row in rows if all(row.get(k) == v for k, v in want.items())]


def test_the_record_is_filled_from_the_queue_git_and_the_releases_and_a_second_time_adds_nothing(tmp_path, state, world):
    record.append([core(9, "review", 40)])  # opened and gone since: neither merged nor open
    new = catch_up.run(sources(tmp_path, state), [], record.lines())
    assert steps(new, repo="core", pr=2) == [("review", 32.0), ("checks", 31.5), ("queue", 30.6), ("main", 30.0), ("main", 29.9)]
    assert next(r for r in new if r["step"] == "review" and r["pr"] == 2)["branch"] == "fix/clock"
    assert next(r for r in new if r["step"] == "main" and r["pr"] == 5)["members"] == [3, 4]
    assert next(r for r in new if r["step"] == "main" and r["pr"] == 5)["titles"] == {"3": "fix(web): a pane that closes", "4": "docs: a word"}
    assert next(r for r in new if r["step"] == "main" and r["pr"] == 7)["bead"] == "bbb22"
    assert steps(new, repo="core", pr=9) == [("closed", 0.0)] and steps(new, repo="core", pr=8) == [("review", 3.0)]
    assert [row["pr"] for row in record.lines() if row.get("from") != "backfill"] == [9]
    cut = {row["version"]: row for row in new if row["step"] == "cut"}
    assert set(cut) == {"1.0.0rc2", "1.0.0rc3"}  # what the first one holds cannot be told: nothing is before it
    assert (cut["1.0.0rc2"]["holds"], cut["1.0.0rc3"]["holds"]) == ([5, 3, 4, 2], [7])  # the release's own commit is no change
    assert steps(new, version="1.0.0rc2") == [("cut", 28.5), ("rejected", 27.5)]
    assert steps(new, version="1.0.0rc3") == [("cut", 25.2), ("published", 24.6), ("accepted", 24.0)]
    assert [(row["version"], row["holds"]) for row in new if row["step"] == "promoted"] == [("1.1.0", [12])]
    assert {row["pr"]: row.get("last") for row in new if row["repo"] == "plugins" and row["step"] == "main"} == {10: None, 11: True, 12: None, 13: None}
    before = record.file_of(NOW).read_bytes()
    assert catch_up.run(sources(tmp_path, state), [], record.lines()) == [] and record.file_of(NOW).read_bytes() == before


def test_two_plugins_with_the_same_version_number_are_two_releases(tmp_path, state):
    more = Repo(tmp_path / "more", hzlib.PLUGINS)
    for number, name in enumerate(("alpha", "beta"), 1):
        more.merge(f"feat: {name} (#{number})", 60 - number, f"plugins/{name}/a")
        more.tag(f"{name}/v1.0.0", 50 - number)
        more.merge(f"fix: {name} (#{number + 10})", 40 - number, f"plugins/{name}/a")
        more.tag(f"{name}/v1.0.1", 30 - number)
    put(state, "status-releases.json", {hzlib.PLUGINS: {"rows": [{"tag_name": f"{name}/v1.0.1", "published_at": iso(ago(20))} for name in ("alpha", "beta")]}})
    new = catch_up.run(sources(tmp_path, state), [], record.lines())
    assert {row["plugin"]: row["holds"] for row in new if row["step"] == "promoted"} == {"alpha": [11], "beta": [12]}
    assert catch_up.run(sources(tmp_path, state), [], record.lines()) == []


def test_the_command_says_what_it_added(tmp_path, state, world):
    rt = app_runtime(tmp_path, Subprocess())
    rt.providers.clock.t = NOW
    first, second = invoke(rt, ["flow", "--backfill"]), invoke(rt, ["--format", "json", "flow", "--backfill"])
    assert (first.exit_code, second.exit_code) == (0, 0), first.stderr + second.stderr
    assert "steps of the last 14 days added: " in first.stdout and json.loads(second.stdout)["added"] == 0


def test_without_git_and_without_files_there_is_nothing_to_add(tmp_path, state):
    commands = FakeCommands()
    assert catch_up.run(sources(tmp_path, state, commands=commands), [str(tmp_path / "gone")], []) == []
    assert not (state / "flow").exists()


def test_a_copy_is_known_by_its_origin_and_a_worktree_by_its_repository(tmp_path, world):
    world.git("worktree", "add", "-q", str(tmp_path / "deep" / "tree"), "-b", "fix/x")
    assert places.common(tmp_path / "deep" / "tree") == places.common(world.path) == world.path and places.common(tmp_path) is None
    rt = app_runtime(tmp_path)
    found = places.clones(Subprocess(), rt.settings, [str(tmp_path / "deep" / "tree")])
    assert {name: clone.path.name for name, clone in found.items()} == {"core": "core", "plugins": "more", "unborn": "elsewhere"}


def test_versions_are_ordered_as_numbers_and_a_final_one_counts_from_the_final_one_before():
    tags = [holds.Tag(name, name, 0) for name in ("v1.0.0", "v1.0.1rc9", "v1.0.1rc10", "v1.0.1", "v1.0.10")]
    before = {t.version: found.version if (found := holds.before(t, tags, final="rc" not in t.version)) else None for t in tags}
    assert before == {"1.0.0": None, "1.0.1rc9": "1.0.0", "1.0.1rc10": "1.0.1rc9", "1.0.1": "1.0.0", "1.0.10": "1.0.1"}


# -- the queue's tick

@pytest.fixture
def looks(state, monkeypatch):
    calls = []
    monkeypatch.setattr(catch_up, "fill", lambda rt, days: calls.append(days))
    return calls


def test_the_tick_looks_every_two_minutes_at_the_last_two_days(tmp_path, looks):
    rt = app_runtime(tmp_path)
    for at in (NOW, NOW + 60, NOW + 121):
        rt.providers.clock.t = at
        catch_up.tick(rt)
    assert looks == [2, 2]


def test_a_failure_of_the_record_is_a_line_in_the_log_and_the_queue_goes_on(monkeypatch):
    said = []
    monkeypatch.setattr(queue_daemon, "log", said.append)
    monkeypatch.setattr(catch_up, "tick", lambda rt: 1 / 0)
    queue_daemon.catch_up_flow()
    queue_daemon.note_flow([(None, None)])
    assert len(said) == 2 and all(line.startswith("flow record failed: ") for line in said)


def test_the_queue_itself_notes_the_moves_of_its_entries(tmp_path, monkeypatch):
    kept = {"items": [{"key": "7", "repo": CORE, "pr": "7", "status": "queued", "bead": "heinzel-management-bbb22"}]}
    monkeypatch.setattr(queue_daemon, "load", lambda: json.loads(json.dumps(kept)))
    monkeypatch.setattr(queue_daemon, "save", kept.update)
    monkeypatch.setattr(record, "clock", lambda: NOW + 60)
    queue_daemon.update("7", detail="not armed: checks not settled")
    queue_daemon.update("7", green_waiting_since=NOW)
    queue_daemon.update("7", status="merged", merge_sha="d" * 40)
    queue_daemon.update(None, paused=False)
    assert [(row["step"], row["pr"], row["bead"], row.get("sha")) for row in record.lines()] == [("queue", 7, "bbb22", None), ("main", 7, "bbb22", "d" * 40)]
