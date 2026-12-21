"""why PR, native. Fixtures in fixtures/why: recorded 2026-11-12 22:57 with the old one-PR tool for PR 797 and 690
(`pr-N-old.txt`), and for 797 the two GitHub answers it read (`gh pr view 797 --json state,mergeStateStatus,headRefOid,title`
and the check runs of its head, the three required names only). No test starts a process or reads the network."""

import json
from pathlib import Path

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import why as why_mod
from steuermaschine_heinzel.native.go_lib import legacy
from steuermaschine_heinzel.native.why import CheckState, blockers, per_name, verdict
from steuermaschine_heinzel.plugin import plugin
from steuermaschine_heinzel.toolmap import ROWS

FIXTURES = Path(__file__).parent / "fixtures" / "why"
REPO = "helmut-hoffer-von-ankershoffen/heinzel"
MAIN_RUNS = [{"databaseId": 43307443399, "headSha": "f19a3782232cb24b682b3e0f5b094abb96da18fd", "attempt": 1, "status": "completed", "conclusion": "success"}]
REQUIRED = ("CI OK", "merge-gate", "coverage-floor")  # what main's ruleset required when the fixtures were recorded
RULES = json.dumps([{"type": "deletion"}, {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": n} for n in REQUIRED]}}])
GREEN = [CheckState(name=n, latest="SUCCESS") for n in ("CI OK", "merge-gate", "coverage-floor")]


def runtime_for(tmp_path, view: str, check_runs: str, queue: dict | None = None, members: bool = True, main_runs=MAIN_RUNS, rules: str = RULES):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    if queue is not None:
        (state / "queue.json").write_text(json.dumps(queue))
    c = FakeCommands()
    c.on(["gh", "pr", "view"], Result(0, view))
    c.on(["gh", "api"], Result(0, check_runs))
    c.on(["gh", "api", f"repos/{REPO}/rules/branches/main"], Result(0, rules))
    c.on(["gh", "run", "list"], Result(0, json.dumps(main_runs)))
    table = {"legacy_state_dir": str(state), **({"why_combine_members_glob": str(tmp_path / "combine-*-members.txt")} if members else {})}
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": table}, Path("."))
    return c, Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, settings, _providers=fake_providers(commands=c))


def test_the_recorded_pr_is_explained_line_for_line_as_the_old_tool_did(tmp_path):
    commands, rt = runtime_for(tmp_path, (FIXTURES / "pr-797-view.json").read_text(), (FIXTURES / "pr-797-check-runs.jsonl").read_text(), queue={"items": []})
    out = invoke(rt, ["why", "797"])
    old = (FIXTURES / "pr-797-old.txt").read_text().splitlines()
    assert out.exit_code == 0 and out.stdout.splitlines() == [legacy.sweep(line, ROWS) for line in old], out
    assert out.stdout.splitlines()[-1] == "  WHY: not in the queue: sm queue add 797"
    assert {tuple(argv[:3]) for argv in commands.calls} == {("gh", "pr", "view"), ("gh", "api", f"repos/{REPO}/commits/5e409527037b01f4fd7ad525bbfc13a39f37b7ae/check-runs"),
                                                             ("gh", "api", f"repos/{REPO}/rules/branches/main"), ("gh", "run", "list"),
                                                             ("git", "remote", "get-url")}  # which repository the checkout is


def test_a_pr_without_the_required_checks_names_them_like_the_old_tool(tmp_path):
    view = json.dumps({"state": "OPEN", "mergeStateStatus": "BLOCKED", "headRefOid": "cb15803" + "0" * 33, "title": "fix(release): hold stable releases as pre-releases until acceptance"})
    _, rt = runtime_for(tmp_path, view, "", queue={"items": []})
    old = (FIXTURES / "pr-690-old.txt").read_text().splitlines()
    listed = [f"  blocker: required check {name}: MISSING" for name in REQUIRED]  # oi8fe: every blocker, before WHY
    assert invoke(rt, ["why", "690"]).stdout.splitlines() == [*old[:-1], *listed, old[-1]]


def test_json_is_one_document_and_roles_are_unknown_without_member_lists(tmp_path):
    _, rt = runtime_for(tmp_path, (FIXTURES / "pr-797-view.json").read_text(), (FIXTURES / "pr-797-check-runs.jsonl").read_text(), members=False)
    doc = why_mod.PullRequestWhy.model_validate_json(invoke(rt, ["--format", "json", "why", "797"]).stdout)
    assert doc.number == 797 and doc.merge_state == "CLEAN" and [c.latest for c in doc.checks] == ["SUCCESS"] * 3 and not doc.roles_known
    assert "  role: unknown (no combine member lists configured)" in doc.render()


def test_queue_entry_holds_and_role_are_read_from_the_recorded_state(tmp_path):
    queue = {"items": [{"key": "797", "status": "merged"}, {"key": "797", "status": "needs work", "detail": "CI OK failed"}], "blocked": "main's latest run is not green"}
    (tmp_path / "combine-web-members.txt").write_text("795 797 801\n")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "release-holds").mkdir()
    (tmp_path / "state" / "release-holds" / "v0.9.40").write_text("")
    _, rt = runtime_for(tmp_path, (FIXTURES / "pr-797-view.json").read_text(), (FIXTURES / "pr-797-check-runs.jsonl").read_text(), queue=queue)
    lines = invoke(rt, ["why", "797"]).stdout.splitlines()
    assert "  queue: needs work CI OK failed" in lines and "  holds: freeze=ON release-holds=['v0.9.40']" in lines
    assert "  last tick waiting: main's latest run is not green" in lines and "  role: combine-web" in lines
    assert lines[-1] == "  WHY: queue says needs work (CI OK failed): re-ship with sm queue add (stale after a push or reopen)"


def test_per_name_takes_the_latest_run_and_keeps_older_failures():
    runs = [{"name": "CI OK", "status": "completed", "conclusion": "failure", "completed_at": "2026-11-12T10:00:00Z"},
            {"name": "CI OK", "status": "completed", "conclusion": "success", "completed_at": "2026-11-12T11:00:00Z"},
            {"name": "merge-gate", "status": "in_progress", "conclusion": None, "completed_at": None}]
    assert per_name(runs, ["CI OK", "merge-gate", "coverage-floor"]) == [
        CheckState(name="CI OK", latest="SUCCESS", older_not_green=["FAILURE"]), CheckState(name="merge-gate", latest="IN_PROGRESS"),
        CheckState(name="coverage-floor", latest="MISSING")]


def test_the_required_checks_are_the_rulesets_and_a_check_it_does_not_require_is_not_shown(tmp_path):
    rules = json.dumps([{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "check"}, {"context": "Gate review"}]}}])
    runs = "\n".join(json.dumps(r) for r in [{"name": "check", "status": "completed", "conclusion": "success", "completed_at": "2026-11-22T08:00:00Z"},
                                               {"name": "coverage-floor", "status": "completed", "conclusion": "failure", "completed_at": "2026-11-22T08:00:00Z"}])
    _, rt = runtime_for(tmp_path, (FIXTURES / "pr-797-view.json").read_text(), runs, queue={"items": []}, rules=rules)
    doc = why_mod.PullRequestWhy.model_validate_json(invoke(rt, ["--format", "json", "why", "797"]).stdout)
    assert [(c.name, c.latest) for c in doc.checks] == [("check", "SUCCESS"), ("Gate review", "MISSING")]


def test_the_verdict_in_the_order_a_person_would_test_it():
    dup = [CheckState(name="CI OK", latest="SUCCESS", older_not_green=["FAILURE"]), *GREEN[1:]]
    queued = {"status": "queued"}
    assert verdict(7, "MERGED", "CLEAN", GREEN, None, False, [], True) == "nothing: PR is MERGED"
    assert verdict(7, "OPEN", "CLEAN", [CheckState(name="CI OK", latest="FAILURE"), *GREEN[1:]], queued, False, [], True) == "required check not green: CI OK"
    assert verdict(7, "OPEN", "BLOCKED", dup, queued, False, [], True).startswith("GitHub BLOCKED with all latest required checks green and an older failed duplicate on CI OK")
    assert verdict(7, "OPEN", "DIRTY", GREEN, queued, False, [], True) == "GitHub mergeStateStatus DIRTY"
    assert verdict(7, "OPEN", "CLEAN", GREEN, None, False, [], True) == "not in the queue: sm queue add 7"
    assert verdict(7, "OPEN", "CLEAN", GREEN, queued, True, [], True) == "merge hold: freeze file"
    assert verdict(7, "OPEN", "CLEAN", GREEN, queued, False, ["v0.9.40"], True) == "merge hold:  v0.9.40"
    assert verdict(7, "OPEN", "CLEAN", GREEN, queued, False, [], False) == "main's latest run is not green for the queue"
    assert verdict(7, "OPEN", "UNSTABLE", GREEN, queued, False, [], True) == "ready: waits for the next 5 minute batch"
    held = {"status": "queued", "detail": "not armed: main's latest run is not green; only a PR that fixes it is armed [pinned failure: run 1 at aaaaaaaa]"}
    # 0.9.76: `sm why` said ready while the loop had recorded why it does not arm the PR
    assert verdict(7, "OPEN", "CLEAN", GREEN, held, False, [], True) == f"queue says {held['detail']}; sm queue why"
    assert blockers("OPEN", "CLEAN", GREEN, held, False, [], True) == [f"queue says {held['detail']}"]
    assert blockers("OPEN", "CLEAN", GREEN, queued, False, [], True) == []


RED_MAIN = [{"databaseId": 43307443400, "headSha": "f19a3782232cb24b682b3e0f5b094abb96da18fd", "attempt": 1, "status": "completed", "conclusion": "failure"}]


def _check(name, conclusion, url="", summary=""):
    return json.dumps({"completed_at": "2026-11-12T21:43:05Z", "conclusion": conclusion, "name": name, "status": "completed",
                       "url": url, "summary": summary})


def test_every_independent_blocker_is_listed_with_its_run_link(tmp_path):
    """oi8fe: main red and a red required gate both show, each check with its run URL; WHY keeps the first."""
    view = json.dumps({"state": "OPEN", "mergeStateStatus": "BLOCKED", "headRefOid": "5e409527037b01f4fd7ad525bbfc13a39f37b7ae", "title": "fix: x"})
    runs = "\n".join([_check("CI OK", "success"), _check("coverage-floor", "success"),
                      _check("merge-gate", "failure", "https://github.com/o/r/actions/runs/1/job/2")])
    _, rt = runtime_for(tmp_path, view, runs, queue={"items": [{"key": "797", "status": "queued"}]}, main_runs=RED_MAIN)
    out = invoke(rt, ["why", "797"]).stdout.splitlines()
    assert "  blocker: required check merge-gate: FAILURE https://github.com/o/r/actions/runs/1/job/2" in out
    assert "  blocker: main's latest run is not green for the queue" in out
    assert "  WHY: required check not green: merge-gate" in out
    assert not any("provider" in line for line in out)


def test_a_provider_class_needs_affirmative_evidence():
    found = per_name([json.loads(_check("merge-gate", "failure", "u", "Claude review stopped: spending limit reached"))], ["merge-gate"])
    assert found[0].provider == "billing or spending limit" and found[0].url == "u"
    assert per_name([json.loads(_check("merge-gate", "failure", "u", "review found 2 problems"))], ["merge-gate"])[0].provider == ""
    assert per_name([json.loads(_check("merge-gate", "success", "u", "spending limit"))], ["merge-gate"])[0].provider == ""


def test_one_blocker_prints_no_blocker_list(tmp_path):
    _, rt = runtime_for(tmp_path, (FIXTURES / "pr-797-view.json").read_text(), (FIXTURES / "pr-797-check-runs.jsonl").read_text(), queue={"items": []})
    assert not [line for line in invoke(rt, ["why", "797"]).stdout.splitlines() if "blocker:" in line]


PLUGINS = "helmut-hoffer-von-ankershoffen/heinzel-plugins"


def _repos_read(commands):
    return [argv[argv.index("-R") + 1] for argv in commands.calls if argv[:3] == ["gh", "pr", "view"]]


def test_a_bare_number_in_a_plugins_checkout_is_a_pr_of_that_repository(tmp_path):
    view = (FIXTURES / "pr-797-view.json").read_text()
    commands, rt = runtime_for(tmp_path, view, (FIXTURES / "pr-797-check-runs.jsonl").read_text(), queue={"items": []})
    commands.on(["git", "remote", "get-url"], Result(0, f"https://github.com/{PLUGINS}.git\n"))
    out = invoke(rt, ["why", "141"])
    assert out.exit_code == 0, out
    assert _repos_read(commands) and set(_repos_read(commands)) == {PLUGINS}


def test_a_repository_word_and_a_number_name_a_pr_of_that_repository_from_anywhere(tmp_path):
    view = (FIXTURES / "pr-797-view.json").read_text()
    commands, rt = runtime_for(tmp_path, view, (FIXTURES / "pr-797-check-runs.jsonl").read_text(), queue={"items": []})
    out = invoke(rt, ["why", "plugins", "#141"])
    assert out.exit_code == 0 and set(_repos_read(commands)) == {PLUGINS}, out
    commands.calls.clear()
    out = invoke(rt, ["why", "sm", "141"])  # the tool's own repository has a word too (sm #139 could not be asked about)
    assert out.exit_code == 0 and set(_repos_read(commands)) == {PLUGINS.replace("heinzel-plugins", "steuermaschine")}, out
    bad = invoke(rt, ["why", "nope", "141"])
    assert bad.exit_code == 2 and "two words name a PR of another repository" in bad.stderr


def test_a_queued_pr_of_the_sm_lane_is_queued_here_too(tmp_path):
    """Bead 767ww: `sm why sm 219` said "queue: not queued" while `sm queue list` showed `sm #219` queued (the key was built
    from the repository's full name)."""
    view = json.dumps({"state": "OPEN", "mergeStateStatus": "BEHIND", "headRefOid": "e" * 40, "title": "fix: x"})
    row = {"key": "sm #219", "repo": "helmut-hoffer-von-ankershoffen/steuermaschine", "pr": "219", "status": "queued",
           "detail": "not armed: behind main; the queue's update runs"}
    _, rt = runtime_for(tmp_path, view, "", queue={"items": [row]})
    out = invoke(rt, ["why", "sm", "219"])
    assert out.exit_code == 0, out
    assert "not queued" not in out.stdout and "queued not armed: behind main" in out.stdout


def test_a_red_check_shows_the_new_code_security_rating_of_the_last_sonar_analysis(tmp_path):
    """Three of nine red CI runs on 20-21 Dec were Sonar new-code security C/D: `sm why PR` names it before the next push."""
    view = json.dumps({"state": "OPEN", "mergeStateStatus": "BLOCKED", "headRefOid": "5e409527037b01f4fd7ad525bbfc13a39f37b7ae", "title": "fix: x"})
    runs = "\n".join([_check("CI OK", "failure"), _check("coverage-floor", "success"), _check("merge-gate", "success")])
    asked = []

    def sonar(url, headers, timeout):
        asked.append(url)
        return 200, json.dumps({"component": {"measures": [{"metric": "new_security_rating", "period": {"value": "4.0"}}]}})

    _, rt = runtime_for(tmp_path, view, runs, queue={"items": []})
    rt.providers.extra["http_fetch"] = sonar
    doc = why_mod.PullRequestWhy.model_validate_json(invoke(rt, ["--format", "json", "why", "797"]).stdout)
    assert [line for line in doc.more if line.startswith("SONAR")] == [
        "SONAR    new-code security D at the last analysis of PR 797: the Sonar ratings check needs A. Fix the finding before the next push "
        "(sm head sonar 797 names it), or close a reviewed false positive once: sm review sonar --pull-request 797 --issue KEY"]
    assert len(asked) == 1 and "metricKeys=new_security_rating" in asked[0]
