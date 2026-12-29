"""What `sm flow --backfill` and the queue's tick find: git says what merged and what a candidate holds, twice adds nothing.

Small real repositories in the test's folder; no network, their origin is only a name."""

import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from coord_kit import app_runtime
from flow_kit import CORE, HOUR, NOW, ago, core, iso

from steuermaschine.defaults import Subprocess
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native.flow_lib import catch_up, changes, facts, holds, picture, places, record
from steuermaschine_heinzel.native.queue_lib import hzlib, main_plan, queue_daemon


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
    put(state, "flow/verdicts/v1.0.0rc3.json", {"accepted": True, "at": iso(ago(23))})  # what sm read on the release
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
    assert steps(new, version="1.0.0rc2") == [("cut", 28.5), ("rejected", 27.5)]  # it never came out
    failed = next(v for v in changes.versions(record.lines()) if v.version == "1.0.0rc2")
    assert failed.rejected and next(r for r in new if r["step"] == "rejected")["failed_cut"] is True
    assert steps(new, version="1.0.0rc3") == [("cut", 25.2), ("published", 24.6), ("accepted", 23.0)]
    assert [(row["version"], row["holds"]) for row in new if row["step"] == "promoted"] == [("1.1.0", [12])]
    assert {row["pr"]: row.get("last") for row in new if row["repo"] == "plugins" and row["step"] == "main"} == {10: None, 11: True, 12: None, 13: None}
    before = record.file_of(NOW).read_bytes()
    assert catch_up.run(sources(tmp_path, state), [], record.lines()) == [] and record.file_of(NOW).read_bytes() == before


def test_accepted_is_the_verdict_of_the_tail_not_testflights_taking_of_the_upload(tmp_path, state, world):
    verdict = state / "flow/verdicts/v1.0.0rc3.json"
    verdict.unlink()
    wrong = {"at": ago(24), "step": "accepted", "repo": "core", "version": "1.0.0rc3", "from": "backfill"}  # as sm 0.74 wrote it
    record.append([wrong, {**wrong, "step": "rejected"}])
    catch_up.run(sources(tmp_path, state), [], record.lines())
    assert steps(record.lines(), version="1.0.0rc3") == [("cut", 25.2), ("published", 24.6)]  # being tested
    put(state, "flow/verdicts/v1.0.0rc3.json", {"accepted": False, "at": iso(ago(23))})
    new = catch_up.run(sources(tmp_path, state), [], record.lines())
    assert steps(new, version="1.0.0rc3") == [("rejected", 23.0)]
    put(state, "flow/verdicts/v1.0.0rc3.json", {"accepted": True, "at": iso(ago(22))})  # a later run replaced the marker
    catch_up.run(sources(tmp_path, state), [], record.lines())
    assert steps(record.lines(), version="1.0.0rc3")[-2:] == [("rejected", 23.0), ("accepted", 22.0)]
    before = record.file_of(NOW).read_bytes()
    assert catch_up.run(sources(tmp_path, state), [], record.lines()) == [] and record.file_of(NOW).read_bytes() == before
    assert b'"from":"backfill"}\n' in before  # the old lines stay in the file and only stop counting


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


class Broken(Subprocess):
    """A git that cannot say what lies between two commits."""

    def run(self, argv, *args, **options):
        return Result(128, "", "fatal: bad object") if any(".." in str(part) for part in argv) else super().run(argv, *args, **options)


def test_a_release_git_cannot_read_is_released_with_unknown_content_and_corrected_later(tmp_path, state, world):
    catch_up.run(sources(tmp_path, state, commands=Broken()), [], record.lines())
    before = picture.draw(facts.Facts(now=NOW, hours=48, lines=record.lines()))
    assert "What alpha 1.1.0 holds is not known yet." in before.gaps and [i.station for i in before.items if i.pr == 12] == ["main"]
    new = catch_up.run(sources(tmp_path, state), [], record.lines())
    assert [row["holds"] for row in new if row["step"] == "promoted"] == [[12]]
    after = picture.draw(facts.Facts(now=NOW, hours=48, lines=record.lines()))
    assert not [gap for gap in after.gaps if "1.1.0" in gap] and [i.station for i in after.items if i.pr == 12] == ["released"]
    assert catch_up.run(sources(tmp_path, state), [], record.lines()) == []


def promoted(rows):
    return {row["version"]: row.get("holds") for row in rows if row["step"] == "promoted"}


@pytest.fixture
def tool(tmp_path, state):
    """A tool of its own that releases every merge, as sm does."""
    tool = Repo(tmp_path / "tool", hzlib.SM)
    tool.merge("fix: old (#20)", 9)
    tool.tag("v1.0.0", 8.9)
    put(state, "status-releases.json", {hzlib.SM: {"rows": [{"tag_name": f"v1.0.{n}", "published_at": iso(ago(8 - n))} for n in range(3)]}})
    return tool


def test_a_release_whose_tag_is_here_before_main_holds_its_changes(tmp_path, state, tool):
    """A fetch brought v1.0.1 while origin/main here still stood at the release before: it was noted as holding nothing, for ever."""
    behind = tool.git("rev-parse", "HEAD")
    tool.merge("fix: only what is open (#21)", 7.2)
    tool.tag("v1.0.1", 7.1)
    tool.merge("feat: a number (#22)", 6.2)
    tool.tag("v1.0.2", 6.1)
    tool.git("update-ref", "refs/remotes/origin/main", behind)
    assert promoted(catch_up.run(sources(tmp_path, state, days=2), [str(tool.path)], [])) == {"1.0.0": None, "1.0.1": [21], "1.0.2": [22]}


def test_a_release_noted_as_empty_gets_its_changes_and_one_that_is_empty_is_noted_once(tmp_path, state, tool):
    tool.merge("fix: only what is open (#21)", 7.2)
    tool.tag("v1.0.1", 7.1)
    tool.tag("v1.0.2", 6.1)  # nothing new in it
    noted = [record.line_of("promoted", ago(7), {"repo": "sm", "version": "1.0.1", "holds": []})]
    new = catch_up.run(sources(tmp_path, state, days=2), [str(tool.path)], noted)
    assert promoted(new) == {"1.0.0": None, "1.0.1": [21], "1.0.2": []}
    assert next(v for v in changes.versions([*noted, *new]) if v.version == "1.0.1").holds == [("sm", 21)]
    assert catch_up.run(sources(tmp_path, state, days=2), [str(tool.path)], [*noted, *new]) == []


def test_a_change_of_a_plugins_tests_waits_for_no_release(tmp_path, state, world):
    """Main is its end, also when the record has it already without that word."""
    more = Repo(tmp_path / "again", hzlib.PLUGINS)
    more.merge("fix: old (#30)", 20, "plugins/alpha/a")
    more.tag("alpha/v1.0.0", 19)
    sha = more.merge("test(alpha): let it arrive (#31)", 18, "plugins/alpha/tests/browser/walk.mjs")
    more.merge("fix: alpha tests itself (#32)", 17, "plugins/alpha/src/tests.py")
    noted = [record.line_of("main", ago(18), {"repo": "plugins", "pr": 31, "sha": sha, "title": "test(alpha): let it arrive"})]
    look = sources(tmp_path, state, days=2)
    look.know(noted)
    clone = holds.Clone(Subprocess(), more.path)
    found = catch_up.missing(look.merged("plugins", clone), noted)
    assert {row["pr"]: row.get("last") for row in found} == {30: None, 31: True, 32: None}
    look.know(found)
    assert list(look.merged("plugins", clone)) == []
    whole = changes.Collection([], [*noted, *found])
    for row in [*noted, *found]:
        whole.take(row)
    change = whole.of("plugins", 31)
    assert change.last and [name for _, name in change.events] == ["main"]


def test_a_title_with_a_line_separator_is_written_once(tmp_path, state, world):
    world.merge("fix: two\u2028lines and\x85a third (#21)", 5)
    assert 21 in [row.get("pr") for row in catch_up.run(sources(tmp_path, state), [], record.lines())]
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
    monkeypatch.setattr(catch_up, "fill", lambda rt, days, *more: calls.append(days) or ([], ""))
    return calls


def test_the_tick_looks_every_two_minutes_at_the_last_two_days(tmp_path, looks):
    rt = app_runtime(tmp_path)
    for at in (NOW, NOW + 60, NOW + 121):
        rt.providers.clock.t = at
        catch_up.tick(rt)
    assert looks == [2, 2]


class Slow(Subprocess):
    """A git that takes SECONDS for every answer, on the clock of the test."""

    def __init__(self, clock, seconds):
        super().__init__()
        self.clock, self.seconds, self.calls = clock, seconds, []

    def run(self, argv, *args, timeout=None, **options):
        self.calls.append(argv)
        self.clock.t += min(self.seconds, timeout)
        return Result(124, "", "timed out") if timeout < self.seconds else super().run(argv, *args, timeout=60, **options)


def said(rows):
    return {(row["step"], row.get("repo"), row.get("pr"), row.get("plugin"), row.get("version"), str(row.get("holds"))) for row in rows}


class GitHub(Subprocess):
    """git as it is; `gh release download` answers from MARKERS, and nothing answers for a tag it has not."""

    def __init__(self, markers):
        super().__init__()
        self.markers, self.asked = markers, []

    def run(self, argv, *args, **options):
        if argv[0] != "gh":
            return super().run(argv, *args, **options)
        self.asked.append(argv[3])
        if (hours := self.markers.get(argv[3])) is None:
            return Result(124, "", "timed out")
        return Result(0, json.dumps({"project": "heinzel", "version": argv[3][1:], "accepted": True, "at": iso(ago(hours))}), "")


def published(*candidates):
    record.append([record.line_of("published", ago(hours), {"repo": "core", "version": version}) for version, hours in candidates])


def test_the_tick_reads_the_verdict_of_the_two_newest_candidates_of_the_last_day_that_have_none(tmp_path, state):
    rt = app_runtime(tmp_path)
    rt.providers.clock.t = NOW
    published(("1.0.0rc1", 30), ("1.0.0rc2", 5), ("1.0.0rc3", 3), ("1.0.0rc4", 2))
    rt.providers.commands = github = GitHub({"v1.0.0rc4": 1, "v1.0.0rc2": 4, "v1.0.0rc1": 29})  # rc3: no answer
    catch_up.tick(rt)
    assert github.asked == ["v1.0.0rc4", "v1.0.0rc3"] and steps(record.lines(), step="accepted") == [("accepted", 1.0)]
    rt.providers.clock.t = NOW + 121
    github.asked.clear()
    catch_up.tick(rt)
    assert github.asked == ["v1.0.0rc3", "v1.0.0rc2"]  # rc1 is older than a day
    assert steps(record.lines(), step="accepted") == [("accepted", 4.0), ("accepted", 1.0)]


def test_backfill_reads_the_verdicts_of_its_fourteen_days_and_goes_on_when_github_does_not_answer(tmp_path, state):
    rt = app_runtime(tmp_path)
    rt.providers.clock.t = NOW
    published(("1.0.0rc1", 30), ("1.0.0rc2", 5), ("1.0.0rc3", 3))
    rt.providers.commands = github = GitHub({"v1.0.0rc1": 29, "v1.0.0rc2": 4})
    new, _ = catch_up.fill(rt, 14)
    assert github.asked == ["v1.0.0rc3", "v1.0.0rc2", "v1.0.0rc1"]
    assert steps(new, step="accepted") == [("accepted", 29.0), ("accepted", 4.0)] and {r["from"] for r in record.lines() if r["step"] == "accepted"} == {"backfill"}
    github.asked.clear()
    assert catch_up.fill(rt, 14)[0] == [] and github.asked == ["v1.0.0rc3"]


def test_a_look_of_the_tick_ends_after_ten_seconds_and_the_next_goes_on(tmp_path, state, world, monkeypatch):
    rt = app_runtime(tmp_path)
    rt.providers.clock.t = NOW
    whole = said(catch_up.missing(sources(tmp_path, state, days=catch_up.TICK_DAYS).lines([]), []))
    rt.providers.commands = git = Slow(rt.providers.clock, 1.5)
    looks = 0
    while said(record.lines()) != whole:
        began, looks = rt.providers.clock.t, looks + 1
        catch_up.tick(rt)
        assert rt.providers.clock.t - began <= 10 and looks < 12, said(record.lines()) ^ whole
        rt.providers.clock.t = NOW + looks * 0.001  # the next tick; the day stays the same
    assert looks > 2
    rt.providers.clock.t = NOW + 300
    git.calls.clear()
    git.seconds = 0.01
    catch_up.tick(rt)
    assert git.calls and not [argv for argv in git.calls if any(".." in part or part == "merge-base" for part in argv)]  # what is known is not asked again


def test_a_look_cut_short_does_not_say_what_ended_without_a_merge(tmp_path, state, world):
    rt = app_runtime(tmp_path)
    rt.providers.clock.t = NOW
    rt.providers.commands = Slow(rt.providers.clock, 6)  # it gets as far as the tags, not to the merges
    catch_up.tick(rt)
    assert {(row["pr"], row["step"]) for row in record.lines()} == {(2, "review"), (8, "review")}  # 2 is merged: nobody has read it yet


def test_a_repository_whose_git_hangs_does_not_keep_the_look_from_the_others(tmp_path, state, world):
    rt = app_runtime(tmp_path)
    rt.providers.clock.t = NOW

    class Hangs(Slow):
        def run(self, argv, *args, timeout=None, **options):
            self.seconds = 60 if str(world.path) in argv else 0.01
            return super().run(argv, *args, timeout=timeout, **options)

    rt.providers.commands = Hangs(rt.providers.clock, 0)
    for _ in range(3):
        catch_up.tick(rt)
        rt.providers.clock.t = NOW
    assert {row["pr"] for row in record.lines() if row["step"] == "main" and row["repo"] == "plugins"} == {11, 12, 13}


def test_the_look_gives_way_at_once_when_the_queue_has_work(tmp_path, state, world):
    rt = app_runtime(tmp_path)
    rt.providers.clock.t = NOW
    rt.providers.commands = git = Slow(rt.providers.clock, 0.01)
    catch_up.tick(rt, lambda: len(git.calls) >= 2)
    assert len(git.calls) == 2
    catch_up.tick(rt)  # the next tick goes on, whenever it comes
    assert len(git.calls) > 4 and any(row["step"] == "main" for row in record.lines())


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


def test_a_repair_push_is_back_in_the_checks_when_it_is_queued_again(tmp_path, state, monkeypatch):
    """`sm ship` notes the review of the new head on the same pull request, then `add` queues it: its checks run again."""
    red, repaired = "a" * 40, "b" * 40
    at, head = [ago(3)], [red]
    monkeypatch.setattr(record, "clock", lambda: at[0])
    monkeypatch.setattr(queue_daemon, "pr_head", lambda repo, number: head[0])
    monkeypatch.setattr(queue_daemon, "guard_findings", lambda repo, number: ([], "PASS"))
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: {"title": "fix(x): y", "body": ""})
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", gate_in_ruleset=False: "")

    def shipped(hours, sha):
        at[0], head[0] = ago(hours), sha
        record.write("review", repo="core", pr=7, branch="fix/x", sha=sha, title="fix(x): y")
        at[0] += 10
        assert queue_daemon.add(SimpleNamespace(pr=[["7"]], after=[])) == 0

    def now():
        [item] = picture.draw(facts.Facts(now=NOW, lines=record.lines(), queue=[{**row, "repo": "core"} for row in queue_daemon.load()["items"]], queue_at=NOW)).items
        return item.station, item.stuck, item.sha

    shipped(3, red)
    at[0] = ago(2.5)
    queue_daemon.update("7", status="needs work", detail="checks failed: unit")
    shipped(1, repaired)
    assert [(row["step"], row["sha"]) for row in record.lines()] == [("review", red), ("checks", red), ("review", repaired), ("checks", repaired)]
    assert now() == ("checks", None, repaired)
    shipped(0.9, repaired)  # the same head once more: nothing moved
    assert [row["step"] for row in record.lines()][4:] == ["review"] and now() == ("checks", None, repaired)


@pytest.mark.parametrize(
    ("config", "slug"),
    [
        ('[core]\n\tbare = false\n[remote "origin"]\n\turl = git@github.com:Owner/Name.git\n[remote "other"]\n\turl = https://github.com/x/y', "owner/name"),
        ('[remote "other"]\n\turl = https://github.com/x/y\n[remote "origin"]\n\tfetch = +refs\n\turl = https://github.com/owner/name/', "owner/name"),
        ('[remote "origin"]\n\tpushurl = https://github.com/x/y', ""),
        ('[remote "origin"]\n\turl = https://example.org/owner/name', ""),
        ('[remote "origin"]\n\turl = https://github.com/owner', ""),
        ("", ""),
    ],
)
def test_the_origin_of_a_copy_is_read_from_its_config(config: str, slug: str) -> None:
    assert holds.origin_slug(config) == slug


def test_the_members_of_a_combined_pull_request_are_read_with_their_whole_titles() -> None:
    text = "Combines #3 fix(web): a pane that\ncloses\nCombines #4 docs: a word\n\nMembers at their heads:\n- #3\nnot Combines #5 this"
    assert holds.members(text) == {"3": "fix(web): a pane that closes", "4": "docs: a word"}
