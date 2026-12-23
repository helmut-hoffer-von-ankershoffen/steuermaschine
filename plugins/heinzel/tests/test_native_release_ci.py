"""`sm release VERSION` dispatches Core's workflow "Release" and watches it; `sm release status` reads its runs; `sm daemon
train` only follows an accepted release on the Mini. GitHub is `FakeGh`; nothing is started, nothing sleeps."""

import json
import time
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.github import Gh
from steuermaschine.github.testing import FakeGh
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import release_ci as area
from steuermaschine_heinzel.native import release_stages
from steuermaschine_heinzel.native import train as train_area
from steuermaschine_heinzel.plugin import plugin

WORKFLOW = "workflow run release-chain.yml"
LISTING = "run list -R helmut-hoffer-von-ankershoffen/heinzel --workflow release-chain.yml --event workflow_dispatch"


def make(tmp_path, monkeypatch, gh):
    monkeypatch.setenv("HOME", str(tmp_path))
    conf = {"release_train_state_dir": str(tmp_path / "train")}
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": conf}, Path("."))
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                   _providers=fake_providers(commands=gh))


@pytest.fixture
def gh():
    return FakeGh()


@pytest.fixture
def rt(tmp_path, monkeypatch, gh):
    return make(tmp_path, monkeypatch, gh)


def doc(rt, model, *args):
    out = invoke(rt, ["--format", "json", *args])
    return out, model.model_validate(json.loads(out.stdout))


def run_view(status="completed", conclusion="success"):
    return {"databaseId": 5, "status": status, "conclusion": conclusion, "displayTitle": "Release 0.9.54", "url": "u", "event": "workflow_dispatch",
            "jobs": [{"name": "Plan", "status": "completed", "conclusion": "success"}, {"name": "Cut v0.9.54", "status": status, "conclusion": conclusion}]}


def dispatchable(gh, view, history=None):
    rows = history or [{"tagName": "v0.9.53"}]
    gh.on("release list", lambda args: rows[:int(args[args.index("-L") + 1])])
    gh.on(LISTING, [{"databaseId": 4}], [{"databaseId": 4}, {"databaseId": 5, "displayTitle": "Release 0.9.54"}])
    gh.on(WORKFLOW, "")
    gh.on("run view 5", view)


def test_a_real_release_refuses_before_any_dispatch_and_names_the_driver(rt, gh):
    """Run 49738367626 (16 Dec 2026): Core's workflow refuses every real run, and the command promised to cut 0.9.98."""
    dispatchable(gh, run_view())
    for typed, driven in (("0.9.54", "0.9.54"), ("next", "patch")):
        out = invoke(rt, ["release", typed])
        assert out.exit_code == 1 and "refuses every real run" in out.stderr and f"sm release drive {driven}" in out.stderr
    assert not [c for c in gh.calls if "workflow" in c]
    help_text = invoke(rt, ["release", "--help"]).stdout + invoke(rt, ["release", "run", "--help"]).stdout + invoke(rt, ["release", "drive", "--help"]).stdout
    assert "sm release drive 0.9.55" in help_text and "sm release drive 0.9.54" in help_text


def test_release_version_is_short_for_release_run_and_dispatches_the_ci_chain(rt, gh):
    dispatchable(gh, run_view())
    out, done = doc(rt, area.ChainRun, "release", "0.9.54", "--dry-run")
    assert out.exit_code == 0 and done.mode == "ci" and done.run_id == 5 and done.lines[-1] == "DRY RUN OK (run 5)"
    dispatched = next(c for c in gh.calls if "workflow" in c and "run" in c and "release-chain.yml" in c)
    assert dispatched[dispatched.index("--ref") + 1] == "main"
    assert "version=0.9.54" in dispatched and "dry_run=true" in dispatched
    assert gh.writes() == []  # a workflow dispatch is the only write, and it changes no repository state by itself


def test_a_failed_run_exits_1_and_says_how_to_resume(rt, gh):
    dispatchable(gh, run_view(conclusion="failure"))
    out, done = doc(rt, area.ChainRun, "release", "run", "0.9.54", "--dry-run")
    assert out.exit_code == 1 and "ended failure" in done.lines[-1] and "dispatch again" in done.lines[-1]
    assert "Cut v0.9.54: failure" in done.lines


def test_dry_run_and_next_reach_the_workflow_inputs(rt, gh):
    dispatchable(gh, run_view())
    out, done = doc(rt, area.ChainRun, "release", "next", "--dry-run")
    dispatched = next(c for c in gh.calls if "release-chain.yml" in c and "workflow" in c)
    assert out.exit_code == 0 and done.lines[-1] == "DRY RUN OK (run 5)"
    assert "version=" in dispatched and "dry_run=true" in dispatched


def test_no_watch_returns_after_the_dispatch(rt, gh):
    dispatchable(gh, run_view(status="in_progress", conclusion=""))
    out, done = doc(rt, area.ChainRun, "release", "0.9.54", "--no-watch", "--dry-run")
    assert out.exit_code == 0 and done.status == "in_progress" and "sm release status" in done.lines[0]


def test_a_run_still_going_after_the_timeout_waits(rt, gh):
    dispatchable(gh, run_view(status="in_progress", conclusion=""))
    out, done = doc(rt, area.ChainRun, "release", "0.9.54", "--timeout", "0", "--dry-run")
    assert out.exit_code == 75 and "still in_progress" in done.lines[-1]


def test_release_run_looks_past_candidates_for_the_final(rt, gh):
    history = [{"tagName": f"v0.9.54rc{n}"} for n in range(10, 0, -1)] + [{"tagName": "v0.9.53"}]
    dispatchable(gh, run_view(), history)
    out = invoke(rt, ["release", "0.9.54"])
    assert out.exit_code == 1 and "sm release drive 0.9.54" in out.stderr  # a right version: the driver is named, no typo


def test_release_run_waits_when_the_older_releases_cannot_be_read(rt, gh):
    gh.on("release list", [{"tagName": f"v0.9.54rc{n}"} for n in range(10, 0, -1)], 503)
    out = invoke(rt, ["release", "0.9.54"])
    assert out.exit_code == 75
    assert not any("workflow" in call for call in gh.calls)


def test_a_mistyped_version_refuses_before_any_dispatch(rt, gh):
    gh.on("release list -R helmut-hoffer-von-ankershoffen/heinzel -L 10", [{"tagName": "v0.9.53"}])
    out = invoke(rt, ["release", "0.9.64"])
    assert out.exit_code == 2 and not any("workflow" in c for c in gh.calls)


def test_a_dispatch_without_a_new_run_refuses_instead_of_guessing(rt, gh):
    gh.on(LISTING, [{"databaseId": 4}])
    gh.on(WORKFLOW, "")
    out = invoke(rt, ["release", "0.9.54", "--dry-run"])
    assert out.exit_code == 1 and "no new run appeared" in out.stderr + out.stdout


def test_a_skipped_release_run_is_not_a_line(rt, gh, monkeypatch):
    monkeypatch.setattr(area, "core_repo", lambda: "example-org/heinzel")
    gh.on("run list", [{"databaseId": 5, "status": "completed", "conclusion": "skipped", "displayTitle": "Release next"}])
    assert area.chain_status(Gh(gh, repo="example-org/heinzel")) == []


def test_a_bad_version_and_local_dry_run_refuse(rt, gh):
    assert invoke(rt, ["release", "run", "v0.9.54"]).exit_code == 2
    assert invoke(rt, ["release", "0.9.54", "--local", "--dry-run"]).exit_code == 2
    assert gh.calls == []


def test_local_is_hidden_and_the_group_keeps_its_commands(rt, gh):
    gh.on("run list", [])
    assert "--local" not in invoke(rt, ["release", "run", "--help"]).stdout
    assert "run " in invoke(rt, ["release", "--help"]).stdout
    assert invoke(rt, ["release", "status"]).exit_code == 0  # a subcommand name is never taken as a version


def test_local_runs_the_local_step_runner_as_the_train_did(rt, gh, monkeypatch):
    seen = {}

    class Done:
        exit = 0

        def render(self):
            return ["ACCEPTED 0.9.54"]

    def fake(cmd, **kwargs):
        seen.update(kwargs, path=cmd.path)
        return Done()

    monkeypatch.setattr(area, "call", fake)
    out, done = doc(rt, area.ChainRun, "release", "0.9.54", "--local")
    assert out.exit_code == 0 and done.mode == "local" and done.lines == ["ACCEPTED 0.9.54"]
    assert seen["path"] == "release resume" and seen["snapshot_acceptance"] and seen["candidate_gate"] and seen["live"]
    assert gh.calls == []


def test_status_shows_the_running_chain_and_its_open_jobs(rt, gh):
    gh.on("run list -R helmut-hoffer-von-ankershoffen/heinzel --workflow release-chain.yml -L 5", [
        {"databaseId": 7, "status": "in_progress", "conclusion": "", "displayTitle": "Release 0.9.54", "event": "workflow_dispatch"},
        {"databaseId": 6, "status": "completed", "conclusion": "success", "displayTitle": "Release next (dry run)", "event": "pull_request"}])
    gh.on("run view 7", {"jobs": [{"name": "Plan", "status": "completed", "conclusion": "success"},
                                  {"name": "Candidate CI of v0.9.54", "status": "in_progress", "conclusion": ""}]})
    gh.on("pr list", [])
    gh.on("run list -R helmut-hoffer-von-ankershoffen/heinzel --branch", [])
    lines = invoke(rt, ["release", "status"]).stdout.splitlines()
    assert "CI release chain: run 7 Release 0.9.54: in_progress" in lines
    assert "  Candidate CI of v0.9.54: in_progress" in lines and not any("Plan" in line for line in lines)


# ----------------------------------------------------------------------------- the follower
class Proof:
    version, acceptance_run = "", None

    def __init__(self, live):
        self.live = live
        self.exit_code = 0 if live else 1

    def render(self):
        return ["LIVE-OK 0.9.54" if self.exit_code == 0 else "NOT-LIVE: serving 0.9.53"]


def accepted(gh, version="0.9.54", ok=True):
    gh.on("api repos/helmut-hoffer-von-ankershoffen/heinzel/releases/latest", {"tag_name": f"v{version}"})
    gh.on(f"release download v{version}", json.dumps({"schema": 1, "project": "heinzel", "version": version, "accepted": ok}))


def test_the_tick_follows_an_accepted_release_once(rt, gh, monkeypatch):
    accepted(gh)
    monkeypatch.setattr(area, "IOS", "release ios-absent")  # the path of a command that does not exist: the follower skips iOS
    updates = []
    monkeypatch.setattr(area.mini, "verify", lambda w, version: updates.append(version) or Proof(live=True))
    out, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert out.exit_code == 0 and tick.action == "follow" and tick.version == "0.9.54" and updates == ["0.9.54"]
    assert "LIVE-OK 0.9.54" in tick.lines and any("does not exist yet" in line for line in tick.lines)
    _, again = doc(rt, train_area.TrainTick, "daemon", "train")
    assert updates == ["0.9.54"] and any("does not exist yet" in line for line in again.lines)  # live once; iOS looked for again


def test_the_tick_stamps_live_ok_and_closes_the_release_window(rt, gh, tmp_path, monkeypatch):
    accepted(gh)
    gh.on("release view v0.9.54", {"tagName": "v0.9.54", "isDraft": False, "isPrerelease": False})
    gh.on("release download v0.9.54", json.dumps({"schema": 1, "project": "heinzel", "version": "0.9.54", "accepted": True, "acceptance_run": 7}))
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    proof = area.mini.MiniVerify(target_kind="minimum", live=True, version="0.9.54", acceptance_run=7)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: proof)
    window = release_stages.window_path(tmp_path)
    assert release_stages.open_window("0.9.54", time.time() - 60, tmp_path)
    out, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert out.exit_code == 0 and not window.exists()
    assert any("recorded LIVE-OK" in line for line in tick.lines)
    assert release_stages.read_record(statedir.path(""), "0.9.54")["live_at"]


def test_the_tick_retries_until_live(rt, gh, monkeypatch):
    accepted(gh)
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    answers = [Proof(live=False), Proof(live=True)]
    monkeypatch.setattr(area.mini, "verify", lambda w, version: answers.pop(0))
    out, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert out.exit_code == 1 and "not live yet" in tick.lines[-1]
    out, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert out.exit_code == 0 and "LIVE-OK 0.9.54" in tick.lines


def test_stable_waits_for_another_version_without_losing_attempts(rt, gh, monkeypatch):
    from steuermaschine_heinzel.native.release_lib import ios

    accepted(gh)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    locked = area.release_ios.ReleaseIos(version="0.9.54", clean=False, reason=ios.LOCK_HELD + "; run the same command again when it is done")
    failed = area.release_ios.ReleaseIos(version="0.9.54", clean=False, reason="upload failed")
    done = area.release_ios.ReleaseIos(version="0.9.54", clean=True)
    results = [failed, locked, locked, locked, locked, failed, done]
    monkeypatch.setattr(area, "call", lambda cmd, **kwargs: results.pop(0))
    assert follow_here(rt).exit == 1
    for _ in range(4):
        tick = follow_here(rt)
        assert tick.exit == 0 and not tick.ios and "deferred" in tick.lines[-1]
    assert follow_here(rt).exit == 1
    assert follow_here(rt).ios == "done" and not results


def test_the_tick_runs_ios_after_live_and_stops_after_three_failures(rt, gh, monkeypatch):
    accepted(gh)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    monkeypatch.setattr(area, "IOS", "release status")  # any existing command stands in for the iOS upload
    calls = []

    class Failed:
        exit_code = 1

        def render(self):
            return ["upload failed"]

    monkeypatch.setattr(area, "call", lambda cmd, **kwargs: calls.append(kwargs) or Failed())
    for _ in range(4):
        _, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert calls == [{"version": "0.9.54"}] * 3 and "failed 3 times" in tick.lines[-1]


def test_the_tick_only_proves_and_never_updates_or_restarts_a_mac(rt, gh, monkeypatch):
    accepted(gh)
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "update", lambda w, version: pytest.fail("the follower updated a Mac; its own updater does"))
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=False))
    out, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert out.exit_code == 1 and "its automatic update installs it" in tick.lines[-1]


def test_an_unaccepted_latest_is_not_followed(rt, gh, monkeypatch):
    accepted(gh, ok=False)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: pytest.fail("followed a release without an accepted marker"))
    out, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert out.exit_code == 0 and "no accepted acceptance.json" in tick.lines[0]


def test_a_dry_tick_says_what_it_would_follow(rt, gh, monkeypatch):
    accepted(gh)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: pytest.fail("a dry tick updated the Mini"))
    _, tick = doc(rt, train_area.TrainTick, "daemon", "train", "--dry-run")
    assert tick.lines == ["dry-run: would follow v0.9.54: sm mini verify, iOS upload"]


def test_now_without_local_refuses(rt, gh):
    out = invoke(rt, ["daemon", "train", "--now"])
    assert out.exit_code == 2 and gh.calls == []


def test_an_unreadable_marker_is_not_followed(rt, gh, monkeypatch):
    gh.on("api repos/helmut-hoffer-von-ankershoffen/heinzel/releases/latest", {"tag_name": "v0.9.54"})
    gh.on("release download v0.9.54", Result(1, "", "release asset not found"))
    monkeypatch.setattr(area.mini, "verify", lambda w, version: pytest.fail("followed without a marker"))
    _, tick = doc(rt, train_area.TrainTick, "daemon", "train")
    assert "no accepted acceptance.json" in tick.lines[0]


def test_the_tick_records_a_failed_ios_upload_without_crashing(rt, gh, monkeypatch):
    accepted(gh)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    out, tick = doc(rt, train_area.TrainTick, "daemon", "train")  # the real `sm release ios`, no Core repository set here
    assert out.exit_code == 1 and tick.lines[-1] == "follow: iOS upload of 0.9.54: failed"
    assert any(line.startswith("IOS NOT-CLEAN 0.9.54: ") and "ios_core_repo" in line for line in tick.lines)


def test_the_result_models_render_their_lines_and_report_their_exit_code():
    chain = area.ChainRun(lines=["a run"], exit=1)
    assert chain.render() == ["a run"] and chain.exit_code == 1
    follow = area.Follow(version="1.2.3", lines=["followed"])
    assert follow.render() == ["followed"] and follow.exit_code == 0
    assert area.vkey("1.2.10") > area.vkey("1.2.9")


def test_a_release_run_that_cannot_be_read_is_a_refusal_naming_the_command(monkeypatch):
    from steuermaschine.engine import Refuse

    monkeypatch.setattr(area, "core_repo", lambda: "o/core")
    gh = type("G", (), {"try_json": lambda self, argv: (None, "no such run")})()
    with pytest.raises(Refuse, match="cannot read the Release run 7"):
        area.read_run(gh, 7)


def follow_here(rt, **kwargs):
    from steuermaschine.native import NativeRuntime, using

    with using(NativeRuntime(rt.providers, rt.settings, rt.project, commands=lambda: plugin.sm_native(rt.settings) or [])):
        return area.follow(False, **kwargs)


def test_off_the_driver_the_tick_makes_the_release_live_here_and_leaves_ios_to_the_driver(rt, gh, monkeypatch):
    accepted(gh)
    updates = []
    monkeypatch.setattr(area.mini, "verify", lambda w, version: updates.append(version) or Proof(live=True))
    monkeypatch.setattr(area, "call", lambda cmd, **kwargs: pytest.fail("an iOS upload off the driver"))
    first = follow_here(rt, ios=False)
    assert updates == ["0.9.54"] and first.exit == 0 and first.lines[-1] == "follow: v0.9.54 is live here; the iOS upload is the driver's"
    again = follow_here(rt, ios=False)
    assert updates == ["0.9.54"] and again.lines == ["follow: v0.9.54 is live here; the iOS upload is the driver's"]


def test_the_ios_record_is_a_state_file_that_moves_with_the_driver_and_takes_over_the_old_store_record(rt, gh, monkeypatch):
    from steuermaschine_heinzel import state as statedir

    accepted(gh)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    rt.providers.store.save(area.FOLLOW_KIND, area.FOLLOW_KEY, {"version": "0.9.54", "live": True, "ios": "failed", "ios_attempts": 3})
    tick = follow_here(rt)
    assert "failed 3 times" in tick.lines[-1]  # the attempts recorded before the split still count
    from steuermaschine.native import NativeRuntime, using

    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        record = json.loads(statedir.path(area.IOS_FILE).read_text())
    assert record == {"version": "0.9.54", "ios": "failed", "ios_attempts": 3}


# ----------------------------------------------------------------------------- the newest release candidate's iOS step (driver)
TAGS = "git/matching-refs/tags/v"
RC_RELEASE = "releases/tags/v0.9.55rc1"


def candidate(gh, *release_answers):
    gh.on(TAGS, "refs/tags/v0.9.53\nrefs/tags/v0.9.54\nrefs/tags/v0.9.54rc1\nrefs/tags/v0.9.55rc1\nrefs/tags/v0.9.55rc10x\n")
    for number in (1, 2):
        gh.on(f"git/ref/tags/v0.9.55rc{number}", {"ref": f"refs/tags/v0.9.55rc{number}", "object": {"type": "commit", "sha": "e" * 40}})
    gh.on("git/ref/heads/main", {"object": {"sha": "f" * 40}})
    gh.on(f"compare/{'e' * 40}...{'f' * 40}", {"status": "ahead"})  # tagged on main, the older path: no proof is asked for
    gh.on(RC_RELEASE, *(release_answers or ({"published_at": "2026-12-17T07:00:00Z", "draft": False, "prerelease": True},)))


def fake_stage(seen, clean=True):
    """`release_ios.stage` as the follower calls it: the gate is asked until it decides, the receipt says the result."""
    from steuermaschine_heinzel.native.release_lib import ios as ios_lib

    def stage(w, version, gate=None, proven=""):
        while (reason := gate(30)) is None:
            pass
        seen.append((version, reason))
        result = ios_lib.IosResult(version=version, clean=clean and reason == "", build="40", beta="IN_BETA_TESTING", reason=reason or "stuck")
        ios_lib.write_receipt(Path(w.state_dir), result, 1.0)
        return result.lines()
    return stage


def test_the_ios_step_of_a_tag_off_main_starts_only_with_its_proven_commit(rt, gh, monkeypatch):
    """The step checks the tag out and runs its scripts here: a tag nobody can prove never gets that far."""
    from steuermaschine_heinzel.native.release_lib import rc_branch

    accepted(gh)
    candidate(gh)
    started = []
    monkeypatch.setattr(area.release_ios, "stage", lambda w, version, gate, proven: started.append(proven) or [])
    with_branch = {"sha": "f" * 40}  # a branch named like the tag, at a commit of main: `commits/TAG` answers with it
    gh.on("commits/v0.9.55rc1", with_branch)
    gh.on(f"compare/{'e' * 40}...{'f' * 40}", {"status": "diverged"})
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    monkeypatch.setattr(rc_branch, "proof", lambda *a: (_ for _ in ()).throw(rc_branch.Refused("no green cut run of main made this tag")))
    tick = follow_here(rt)
    assert started == [] and tick.exit == 0 and not tick.rc_ios
    assert tick.lines[-1] == "follow: the iOS step of 0.9.55rc1 does not start: no green cut run of main made this tag"
    monkeypatch.setattr(rc_branch, "proof", lambda *a: "e" * 40)
    follow_here(rt)
    gh.on(f"compare/{'e' * 40}...{'f' * 40}", {"status": "ahead"})
    follow_here(rt)
    assert started == ["e" * 40] * 2  # on main too: only the commit that was checked is built


def test_the_driver_tick_starts_the_newest_candidates_ios_step_at_its_tag_once(rt, gh, monkeypatch):
    accepted(gh)
    candidate(gh, {"draft": True}, {"published_at": "2026-12-17T07:00:00Z", "draft": False, "prerelease": True})
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    seen = []
    monkeypatch.setattr(area.release_ios, "stage", fake_stage(seen))
    tick = follow_here(rt)
    assert seen == [("0.9.55rc1", "")] and rt.providers.clock.slept == [30]  # archived at the tag, confirmed once published
    assert tick.rc == "0.9.55rc1" and tick.rc_ios == "done" and tick.exit == 0
    assert "IOS-OK 0.9.55rc1 build 40 (TestFlight 0.9.55 (40)) IN_BETA_TESTING in the internal TestFlight group" in tick.lines
    assert tick.lines[-1] == "follow: iOS step of 0.9.55rc1: done" and tick.version == "0.9.54"
    again = follow_here(rt)
    assert seen == [("0.9.55rc1", "")] and again.rc_ios == "done" and not any("0.9.55rc1" in line for line in again.lines)


def test_a_candidate_never_published_ends_not_clean_and_stops_after_three_attempts(rt, gh, monkeypatch):
    accepted(gh)
    candidate(gh, {"draft": True})
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    seen = []
    monkeypatch.setattr(area.release_ios, "stage", fake_stage(seen))
    ticks = [follow_here(rt) for _ in range(4)]
    assert [s[0] for s in seen] == ["0.9.55rc1"] * 3 and "was not published in time after its tag" in seen[0][1]
    assert ticks[0].exit == 1 and ticks[0].lines[-1] == "follow: iOS step of 0.9.55rc1: failed"
    assert ticks[-1].lines[-1] == "follow: the iOS step of 0.9.55rc1 failed 3 times; run sm release ios 0.9.55rc1 after the fix"


def test_no_candidate_above_the_finals_and_unreadable_tags_add_nothing(rt, gh, monkeypatch):
    accepted(gh)
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    monkeypatch.setattr(area.release_ios, "stage", lambda *a, **k: pytest.fail("an iOS step without a new candidate"))
    unreadable = follow_here(rt)  # no fake answer for the tags: unreadable, nothing said or started
    assert unreadable.rc == "" and not any("rc" in line for line in unreadable.lines)
    gh.on(TAGS, "refs/tags/v0.9.54rc1\nrefs/tags/v0.9.54\n")  # the candidate of the final that is Latest already
    old = follow_here(rt)
    assert old.rc == "" and not any("rc" in line for line in old.lines)
    assert area.newest_rc(gh, "o/r", "0.9.56") == ""


def test_off_the_driver_no_candidate_ios_and_a_dry_tick_says_what_it_would_start(rt, gh, monkeypatch):
    accepted(gh)
    candidate(gh)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    monkeypatch.setattr(area.release_ios, "stage", lambda *a, **k: pytest.fail("a candidate's iOS step off the driver"))
    assert follow_here(rt, ios=False).rc == ""
    _, tick = doc(rt, train_area.TrainTick, "daemon", "train", "--dry-run")
    assert tick.lines == ["dry-run: would follow v0.9.54: iOS upload",  # live already (the tick above)
                          "dry-run: would start the iOS step of 0.9.55rc1 (TestFlight 0.9.55, the next build)"]


def test_a_new_candidate_starts_with_its_own_attempts_not_the_older_ones(rt, gh, monkeypatch):
    """R2: rc1 failed three times; rc2 appears and gets attempt 1 (the record is per candidate)."""
    accepted(gh)
    candidate(gh, {"draft": True})
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    seen = []
    monkeypatch.setattr(area.release_ios, "stage", fake_stage(seen))
    for _ in range(4):
        follow_here(rt)
    assert [s[0] for s in seen] == ["0.9.55rc1"] * 3
    gh.on(TAGS, "refs/tags/v0.9.54\nrefs/tags/v0.9.55rc1\nrefs/tags/v0.9.55rc2\n")
    gh.on("releases/tags/v0.9.55rc2", {"published_at": "2026-12-17T08:00:00Z", "draft": False, "prerelease": True})
    tick = follow_here(rt)
    assert [s[0] for s in seen] == ["0.9.55rc1"] * 3 + ["0.9.55rc2"] and tick.rc_ios == "done" and tick.exit == 0


def test_a_step_running_elsewhere_or_holding_the_lock_uses_no_attempt(rt, gh, monkeypatch):
    """R3: `sm release X.Y.ZrcN` (or a person) runs the same step: the follower waits, it never burns an attempt."""
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.release_lib import ios as ios_lib

    accepted(gh)
    candidate(gh)
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        state = Path(str(area.world().state_dir))
    now = rt.providers.clock.now()
    # A different version holds the lock. No receipt for the candidate, no claim that it is running.
    monkeypatch.setattr(area.release_ios, "stage", lambda w, version, gate, proven: [area.release_ios.deferred(version)])
    for _ in range(4):
        tick = follow_here(rt)
        assert tick.exit == 0 and not tick.rc_ios and "deferred" in tick.lines[-2] and "running" not in tick.lines[-1]
    assert not ios_lib.read_receipt(state, "0.9.55rc1")
    ios_lib.write_receipt(state, ios_lib.IosResult(version="0.9.55rc1"), now - 60, running=True)  # the other step, a minute in
    monkeypatch.setattr(area.release_ios, "stage", lambda *a, **k: pytest.fail("a second step beside a running one"))
    for _ in range(4):
        tick = follow_here(rt)
        assert tick.exit == 0 and tick.lines[-1] == "follow: the iOS step of 0.9.55rc1 is running elsewhere; the next tick looks again"

    def locked(w, version, gate=None, proven=""):  # it started between the read and the step: the lock refuses, the receipt is the other's
        ios_lib.write_receipt(state, ios_lib.IosResult(version=version), rt.providers.clock.now(), running=True)
        return [area.release_ios.deferred(version)]
    ios_lib.write_receipt(state, ios_lib.IosResult(version="0.9.55rc1", reason="stuck"), now - 2 * ios_lib.STUCK_SECONDS)
    monkeypatch.setattr(area.release_ios, "stage", locked)
    for _ in range(4):
        tick = follow_here(rt)
        ios_lib.write_receipt(state, ios_lib.IosResult(version="0.9.55rc1", reason="stuck"), now - 2 * ios_lib.STUCK_SECONDS)
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        record = json.loads(statedir.path(area.RC_IOS_FILE).read_text())
    assert record["ios_attempts"] == 0 and tick.exit == 0 and tick.lines[-1].endswith("is running elsewhere; the next tick looks again")
    # gxtue: a holder whose own receipt is dead (stale heartbeat) still holds the lock: its refusal uses no attempt either.
    def locked_dead(w, version, gate=None, proven=""):
        ios_lib.write_receipt(state, ios_lib.IosResult(version=version, heartbeat=now - 600), now - 900, running=True)
        return [area.release_ios.deferred(version)]
    monkeypatch.setattr(area.release_ios, "stage", locked_dead)
    tick = follow_here(rt)
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        record = json.loads(statedir.path(area.RC_IOS_FILE).read_text())
    assert record["ios_attempts"] == 0 and "deferred" in tick.lines[-2] and "next tick looks again" in tick.lines[-1]
    # A step whose heartbeat stopped two minutes ago died: the follower does not wait for it (D-A of the sm 230 review).
    beating = {"running": True, "started": now - 600, "heartbeat": ios_lib.iso(now - ios_lib.HEARTBEAT_STALE + 1)}
    assert area.running(beating, now) and not area.running(dict(beating, heartbeat=ios_lib.iso(now - ios_lib.HEARTBEAT_STALE)), now)
    whole = ios_lib.STUCK_SECONDS + 60 * ios_lib.CONFIRM_WAIT_MINUTES  # no phases: archive, upload and the whole confirmation
    stuck = {"running": True, "started": now - whole - 1}
    assert not area.running(stuck, now) and area.running(dict(stuck, started=now - 5), now) and not area.running({"running": True, "started": "x"}, now)
    # gxtue: a confirmation 70 min after the publish still runs (Apple's time for 0.9.99rc1); the follower starts no second step.
    confirming = {"running": True, "started": now - 9000, "phases": {"publish_wait": ios_lib.iso(now - 8700), "published": ios_lib.iso(now - 70 * 60)}}
    assert area.running(confirming, now)
    assert not area.running(confirming, now + 60 * ios_lib.CONFIRM_WAIT_MINUTES + ios_lib.CONFIRM_STUCK_MARGIN - 70 * 60)
    assert not area.running(confirming, now, confirm_minutes=30)


def test_after_one_wait_for_the_publish_the_next_ticks_wait_without_an_attempt_until_it_is_published(rt, gh, monkeypatch):
    """F1: a candidate not published in time is not waited for again in every tick; once published it is confirmed."""
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.release_lib import ios as ios_lib

    accepted(gh)
    candidate(gh, {"draft": True})
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        state = Path(str(area.world().state_dir))
    seen = []

    def waited(w, version, gate=None, proven=""):
        reason = None
        while (reason := gate(30)) is None:
            pass
        seen.append(reason)
        result = ios_lib.IosResult(version=version, clean=reason == "", build="40", beta="IN_BETA_TESTING", reason=reason or "")
        result.phases.update(publish_wait="2026-12-17T07:00:00+00:00", **({"published": "2026-12-17T07:30:00+00:00"} if reason == "" else {}))
        ios_lib.write_receipt(state, result, 1.0)
        return result.lines()
    monkeypatch.setattr(area.release_ios, "stage", waited)
    first = follow_here(rt)
    slept = len(rt.providers.clock.slept)
    assert first.exit == 1 and len(seen) == 1 and "not published in time" in seen[0]
    for _ in range(3):
        tick = follow_here(rt)
        assert tick.exit == 0 and tick.lines[-1] == "follow: the iOS step of 0.9.55rc1 waits for the published pre-release; the next tick looks again"
    assert len(seen) == 1 and len(rt.providers.clock.slept) == slept  # no second wait
    gh.on(RC_RELEASE, {"published_at": "2026-12-17T07:30:00Z", "draft": False, "prerelease": True})
    tick = follow_here(rt)
    assert seen == [seen[0], ""] and tick.rc_ios == "done"


def test_a_failed_candidate_step_keeps_the_latest_result_and_exits_1(rt, gh, monkeypatch):
    """F4 and F5: three failed attempts exit 1 like the Latest's; an error in the candidate's step keeps the Latest's lines."""
    accepted(gh)
    candidate(gh)
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    monkeypatch.setattr(area, "follow_rc", lambda *a: (_ for _ in ()).throw(ValueError("garbled record")))
    tick = follow_here(rt)
    assert tick.exit == 1 and tick.version == "0.9.54" and "LIVE-OK 0.9.54" in tick.lines
    assert tick.lines[-1] == "follow: the build's iOS step failed (ValueError: garbled record)"


def test_the_candidate_is_above_the_final_tags_and_latest_each_on_its_own():
    """M16, M17: the finals bound the candidate by the tags alone and by Latest alone."""
    gh = FakeGh()
    gh.on(TAGS, "refs/tags/v0.9.56\nrefs/tags/v0.9.55rc1\n")
    assert area.newest_rc(Gh(gh, repo="o/r"), "o/r", None) == ""  # a final tag above it
    gh.on(TAGS, "refs/tags/v0.9.55rc1\nrefs/tags/v0.9.55rc2\n")
    assert area.newest_rc(Gh(gh, repo="o/r"), "o/r", "0.9.55") == ""  # Latest above it, no final tag
    assert area.newest_rc(Gh(gh, repo="o/r"), "o/r", "0.9.54") == "0.9.55rc2"


def plain_candidate(gh, prerelease=True, branch="e" * 40):
    """0.9.100 cut as a candidate on its release branch, above Latest 0.9.99."""
    gh.on(TAGS, "refs/tags/v0.9.98\nrefs/tags/v0.9.99rc33\nrefs/tags/v0.9.99\nrefs/tags/v0.9.100\nrefs/tags/v0.9.101.dev2\n")
    gh.on("git/ref/tags/v0.9.100", {"ref": "refs/tags/v0.9.100", "object": {"type": "commit", "sha": "e" * 40}})
    gh.on("git/ref/heads/main", {"object": {"sha": "f" * 40}})
    gh.on("git/ref/heads/release/v0.9.100", {"ref": "refs/heads/release/v0.9.100", "object": {"sha": branch}})
    gh.on(f"compare/{'e' * 40}...{'f' * 40}", {"status": "diverged"})
    gh.on("releases/tags/v0.9.100", {"published_at": "2026-12-26T07:00:00Z", "draft": False, "prerelease": prerelease, "assets": []})


def test_the_newest_candidate_may_carry_a_plain_number_and_an_unclear_one_is_none():
    gh = FakeGh()
    plain_candidate(gh)
    look = lambda latest: area.newest_rc(Gh(gh, repo="o/r"), "o/r", latest)  # noqa: E731
    assert look("0.9.99") == "0.9.100" and look(None) == "0.9.100"
    calls = len(gh.calls)
    assert look("0.9.100") == "" and len(gh.calls) == calls + 1  # it is Latest now: nothing above it, and no origin is read
    plain_candidate(gh, branch="d" * 40)
    assert look("0.9.99") == ""  # neither on main nor on its branch
    gh.on(f"compare/{'e' * 40}...{'f' * 40}", {"status": "ahead"})
    gh.on(TAGS, "refs/tags/v0.9.100\nrefs/tags/v0.9.101rc1\n")
    assert look("0.9.99") == "0.9.101rc1"  # 0.9.100 is a release of the older path that waits for its acceptance


def test_the_ios_step_of_a_plain_candidate_starts_at_its_tag_with_the_proven_commit(rt, gh, monkeypatch):
    from steuermaschine_heinzel.native.release_lib import rc_branch

    accepted(gh, "0.9.99")
    plain_candidate(gh)
    monkeypatch.setattr(area, "IOS", "release ios-absent")
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    monkeypatch.setattr(rc_branch, "proof", lambda *a: "e" * 40)
    seen, started = [], []
    stage = fake_stage(seen)
    monkeypatch.setattr(area.release_ios, "stage", lambda w, version, gate, proven: started.append((version, proven)) or stage(w, version, gate))
    tick = follow_here(rt)
    assert started == [("0.9.100", "e" * 40)] and (tick.rc, tick.rc_ios, tick.exit) == ("0.9.100", "done", 0)
    follow_here(rt)
    assert len(started) == 1


def test_after_the_promotion_the_candidates_build_stays_and_nothing_is_uploaded_again(rt, gh, monkeypatch):
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine_heinzel.native.release_lib import ios as ios_lib

    accepted(gh, "0.9.100")
    plain_candidate(gh, prerelease=False)
    monkeypatch.setattr(area.mini, "verify", lambda w, version: Proof(live=True))
    monkeypatch.setattr(area, "call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no second iOS step")))
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        state = Path(str(area.world().state_dir))
    ios_lib.write_receipt(state, ios_lib.IosResult(version="0.9.100", clean=True, build="140", beta="IN_BETA_TESTING"), 1.0)
    tick = follow_here(rt)
    assert (tick.version, tick.live, tick.ios, tick.exit) == ("0.9.100", True, "done", 0) and "with the build of the candidate" in "\n".join(tick.lines)
