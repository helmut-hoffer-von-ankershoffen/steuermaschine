"""The verbs that absorb old commands: `sm why SUBJECT` picks the read by its subject, `sm ship PR` and `sm ship` for a
worktree of another repository, `sm review sonar [PR]`, `sm alarm list [--check]`. The reads themselves are the old
commands' functions; here they are replaced, so only the routing is tested."""

import contextlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from coord_kit import app_runtime

from steuermaschine.engine import Refuse
from steuermaschine.github.models import Run, RunJobs, RunList
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native import alarm, ci_ops, ci_read, plugin_gallery, ship, ship_driver, why_subject
from steuermaschine_heinzel.native.alarm import AlarmRow, Alarms
from steuermaschine_heinzel.native.ci_read import CiWhy
from steuermaschine_heinzel.native.queue import QueueWhy
from steuermaschine_heinzel.native.release_read import ReleaseStatus
from steuermaschine_heinzel.native.ship import HeadResult
from steuermaschine_heinzel.native.ship_lib import prepare
from steuermaschine_heinzel.native.tasks_lib.beads import TaskShown
from steuermaschine_heinzel.native.why import CheckState, PullRequestWhy


def pr(number=7, red=()):
    return PullRequestWhy(number=number, state="OPEN", checks=[CheckState(name=n, latest="FAILURE" if n in red else "SUCCESS") for n in ("CI OK", "merge-gate")],
                          why="x")


@pytest.fixture
def reads(monkeypatch):
    calls = []
    monkeypatch.setattr(why_subject, "world", lambda: SimpleNamespace(repo="o/r", gh=SimpleNamespace(try_json=lambda argv, timeout=30: (calls.append(argv) or [{"number": 9}], ""))))
    monkeypatch.setattr(why_subject, "explain", lambda w, n: pr(n, red={7: ("CI OK", "merge-gate"), 8: ()}.get(n, ())))
    monkeypatch.setattr(ci_read, "explain_ci", lambda w, n: CiWhy(target=n, kind="run" if n > 99999 else "pr", cause=f"cause {n}"))
    monkeypatch.setattr(why_subject.rejudge, "sonar_head", lambda n, repo="": (_ for _ in ()).throw(RuntimeError("sonar down")))
    monkeypatch.setattr(why_subject, "about", lambda version: why_subject.stage.About(version=version))
    monkeypatch.setattr(why_subject.queue, "queue_why", lambda: QueueWhy(queued=[], merge_freeze=False, lines=["queue: empty"]))
    monkeypatch.setattr(why_subject.release_read, "release_status", lambda line=False: ReleaseStatus(active=True, version="0.9.55", lines=["release 0.9.55: tag"]))
    return calls


def why(tmp_path, *args):
    return invoke(app_runtime(tmp_path), ["why", *args])


def test_a_pr_with_red_checks_adds_the_ci_cause_and_sonar(tmp_path, reads):
    out = why(tmp_path, "7").stdout
    assert "CI\n  CAUSE    cause 7" in out and "SONAR    unknown: RuntimeError: sonar down" in out
    green = why(tmp_path, "8").stdout
    assert "CAUSE" not in green and "SONAR" not in green


def test_a_run_a_version_a_branch_and_nothing_named(tmp_path, reads):
    assert why(tmp_path, "44934734258").stdout.startswith("CAUSE    cause 44934734258")
    assert why(tmp_path, "v0.9.55").stdout == "release 0.9.55: tag\n"
    assert why(tmp_path, "0.9.54").stdout.splitlines()[:2] == ["v0.9.54: nothing is tagged or published under this number", "v0.9.54 is not in flight; the release in flight is v0.9.55:"]
    assert why(tmp_path, "fix/topic").stdout.startswith("PR 9 ") and reads[-1][:6] == ["pr", "list", "-R", "o/r", "--head", "fix/topic"]
    assert why(tmp_path).stdout == "QUEUE\n  queue: empty\nRELEASE\n  release 0.9.55: tag\n"


def test_a_full_pr_url_reads_the_repository_it_names(tmp_path, reads, monkeypatch):
    from steuermaschine_heinzel.native.admission_lib.identity import CORE, PLUGINS
    from steuermaschine_heinzel.native.go_lib import probes

    seen = []
    monkeypatch.setattr(why_subject, "world", lambda: probes.World(commands=None, clock=None, state_dir=tmp_path, core="", repo=CORE))
    monkeypatch.setattr(why_subject, "explain", lambda w, n, key=None: seen.append(("explain", w.repo, n, key)) or pr(n, red=("CI OK", "merge-gate")))
    monkeypatch.setattr(ci_read, "explain_ci", lambda w, n: seen.append(("ci", w.repo, n)) or CiWhy(target=n, kind="pr", cause=f"cause {n}", next=f"sm ci faillog {n}"))
    url = f"https://github.com/{PLUGINS}/pull/38"
    out = why(tmp_path, url).stdout
    assert seen == [("explain", PLUGINS, 38, "plugins #38"), ("ci", PLUGINS, 38)]
    assert f"NEXT     sm ci watch {url}" in out and "sm ci faillog 38" not in out and "SONAR" not in out  # the merge gate is Core's
    seen.clear()
    core = why(tmp_path, f"https://github.com/{CORE}/pull/7/checks").stdout  # the core repository's URL: as the bare number
    assert seen == [("explain", CORE, 7, None), ("ci", CORE, 7)] and "SONAR    unknown" in core and "sm ci faillog 7" in core
    assert why_subject.kind("https://github.com/o/r/pull/x") == "branch" and why_subject.kind(url) == "url"
    monkeypatch.setattr(why_subject, "world", lambda: probes.World(commands=None, clock=None, state_dir=tmp_path, core="", repo=CORE,
                                                                   settings={"sonar_projects": {PLUGINS: "plugins_key"}}))
    asked = []
    monkeypatch.setattr(why_subject.rejudge, "sonar_head", lambda n, repo="": asked.append((n, repo)) or (_ for _ in ()).throw(RuntimeError("sonar down")))
    assert "SONAR    unknown" in why(tmp_path, url).stdout and asked == [(38, PLUGINS)]  # 8n51: a repository with its own Sonar project


@pytest.fixture
def reviewed_release(tmp_path, monkeypatch):
    from steuermaschine_heinzel import state
    from steuermaschine_heinzel.native.release_lib import exact_queue

    # The runner's actual files, with its root confined to this fixture.
    root = tmp_path / "release-state"
    holds = root / "release-holds"
    holds.mkdir(parents=True)
    monkeypatch.setattr(state, "root", lambda: root)
    token = "d" * 32
    hold = holds / token
    hold.write_text("0.9.55")
    receipt = root / "release.json"
    receipt.write_text(json.dumps({"version": "0.9.55", "merge_route": exact_queue.MODE, "freeze_token": token}))
    release = why_subject.release_read
    monkeypatch.setattr(release, "release_status", lambda line=False: ReleaseStatus(
        active=True, ci_chain=["hosted Release: queued"], lines=["no release in flight", "hosted Release: queued"]))
    monkeypatch.setattr(why_subject, "stage_table", lambda _version: [])

    head = "a" * 40
    pr_row = {"number": 962, "state": "OPEN", "headRefOid": head, "isCrossRepository": False,
              "baseRefName": "main", "title": "chore(release): v0.9.55"}
    run = Run(id="100001", status="completed", conclusion="failure", branch="release/v0.9.55",
              event="pull_request", workflow="CI", head=head)
    older_head = run.model_copy(update={"id": "100002", "head": "b" * 40, "created": "later"})
    hub = SimpleNamespace(gh=SimpleNamespace(try_json=lambda argv: ([pr_row], "")),
                          runs=lambda **kwargs: RunList(runs=[older_head, run]),
                          jobs=lambda _id: RunJobs(run=run.id, failed=["candidate test"]))
    monkeypatch.setattr(release, "github", lambda: hub)
    return receipt, hold, hub


def test_why_version_reports_reviewed_queue_hold_and_exact_failed_ci(tmp_path, reviewed_release):
    receipt, hold, _ = reviewed_release
    saved = receipt.read_bytes(), hold.read_bytes()
    result = why(tmp_path, "v0.9.55")
    assert result.exit_code == 0
    out = result.stdout
    assert "v0.9.55: local reviewed release queue" in out
    assert "release-owned hold: present" in out and "PR #962 open" in out
    assert "candidate CI run 100001 attempt 1: failure" in out and "candidate test" in out
    assert "sm release candidate 100001" in out and "hosted Release: queued" in out
    assert "100002" not in out and "no release in flight" not in out
    assert (receipt.read_bytes(), hold.read_bytes()) == saved


def test_why_version_preserves_missing_inconsistent_and_nonmatching_release_state(tmp_path, reviewed_release):
    receipt, hold, _ = reviewed_release
    assert "local reviewed release queue" not in why(tmp_path, "0.9.56").stdout
    hold.write_text("0.9.56")
    assert "not a regular file owned by this version" in why(tmp_path, "0.9.55").stdout
    receipt.unlink()
    out = why(tmp_path, "0.9.55").stdout
    assert "release receipt is missing while a snapshot hold is active" in out and "no release in flight" not in out
    assert hold.read_text() == "0.9.56"


def test_why_version_reports_reviewed_resume_command_on_first_attempt_green(tmp_path, reviewed_release):
    _, _, hub = reviewed_release
    runs = hub.runs().runs
    runs[1].conclusion = "success"
    hub.runs = lambda **kwargs: RunList(runs=runs)
    assert "NEXT     sm release resume 0.9.55 --snapshot-acceptance --reviewed-queue" in why(tmp_path, "0.9.55").stdout


def test_why_version_refuses_to_report_ci_for_a_moved_reviewed_head(tmp_path, reviewed_release, monkeypatch):
    from steuermaschine_heinzel.native.release_lib import exact_queue

    candidate = exact_queue.Candidate("0.9.55", "d" * 32, 962, "b" * 40, "c" * 40, "e" * 40, 100002)
    monkeypatch.setattr(exact_queue, "read_candidate", lambda _version, _token: candidate)
    out = why(tmp_path, "0.9.55").stdout
    assert "current PR or head differs from the recorded exact candidate" in out and "candidate CI run" not in out


def test_why_version_uses_opened_pr_pin_and_accepts_the_ci_run_name(tmp_path, reviewed_release):
    receipt, _, hub = reviewed_release
    data = json.loads(receipt.read_text())
    run = hub.runs().runs[1]
    run.workflow = f"CI {'c' * 40}"
    data["release_pr_opened"] = {"pr": 962, "head": run.head, "at": "2026-11-25T14:00:00Z"}
    receipt.write_text(json.dumps(data))
    assert "candidate CI run 100001 attempt 1: failure" in why(tmp_path, "0.9.55").stdout

    data["release_pr_opened"]["pr"] = 964
    receipt.write_text(json.dumps(data))
    out = why(tmp_path, "0.9.55").stdout
    assert "differs from the recorded release PR pin" in out and "candidate CI run" not in out


def test_nothing_named_keeps_what_could_be_read(tmp_path, reads, monkeypatch):
    monkeypatch.setattr(why_subject.queue, "queue_why", lambda: (_ for _ in ()).throw(Refuse("no queue state")))
    out = why(tmp_path).stdout
    assert "UNKNOWN  queue: no queue state" in out and "release 0.9.55: tag" in out


def test_a_bead_or_a_branch_without_a_slash(tmp_path, reads, monkeypatch):
    monkeypatch.setattr(why_subject.beads.Tracker, "show", lambda self, bead: TaskShown(bead=bead, text="the bead"))
    assert why(tmp_path, "lb7p").exit_code == 0
    monkeypatch.setattr(why_subject.beads.Tracker, "show", lambda self, bead: (_ for _ in ()).throw(RuntimeError("no bead")))
    assert why(tmp_path, "topic").stdout.startswith("PR 9 ")
    monkeypatch.setattr(why_subject, "world", lambda: SimpleNamespace(repo="o/r", gh=SimpleNamespace(try_json=lambda argv, timeout=30: ([], ""))))
    gone = why(tmp_path, "nothing")
    assert gone.exit_code == 2 and "no PR number, version, run id, branch or bead" in gone.stderr
    assert why(tmp_path, "fix/none").exit_code == 1


def test_why_main_reads_mains_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(why_subject.ci_evidence, "ci_main", lambda: TaskShown(bead="main", text="main green"))
    assert why(tmp_path, "main").exit_code == 0


def test_ship_pr_needs_live_and_queues_through_the_old_ship(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ship, "head_ship", lambda **kw: seen.append(kw) or HeadResult(action="ship", target=kw["pr"], verdict="queued", lines=["queued 801"]))
    rt = app_runtime(tmp_path)
    dry = invoke(rt, ["ship", "801"])
    assert dry.exit_code == 2 and "sm ship 801 --live" in dry.stderr and not seen
    done = invoke(rt, ["--format", "json", "ship", "801", "--live", "--set", "reviewed=review: FILE"])
    doc = json.loads(done.stdout)
    assert done.exit_code == 0 and doc["pr"] == 801 and doc["status"] == "queued" and seen[0]["reason"] == "review: FILE"


def test_ship_of_another_repository_opens_its_pr_through_the_old_route(tmp_path, monkeypatch):
    c = FakeCommands()
    c.on(["git", "-C", "/wt", "remote", "get-url", "origin"], Result(0, "git@github.com:helmut-hoffer-von-ankershoffen/heinzel-plugins.git\n"))
    c.on(["git", "-C", "/wt", "log", "--no-merges", f"--format=%s{prepare.FIELD}%b{prepare.RECORD}", "origin/main..HEAD"],
         Result(0, f"fix(audio): louder{prepare.FIELD}{prepare.RECORD}"))  # the commits of the branch: the title is derived from them
    c.on([*plugin_gallery.FROZEN, "screenshots-check", "--all", "--json"], Result(0, '{"ok": true, "fresh": [], "stale": [], "failed": []}\n'))  # every gallery fresh
    seen = []
    monkeypatch.setattr(ship, "head_pr", lambda **kw: seen.append(kw) or HeadResult(action="pr", target="x", verdict="queued", lines=["opened PR #38"]))
    out = invoke(app_runtime(tmp_path, c), ["--format", "json", "ship", "/wt", "--live", "--set", "bead=abc"])
    doc = json.loads(out.stdout)
    assert doc["pr"] == 38 and doc["phase"] == "helmut-hoffer-von-ankershoffen/heinzel-plugins: queued" and seen[0]["title"] == "fix(audio): louder" and seen[0]["bead"] == "abc"
    assert seen[0]["live"] is True


def test_ship_of_another_repository_needs_a_title(tmp_path, monkeypatch):
    c = FakeCommands()
    c.on(["git", "-C", "/wt", "remote", "get-url", "origin"], Result(0, "https://github.com/helmut-hoffer-von-ankershoffen/heinzel-plugins\n"))
    c.on(["git", "-C", "/wt", "log", "-1", "--format=%s"], Result(1, ""))
    out = invoke(app_runtime(tmp_path, c), ["ship", "/wt"])
    assert out.exit_code == 2 and "no title" in out.stderr
    assert ship_driver.other_repo(SimpleNamespace(providers=SimpleNamespace(commands=c)), "/elsewhere") is None


def test_review_sonar_is_the_old_closure_for_one_pr(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ci_ops, "ci_sonar_close", lambda **kw: seen.append(kw) or ci_ops.SonarClose(live=False, project="p", pull_request=kw["pull_request"], open_before=0))
    out = invoke(app_runtime(tmp_path), ["review", "sonar", "485", "--issue", "A,B", "--issue", "C"])
    assert out.exit_code == 0 and seen == [{"config": None, "apply": False, "pull_request": 485, "issue": ["A", "B", "C"]}]


def test_alarm_list_adds_the_asks_and_with_check_the_deadlines(tmp_path, monkeypatch):
    monkeypatch.setattr(alarm, "alarm_check", lambda: Alarms(checked=True, alarms=[AlarmRow(level="WARN", key="k", text="slow")]))
    monkeypatch.setattr(alarm, "owner_asks", lambda: ["message 1"])
    monkeypatch.setattr(alarm, "deadlines", lambda: ["ACTION: crash"])
    out = invoke(app_runtime(tmp_path), ["alarm", "list", "--check"]).stdout
    assert out == "WARN slow [since ?; key k]\nASKS\n  message 1\nDEADLINES\n  ACTION: crash\n"


def test_the_asks_and_the_deadlines_degrade(monkeypatch):
    from steuermaschine_heinzel.native import tick
    from steuermaschine_heinzel.native.asks_lib import asks

    monkeypatch.setattr(asks, "audit", lambda *a: (_ for _ in ()).throw(FileNotFoundError("none")))
    assert alarm.owner_asks() == []
    monkeypatch.setattr(asks, "audit", lambda *a: (_ for _ in ()).throw(ValueError("broken")))
    assert alarm.owner_asks() == ["unknown: ValueError: broken"]
    monkeypatch.setattr(asks, "audit", lambda *a: SimpleNamespace(messages=[1], open=[], render=lambda: ["one", ""]))
    assert alarm.owner_asks() == ["one"]
    from steuermaschine.native import NativeCommand, NativeRuntime, using

    quiet = NativeCommand("tick", lambda raw=False: SimpleNamespace(render=lambda: ["OK quiet", "ACTION: x"]), "")
    with using(NativeRuntime(None, {}, None, commands=lambda: [quiet])):
        assert alarm.deadlines() == ["ACTION: x"]
    broken = NativeCommand("tick", lambda raw=False: (_ for _ in ()).throw(OSError("gone")), "")
    with using(NativeRuntime(None, {}, None, commands=lambda: [broken])):
        assert alarm.deadlines() == ["unknown: OSError: gone"]
    assert tick.tick


# ----------------------------------------------------------------------------- sm release VERSION
def test_release_refuses_a_typo_and_a_version_that_is_neither_current_nor_next(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import release_drive, release_read

    ran = []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ran.append(kw) or SimpleNamespace(render=lambda: ["ran"], exit_code=0, model_dump=lambda **k: {}))
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    c = FakeCommands()
    c.on(["gh", "release", "list"], Result(0, json.dumps([{"tagName": "v0.9.53"}, {"tagName": "v0.9.52"}, {"tagName": "nightly"}])))
    rt = app_runtime(tmp_path, c)
    typo = invoke(rt, ["release", "0.9.5x"])
    assert typo.exit_code == 2 and "'0.9.5x' is no version" in typo.stderr and not ran
    far = invoke(rt, ["release", "0.9.80"])
    assert far.exit_code == 2 and "0.9.53, 0.9.54, 0.10.0" in far.stderr and "sm release drive 0.9.54" in far.stderr and not ran
    assert release_drive.allowed("", "") == [] and release_drive.released([]) == ""


def test_release_runs_the_driver_for_the_next_version_and_patch(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import release_drive, release_read

    monkeypatch.setattr(release_read, "release_status", lambda line=False: (_ for _ in ()).throw(Refuse("unreadable")))
    for version in ("0.9.54", "patch"):
        release_drive.guard(version, [{"tagName": "v0.9.53"}], "")
    release_drive.guard("0.9.60", [{"tagName": "v0.9.53"}], "0.9.60")  # the release in flight
    with pytest.raises(release_drive.Wait):
        release_drive.guard("0.9.54", None, "")
    seen = []
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: seen.append(kw) or "ran")
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=lambda argv: [{"tagName": "v0.9.53"}]))
    assert release_drive.release_drive(version="0.9.54", absorb=False) == "ran" and release_drive.release_drive(version="9.9.9", absorb=True) == "ran"
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=lambda argv: (_ for _ in ()).throw(RuntimeError("down"))))
    with pytest.raises(release_drive.Wait):
        release_drive.release_drive(version="0.9.54", absorb=False)


# ----------------------------------------------------------------------------- the working files in the journals
def test_mirror_puts_every_piece_into_its_subjects_journal_and_the_view_gives_it_back(tmp_path):
    from steuermaschine.subjects import Journals
    from steuermaschine_heinzel.native import journal_view

    files = tmp_path / "state"
    (files / "release").mkdir(parents=True)
    (files / "train").mkdir()
    (files / "queue.json").write_text(json.dumps({"items": [{"key": "801", "status": "queued"}, {"no": "key"}], "blocked": "main red"}))
    (files / "release" / "v0.9.53.json").write_text(json.dumps({"finished": True, "accepted": True}))
    (files / "train" / "v0.9.54.json").write_text(json.dumps({"version": "0.9.54", "phase": "cut"}))
    (files / "release.json").write_text(json.dumps({"version": "0.9.54", "step": "tag"}))
    (files / "alarm.json").write_text(json.dumps({"stall:801": {"cls": "ALERT", "text": "stall"}}))
    j = Journals(tmp_path / "journals")
    changed = journal_view.mirror(j, files, 1.0)
    assert "pr/801 queue" in changed and "version/0.9.54 train" in changed and journal_view.mirror(j, files, 2.0) == []
    view, old = journal_view.View(j), journal_view.Files(files)
    for name in ("queue_state", "merge_frozen", "hold_files", "active_trains", "release_tails", "release_receipt", "accepted_versions", "dropped_candidates", "alarm_state"):
        got, want = getattr(view, name)(), getattr(old, name)()
        assert (got == want) if name != "queue_state" else (got["items"] == [i for i in want["items"] if "key" in i] and got["blocked"] == "main red"), name
    assert view.release_holds() == []
    (files / "queue.json").write_text(json.dumps({"items": []}))
    journal_view.mirror(j, files, 3.0)
    assert view.queue_state()["items"] == [] and journal_view.mirror(None, files, 4.0) == []
    empty = journal_view.View(Journals(tmp_path / "none"))
    assert empty.queue_state()["readable"] is False and empty.release_receipt() is None and empty.alarm_state() == {}
    (files / "alarm.json").write_text("{")  # unreadable: the journal keeps the last good one
    journal_view.mirror(j, files, 5.0)
    assert view.alarm_state() == {"stall:801": {"cls": "ALERT", "text": "stall"}}


def test_mirrored_commands_never_fail_on_the_mirror(monkeypatch, capsys):
    from steuermaschine_heinzel.native import journal_view

    monkeypatch.setattr(journal_view, "mirror_now", lambda: (_ for _ in ()).throw(OSError("disk")))
    assert journal_view.mirrored(lambda x: x + 1)(1) == 2
    assert "subject journals were not updated (OSError: disk)" in capsys.readouterr().err


def test_go_reads_the_queue_from_the_journals(tmp_path):
    from steuermaschine.subjects import Journals
    from steuermaschine_heinzel.native import journal_view
    from steuermaschine_heinzel.native.go_lib import probes

    j = Journals(tmp_path / "journals")
    j.append("pr", "801", "queue", {"key": "801", "status": "queued", "added": 5}, 1.0)
    j.append("branch", "main", "queue", {"keys": ["801"], "blocked": ""}, 1.0)
    w = SimpleNamespace(journals=j, state_dir=tmp_path / "nothing", now=lambda: 10.0, settings={}, gh_json=lambda *a, **k: [], repo="o/r", requests=[])
    assert isinstance(journal_view.source(w), journal_view.View)
    assert probes.probe_alarms(w) == {} and probes.probe_receipts(w) == [] and probes.probe_holds(w)["files"] == []
    assert probes.probe_release(w) == {"active": None, "latest_accepted": None, "dropped": [], "build": {}}


def test_the_plugin_brings_its_state_into_the_journals_at_migrate_state(tmp_path):
    from steuermaschine.subjects import JournalStore
    from steuermaschine_heinzel.plugin import plugin

    store = JournalStore(tmp_path)
    (tmp_path / "dash").mkdir()
    (tmp_path / "dash" / "queue.json").write_text(json.dumps({"items": [{"key": "9", "status": "queued"}]}))
    lines = plugin.sm_journal_migrate(SimpleNamespace(store=store, clock=SimpleNamespace(now=lambda: 1.0)), {"legacy_state_dir": str(tmp_path / "dash")})
    assert "pr/9 queue" in lines


def test_note_goes_to_the_log_of_the_day_not_the_tracking_document(tmp_path):
    doc = tmp_path / "AGENTS.md"
    doc.write_text("# Doc\n")
    rt = app_runtime(tmp_path, coord_document=str(doc), coord_log_dir=str(tmp_path / "log"))
    out = invoke(rt, ["--format", "json", "note", "0.9.54 dropped"])
    path = Path(json.loads(out.stdout)["document"])
    assert out.exit_code == 0 and path.parent == tmp_path / "log" and "0.9.54 dropped" in path.read_text() and doc.read_text() == "# Doc\n"


def test_the_driver_writes_its_own_gap_note_for_exit_1_and_70_and_runs_the_ios_stage_after_accepted(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import release, release_drive, release_read
    from steuermaschine_heinzel.native.release import ReleaseRun

    notes, stages = [], []
    monkeypatch.setattr(release_read, "release_status", lambda line=False: ReleaseStatus(active=False))
    monkeypatch.setattr(release.journal, "note", lambda text: notes.append(text))
    monkeypatch.setattr(release_drive, "world", lambda: SimpleNamespace(repo="o/r", gh_json=lambda argv: [{"tagName": "v0.9.53"}]))
    monkeypatch.setattr(release_drive.release_ios, "stage", lambda w, v: stages.append(v) or ["IOS-OK"])
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ReleaseRun(action="resume", version="0.9.54", exit=1, stopped="compose failed"))
    release_drive.release_drive(version="0.9.54", absorb=False)
    assert notes == ["sm gap: `sm release drive 0.9.54` exited 1: compose failed"] and not stages
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        release_drive.release_drive(version="0.9.54", absorb=False)
    assert notes[-1] == "sm gap: `sm release drive 0.9.54` exited 70: RuntimeError: boom"
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ReleaseRun(action="resume", version="0.9.54", exit=75, stopped="WAITING"))
    release_drive.release_drive(version="0.9.54", absorb=False)
    assert len(notes) == 2  # exit 75 is not a gap
    ok = ReleaseRun(action="resume", version="0.9.54", exit=0, finished=True, accepted=True)
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: ok)
    assert release_drive.release_drive(version="0.9.54", absorb=False).ios == ["IOS-OK"] and stages == ["0.9.54"]
    # The driver asks the resume to start the iOS build at publish (IOS_AT_PUBLISH), also without --live; lines it brings are kept.
    asked = []
    built = ReleaseRun(action="resume", version="0.9.54", exit=0, finished=True, accepted=True, ios=["IOS-OK at publish"])
    monkeypatch.setattr(release_drive, "release_resume", lambda **kw: asked.append(release_drive.IOS_AT_PUBLISH.get()) or built)
    assert release_drive.release_drive(version="0.9.54", absorb=False).ios == ["IOS-OK at publish"] and stages == ["0.9.54"]
    assert asked == [True] and release_drive.IOS_AT_PUBLISH.get() is False


def test_a_resume_that_was_typed_writes_its_own_gap_note(monkeypatch):
    """A final or a tag replacement leaves main frozen when it stops: nobody heard of it when `sm release resume` was typed."""
    from steuermaschine_heinzel.native import release
    from steuermaschine_heinzel.native.release import ReleaseRun

    notes, ends = [], []

    @release.gap_noted("release resume")
    def resume(version, **options):
        end = ends[0]
        if isinstance(end, Exception):
            raise end
        return ReleaseRun(action="resume", version=version, **end)

    monkeypatch.setattr(release.journal, "note", notes.append)
    for end, note in (({"exit": 0}, ""), ({"exit": 75, "stopped": "WAITING"}, ""), (Refuse("no such release", "", code=2), ""),
                      ({"exit": 1, "stopped": "compose failed"}, "exited 1: compose failed"),
                      ({"exit": 1, "lines": ["ok   tag"], "live": ["NOT-LIVE: 0.9.53 runs", " "]}, "exited 1: NOT-LIVE: 0.9.53 runs"),
                      ({"exit": 1}, "exited 1: no reason shown"), (Refuse("the records checkout is unset", "", code=1), "exited 1: the records checkout is unset"),
                      (RuntimeError("boom"), "exited 70: RuntimeError: boom")):
        ends[:], notes[:] = [end], []
        with pytest.raises(type(end)) if isinstance(end, Exception) else contextlib.nullcontext():
            resume("0.9.54")
        assert notes == ([f"sm gap: `sm release resume 0.9.54` {note}"] if note else [])
    monkeypatch.setattr(release.journal, "note", lambda text: (_ for _ in ()).throw(OSError("full")))
    ends[:] = [{"exit": 1}]
    assert resume("0.9.54").exit == 1  # a log that cannot be written changes nothing


def test_status_waits_for_a_promote_only_when_it_writes():
    from steuermaschine_heinzel.native import status

    command = status.status.__sm_native__
    assert command.writes and command.writes_if == "write"  # the snapshot producer reads `status --runners` all day, also during a promote
    assert "write" in inspect.signature(status.status).parameters
