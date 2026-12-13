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


def dispatchable(gh, view):
    gh.on("release list -R helmut-hoffer-von-ankershoffen/heinzel -L 10", [{"tagName": "v0.9.53"}])
    gh.on(LISTING, [{"databaseId": 4}], [{"databaseId": 4}, {"databaseId": 5, "displayTitle": "Release 0.9.54"}])
    gh.on(WORKFLOW, "")
    gh.on("run view 5", view)


def test_release_version_is_short_for_release_run_and_dispatches_the_ci_chain(rt, gh):
    dispatchable(gh, run_view())
    out, done = doc(rt, area.ChainRun, "release", "0.9.54")
    assert out.exit_code == 0 and done.mode == "ci" and done.run_id == 5 and done.lines[-1] == "RELEASED (run 5)"
    dispatched = next(c for c in gh.calls if "workflow" in c and "run" in c and "release-chain.yml" in c)
    assert dispatched[dispatched.index("--ref") + 1] == "main"
    assert "version=0.9.54" in dispatched and "dry_run=false" in dispatched
    assert gh.writes() == []  # a workflow dispatch is the only write, and it changes no repository state by itself


def test_a_failed_run_exits_1_and_says_how_to_resume(rt, gh):
    dispatchable(gh, run_view(conclusion="failure"))
    out, done = doc(rt, area.ChainRun, "release", "run", "0.9.54")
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
    out, done = doc(rt, area.ChainRun, "release", "0.9.54", "--no-watch")
    assert out.exit_code == 0 and done.status == "in_progress" and "sm release status" in done.lines[0]


def test_a_run_still_going_after_the_timeout_waits(rt, gh):
    dispatchable(gh, run_view(status="in_progress", conclusion=""))
    out, done = doc(rt, area.ChainRun, "release", "0.9.54", "--timeout", "0")
    assert out.exit_code == 75 and "still in_progress" in done.lines[-1]


def test_a_mistyped_version_refuses_before_any_dispatch(rt, gh):
    gh.on("release list -R helmut-hoffer-von-ankershoffen/heinzel -L 10", [{"tagName": "v0.9.53"}])
    out = invoke(rt, ["release", "0.9.64"])
    assert out.exit_code == 2 and not any("workflow" in c for c in gh.calls)


def test_a_dispatch_without_a_new_run_refuses_instead_of_guessing(rt, gh):
    gh.on("release list -R helmut-hoffer-von-ankershoffen/heinzel -L 10", [{"tagName": "v0.9.53"}])
    gh.on(LISTING, [{"databaseId": 4}])
    gh.on(WORKFLOW, "")
    out = invoke(rt, ["release", "0.9.54"])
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
