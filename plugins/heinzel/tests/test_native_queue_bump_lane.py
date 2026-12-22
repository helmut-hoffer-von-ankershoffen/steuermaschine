"""Core ends the macOS lane of a tested pure release bump at once, green and without a macOS job (bead l7ult). The macOS
side of such a tip is then its parent's own full lane; without that, main stayed red for good when a daily run on the
bump's base ended red later, or when a homepage-only commit landed on top."""

import base64
import json
from pathlib import Path

import pytest
import test_native_queue_main_tip as tips
from test_native_queue_main_tip import CODE_COMMIT, DOCS_COMMIT, PINNED, TIP, World, full_run_jobs, job, lane, lane_jobs, row, skipped_run_jobs

from steuermaschine_heinzel.native.queue_lib import bump_gain, hzlib, main_tip

CASE = next(c for c in json.loads((Path(__file__).parent / "fixtures" / "release" / "focused_bump_cases.json").read_text())["cases"]
            if c["expect"] == "focused")
SUBJECT = "chore(release): v0.9.99rc17 (#1410)"
BASE = "c" * 40
PUSH, LANE, BASE_LANE = 49200000000, 49200000009, 49100000009


def short(run, sha):
    """The lane that found its commit tested: every macOS cell skipped, the aggregate green."""
    return [*(job(c, "skipped", run, sha) for c in tips.MACOS), job("Changed paths", "success", run, sha), job("CI OK", "success", run, sha)]


class Bumped(World):
    """Main's `line` of commits, newest first, each a real rc bump on the next; the last one ran the full lane."""

    def __init__(self, monkeypatch, line=(TIP, BASE), pin=None, tip=None, **options):
        push, lanes, jobs = line[0], [], {PUSH: full_run_jobs(PUSH, line[0])}
        for n, sha in enumerate(line):
            run = LANE - n if sha != line[-1] else BASE_LANE
            lanes.append(lane(run, sha))
            jobs[run] = short(run, sha) if sha != line[-1] else lane_jobs(run, sha)
        super().__init__(monkeypatch, [lanes[0], row(PUSH, push), *lanes[1:]], jobs, tip=tip or push, pin=pin, history="red", **options)
        self.line, self.files, self.message, self.calls = line, json.loads(json.dumps(CASE["files"])), SUBJECT, []
        self.over = {}

    def ghj(self, *args, default=None):
        path = args[1].removeprefix(f"repos/{hzlib.CORE}/") if args[0] == "api" else ""
        self.calls.append(path)
        if path in self.over:
            return self.over[path]
        parents = dict(zip(self.line, self.line[1:], strict=False))
        if path.removeprefix("commits/") in parents:
            sha = path.removeprefix("commits/")
            return {"sha": sha, "parents": [{"sha": parents[sha]}], "commit": {"message": self.message}}
        for sha, parent in parents.items():
            if path == f"compare/{parent}...{sha}":
                return {"status": "ahead", "behind_by": 0, "files": [{"filename": n, "status": f["status"]} for n, f in self.files.items()]}
        name, _, ref = path.partition("contents/")[2].partition("?ref=")
        if name in self.files:
            # one real bump, seen from every step of the line: the parent side is what the step before it is judged against
            side = "head" if ref == self.reading() else "base"
            return {"type": "file", "encoding": "base64", "content": base64.b64encode(self.files[name][side].encode()).decode()}
        return super().ghj(*args, default=default)

    def reading(self):
        return next(c for c in reversed(self.calls) if c.startswith("compare/")).rpartition("...")[2]


def test_a_bump_whose_lane_ran_no_suite_is_green_by_its_parents_full_lane(monkeypatch, real_main_tip):
    world = Bumped(monkeypatch)
    q = world.q()
    assert main_tip.judged(q) == "green"
    assert f"macOS-lane run {BASE_LANE} at {BASE[:8]} (only a pure release bump since)" in main_tip.LAST[-1].reason
    first = len(world.calls)
    assert main_tip.judged(q) == "green" and len(world.calls) - first < first  # the bump itself is proven once


def test_a_daily_run_on_the_base_that_ends_red_later_does_not_hold_main_for_good(monkeypatch, real_main_tip):
    """Rule A refuses then (base_runs); the bump's own Linux run and the parent's lane prove the tip and clear the pin."""
    pin = row(PUSH + 5, BASE, "failure", "schedule")
    world = Bumped(monkeypatch, pin=pin)
    world.runs.append(pin)
    assert main_tip.judged(world.q()) == "green" and world.data["main_failure"] == {}


def test_a_homepage_only_commit_on_top_of_the_bump_is_green(monkeypatch, real_main_tip):
    """Its push dispatches no macOS lane and ran no cell; the docs hop reaches the bump."""
    bump = "b" * 40
    world = Bumped(monkeypatch, (bump, BASE), tip=TIP, commit={**DOCS_COMMIT, "parents": [{"sha": bump}]})
    world.runs.insert(0, row(PUSH + 20, TIP))
    world.jobs[PUSH + 20] = skipped_run_jobs(PUSH + 20)
    assert main_tip.judged(world.q()) == "green"
    assert f"at {bump[:8]} (below the docs-only {TIP[:8]})" in main_tip.LAST[-1].reason and str(BASE_LANE) in main_tip.LAST[-1].reason


def test_bumps_in_a_row_end_at_the_first_real_lane_and_are_bounded(monkeypatch, real_main_tip):
    shas = [c * 40 for c in "123456"]
    assert main_tip.judged(Bumped(monkeypatch, shas[:main_tip.BUMP_HOPS + 1]).q()) == "green"
    bump_gain.forget()
    assert main_tip.judged(Bumped(monkeypatch, shas[:main_tip.BUMP_HOPS + 2]).q()) == "red"
    assert "within 3 bumps" in main_tip.LAST[-1].reason


def edit(world, name, old, new):
    assert old in world.files[name]["head"]
    world.files[name]["head"] = world.files[name]["head"].replace(old, new, 1)


def jobs_at_base(world, change):
    world.jobs[BASE_LANE] = change(world.jobs[BASE_LANE])


def base_lane(world, **fields):
    world.runs[-1] = {**world.runs[-1], **fields}


@pytest.mark.parametrize(("change", "why"), [
    (lambda w: setattr(w, "message", "fix: x (#1410)"), "no rc release bump"),
    (lambda w: setattr(w, "message", "chore(release): v0.9.99 (#1410)"), "no rc release bump"),  # a final gets its own lane
    (lambda w: w.files.update({"src/heinzel/x.py": {"status": "modified", "base": "a", "head": "b"}}), "no pure bump"),
    (lambda w: edit(w, "pyproject.toml", "[project]", "[project]\nx = 1"), "no pure bump"),
    (lambda w: w.over.update({f"commits/{TIP}": None}), "unreadable"),
    (lambda w: w.over.update({f"commits/{TIP}": {"sha": TIP, "commit": 1}}), "unreadable"),
    (lambda w: w.over.update({f"commits/{TIP}": {"sha": TIP, "parents": [{"sha": BASE}, {"sha": PINNED}], "commit": {"message": SUBJECT}}}), "one parent"),
    (lambda w: w.over.update({f"compare/{BASE}...{TIP}": None}), "diff is unreadable"),
    (lambda w: w.over.update({f"contents/pyproject.toml?ref={BASE}": None}), "content unreadable"),
    (lambda w: w.runs.pop(), "has no green macOS-lane run"),
    (lambda w: base_lane(w, conclusion="failure"), "has no green macOS-lane run"),
    (lambda w: base_lane(w, conclusion="cancelled"), "has no green macOS-lane run"),
    (lambda w: base_lane(w, status="in_progress", conclusion=None), "has no green macOS-lane run"),
    (lambda w: w.runs.append(lane(BASE_LANE + 1, BASE, status="in_progress")), "has no green macOS-lane run"),
    (lambda w: w.jobs.pop(BASE_LANE), "cannot be read"),
    (lambda w: jobs_at_base(w, lambda jobs: [j for j in jobs if j["name"] != tips.MACOS[0]]), "did not run every macOS cell"),
    (lambda w: jobs_at_base(w, lambda jobs: [{**j, "conclusion": "failure"} if j["name"] == "CI OK" else j for j in jobs]), "did not run every macOS cell"),
])
def test_anything_but_a_pure_bump_on_a_real_green_lane_holds(monkeypatch, real_main_tip, change, why):
    world = Bumped(monkeypatch)
    change(world)
    assert main_tip.judged(world.q()) == "red" and main_tip.unproven()
    assert why in main_tip.LAST[-1].reason, main_tip.LAST[-1].reason


def test_the_parents_lane_never_stands_in_for_a_red_missing_or_unfinished_run_of_the_bump(monkeypatch, real_main_tip):
    world = Bumped(monkeypatch)
    world.jobs[PUSH] = full_run_jobs(PUSH, TIP, failed=tips.LINUX[0])
    world.runs[1] = row(PUSH, TIP, "failure")
    assert main_tip.judged(world.q()) == "red"
    world = Bumped(monkeypatch)
    world.runs[0] = lane(LANE, TIP, status="in_progress")
    assert main_tip.judged(world.q()) == "red" and "is not completed" in main_tip.LAST[-1].reason
    world = Bumped(monkeypatch)
    world.runs[0] = lane(LANE, TIP, "failure")
    assert main_tip.judged(world.q()) == "red" and world.data["main_failure"]["databaseId"] == LANE


def test_a_pinned_lane_failure_newer_than_the_parents_lane_stays(monkeypatch, real_main_tip):
    pin = lane(BASE_LANE + 3, PINNED, "failure")
    world = Bumped(monkeypatch, pin=pin)
    assert main_tip.judged(world.q()) == "red" and world.data["main_failure"] == pin


def rerun(monkeypatch, **pin):
    """The bump's short lane failed on attempt 1, was pinned, and is green on attempt 2."""
    world = Bumped(monkeypatch, pin={**lane(LANE, TIP, "failure"), **pin})
    world.runs[0] = lane(LANE, TIP, attempt=2)
    world.jobs[(LANE, 1)] = [*short(LANE, TIP), job("Secret scan", "failure", LANE)]
    return world


def test_a_short_lane_that_passes_on_its_rerun_clears_its_own_pin(monkeypatch, real_main_tip):
    """The rerun keeps the run number, which is newer than the parent's lane: main stayed red for good."""
    world = Bumped(monkeypatch)
    world.runs[0] = lane(LANE, TIP, "failure")
    assert main_tip.judged(world.q()) == "red" and world.data["main_failure"]["databaseId"] == LANE
    world.runs[0] = lane(LANE, TIP, attempt=2)
    assert main_tip.judged(world.q()) == "green" and world.data["main_failure"] == {}


@pytest.mark.parametrize("pin", [
    {"databaseId": LANE + 1}, {"databaseId": LANE - 1}, {"headSha": PINNED}, {"headSha": None}, {"attempt": 2}, {"attempt": 3}, {"attempt": None}, {"attempt": "1"},
])
def test_only_a_later_attempt_of_the_pinned_run_itself_clears_it(monkeypatch, real_main_tip, pin):
    world = rerun(monkeypatch, **pin)
    assert main_tip.judged(world.q()) == "red" and world.data["main_failure"] == {**lane(LANE, TIP, "failure"), **pin}
    assert "is newer than the lane proof" in main_tip.LAST[-1].reason


@pytest.mark.parametrize("change", [
    lambda w: w.runs.__setitem__(0, lane(LANE, TIP, status="in_progress", attempt=2)),
    lambda w: w.runs.__setitem__(0, lane(LANE, TIP, "failure", attempt=2)),
    lambda w: w.runs.__setitem__(0, lane(LANE, TIP, "cancelled", attempt=2)),
    lambda w: w.runs.__setitem__(0, {**lane(LANE, TIP), "attempt": None}),
    lambda w: w.jobs.update({LANE: [{**j, "conclusion": "cancelled"} if j["name"] == "Changed paths" else j for j in w.jobs[LANE]]}),
    lambda w: w.jobs.pop(LANE),
    lambda w: w.jobs.pop(BASE_LANE),
    lambda w: base_lane(w, conclusion="failure"),
    lambda w: setattr(w, "message", "fix: x (#1410)"),
])
def test_a_rerun_that_is_not_green_or_a_parent_that_proves_nothing_keeps_the_pin(monkeypatch, real_main_tip, change):
    world = rerun(monkeypatch)
    change(world)
    assert main_tip.judged(world.q()) in ("red", "unknown") and world.data["main_failure"]["databaseId"] == LANE


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize(("first", "why"), [
    (lane_jobs(LANE, TIP, failed=tips.MACOS[0]), "attempt 1 did not pass " + tips.MACOS[0]),
    ([*lane_jobs(LANE, TIP)[:1], job("macOS web end-to-end", "cancelled", LANE)], "attempt 1 did not pass macOS web end-to-end"),
    ([job(tips.MACOS[0], None, LANE)], "attempt 1 did not pass"),
    (None, "attempt 1 cannot be read"),
])
def test_a_macos_failure_of_an_earlier_attempt_is_not_hidden_by_a_short_rerun(monkeypatch, real_main_tip, pinned, first, why):
    """Review of b5d60b23: attempt 1 ran the full lane and a Mac test failed; a rerun of the whole run ended short."""
    world = rerun(monkeypatch)
    pin = world.data["main_failure"] = world.data["main_failure"] if pinned else {}
    world.jobs[(LANE, 1)] = first
    assert main_tip.judged(world.q()) == "red" and world.data["main_failure"] == pin and why in main_tip.LAST[-1].reason


def test_every_earlier_attempt_is_read(monkeypatch, real_main_tip):
    world = rerun(monkeypatch)
    world.runs[0] = lane(LANE, TIP, attempt=3)
    world.jobs[(LANE, 2)] = lane_jobs(LANE, TIP, failed=tips.MACOS[0])
    assert main_tip.judged(world.q()) == "red" and "attempt 2 did not pass" in main_tip.LAST[-1].reason
    world.jobs[(LANE, 2)] = lane_jobs(LANE, TIP)  # the suites ran and passed there
    assert main_tip.judged(world.q()) == "green"


def test_a_hidden_macos_failure_of_a_bump_further_down_holds_too(monkeypatch, real_main_tip):
    world = Bumped(monkeypatch, (TIP, "b" * 40, BASE))
    world.runs[2] = {**world.runs[2], "attempt": 2}
    world.jobs[(LANE - 1, 1)] = lane_jobs(LANE - 1, "b" * 40, failed=tips.MACOS[0])
    assert main_tip.judged(world.q()) == "red" and "at its parent bbbbbbbb: attempt 1 did not pass" in main_tip.LAST[-1].reason


def test_a_short_lane_on_a_content_commit_proves_nothing(monkeypatch, real_main_tip):
    runs, jobs = tips.green_tip()
    world = World(monkeypatch, runs, {**jobs, LANE: short(LANE, TIP)}, commit=CODE_COMMIT)
    assert main_tip.judged(world.q()) == "red" and "ran no macOS job" in main_tip.LAST[-1].reason


def test_a_judge_without_a_bump_reader_holds():
    runs = [lane(LANE, TIP), row(PUSH, TIP)]
    found = tips.judge_of(runs, {LANE: short(LANE, TIP), PUSH: full_run_jobs(PUSH, TIP)})
    assert found.state == main_tip.NONE and "cannot be read as a release bump" in found.reason
