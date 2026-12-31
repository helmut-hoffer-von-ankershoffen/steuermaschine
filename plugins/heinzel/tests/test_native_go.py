"""go, native. fixtures/go/go-real-state.json is a real state recorded on 2026-11-12, go-matrix.json what the old tool
decided on made-up ones. No test here starts a process or reads the network."""

import json
import re
from pathlib import Path
from typing import ClassVar

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import go as go_mod
from steuermaschine_heinzel.native.go_lib import decide as rules
from steuermaschine_heinzel.native.go_lib import legacy, probes
from steuermaschine_heinzel.native.go_lib.words import Words, q
from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.plugin import plugin
from steuermaschine_heinzel.toolmap import ROWS

FIXTURES = Path(__file__).parent / "fixtures" / "go"
MAIN = "437bb247d164d5c5140e5acab1518ba6ea54bb3e"
HEAD = "e9c943810ea75cfad155a431a2f168b2a9559828"
NOW = 1_800_000_000
OLD = re.compile(r"(?<![\w./-])hz-[a-z]")  # an old tool name as a word (a state file name does not match)


class OldWords(Words):
    """The spelling of the old tool, for byte-for-byte parity of the decision."""

    TRAPS: ClassVar = {  # texts that say today what is true today; the choice of the trap is what the recording proves
        "batch": "Batch plan trap: pre-open plans prepared at one main are valid for the FIRST merge only; "
                 "after any merge every other prepared packet is stale and must be rebuilt on the new main.",
        "cycle": "Every correction costs a full cycle (new head, new packet, review, apply, 25 min CI): "
                 "read every failing check before changing the head, and change it once.",
    }

    def trap(self, key):
        text = self.TRAPS.get(key) or super().trap(key)
        return (text.replace("`sm queue why`", "`hz-queue why`").replace("only sm mini verify proves", "only hz-verify-mini proves")
                .replace("`sm focus done`", "`hz-go focus done`").replace("sm review sonar handles", "hz-sonar-close handles"))

    def drop(self, version):
        return f"hz-release {version} --drop-candidate"

    def ci_why(self, run):
        return f"hz-ci-cause {run}"

    def release_status(self):
        return "hz-release-status"

    def main_evidence(self):
        return "hz-main-evidence"

    def verify_mini(self, version):
        return f"hz-verify-mini --minimum {version}"

    def go(self):
        return "hz-go"

    def queue_why_pr(self, number):
        return f"hz-why {number}"

    def queue_tick(self):
        return "the hz-queue tick (launchd, every 5 min)"

    def sonar(self, number):
        return (f"curl -fsS 'https://sonarcloud.io/api/issues/search?componentKeys=helmut-hoffer-von-ankershoffen_heinzel&pullRequest={number}&resolved=false&ps=100'"
                " | jq -r '.issues[] | [.key, .type, .severity, .rule, (.component | sub(\"^[^:]*:\"; \"\")), (.line // \"-\"), .message] | @tsv'")

    def faillog(self, target):
        return f"hz-faillog {target}"

    def ship(self, number):
        return f"hz-ship {number}"

    def focus(self, verb, worktree=None, entry=None):
        return f"hz-go focus {verb}" + (f" {q(worktree)}" if worktree is not None else "")

    def cut(self, version=""):
        return "hz-train tick --now"

    def alarm_ack(self, key):
        return f"hz-alarm ack {q(key)}"


def renamed(doc):
    """Adapt legacy fixtures to explicit inventory scope and current command names."""
    # Legacy fixtures model complete inventories; make that premise explicit.
    recent = doc["state"].get("runs")
    doc["state"]["active_runs"] = {"complete": isinstance(recent, list), "runs": [r for r in recent if r.get("status") in rules.ACTIVE] if isinstance(recent, list) else []}
    return doc


def recorded(name):
    return renamed(json.loads((FIXTURES / name).read_text()))


def old_shape(decision):
    """Without the STATE lines: they say today what the old tool did not know, and leave out what nobody can use."""
    return {k: v for k, v in decision.items() if k not in ("also_items", "facts")}


def old_lines(decision):
    return "\n".join(rules.render({**decision, "facts": []}))


# ------------------------------------------------------------------ parity with the old tool
def test_the_decisions_of_the_old_tools_own_test_file_are_reproduced_byte_for_byte():
    # Recorded 2026-11-12: every decide() call of the old tool's tests, with its state, time, decision and text. The cases
    # that needed a packet, a receipt, a process, a rehearsal or the old way to drop a candidate went with that code.
    matrix = [renamed(doc) for doc in json.loads((FIXTURES / "go-matrix.json").read_text())]
    assert len(matrix) == 17 and len({doc["decision"]["kind"] for doc in matrix}) >= 10
    for n, doc in enumerate(matrix):
        mine = rules.decide(doc["state"], doc["now"], OldWords())
        assert ("active runs unknown" in mine["facts"][0]) is not doc["state"]["active_runs"]["complete"], n
        assert old_shape(mine) == old_shape(doc["decision"]) and old_lines(mine) == old_lines(doc["decision"]), (n, doc["decision"]["kind"])


def test_no_decision_of_the_matrix_names_an_old_tool_in_sm_words():
    for n, doc in enumerate(renamed(d) for d in json.loads((FIXTURES / "go-matrix.json").read_text())):
        text = "\n".join(go_mod.report(doc["state"], doc["now"]).render())
        assert not OLD.search(text), (n, OLD.search(text), text)


def test_a_real_state_is_decided_in_sm_words():
    doc = renamed(json.loads((FIXTURES / "go-real-state.json").read_text()))
    report = go_mod.report(doc["state"], doc["now"])
    text = "\n".join(report.render())
    assert not OLD.search(text), OLD.search(text)
    assert report.kind == "focus-local" and report.next == "sm ship '~/Code/heinzel-e2e-details'"
    assert report.aside == ["PR #630 (feat/audio-halo-swarm a18d5f62e) conflicts with main", "PR #585 (ci/affected-selector 017a00b0b) conflicts with main"]
    assert [a.phase for a in report.also] == ["backlog: PR #690 (fix/cgdn-prerelease-hold cb15803c6) every check green but BLOCKED -> sm why 690",
                                              "backlog: PR #784 (feat/py-bundle-0912b 45654064e) red: Focused tests (python), CI OK, coverage-floor -> sm why 784"]


# ------------------------------------------------------------------ pure decisions
def run_row(run_id, branch="main", status="completed", conclusion="success", sha=MAIN, workflow="CI", event="push"):
    return {"databaseId": run_id, "headBranch": branch, "headSha": sha, "status": status, "conclusion": conclusion, "workflowName": workflow, "event": event}


def pr_row(number, branch="fix/x", head="a" * 40, merge="CLEAN", checks=(("CI OK", "COMPLETED", "SUCCESS"),), draft=False):
    return {"number": number, "title": "t", "headRefName": branch, "headRefOid": head, "isDraft": draft, "mergeStateStatus": merge,
            "statusCheckRollup": [{"name": n, "status": s, "conclusion": c} for n, s, c in checks]}


def state(**over):
    base = {"main": {"sha": MAIN}, "runs": [run_row(1)], "prs": [], "releases": {"latest": "0.9.39"},
            "queue": {"queued": [], "freeze": False, "verdict": "nothing queued", "main_runs": [], "added": {}}, "train": {"trains": [], "tails": []},
            "release": {"active": None, "dropped": []}, "holds": {"files": [], "prs": {}},
            "mini": {"cli": "0.9.39", "live": None, "live_ok": None}, "since_tag": {"count": 0}}
    result = {**base, **over}
    recent = result["runs"]
    result.setdefault("active_runs", {"complete": isinstance(recent, list), "runs": [r for r in recent if r.get("status") in rules.ACTIVE] if isinstance(recent, list) else []})
    return result


def focus(**over):
    return {"worktree": "/wt", "for": "0.9.40", "note": "", "head": HEAD, "branch": "fix/e2e", "subject": "s", "dirty": False, "prs": [], **over}


def test_go_shows_the_installed_candidate_when_its_final_is_published():
    report = rules.decide(state(mini={"cli": "0.9.39rc2"}), NOW)
    assert report["kind"] == "published-not-live" and "Mini still on 0.9.39rc2" in report["phase"]
    assert rules.decide(state(mini={"cli": "0.9.40rc1"}), NOW)["kind"] == "idle"


def test_go_version_order_keeps_normalized_tags_and_missing_focus_targets():
    key = rules.version_key
    assert key("") == key("None") < key("0.0.0")
    assert key("0.9.38") < key("v0.9.39rc2") < key("0.9.39rc10") < key("0.9.39") == key("v0.9.39")


def test_idle_and_cut_ready():
    assert rules.decide(state(), NOW)["kind"] == "idle"
    cut = rules.decide(state(since_tag={"count": 3}), NOW)
    assert cut["kind"] == "cut-ready" and cut["next"] == "sm release drive 0.9.40" and "Consumer pin" in cut["trap"]


def test_running_candidate_names_only_measured_recent_ci_times():
    running = run_row(10, "release/v0.9.40", "in_progress", None)

    def history(day, minutes):
        return {**run_row(day, f"release/v0.9.{day}"), "createdAt": f"2026-10-{day:02}T08:00:00Z",
                "updatedAt": f"2026-10-{day:02}T08:{minutes:02}:00Z"}

    def waiting(*rows):
        sample = state(prs=[pr_row(9, branch="release/v0.9.40")], runs=[running, *rows],
                       release_times=rules.durations(list(rows), cut=False))
        return rules.decide(sample, NOW)["waiting"]

    sample = [history(4, 17), history(2, 20)]
    other = history(9, 55)
    ignored = [{**other, key: value} for key, value in (
        ("headBranch", "main"), ("headBranch", "release/validate"), ("workflowName", "Publish"),
        ("status", "queued"), ("conclusion", "cancelled"),
        ("createdAt", None), ("updatedAt", "bad"), ("updatedAt", other["createdAt"]))]
    assert waiting(*ignored, *sample) == waiting() == "candidate CI run 10; watch with sm release status"
    assert "median 17 min over 3 runs" in waiting(*sample, history(3, 5))
    short = [{**history(i, 2), "headBranch": f"release/v1.0.0rc{i}",
              "updatedAt": f"2026-10-{i:02}T08:00:25Z"} for i in range(1, 5)]
    assert "median 25 s over 4 runs" in waiting(*short)
    # The oldest, slow run is outside the five most recent, regardless of list order.
    assert "median 17 min over 5 runs" in waiting(history(1, 50), history(6, 32), *sample, history(5, 6), history(3, 5))


def test_candidate_history_survives_a_busy_repository(monkeypatch):
    monkeypatch.setattr(probes.core_facts, "ci_file", lambda: "ci.yml")

    class History:
        repo = "org/core"

        def gh_json(self, args, timeout):
            assert timeout <= 10
            assert args[args.index("--status") + 1] == "completed"
            assert "updatedAt" in args[args.index("--json") + 1]
            limit = int(args[args.index("-L") + 1])
            workflow = args[args.index("--workflow") + 1]
            if workflow == "candidate.yml":
                return cuts[:limit]
            assert workflow == "ci.yml"
            return [*unrelated, *release][:limit]

    release = [{**run_row(day, f"release/v0.9.{day}"), "createdAt": f"2026-10-{day:02}T08:00:00Z",
                "updatedAt": f"2026-10-{day:02}T08:{8+day*2:02}:00Z"} for day in range(1, 6)]
    cuts = [{**row, "headBranch": "main", "workflowName": "Candidate"} for row in release]
    unrelated = [run_row(i, branch="main") for i in range(130, 9, -1)]
    active = run_row(205, "release/v0.9.40", "in_progress", None)
    for inventory in ({"unknown": "active probe timed out"}, {"complete": False, "runs": []}):
        sample = state(prs=[pr_row(9, branch="release/v0.9.40")], active_runs=inventory,
                       runs=[active, *unrelated[:56], *reversed(release[-3:])])
        assert rules.decide(sample, NOW)["waiting"] == "candidate CI run 205; watch with sm release status"
        probes.collect_times(History(), sample)
        assert "median 14 min over 5 runs" in rules.decide(sample, NOW)["waiting"]
    # The current timer cuts on main. These are a separate workflow, never mixed with release-branch CI.
    sample = state(runs=[{**active, "headBranch": "main", "workflowName": "Candidate"}])
    probes.collect_times(History(), sample)
    assert "Candidate build running (median 14 min over 5 runs)" in rules.decide(sample, NOW)["facts"]
    cuts = cuts[:2]
    probes.collect_times(History(), sample)
    assert "Candidate build running" in rules.decide(sample, NOW)["facts"]

    def offline(*args, **kw):
        raise RuntimeError("no run history")

    monkeypatch.setattr(History, "gh_json", offline)
    probes.collect_times(History(), sample)
    assert sample["cut_times"] == {"unknown": "no run history"}
    assert "Candidate build running" in rules.decide(sample, NOW)["facts"]
    quiet = state()
    probes.collect_times(History(), quiet)
    assert "cut_times" not in quiet and "release_times" not in quiet


def test_candidate_main_and_queue_phases():
    failed = rules.decide(state(prs=[pr_row(9, branch="release/v0.9.40")], runs=[run_row(1), run_row(5, branch="release/v0.9.40", conclusion="failure")]), NOW)
    assert failed["kind"] == "candidate-failed" and failed["next"] == "sm ci why 5" and failed["then"].endswith("sm release drop 0.9.40")
    red = rules.decide(state(runs=[run_row(2, conclusion="failure")]), NOW)
    assert red["kind"] == "main-red" and red["next"] == "sm why main"
    queue = {"queued": ["12"], "freeze": False, "verdict": "", "main_runs": [], "added": {"12": NOW - 40 * 60}}
    stalled = rules.decide(state(prs=[pr_row(12)], queue=queue), NOW)
    assert stalled["kind"] == "pr-queued-stalled" and stalled["next"] == "sm queue why 12"
    fresh = rules.decide(state(prs=[pr_row(12)], queue={**queue, "added": {"12": NOW - 60}}), NOW)
    assert fresh["kind"] == "pr-queued" and fresh["waiting"] == "the queue tick (launchd, every 5 min) to merge #12"
    batch = {**queue, "queued": ["12", "14", "20"], "batch": "20", "in_batch": ["12"], "added": dict.fromkeys(("12", "14", "20"), NOW - 40 * 60)}
    held = rules.decide(state(prs=[pr_row(12), pr_row(14)], queue=batch), NOW)
    assert held["kind"] == "pr-queued" and held["waiting"] == "the checks of #20" and "tested together in #20" in held["phase"]
    assert any("joins the next batch after #20" in line for line in held["also"])
    late = rules.decide(state(prs=[pr_row(12), pr_row(20)], queue=batch), NOW)  # the batch itself is late: that is a stall
    assert late["kind"] == "pr-queued-stalled" and late["next"] == "sm queue why 20"
    sonar = rules.decide(state(prs=[pr_row(13, head=HEAD, checks=(("SonarCloud Code Analysis", "COMPLETED", "FAILURE"),))]), NOW)
    assert "sm head sonar 13" in [sonar["next"], *sonar["also"]] or sonar["next"] == "sm head sonar 13"


def test_green_release_pr_still_waits_for_review_or_merge():
    branch = "release/v0.9.40"
    snap = state(prs=[pr_row(959, branch=branch, head=HEAD, merge="BLOCKED")],
                 runs=[run_row(1), run_row(9, branch=branch, sha=HEAD, event="pull_request")],
                 release={"active": {"version": "0.9.40", "merge_route": "reviewed-release-queue"}})
    d = rules.decide(snap, NOW)
    assert d["kind"] == "candidate-running"
    assert d["phase"] == "candidate v0.9.40 CI green; PR #959 awaits review or merge"
    assert d["next"] == "sm why 0.9.40"


def test_pending_tail_uses_positive_post_tag_evidence_and_leaves_next_cut_runnable():
    tail = {"trains": [], "tails": [], "active_tail": "0.9.40"}
    d = rules.decide(state(train=tail), NOW)
    assert d["kind"] == "release-tail" and d["next"] == "sm why 0.9.40"
    assert d["phase"] == "release v0.9.40 is past the tag; release tail pending"
    assert rules.decide(state(train=tail, since_tag={"count": 3}), NOW)["kind"] == "cut-ready"
    receipt = {"version": "0.9.40", "freeze_lifted_at": "2026-11-24T01:00:00Z"}
    assert rules.decide(state(release={"active": receipt}), NOW)["kind"] == "release-tail"


def test_green_branch_with_unreadable_merge_evidence_does_not_claim_tail():
    branch = "release/v0.9.40"
    snap = state(prs=rules.unknown("PR lookup failed"), train=rules.unknown("receipt unreadable"),
                 runs=[run_row(9, branch=branch, event="pull_request")], release={"active": {"version": "0.9.40"}})
    d = rules.decide(snap, NOW)
    assert d["phase"] == "candidate v0.9.40 CI green; merge or tag not verified"
    assert d["next"] == "sm why 0.9.40" and "prs: PR lookup failed" in d["unknown"]


def test_an_unknown_probe_is_named_and_the_decision_is_made_on_the_rest():
    d = rules.decide(state(prs=rules.unknown("gh exited 1: rate limit")), NOW)
    assert d["unknown"] == ["prs: gh exited 1: rate limit"] and d["kind"] == "idle"


def test_a_focus_head_that_is_only_local_is_shipped_next_and_a_running_ship_carries_it():
    d = rules.decide(state(focus=[focus()]), NOW)
    assert d["kind"] == "focus-local" and d["next"] == "sm ship /wt" and "local, unpushed (no validation run" in d["phase"]
    run = {"pipeline": "head.admit", "key": HEAD, "label": "fix/e2e", "arg": "/wt", "status": "running", "running": "check", "pid": 9, "phase": "the local check runs"}
    going = rules.decide(state(focus=[focus()], pipelines=[{**run, "alive": True}]), NOW)
    assert going["kind"] == "pipeline-running" and going["next"] is None and not going["also"]
    stopped = rules.decide(state(focus=[focus()], pipelines=[{**run, "alive": False}]), NOW)
    assert stopped["kind"] == "pipeline-interrupted" and "local, unpushed" in stopped["also"][0]


def make_world(tmp_path, commands=None, **settings):
    p = fake_providers(commands=commands or FakeCommands())
    return probes.World(commands=p.commands, clock=p.clock, state_dir=tmp_path / "state", core="/core", repo="o/r", settings=settings)






# ------------------------------------------------------------------ adopted state files and the sweep
def test_legacy_readers_fill_defaults_and_fail_closed_on_holds(tmp_path):
    assert legacy.queue_state(tmp_path)["items"] == [] and legacy.alarm_state(tmp_path) == {}
    assert not legacy.merge_frozen(tmp_path) and legacy.release_receipt(tmp_path) is None
    (tmp_path / "release-holds").write_text("not a directory")
    assert legacy.merge_frozen(tmp_path)  # a malformed hold blocks like an owned one
    (tmp_path / "queue.json").write_text(json.dumps({"items": [{"key": "7", "status": "queued", "added": 5}], "blocked": "merge freeze is on"}))
    assert legacy.queue_state(tmp_path)["blocked"] == "merge freeze is on"


def test_sentences_from_state_files_are_renamed_to_sm_commands_and_file_names_stay():
    text = "STALL #801 BLOCKED; hz-queue why | CANDIDATE run 5: 2 failed; hz-faillog 5 | hz-rehearse status --json | see ~/.cache/hz-queue.json | hz-alarm ack k"
    assert legacy.sweep(text, ROWS) == ("STALL #801 BLOCKED; sm queue why | CANDIDATE run 5: 2 failed; sm ci faillog 5 | the rehearse step status --json "
                                        "| see ~/.cache/hz-queue.json | sm alarm ack k")


def test_a_refused_ship_whose_pull_request_was_let_into_the_queue_is_no_next_step():
    refused = {"pipeline": "head.admit", "key": HEAD, "label": "fix/x", "arg": "/wt", "status": "refused", "phase": "pr refused: FLAG"}
    queue = {"queued": [], "freeze": False, "verdict": "", "main_runs": [], "added": {}}
    shown = [repr(rules.decide(state(prs=[pr_row(12, head=HEAD)], pipelines=[refused], queue={**queue, "queued": queued}), NOW)) for queued in ([], ["12"])]
    assert ["pr refused" in text for text in shown] == [True, False]


def test_queue_verdict_and_waits_from_what_the_last_tick_recorded():
    items = [{"key": "790", "status": "queued", "waiting_since": NOW - 277 * 60, "wait_reason": "BLOCKED with green checks"}]
    waits = probes.queue_waits(items, NOW)
    assert waits == ["item 790: waiting 277 min: BLOCKED with green checks"]
    ready = {"status": "queued", "ready_since": NOW - 40 * 60}
    core = [{**ready, "key": "12", "repo": hzlib.CORE}, {**ready, "key": "20", "repo": hzlib.CORE, "batch_members": [{"key": "12"}]}]
    other = {**ready, "key": "plugins#3", "repo": "somebody/plugins"}  # merges beside a batch, so it can be late
    assert [line.split(":")[0] for line in probes.queue_waits([*core, other], NOW)] == ["item 20", "item plugins#3"]
    data = {"items": items, "blocked": ""}
    assert probes.queue_verdict(data, "open", waits) == "no queue-level block recorded, but 790: waiting 277 min: BLOCKED with green checks"
    assert probes.queue_verdict(data, "release", waits) == probes.FREEZE_STATUS["release"]
    assert probes.queue_verdict({"items": [], "blocked": ""}, "open", []) == "nothing queued"
    assert probes.queue_verdict({"items": items, "blocked": "main's latest run is not green"}, "open", []) == "last tick: main's latest run is not green"


# ------------------------------------------------------------------ the command, through the whole tree
def scripted(tmp_path) -> FakeCommands:
    c = FakeCommands()
    c.on(["git", "-C", "/core", "ls-remote", "origin"], Result(0, f"{MAIN}\trefs/heads/main\n"))
    c.on(["git", "-C", "/core", "ls-remote", "--heads"], Result(0, f"{MAIN}\trefs/heads/main\n"))
    c.on(["git", "-C", "/core", "rev-list"], Result(0, "3\n"))
    c.on(["gh", "run", "list"], Result(0, json.dumps([run_row(1)])))
    c.on(["gh", "pr", "list"], Result(0, "[]"))
    c.on(["gh", "api"], Result(0, "{}"))
    c.on(["gh", "api", "repos/o/core/releases/latest"], Result(0, json.dumps({"tag_name": "v0.9.39", "published_at": "x"})))
    c.on(["ps"], Result(0, "  1 01:00 /sbin/launchd\n"))
    c.on(["hz", "--version"], Result(0, "hz 0.9.39\n"))
    return c


def runtime_for(tmp_path, commands):
    state_dir = tmp_path / "state"
    (state_dir / "focused-admission-receipts").mkdir(parents=True)
    (state_dir / "alarm.json").write_text(json.dumps({"stall:801": {"cls": "ALERT", "text": "STALL #801 BLOCKED; hz-queue why", "first": 5, "acked": False}}))
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"repo": "o/core", "legacy_state_dir": str(state_dir), "core_repo_dir": "/core", }}, Path("."))
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, settings, _providers=fake_providers(commands=commands))


def test_go_in_text_through_the_command_tree(tmp_path):
    commands = scripted(tmp_path)
    out = invoke(runtime_for(tmp_path, commands), ["go"])
    assert out.exit_code == 0, out
    lines = out.stdout.splitlines()
    assert lines[0] == "ALERT    STALL #801 BLOCKED; sm queue why  (silence: sm alarm ack stall:801)"
    assert lines[1] == f"PHASE    main {MAIN[:8]} green, 3 commits since v0.9.39, no candidate" and lines[2] == "NEXT     sm release drive 0.9.40"
    assert lines[-1].endswith("s, read-only)") and not OLD.search(out.stdout)
    assert not [argv for argv in commands.calls if argv[0] not in ("git", "gh", "ps", "hz")]


def test_go_in_json_is_one_document_of_the_model(tmp_path):
    out = invoke(runtime_for(tmp_path, scripted(tmp_path)), ["--format", "json", "go"])
    assert out.exit_code == 0, out
    report = go_mod.Go.model_validate_json(out.stdout)
    assert report.kind == "cut-ready" and report.read_only and report.alarms[0].key == "stall:801" and report.unknown == []
    assert report.probes["queue"]["verdict"] == "nothing queued" and report.probes["main"] == {"sha": MAIN}


def test_a_failing_probe_degrades_to_unknown_and_go_still_answers(tmp_path):
    commands = scripted(tmp_path)
    commands.on(["gh", "pr", "list"], Result(1, "", "gh: HTTP 502"))
    rt = runtime_for(tmp_path, commands)
    with using(NativeRuntime(rt.providers, rt.settings, None)):
        report = go_mod.go(all_=False)
    assert any(u.startswith("prs: gh: HTTP 502") for u in report.unknown) and report.phase


# ------------------------------------------------------------------ focus and acknowledgements come from the core commands
def test_the_old_focus_file_is_history_and_the_focus_list_of_sm_focus_is_read(tmp_path):
    w = make_world(tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "go-focus.json").write_text(json.dumps({"entries": [{"worktree": "/old", "for": "0.9.40", "note": "n"}]}))
    assert probes.declared_focus(w) == []  # NEXT comes from GitHub and the journals only
    w.focus_list = {"/new": {"for": "0.9.41", "note": ""}, "1.4.0": {"for": ""}}
    assert probes.declared_focus(w) == [{"worktree": "/new", "for": "0.9.41", "note": "", "source": "focus-list"}]
    w.focus_list = {}
    assert probes.declared_focus(w) == []


def test_a_merged_focus_head_names_the_command_that_takes_it_off():
    merged = focus(prs=[{"state": "MERGED", "headRefOid": HEAD}])
    assert "fix/e2e e9c943810 is merged: sm focus done /wt" in rules.decide(state(focus=[{**merged, "source": "focus-list"}]), NOW)["side"][0]
    assert rules.decide(state(focus=[{**merged, "source": "old-file"}]), NOW)["side"][0].endswith("is merged: sm focus add /wt --for 0.9.40 && sm focus done /wt")


def test_an_alert_acknowledged_with_sm_alarm_ack_no_longer_leads_go():
    alarms = {"stall:801": {"cls": "ALERT", "text": "STALL #801", "first": 5, "acked": False}}
    assert go_mod.report(state(alarms=alarms), NOW).alarms[0].key == "stall:801"
    assert go_mod.report(state(alarms=alarms), NOW, acks={"stall:801": NOW}).alarms == []


def test_go_items_for_the_core_frame_carry_phase_next_and_the_rest(tmp_path):
    rt = runtime_for(tmp_path, scripted(tmp_path))
    items = go_mod.go_items(rt.providers, rt.settings)
    assert items[0].rank == 10 and items[0].phase.endswith("green, 3 commits since v0.9.39, no candidate") and items[0].next == "sm release drive 0.9.40"  # the visible verb, as sm go prints it


# ------------------------------------------------------------------ the rehearsal verdict: the store document first, the old file only without one
REHEARSAL = ("heinzel.rehearse.state", "rehearsal")  # where the native rehearsal writes (rehearse_lib/rehearsal.py KIND, KEY)
RED = {"main": MAIN, "verdict": "red", "failures": ["End-to-end web (ubuntu-latest): failure https://github.com/o/r/actions/runs/71"]}
GREEN = {"main": MAIN, "verdict": "green", "failures": []}


def decided(rt):
    with using(NativeRuntime(rt.providers, rt.settings, None)):
        return go_mod.go(all_=False, live=False)










def test_global_idle_uses_complete_active_inventory_not_recent_history():
    recent = [run_row(i) for i in range(60)]
    old = run_row(900, branch="old/backlog", status="queued")
    snapshot = state(runs=recent, active_runs={"complete": True, "runs": [old]})
    decision = rules.decide(snapshot, NOW)
    assert decision["facts"][0].endswith("; 1 run active")


@pytest.mark.parametrize("inventory", [None, {"unknown": "page failure"}, {"complete": False, "reason": "truncated", "runs": []}])
def test_unknown_or_truncated_active_inventory_never_claims_idle(inventory):
    decision = rules.decide(state(active_runs=inventory), NOW)
    assert decision["facts"][0].endswith("; active runs unknown")


def test_active_probe_preserves_failure_and_truncation(tmp_path, monkeypatch):
    from steuermaschine.github.models import RunList

    for result in (RunList(state="unknown: page failed"), RunList(truncated=True), RunList()):
        monkeypatch.setattr(probes.GitHub, "active", lambda self, limit, result=result: result)
        actual = probes.probe_active_runs(make_world(tmp_path))
        assert actual["complete"] is (result.state == "ok" and not result.truncated)


@pytest.mark.parametrize("failure", [True, False])
def test_active_probe_actual_paginated_provider_refuses_incomplete(tmp_path, failure):
    from steuermaschine.github.testing import FakeGh

    fake = FakeGh().on("actions/runs", {"workflow_runs": []})
    if failure:
        fake.on("status=queued", 403)
    else:
        rows = [{"id": i, "status": "queued"} for i in range(100)]
        fake.on("status=queued", {"total_count": 350, "workflow_runs": rows})
    inventory = probes.probe_active_runs(make_world(tmp_path, commands=fake))
    assert not inventory["complete"]
    assert inventory["reason"].startswith("unknown:") if failure else inventory["reason"] == "truncated"
    decision = rules.decide(state(active_runs=inventory), NOW)
    assert "; active runs unknown" in decision["facts"][0]




# ------------------------------------------------------------------ what a healthy day prints (24 December 2026, sm 0.72.4 said 20 lines and more)
RC = {"version": "0.9.99rc56", "state": "published", "at": "2026-12-24T15:08:13Z", "tagged": True}


def today(**over):
    """What the probes read on 24 December, without what was broken that hour."""
    runs = [run_row(51617247129), run_row(51619963439, "fix/app-updates-signed-out", "in_progress", None, workflow="Docs"),
            run_row(51619963565, "fix/app-updates-signed-out", "in_progress", None), run_row(51617839665, status="in_progress", conclusion=None, workflow="CI macOS")]
    return state(**{"runs": runs, "main_ci": {"state": "green", "run": 51617247129, "sha": MAIN}, "main_workload": {"run": 51617247129, "workload": "full"},
                    "prs": [pr_row(1510, "fix/site-pictures-by-git")], "releases": {"latest": "0.9.98"}, "mini": {"cli": "0.9.98"},
                    "queue": {"queued": ["1510"], "freeze": False, "verdict": "no block recorded; the next tick should merge", "main_runs": [], "added": {"1510": NOW - 240}},
                    "train": {"active_tail": "0.9.45", "trains": [], "tails": ["0.9.97 tail: ACCEPTED, acceptance run 49599009264", "0.9.98 tail: ACCEPTED, acceptance run 49742062185"]},
                    "release": {"active": None, "dropped": [], "build": RC}, "since_tag": {"count": 149},
                    "ready": {"count": 42, "first": [{"bead": "his", "priority": 1, "next": True}, {"bead": "old", "priority": 1}, {"bead": "abc", "priority": 2}]}, **over})


def test_a_healthy_day_prints_ten_lines():
    from steuermaschine_heinzel.native import driver

    result = go_mod.report(today(), NOW, 7.7)
    result.this_host = driver.ThisHost(name="pro", listed=True, roles=["runner-ci", "runner-release"], is_driver=True, driver="pro")
    lines = result.render()
    assert len(lines) == 10, "\n".join(lines)
    assert [line.split("  ")[0] for line in lines] == ["THIS MAC", "PHASE", "NEXT", "WAITING", "TRAP", "STATE", "", "", "", ""]
    assert lines[5:] == [f"STATE    main {MAIN[:8]} CI green (run 51617247129, full candidate workload); 3 runs active",
                         "         latest release v0.9.98; Mini CLI 0.9.98 (live not probed; --live)",
                         "         candidate: v0.9.99rc56 is public as a pre-release",
                         "         queue: 1510; freeze off; no block recorded; the next tick should merge",
                         "         work: 42 ready, first his (P1, the owner wants it next), old (P1), abc (P2); sm work list ready  (7.7s, read-only)"]


@pytest.mark.parametrize(("latest", "tail", "pending"), [("0.9.98", "0.9.45", False), ("0.9.98", "0.9.98", True), ("0.9.98", "0.9.99", True), ("", "0.9.45", True)])
def test_a_release_older_than_the_newest_final_is_never_pending(latest, tail, pending):
    decision = rules.decide(today(releases={"latest": latest}, train={"active_tail": tail}, prs=[], since_tag={}), NOW)
    assert (f"release v{tail} is past the tag; release tail pending" in [decision["phase"], *decision["also"]]) is pending
    receipt = rules.decide(today(releases={"latest": latest}, train={}, release={"active": {"version": tail}}, prs=[], since_tag={}), NOW)
    assert (f"candidate v{tail} starting (PR #None, CI run None)" == receipt["phase"]) is pending


def test_the_train_line_shows_only_what_is_not_over():
    def line(**train):
        return [fact for fact in rules.decide(today(train=train), NOW)["facts"] if fact.startswith("train:")]

    assert line(tails=["0.9.98 tail: ACCEPTED, acceptance run 1"]) == [] == line(tails=["0.9.45 tail: tail running, acceptance run -"], trains=["train v0.9.45: cut (idle, attempts 1)"])
    assert line(tails=["0.9.97 tail: ACCEPTED, acceptance run 1", "0.9.98 tail: NOT ACCEPTED, acceptance run 2"]) == ["train: 0.9.98 tail: NOT ACCEPTED, acceptance run 2"]
    assert line(trains=["train v0.9.99: cut (running, attempts 0)"]) == ["train: train v0.9.99: cut (running, attempts 0)"]


@pytest.mark.parametrize(("requests", "words"), [
    ([{"version": "0.9.99rc53", "state": "tagged"}, RC], "candidate: v0.9.99rc53 is tagged, not public yet (Publish, signing, TestFlight); sm why 0.9.99rc53"),
    ([{"version": "0.9.99rc57", "state": "cutting"}], "candidate: v0.9.99rc57 is being cut"), ([{"version": "0.9.99rc57", "state": "failed"}, RC], "candidate: v0.9.99rc57 failed; sm why 0.9.99rc57"),
    ([RC, {"version": "0.9.99rc53", "state": "tagged"}], "candidate: v0.9.99rc53 is tagged, not public yet (Publish, signing, TestFlight); sm why 0.9.99rc53"),  # the open one first
    ([{"version": "0.9.99rc57", "state": "nothing"}, RC], "candidate: v0.9.99rc56 is public as a pre-release"),
    ([{"version": "0.9.98rc9", "state": "published"}], "candidate: none"), ([{"version": "0.9.99rc1"}], "candidate: none"), ([], "candidate: none")])
def test_state_names_the_open_candidate(tmp_path, requests, words):
    w = make_world(tmp_path)
    w.requests = requests
    build = probes.newest_build(w)
    assert words in rules.decide(today(release={"active": None, "dropped": [], "build": build}), NOW)["facts"]


def test_the_requests_of_release_build_reach_sm_next(tmp_path):
    rt = runtime_for(tmp_path, scripted(tmp_path))
    rt.providers.store.save("release.rc", "requests", {"requests": [{"version": "0.9.40rc3", "state": "tagged"}]})
    assert "candidate: v0.9.40rc3 is tagged, not public yet" in invoke(rt, ["next"]).stdout


def test_a_focus_entry_whose_worktree_is_gone_drops_itself(tmp_path):
    gone = "/work/heinzel-r051"  # three entries of 12 December stood in `sm next` for days
    c = FakeCommands()
    c.on(["git", "-C", gone], Result(128, "", f"fatal: cannot change to '{gone}': No such file or directory"))
    c.on(["git", "-C", "/work/broken"], Result(128, "", "fatal: not a git repository"))
    w = make_world(tmp_path, commands=c)
    w.focus_list = {gone: {"for": "0.9.51"}, "/work/broken": {"for": "0.9.99"}}
    assert [row["worktree"] for row in probes.probe_focus(w)] == ["/work/broken"]


def test_the_ready_work_comes_from_the_export_in_the_owners_order(tmp_path):
    from coord_kit import NOW as TAKEN
    from test_native_bead_schema import P, good

    from steuermaschine_heinzel import state as statedir
    from steuermaschine_heinzel.native.tasks_lib import export

    rows = [good(id=P + "top", priority=0), good(id=P + "old"), good(id=P + "his", labels=[*good()["labels"], "next"], metadata={"next_at": "2026-12-24T15:00:00Z"}), good(id=P + "low", priority=3)]
    data = {"format": export.FORMAT, "taken_at": export.stamp(TAKEN), "tracker": str(tmp_path), "beads": rows, "ready": [r["id"] for r in rows]}
    w = make_world(tmp_path, coord_tracker_dir=str(tmp_path))
    assert probes.probe_ready(w) == {"count": 0, "first": []} and probes.probe_ready(make_world(tmp_path)) == {}  # no export, no tracker
    statedir.path(export.FILE).write_text(json.dumps(data))
    found = probes.probe_ready(w)
    assert found["count"] == 4 and [(b["bead"], b["next"]) for b in found["first"]] == [("top", False), ("his", True), ("old", False)]


# ------------------------------------------------------------------ cxjm: the core go frame gets the plugin's items
def test_bare_sm_is_byte_for_byte_the_recorded_golden(tmp_path):
    """The golden was recorded before the hookimpl (integrate/059-sm, 4f80586a) on this scripted world: registering
    `sm_go_items` must not change what every agent reads first. Only the timing in the last line varies."""
    import re

    out = invoke(runtime_for(tmp_path, scripted(tmp_path)), ["next"])  # the dashboard moved from bare `sm` to `sm next`
    text = re.sub(r"\(\d+(\.\d+)?s, read-only\)", "(Ns, read-only)", out.stdout)
    assert out.exit_code == 0 and text == (Path(__file__).parent / "fixtures" / "go" / "bare-sm.txt").read_text()


def test_the_core_frame_collects_the_plugins_items_through_the_hook(tmp_path):
    from steuermaschine import go as core_go

    rt = runtime_for(tmp_path, scripted(tmp_path))
    items = rt.plugin.go_items(rt.providers, rt.settings)
    assert items and items[0].phase.endswith("green, 3 commits since v0.9.39, no candidate")
    report = core_go.compute(rt.project, rt.providers.store, rt.plugin, rt.providers, rt.settings)
    shown = [(report["phase"], report["next"]), *((i["phase"], i["next"]) for i in report["also"])]
    assert (items[0].phase, items[0].next) in shown  # the alarm leads the frame for now: ALERT moves into go_report in step two
    assert core_go.compute(rt.project, rt.providers.store, None, rt.providers, rt.settings)["phase"].startswith("idle")


def test_step_two_the_core_frame_prints_the_plugins_alert_aside_and_state(tmp_path):
    """cxjm step two: the plugin's ALERT, ASIDE, STATE and UNKNOWN lines reach the core frame through `sm_go_report`;
    without the plugin the frame prints its own counts as before."""
    from steuermaschine import go as core_go

    rt = runtime_for(tmp_path, scripted(tmp_path))
    report = core_go.compute(rt.project, rt.providers.store, rt.plugin, rt.providers, rt.settings)
    lines = core_go.render(report)
    golden = (Path(__file__).parent / "fixtures" / "go" / "bare-sm.txt").read_text().removesuffix("  (Ns, read-only)\n").splitlines()
    assert lines[0] == golden[0]  # the ALERT line, word for word
    assert lines[:-1] == golden and lines[-1] == "         (read-only)"  # the whole frame equals the golden but for the timing
    assert [ln for ln in lines if ln.startswith("STATE")] == [golden[4]]
    state = golden[4:]
    assert lines[-1 - len(state):-1] == state  # every STATE line of the plugin, in order, before "(read-only)"
    assert sum(1 for ln in lines if "STALL #801" in ln) == 1  # the alarm is printed once, as ALERT, not again as PHASE
    from steuermaschine.models import GoReport

    assert [ln[9:] for ln in state] == GoReport.model_validate(report).facts  # the frame's --format json stays typed
    bare = core_go.render(core_go.compute(rt.project, rt.providers.store, None, rt.providers, rt.settings))
    assert not any(ln.startswith("ALERT") for ln in bare) and bare[-2].startswith("STATE    project")
