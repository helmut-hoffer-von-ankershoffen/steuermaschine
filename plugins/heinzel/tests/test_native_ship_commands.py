"""`sm head push | guard | ship | pr` through the command tree, on a scripted runner
(`gh`, `git`, `bd` and the run lock all answer from one table). No network, no real process, every path in a sandbox."""

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine import fetching, leaks
from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.engine import Refuse
from steuermaschine.github.testing import FakeGh
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native import pr_owned
from steuermaschine_heinzel.native import preflight as preflight_area
from steuermaschine_heinzel.native import queue as queue_area
from steuermaschine_heinzel.native import ship as area
from steuermaschine_heinzel.native.flow_lib import record as flow_record
from steuermaschine_heinzel.native.queue_lib import direct, hzlib
from steuermaschine_heinzel.native.ship_lib import deps, push_failure, push_gate
from steuermaschine_heinzel.pipelines import head_admit
from steuermaschine_heinzel.plugin import plugin

REAL = Path(__file__).parent / "fixtures" / "queue" / "state-2026-11-12.json"
CORE = "helmut-hoffer-von-ankershoffen/heinzel"
HEAD = "e9c943810ea75cfad155a431a2f168b2a9559828"
DIFF = "diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n@@ -1,1 +1,2 @@\n x = 1\n+y = 2\n"
WEAKER = ("diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n--- a/.github/workflows/ci.yml\n"
          "+++ b/.github/workflows/ci.yml\n@@ -10,1 +10,2 @@\n   steps:\n+    continue-on-error: true\n")
GREEN = [{"name": n, "status": "COMPLETED", "conclusion": "SUCCESS"} for n in ("CI OK", "merge-gate", "coverage-floor")]


def long_ago() -> str:
    """Forty minutes before now, as the code host writes a time."""
    return (datetime.now(UTC) - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def nothing_real(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    monkeypatch.setenv("HZ_ALARM_NOTIFY", "off")
    for name in ("HZ_QUEUE_STATE", "HZ_PUSH_GATE_MIN", "HZ_PR_OPEN_REPO", "DRAFT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: pytest.fail(f"a real process was started: {argv}"))
    yield
    queue_area.reset()


@pytest.fixture
def gh():
    fake = FakeGh().on("pr diff 801", DIFF).on("pr view 801", {"title": "fix: x", "body": "one fix", "headRefOid": HEAD, "headRefName": "fix/x"})
    return fake.on("run list", []).on("--event pull_request", "0\n")  # gh applies the -q filter: a count


@pytest.fixture
def rt(tmp_path, gh):
    state = tmp_path / ".cache" / "queue.json"
    shutil.copy(REAL, state)
    records = tmp_path / "records"
    (records / "research").mkdir(parents=True)
    (records / "tools").mkdir()
    (records / "AGENTS.md").write_text("## 9. Log\n")
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"queue_state_file": str(state), "queue_records_dir": str(records)}}, Path("."))
    runtime = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                      _providers=fake_providers(commands=gh))
    runtime.state_file, runtime.records = state, records
    return runtime


def keys(rt):
    return [i["key"] for i in json.loads(rt.state_file.read_text())["items"] if i["status"] == "queued"]


def doc(out):
    return area.HeadResult.model_validate(json.loads(out.stdout))


def held(gh):
    """A release candidate CI run is queued: it owns the runners, PR CI queues behind it."""
    gh.on("--status queued --limit 50", [{"databaseId": 77, "headBranch": "release/v0.9.40", "status": "queued", "createdAt": long_ago()}])
    gh.on("--status in_progress --limit 50", [])


def starved(gh):
    """Main CI has had a run queued for 40 minutes and no job of main is running."""
    gh.on("run list -R " + CORE + " --status queued --branch main", [{"createdAt": long_ago()}])
    gh.on("--branch main --event push", [{"databaseId": 9, "status": "queued"}])
    gh.on("actions/runs/9/jobs", "0\n")
    gh.on("pr list", [])


# ----------------------------------------------------------------------------- push
def test_push_gate_says_ok_when_main_ci_is_not_starved_and_reads_only(rt, gh):
    out = invoke(rt, ["head", "push", "801", "--gate-only"])
    assert out.exit_code == 0 and out.stdout.startswith("OK: main CI not starved"), out
    assert not gh.writes() and all(c[0] == "gh" for c in gh.calls)


def test_push_gate_says_ok_with_one_info_line_when_main_ci_is_starved(rt, gh):
    starved(gh)
    out = invoke(rt, ["--format", "json", "head", "push", "801", "--gate-only"])
    result = doc(out)
    assert out.exit_code == 0 and result.verdict != "wait" and result.lines[0].startswith("OK: main CI has been queued 4")


def test_push_gate_ignores_a_run_of_another_workflow_left_queued_on_main(rt, gh):
    """21 Dec 2026: a release run GitHub never finished (queued since 7 Dec) read as "main CI has been queued 20061 min"."""
    gh.on("--status queued --branch main --limit 50", [{"createdAt": "2026-12-07T19:16:53Z"}])  # what a read of every workflow finds
    out = invoke(rt, ["head", "push", "801", "--gate-only"])
    assert out.exit_code == 0 and out.stdout.startswith("OK: main CI not starved (oldest queued none"), out
    assert [c for c in gh.lines() if "--branch main" in c] == [f"run list -R {CORE} --status queued --branch main --workflow ci.yml --limit 50 --json createdAt"]


def test_push_gate_never_refuses_for_a_release_candidate_a_merge_freeze_or_a_starved_main(rt, gh):
    held(gh)
    out = invoke(rt, ["head", "push", "801", "--gate-only"])
    assert out.exit_code == 0 and "release candidate CI run 77 is active" in out.stdout and "WAIT" not in out.stdout
    (statedir.root() / "merge-freeze").touch()  # the freeze protects main merges, not pushes
    assert invoke(rt, ["head", "push", "801", "--gate-only"]).exit_code == 0
    assert invoke(rt, ["head", "push", "801", "--min", "15"]).exit_code == 0
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        assert push_gate.check("feat/z")[0] == push_gate.OK


def test_printed_lines_are_passed_on_line_by_line():
    assert area._translate("retry: sm head pr\nnext") == ["retry: sm head pr", "next"]


def test_wait_reason_is_empty_for_ok_and_the_wait_line_otherwise(rt, gh):
    with using(NativeRuntime(rt.providers, rt.settings, rt.project)):
        assert push_gate.wait_reason("801") == ""
        starved(gh)
        assert push_gate.wait_reason("801") == ""  # a starved main queue never makes a push wait
    down = FakeGh().on("run list", Result(1, "", "gh: Bad Gateway (HTTP 502)"))
    with using(NativeRuntime(fake_providers(commands=down), rt.settings, rt.project)):
        assert push_gate.check("801") == (0, ["OK (unchecked): gh unavailable (CalledProcessError); push"])  # fails open
        assert push_gate.wait_reason("801") == ""


def test_push_runs_the_preflight_areas_ci_meta_first_without_quoting_a_text(rt, gh, monkeypatch):
    seen = []

    def meta_of(runtime, worktree, ref="", pr=None, *, quote=True):
        seen.append((pr, ref, quote))
        return SimpleNamespace(problems=["commit 1 subject (1 = newest): not conventional -> reword"], commits=1)

    monkeypatch.setattr(preflight_area, "meta_of", meta_of)
    bad = invoke(rt, ["head", "push", "801"])
    assert bad.exit_code == 1 and seen == [(801, "", False)] and "commit 1 subject" in bad.stdout and "fix the CI meta problems above BEFORE pushing" in bad.stderr
    monkeypatch.setattr(deps, "ci_meta", lambda worktree, pr=None, ref="": [])
    assert invoke(rt, ["head", "push", "801"]).exit_code == 0
    held(gh)
    assert invoke(rt, ["head", "push", "801"]).exit_code == 0  # an active candidate is an info line, not a refusal


def test_push_of_a_branch_checks_that_branch_not_the_worktrees_head(rt, gh, monkeypatch):
    seen = []
    monkeypatch.setattr(deps, "ci_meta", lambda worktree, pr=None, ref="": seen.append((pr, ref)) or [])
    gh.on("pr list", [])
    invoke(rt, ["head", "push", "fix/other"])
    invoke(rt, ["head", "push", "801"])
    assert seen == [("fix/other", "fix/other"), ("801", "")]


TERM = "zorblax"  # an invented confidential term: no output, error or log line may ever carry it


def term_checker(argv):
    """The head's confidentiality checker, scripted: a finding (line and term number only) for each line of the
    checked file that carries TERM."""
    text = Path(argv[argv.index("--commit-msg") + 1]).read_text()
    found = [f"text:{n}: confidential term #1" for n, line in enumerate(text.splitlines(), 1) if TERM in line.lower()]
    return Result(1, "", "\n".join(found) + "\n") if found else Result(0, "", "")


def leaked(tmp_path, *outputs, skip=()) -> list[str]:
    """Every output and every file under the sandbox (state, records, logs) that carries TERM."""
    hits = [f"output {i}" for i, text in enumerate(outputs) if TERM in (text or "").lower()]
    for path in tmp_path.rglob("*"):
        if path.is_file() and path not in skip and TERM in path.read_text(errors="replace").lower():
            hits.append(str(path))
    return hits


def test_push_names_where_a_term_is_and_never_prints_it(rt, gh, tmp_path, monkeypatch):
    """`sm head push 801` with a term in a commit subject, the PR title and the branch name: the lines name the
    positions (and the subject rule), never the text."""
    head = tmp_path / "wt"
    (head / "scripts").mkdir(parents=True)
    (head / "scripts" / "check_confidentiality.py").write_text("# stand-in: the runner is scripted\n")
    monkeypatch.chdir(head)
    gh.on("pr view 801 --repo", {"title": f"fix: {TERM} launch", "headRefName": f"feat/{TERM.upper()}", "baseRefName": "main"})
    gh.on("pulls/801/commits", [[{"commit": {"message": "fix: clean one"}}, {"commit": {"message": f"Add {TERM} export\n\nbody"}}]])
    gh.on("--commit-msg", term_checker)
    out = invoke(rt, ["head", "push", "801"])
    assert out.exit_code == 1, out
    assert not leaked(tmp_path, out.stdout, out.stderr), out
    for line in ("commit 2 subject (1 = newest) -> not conventional", "branch name -> lowercase", "the commit 2 subject (1 = newest) contains a confidential term",
                 "the PR title contains a confidential term", "the branch name contains a confidential term"):
        assert any(line.replace(" -> not conventional", ": not conventional") in got or line in got for got in out.stdout.splitlines()), (line, out.stdout)
    assert len([c for c in gh.calls if "--commit-msg" in c]) == 1 and not any(TERM in a.lower() for c in gh.calls for a in c)  # one call, on a file


# ----------------------------------------------------------------------------- guard, ship
def test_guard_passes_a_plain_diff_and_flags_a_weakened_check(rt, gh):
    assert invoke(rt, ["head", "guard", "801"]).stdout == "PASS 801\n"
    gh.on("pr diff 801", WEAKER)
    flagged = invoke(rt, ["--format", "json", "head", "guard", "801"])
    assert flagged.exit_code == 1 and doc(flagged).verdict == "flag" and doc(flagged).lines[0].startswith("FLAG 801: 1 change(s)")
    gh.on("pr diff 801", Result(1, "", "no access"))
    assert invoke(rt, ["head", "guard", "801"]).exit_code == 2


def test_ship_queues_a_pr_the_guard_passes_with_the_calls_of_the_old_script_in_order(rt, gh):
    out = invoke(rt, ["head", "ship", "801"])
    assert (out.exit_code, out.stdout) == (0, "queued 801\n"), out
    assert keys(rt) == ["801"]
    assert gh.lines() == [
        f"run list -R {CORE} --event pull_request --limit 60 --json status -q " + '[.[]|select(.status=="queued" or .status=="in_progress")]|length',
        f"pr diff 801 -R {CORE}",  # the guard
        f"pr view 801 -R {CORE} --json state",  # the queue takes an open PR only (a bare number names Core)
        f"pr view 801 -R {CORE} --json headRefOid",  # the queue binds its guard verdict to this head ...
        f"pr diff 801 -R {CORE}",  # the queue guards again when it adds
        f"pr view 801 -R {CORE} --json headRefOid",  # ... and refuses when it moved meanwhile
        f"pr view 801 -R {CORE} --json title,body",
    ]


def test_flagged_core_ship_requires_explicit_exact_operator_authorization(rt, gh):
    gh.on("pr diff 801", WEAKER)
    out = invoke(rt, ["head", "ship", "801"])
    assert out.exit_code and keys(rt) == [] and "--authorize-guard" in out.stderr
    assert f'sm queue add 801 --expected-head {HEAD} --authorize-guard "REASON"' in out.stderr  # the command that works, named whole
    plain = invoke(rt, ["queue", "add", "801"])
    assert plain.exit_code and f'sm queue add 801 --expected-head {HEAD} --authorize-guard "REASON"' in plain.stderr
    with_repo = invoke(rt, ["queue", "add", "--repo", "steuermaschine", "147", "--expected-head", HEAD])
    assert with_repo.exit_code == 2 and "sm queue add steuermaschine 147" in with_repo.stderr and "takes no --repo" in with_repo.stderr
    gh.on("--json baseRefOid", {"baseRefOid": "b" * 40})
    assert invoke(rt, ["queue", "add", "801", "--reviewed", "former receipt", "--reviewed-head", HEAD]).exit_code
    assert invoke(rt, ["queue", "add", "acme", "801", "--authorize-guard", "reason", "--expected-head", HEAD]).exit_code
    for options in ([], ["--expected-head", "f" * 40]):
        assert invoke(rt, ["queue", "add", "801", "--authorize-guard", "specific triage", *options]).exit_code
        assert keys(rt) == []
    authorized = invoke(rt, ["queue", "add", "801", "--authorize-guard", "specific triage", "--expected-head", HEAD])
    assert authorized.exit_code == 0
    item = json.loads(rt.state_file.read_text())["items"][-1]
    auth = item["guard_authorization"]
    assert (auth["reason"], auth["base"], auth["head"], auth["findings"]) == ("specific triage", "b" * 40, HEAD, ["coe"])
    assert len(auth["digest"]) == 64
    assert item["guarded_head"] == HEAD and not item["reviewed_head"]


def test_operator_authorization_pins_a_clean_core_pr_and_still_refuses_an_unreadable_diff(rt, gh):
    # A protected path with no diff guard finding had no way past the merge rule (Core #1040).
    gh.on("--json baseRefOid", {"baseRefOid": "b" * 40})
    authorized = invoke(rt, ["queue", "add", "801", "--authorize-guard", "protected path", "--expected-head", HEAD])
    assert authorized.exit_code == 0, authorized.stderr
    auth = json.loads(rt.state_file.read_text())["items"][-1]["guard_authorization"]
    assert (auth["base"], auth["head"], auth["findings"]) == ("b" * 40, HEAD, [])
    gh.on("pr diff 802", Result(1, "", "unavailable"))
    unreadable = invoke(rt, ["queue", "add", "802", "--authorize-guard", "protected path", "--expected-head", HEAD])
    assert unreadable.exit_code == 1 and "802" not in str(keys(rt))


def test_policy_pin_refuses_a_moved_head_and_an_unreadable_guard(rt, gh):
    gh.on("pr diff 801", WEAKER)
    moved = invoke(rt, ["queue", "add", "801", "--expected-head", "b" * 40])
    assert moved.exit_code == 1 and keys(rt) == []
    gh.on("pr diff 801", Result(1, "", "unavailable"))
    unreadable = invoke(rt, ["queue", "add", "801", "--expected-head", HEAD])
    assert unreadable.exit_code == 1 and keys(rt) == []


def test_ship_pins_the_reviewed_head_and_passes_the_queues_refusal_on(rt, gh):
    pinned = invoke(rt, ["head", "ship", "801", "review r", "--reviewed-head", HEAD])
    row = json.loads(rt.state_file.read_text())["items"][-1]
    assert pinned.exit_code == 0 and row["reviewed_head"] == HEAD
    moved = invoke(rt, ["head", "ship", "801", "review r", "--reviewed-head", "f" * 40])
    assert moved.exit_code == 1 and "current reviewed head differs" in moved.stderr
    empty = invoke(rt, ["head", "ship", "801", "review r", "--reviewed-head", ""])
    assert empty.exit_code == 1 and "--reviewed-head requires one normal PR" in empty.stderr


@pytest.mark.parametrize("argv", [["801", "--reviewed-head", HEAD], ["801", "", "--reviewed-head", HEAD], ["801", "--for", "web=abc"], ["801", "--dry-run"]])
def test_ship_usage_errors_are_exit_2_and_queue_nothing(rt, argv):
    out = invoke(rt, ["head", "ship", *argv])
    assert out.exit_code == 2 and "usage:" in out.stderr and keys(rt) == []


def test_ship_says_when_more_than_five_pr_ci_runs_are_in_flight(rt, gh):
    gh.on("--event pull_request", "7\n")
    out = invoke(rt, ["head", "ship", "801"])
    assert out.stdout.splitlines() == ["NOTE: 7 PR CI runs in flight > 5: queue is fine, but push nothing new until it drops", "queued 801"]


@pytest.mark.parametrize(("answer", "pauses"), [
    (Result(124, "", "timed out"), []),
    (Result(1, "", "gh: Bad Gateway (HTTP 502)"), [5, 20, 60]),
    ("not a number\n", []),
])
def test_ship_counts_an_unreadable_pr_ci_listing_as_unknown_not_zero(rt, gh, monkeypatch, answer, pauses):
    """Bead p1mu: a gh run list timeout (exit 124) or failure is no evidence of 0 runs in flight; say unknown and wait."""
    slept = []
    monkeypatch.setattr(hzlib, "sleep", slept.append)
    gh.on("--event pull_request", answer)
    out = invoke(rt, ["head", "ship", "801"])
    assert slept == pauses
    assert sum("--event pull_request" in line for line in gh.lines()) == len(pauses) + 1
    assert out.stdout.splitlines()[0].startswith("NOTE: PR CI runs in flight unknown (") and "push nothing new until it can be read" in out.stdout
    assert out.stdout.splitlines()[-1] == "queued 801"


def test_ship_fix_forward_goes_to_the_queues_lane_with_its_options(rt, gh):
    out = invoke(rt, ["head", "ship", "801", "--fix-forward", "--for", "web-2=9kk", "--dry-run"])
    assert out.exit_code == 1 and keys(rt) == []  # the lane checked and refused (no red main in this script); nothing queued
    assert any("fix-forward" in line for line in (out.stdout + out.stderr).splitlines())


def test_ship_fix_forward_passes_reviewed_head_to_the_lane_which_refuses_it(rt, gh):
    """Blocker: --reviewed-head was dropped, so the lane pinned whatever the PR head is now. It reaches the queue, as
    the script's "$@" did, and the queue refuses it in the fix-forward lane: nothing is queued."""
    out = invoke(rt, ["head", "ship", "801", "--fix-forward", "--for", "web-2=9kk", "--reviewed", "r", "--reviewed-head", HEAD])
    assert out.exit_code == 1 and "--reviewed-head requires one normal PR" in out.stderr and keys(rt) == [], out
    assert not any("pr merge" in line for line in gh.lines())


def test_ship_fix_forward_passes_a_positional_reason_to_the_lane_which_refuses_it(rt, gh):
    out = invoke(rt, ["head", "ship", "801", "independent review: r", "--fix-forward", "--for", "web-2=9kk"])
    assert out.exit_code == 1 and "--fix-forward takes exactly one core PR" in out.stderr and keys(rt) == [], out


# ----------------------------------------------------------------------------- pr
@pytest.fixture
def worktree(gh, tmp_path, monkeypatch):
    """A scripted worktree on branch fix/x at HEAD, clean, containing origin/main; the remote branch does not exist."""
    monkeypatch.setattr(deps, "commit_meta", lambda worktree, pr=None, ref="": ([], 1))
    monkeypatch.setattr(preflight_area, "texts_check", lambda rt, worktree, *, title, body="": [])
    gh.on("rev-parse --abbrev-ref HEAD", "fix/x\n").on("status --porcelain", "").on("fetch --quiet origin main", "")
    gh.on("merge-base --is-ancestor origin/main " + HEAD, "").on("ls-remote --heads origin refs/heads/fix/x", "").on("rev-parse HEAD", HEAD + "\n")
    gh.on("remote get-url origin", f"git@github.com:{CORE}.git\n").on("rev-list --count origin/main.." + HEAD, "1\n")
    gh.on("pr list -R " + CORE + " --head fix/x", [])
    body = tmp_path / "body.md"
    body.write_text("What changed for users.\n")
    return body


def test_pr_without_live_checks_everything_and_prints_the_plan_but_pushes_and_opens_nothing(rt, gh, worktree):
    out = invoke(rt, ["--format", "json", "head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree)])
    result = doc(out)
    assert out.exit_code == 0 and result.verdict == "dry_run", out
    assert any(f"gate run --max-wait 1800 -- git push origin {HEAD}:refs/heads/fix/x" in line for line in result.lines)
    assert any("gh pr create" in line and "--body-file" in line for line in result.lines)
    assert not gh.writes() and not any("git push" in " ".join(c) for c in gh.calls) and not any(c[:3] == ["gh", "pr", "merge"] for c in gh.calls)


OPENED = {"number": 801, "title": "fix(web): keep the draft", "body": "What changed for users.\n", "state": "OPEN", "headRefName": "fix/x", "headRefOid": HEAD,
          "baseRefName": "main", "isCrossRepository": False, "headRepositoryOwner": {"login": CORE.split("/")[0]}, "headRepository": {"name": CORE.split("/")[1]},
          "url": "https://example.invalid/pull/801"}


def live_pr(gh, adopted=None, **view):
    """The forge side of a live run: no PR before the push (or `adopted`, an open one), one after create; the read back is OPENED + `view`."""
    if adopted is None:
        gh.on("pr list -R " + CORE + " --head fix/x", [], [], [], [OPENED])  # push gate, plan, before create, after create
    else:
        gh.on("pr list -R " + CORE + " --head fix/x", [], [adopted])
    gh.on("gate run --max-wait", "pushed\n").on("pr create", "https://example.invalid/pull/801\n")
    gh.on("pr view 801 -R " + CORE + " --json number", {**OPENED, **view})


def test_pr_live_pushes_the_checked_sha_once_under_the_run_lock_opens_the_pr_and_ships(rt, gh, worktree):
    live_pr(gh)
    bodies = []
    gh.on("pr create", lambda argv: bodies.append((argv[argv.index("--body-file") + 1], Path(argv[argv.index("--body-file") + 1]).read_text())) or "https://example.invalid/pull/801\n")
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 0 and out.stdout.splitlines()[-2:] == ["queued 801", "801"], out
    item = json.loads(rt.state_file.read_text())["items"][-1]
    assert item["guarded_head"] == HEAD and "expected_head" not in item and not item["reviewed_head"]  # plain: the batch queue may take it
    lines = [" ".join(c) for c in gh.calls]
    push = [line for line in lines if "git push" in line]
    assert len(push) == 1 and push[0].endswith(f"-m steuermaschine.app gate run --max-wait 1800 -- git push origin {HEAD}:refs/heads/fix/x")
    assert not any("--force" in c or "+" + HEAD in " ".join(c) for c in gh.calls)  # never forced
    assert not any("make" in c for c in gh.calls)  # the repository's own PR route is never run
    create = next(c for c in gh.calls if c[:3] == ["gh", "pr", "create"])
    assert create[create.index("--title") + 1] == "fix(web): keep the draft"
    assert bodies[0][0] != str(worktree) and bodies[0][1] == "What changed for users.\n"  # a private copy of the checked text
    assert not Path(bodies[0][0]).exists()  # and removed afterwards
    order = [next(i for i, line in enumerate(lines) if needle in line) for needle in ("git push", "pr create", "pr diff 801")]
    assert order == sorted(order)
    assert not any(c[:3] == ["gh", "pr", "merge"] or "--auto" in c for c in gh.calls)  # merging is the queue's job; auto-merge is never switched on
    assert keys(rt) == ["801"]


HUNG = Result(124, "", "timed out after 40s: git")
GITHUB_READS = ["fetch --quiet origin main", "ls-remote --heads origin refs/heads/fix/x"]


@pytest.mark.parametrize("read", GITHUB_READS)
def test_pr_asks_github_again_when_a_read_hangs(rt, gh, worktree, monkeypatch, read):
    """On 23 December one fetch hung after seven minutes of checks and ended the ship; the same fetch took 3.5 s a moment later."""
    monkeypatch.setattr(fetching, "PAUSE", 0)
    live_pr(gh)
    gh.on(read, HUNG, HUNG, "")
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 0 and keys(rt) == ["801"], out
    assert len([line for line in gh.lines() if read in line]) == 3 and len([line for line in gh.lines() if "git push" in line]) == 1


@pytest.mark.parametrize("read", GITHUB_READS)
def test_pr_waits_when_github_never_answers_and_has_pushed_nothing(rt, gh, worktree, monkeypatch, read):
    monkeypatch.setattr(fetching, "PAUSE", 0)
    live_pr(gh)
    gh.on(read, HUNG)
    out = invoke(rt, ["--format", "json", "head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 75 and doc(out).verdict == "wait", out
    assert "GitHub did not answer, asked 3 times (timed out after 40s: git); this run pushed nothing. Run the same command again later" in out.stderr
    assert not published(gh) and keys(rt) == []


def test_pr_refuses_a_remote_branch_that_cannot_be_compared_for_another_reason(rt, gh, worktree):
    live_pr(gh)
    gh.on("fetch --quiet origin main", Result(128, "", "fatal: couldn't find remote ref main"))
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 2 and "cannot fetch origin/main: fatal: couldn't find remote ref main" in out.stderr and not published(gh), out
    assert len([line for line in gh.lines() if "fetch --quiet origin main" in line]) == 1


def test_pr_no_queue_pushes_opens_and_guards_the_pr_but_queues_nothing(rt, gh, worktree):
    """Builders need "open the PR, do not merge" without relying on the review stop: `--no-queue` stops after the guard."""
    live_pr(gh)
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live", "--no-queue"])
    assert out.exit_code == 0 and out.stdout.splitlines()[-3:] == ["head pr: guard 801 (--no-queue: the PR is not queued)", "PASS 801", "801"], out
    assert keys(rt) == [] and len([c for c in gh.calls if "git push" in " ".join(c)]) == 1
    assert not any(c[:3] == ["gh", "pr", "merge"] or "--auto" in c for c in gh.calls)


def test_a_shipped_pr_is_in_the_flow_record_with_its_issue_branch_and_head_and_then_in_the_queue(rt, gh, worktree):
    live_pr(gh)
    assert invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"]).exit_code == 0
    review, checks = flow_record.lines()
    assert {k: review.get(k) for k in ("step", "repo", "pr", "bead", "branch", "sha", "title")} == {
        "step": "review", "repo": "core", "pr": 801, "bead": "abc", "branch": "fix/x", "sha": HEAD, "title": "fix(web): keep the draft"}
    assert (checks["step"], checks["repo"], checks["pr"]) == ("checks", "core", 801)


def test_pr_with_an_operator_authorization_queues_a_flagged_diff_pinned_to_the_pushed_head(rt, gh, worktree):
    """One command after the push: the operator's --authorize-guard reaches the queue with the pushed head."""
    live_pr(gh)
    gh.on("pr diff 801", WEAKER).on("--json baseRefOid", {"baseRefOid": "b" * 40})
    refused = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert refused.exit_code == 2 and "--authorize-guard" in refused.stderr + refused.stdout and keys(rt) == [], refused
    live_pr(gh, adopted=OPENED)  # the same command again: the PR is open and the branch holds the pushed head
    gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{HEAD}\t{BRANCH_REF}\n")
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live", "--authorize-guard", "specific triage"])
    assert out.exit_code == 0, out
    item = json.loads(rt.state_file.read_text())["items"][-1]
    auth = item["guard_authorization"]
    assert (item["key"], item["expected_head"], auth["head"], auth["reason"], auth["findings"]) == ("801", HEAD, HEAD, "specific triage", ["coe"])
    assert len([c for c in gh.calls if "gate run --max-wait" in " ".join(c)]) == 1  # one push in all


def test_the_ship_step_refuses_an_authorization_without_the_checked_head_or_with_a_review_reason():
    from steuermaschine_heinzel.native.ship_lib import ship as step

    assert step.ship("801", authorize="x").returncode == 2
    assert step.ship("801", "review r", expected_head=HEAD, authorize="x").returncode == 2


def test_pr_no_queue_of_a_flagged_diff_is_needs_review_and_queues_nothing(rt, gh, worktree):
    live_pr(gh)
    gh.on("pr diff 801", WEAKER)
    flagged = invoke(rt, ["--format", "json", "head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live", "--no-queue"])
    result = doc(flagged)
    assert flagged.exit_code == 2 and result.verdict == "needs_review" and "NEEDS_REVIEW 801" in result.lines and result.lines[-1] == "801"
    assert keys(rt) == []


def test_pr_body_changed_after_the_check_is_not_what_gh_reads(rt, gh, worktree):
    """gh used to re-read the user's file at create time; the file now changes during the push, gh gets the checked text."""
    live_pr(gh)
    bodies = []
    gh.on("gate run --max-wait", lambda argv: (worktree.write_text(f"Prepared for {TERM}.\n"), "pushed\n")[1])
    gh.on("pr create", lambda argv: bodies.append(Path(argv[argv.index("--body-file") + 1]).read_text()) or "https://example.invalid/pull/801\n")
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 0 and bodies == ["What changed for users.\n"], out


def test_pr_of_a_focus_head_goes_ahead_as_a_fast_check_and_a_release_branch_is_a_full_exclusive_run(rt, gh, worktree):
    live_pr(gh)
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    push = [" ".join(c) for c in gh.calls if "git push" in " ".join(c)]
    assert out.exit_code == 0 and "--exclusive" not in push[0] and "--priority" not in push[0]  # an ordinary head queues as usual
    pr_owned.save_pending(rt.providers.store, CORE, "fix/x", HEAD)  # reset the fixture for a separate first publication
    rt.providers.store.save("focus", "list", {str(Path(".").resolve()): {"for": "0.9.41"}})
    gh.calls.clear()
    live_pr(gh)
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    push = [" ".join(c) for c in gh.calls if "git push" in " ".join(c)]
    assert out.exit_code == 0, out
    assert push[0].endswith(f"gate run --max-wait 1800 --priority 2 -- git push origin {HEAD}:refs/heads/fix/x")  # ahead of the fast checks that wait
    assert "--exclusive" not in push[0] and "--full" not in push[0] and "critical path: ahead of the other pushes" in out.stdout + out.stderr
    assert deps.gate(5, exclusive=True)[-6:] == ["5", "--priority", "2", "--full", "--exclusive", "--"]  # only a full run is exclusive


def test_pr_of_a_release_branch_pushes_as_a_full_exclusive_run(rt, gh, worktree):
    """A release push keeps the machine to itself under the load bars: it never takes the fast lane."""
    gh.on("rev-parse --abbrev-ref HEAD", "release/v0.9.54\n").on("ls-remote --heads origin refs/heads/release/v0.9.54", "")
    gh.on("pr list -R " + CORE + " --head release/v0.9.54", [], [], [], [])
    out = invoke(rt, ["head", "pr", "abc", "chore(release): v0.9.54", "--body-file", str(worktree)])
    text = out.stdout + out.stderr
    assert f"--priority 2 --full --exclusive -- git push origin {HEAD}:refs/heads/release/v0.9.54" in text, text


def test_pr_refuses_when_head_moves_during_the_checks_and_pushes_nothing(rt, gh, worktree):
    live_pr(gh)
    gh.on("rev-parse HEAD", HEAD + "\n", "f" * 40 + "\n")
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1 and "moved while it was checked" in out.stderr and not published(gh), out


def test_pr_opens_no_pr_when_head_moved_during_the_wait_for_the_run_lock(rt, gh, worktree):
    live_pr(gh)
    gh.on("rev-parse HEAD", HEAD + "\n", HEAD + "\n", "f" * 40 + "\n")  # before the checks, after them, after the push
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1 and "HEAD moved while this command waited for the run lock" in out.stderr, out
    pushes = [c for c in gh.calls if "push" in c]
    assert len(pushes) == 1 and pushes[0][-1] == f"{HEAD}:refs/heads/fix/x"  # what went out is the checked commit
    assert not any(c[:3] == ["gh", "pr", "create"] for c in gh.calls) and keys(rt) == []


def test_pr_gives_up_with_75_when_the_run_lock_is_not_free_within_the_setting(rt, gh, worktree, monkeypatch):
    live_pr(gh)
    configure = deps.configure
    monkeypatch.setattr(deps, "configure", lambda: {**configure(), "head_pr_lock_max_wait_seconds": 5})
    gh.on("gate run --max-wait", Result(75, "", "sm gate: gave up after 5s (max wait 5s)\n"))
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 75 and "not free within 5s" in out.stderr and "nothing was pushed" in out.stderr, out
    assert any(c[-6:-2] == ["--max-wait", "5", "--", "git"] or "--max-wait 5 --" in " ".join(c) for c in gh.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in gh.calls) and keys(rt) == []


def test_pr_names_the_failing_hook_and_test_lines_of_a_failed_push(rt, gh, worktree):
    live_pr(gh)
    output = "ruff check....Passed\nunit tests....\x1b[41mFailed\x1b[m\n- hook id: unit\n" + "noise\n" * 40 + "FAILED tests/a_test.py::test_a - boom\n"
    gh.on("gate run --max-wait", Result(1, output, "error: failed to push some refs to 'origin'\n"))
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1, out
    assert "the push exited 1; no PR was opened: unit tests....Failed | - hook id: unit | FAILED tests/a_test.py::test_a - boom" in out.stderr, out
    assert not any(c[:3] == ["gh", "pr", "create"] for c in gh.calls)


DROPPED = Result(243, "confidential terms in the commits being pushed....Passed\n", "Connection to github.com closed by remote host.\n")


def test_pr_pushes_once_more_when_only_the_connection_was_lost(rt, gh, worktree):
    live_pr(gh)
    gh.on("ls-remote --heads origin refs/heads/fix/x", "").on("gate run --max-wait", DROPPED, Result(0, "", ""))
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 0 and "pushing once more" in out.stdout + out.stderr, out
    assert sum("push" in c and "gate" in c for c in gh.calls) == 2


def test_pr_says_plainly_that_the_connection_was_lost(rt, gh, worktree):
    live_pr(gh)
    gh.on("ls-remote --heads origin refs/heads/fix/x", "").on("gate run --max-wait", DROPPED)
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 243 and "head pr: connection to GitHub lost during the push" in out.stderr, out
    assert "confidential" not in out.stderr.split("no PR was opened")[0]
    assert sum("push" in c and "gate" in c for c in gh.calls) == 2 and not any(c[:3] == ["gh", "pr", "create"] for c in gh.calls)


def test_a_credential_in_the_commits_stops_the_push_and_opens_no_pr(rt, gh, worktree, monkeypatch):
    live_pr(gh)
    gh.on("ls-remote --heads origin refs/heads/fix/x", "")
    asked = []
    monkeypatch.setattr(leaks, "refusal", lambda run, where, sha, remote, env: asked.append((sha, remote)) or "1 credential(s) in the commits to push: abc a.py:1 (rule); nothing was pushed")
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1 and "1 credential(s) in the commits to push: abc a.py:1 (rule); nothing was pushed" in out.stderr, out
    assert len(asked) == 1 and asked[0][1] == "origin" and len(asked[0][0]) == 40
    assert not any("push" in c and "gate" in c for c in gh.calls) and not any(c[:3] == ["gh", "pr", "create"] for c in gh.calls)


def test_a_push_failure_without_a_known_line_shows_the_last_lines():
    assert push_failure.digest("") == ""
    assert push_failure.digest("a\n\nb\n") == "a | b"
    assert push_failure.digest("\n".join(f"FAILED t.py::test_{n}" for n in range(11))).endswith("| +3 more lines")


def test_a_failed_hook_shows_its_own_error_lines_even_after_much_noise():
    out = "\n".join(["ruff.....................................................................Passed",
                     "main schedule policy.....................................................Failed",
                     "- hook id: main-schedule-policy", "- exit code: 1", "",
                     ".github/main-schedule.json is stale: run uv run python scripts/main_schedule_policy.py",
                     "lock check...............................................................Failed",
                     "- hook id: lock", "- exit code: 1", "the lock file does not match the manifest",
                     "types....................................................................Failed",
                     "- hook id: types", *[f"src/a.py:{n}: error: bad" for n in range(12)],
                     "error: failed to push some refs to 'origin'"])
    shown = push_failure.digest(out)
    assert ".github/main-schedule.json is stale: run uv run python scripts/main_schedule_policy.py" in shown
    assert "the lock file does not match the manifest" in shown and "more lines" in shown and "failed to push" not in shown


@pytest.mark.parametrize(("view", "why"), [
    ({"isCrossRepository": True, "headRepositoryOwner": {"login": "someone-else"}}, "from another repository (a fork)"),
    ({"headRefOid": "f" * 40}, "not at the pushed head"),
    ({"baseRefName": "release"}, "not into main"),
    ({"headRefName": "fix/y"}, "not on the branch fix/x"),
])
def test_pr_ships_only_the_pr_of_this_repository_at_the_pushed_sha(rt, gh, worktree, view, why):
    adopted = {**OPENED, **view}
    live_pr(gh, adopted=adopted, **view)
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1 and why in out.stderr and "it is not shipped" in out.stderr, out
    assert keys(rt) == [] and not any("pr diff 801" in line for line in gh.lines())


PR_HEAD_ARGS = ["head", "pr", "abc", "fix(web): keep the draft", "--live"]
OLD_HEAD = "b" * 40
BRANCH_REF = "refs/heads/fix/x"


def stale_pr_after_push(gh):
    older = {**OPENED, "headRefOid": OLD_HEAD}
    live_pr(gh, adopted=older)
    gh.on("fetch --quiet origin fix/x", "").on(f"merge-base --is-ancestor {OLD_HEAD} {HEAD}", "")
    gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{OLD_HEAD}\t{BRANCH_REF}\n", f"{HEAD}\t{BRANCH_REF}\n")
    return older


def test_pr_rechecks_one_stale_read_and_ships_only_the_pushed_head(rt, gh, worktree):
    older = stale_pr_after_push(gh)
    gh.on("pr view 801 -R " + CORE + " --json number", older, OPENED)
    out = invoke(rt, PR_HEAD_ARGS)
    assert out.exit_code == 0 and keys(rt) == ["801"], out
    assert sum("git push" in line for line in gh.lines()) == 1
    assert sum("--json number,state,title,body" in line for line in gh.lines()) == 2
    assert not any("pr create" in line for line in gh.lines())


def test_pr_asks_again_for_the_remote_branch_that_its_head_contains(rt, gh, worktree, monkeypatch):
    monkeypatch.setattr(fetching, "PAUSE", 0)
    older = stale_pr_after_push(gh)
    gh.on("pr view 801 -R " + CORE + " --json number", older, OPENED).on("fetch --quiet origin fix/x", HUNG, "")
    out = invoke(rt, PR_HEAD_ARGS)
    assert out.exit_code == 0 and keys(rt) == ["801"] and len([line for line in gh.lines() if "fetch --quiet origin fix/x" in line]) == 2, out


def test_pr_waits_on_an_old_view_then_resumes_by_number_without_a_duplicate_or_push(rt, gh, worktree):
    older = stale_pr_after_push(gh)
    gh.on("pr view 801 -R " + CORE + " --json number", older)
    out = invoke(rt, PR_HEAD_ARGS)
    assert out.exit_code == 75 and "Waiting for GitHub to show" in out.stderr and "new branch" not in out.stderr, out
    assert keys(rt) == [] and not any("pr diff 801" in line for line in gh.lines())
    gh.calls.clear()
    gh.on("pr list -R " + CORE + " --head fix/x", [])  # listing can independently lag the direct PR read
    gh.on("pr view 801 -R " + CORE + " --json number", OPENED)
    resumed = invoke(rt, PR_HEAD_ARGS)
    assert resumed.exit_code == 0 and keys(rt) == ["801"], resumed
    assert "no push needed" in resumed.stdout and not any("git push" in line or "pr create" in line for line in gh.lines())


def test_pr_refuses_when_git_has_a_different_tip_after_push(rt, gh, worktree):
    older = stale_pr_after_push(gh)
    gh.on("pr view 801 -R " + CORE + " --json number", older)
    moved = "c" * 40
    gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{OLD_HEAD}\t{BRANCH_REF}\n", f"{moved}\t{BRANCH_REF}\n")
    out = invoke(rt, PR_HEAD_ARGS)
    assert out.exit_code == 1 and f"now points at {moved[:8]}" in out.stderr, out
    assert keys(rt) == [] and not any("pr create" in line for line in gh.lines())


def test_pr_waits_if_the_second_read_is_unavailable(rt, gh, worktree):
    older = stale_pr_after_push(gh)
    gh.on("pr view 801 -R " + CORE + " --json number", older, Result(1, "", "read unavailable"))
    out = invoke(rt, PR_HEAD_ARGS)
    assert out.exit_code == 75 and "head cannot be confirmed" in out.stderr, out
    assert keys(rt) == [] and not any("pr create" in line for line in gh.lines())


def test_pr_refuses_different_repository_on_the_second_read(rt, gh, worktree):
    older = stale_pr_after_push(gh)
    gh.on("pr view 801 -R " + CORE + " --json number", older, {**OPENED, "isCrossRepository": True})
    out = invoke(rt, PR_HEAD_ARGS)
    assert out.exit_code == 1 and "from another repository" in out.stderr, out
    assert keys(rt) == [] and not any("pr create" in line for line in gh.lines())


def admit_args(rt, worktree, monkeypatch):
    rt.providers.vcs.h, rt.providers.vcs.b = HEAD, "fix/x"
    monkeypatch.setattr(head_admit, "check_probe", lambda ctx: "check ready")
    monkeypatch.setattr(head_admit, "suite_probe", lambda ctx: "suite ready")
    monkeypatch.setattr(head_admit, "protected_changes", lambda ctx: [])
    return ["head", "admit", str(worktree.parent), "--set", "bead=abc", "--set", "title=fix(web): keep the draft", "--live"]


@pytest.mark.parametrize(("changes", "error"), [({}, ""), ({"baseRefName": "release"}, "not into main"), ({"state": "CLOSED"}, "not open")])
def test_admit_reconciles_an_interrupted_successful_push_without_replacing_the_pr(rt, gh, worktree, monkeypatch, changes, error):
    args = admit_args(rt, worktree, monkeypatch)
    stale_pr_after_push(gh)

    def publish(_argv):
        intent = pr_owned.pending_pr(rt.providers.store, CORE, "fix/x", HEAD)
        assert intent["number"] == 801 and intent["before"] == OLD_HEAD and "guard" not in intent
        gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{HEAD}\t{BRANCH_REF}\n")
        raise KeyboardInterrupt  # origin accepted the push, but the client did not get its reply

    gh.on("gate run --max-wait", publish)
    stopped = invoke(rt, args)
    assert stopped.exit_code == 130, stopped
    assert keys(rt) == []
    gh.on("pr list -R " + CORE + " --head fix/x", [{**OPENED, "number": 802}])
    gh.on("pr view 801 -R " + CORE + " --json number,state,title,body", {**OPENED, **changes})
    gh.on("pr view 801 -R " + CORE + " --json number,state,headRefName", {**OPENED, **changes})
    result = invoke(rt, args)
    assert sum("git push" in line for line in gh.lines()) == 1 and not any("pr create" in line for line in gh.lines())
    if error:
        assert result.exit_code == 1 and error in result.stdout, result
        assert keys(rt) == [] and not any("pr diff 801" in line for line in gh.lines())
    else:
        assert result.exit_code == 0 and keys(rt) == ["801"], result
        assert any("pr diff 801" in line for line in gh.lines())
        assert pr_owned.pending_pr(rt.providers.store, CORE, "fix/x", HEAD)["guard"] == "done"


def test_admit_runs_the_guard_on_a_preexisting_exact_pr_without_pushing(rt, gh, worktree, monkeypatch):
    args = admit_args(rt, worktree, monkeypatch)
    live_pr(gh, adopted=OPENED)
    gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{HEAD}\t{BRANCH_REF}\n")
    result = invoke(rt, args)
    assert result.exit_code == 0 and keys(rt) == ["801"], result
    assert any("pr diff 801" in line for line in gh.lines())
    assert not any("git push" in line or "pr create" in line for line in gh.lines())


def test_admit_retries_unpublished_intent_only_at_the_original_ref_and_pr(rt, gh, worktree, monkeypatch):
    args = admit_args(rt, worktree, monkeypatch)
    older = stale_pr_after_push(gh)
    gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{OLD_HEAD}\t{BRANCH_REF}\n")
    gh.on("gate run --max-wait", Result(75, "", "lock unavailable"), "pushed")
    first = invoke(rt, args)
    assert first.exit_code == 75 and not keys(rt), first
    assert not pr_owned.pending_pr(rt.providers.store, CORE, "fix/x", HEAD).get("pushed")
    gh.on("pr view 801 -R " + CORE + " --json number,state,title,body", older, OPENED)
    gh.on("pr view 801 -R " + CORE + " --json number,state,headRefName", OPENED)
    result = invoke(rt, args)
    assert result.exit_code == 0 and keys(rt) == ["801"], result
    assert sum("git push" in line for line in gh.lines()) == 2 and not any("pr create" in line for line in gh.lines())


def test_admit_guard_cannot_queue_a_replacement_head(rt, gh, worktree, monkeypatch):
    args = admit_args(rt, worktree, monkeypatch)
    live_pr(gh, adopted=OPENED)
    gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{HEAD}\t{BRANCH_REF}\n")
    gh.on("--json headRefOid", {"headRefOid": HEAD}, {"headRefOid": OLD_HEAD})
    result = invoke(rt, args)
    # jbjby on integrate: the series' --guard-head is integrate's --expected-head, whose refusal names the moved head
    assert result.exit_code == 1 and "the PR head is unreadable or moved while the diff guard read it" in result.stdout, result
    assert keys(rt) == [] and "guard" not in pr_owned.pending_pr(rt.providers.store, CORE, "fix/x", HEAD)


@pytest.mark.parametrize("row", [
    {"repo": CORE + "-plugins", "status": "queued", "guarded_head": HEAD, "reviewed_head": HEAD},
    {"repo": CORE, "status": "queued", "guarded_head": OLD_HEAD, "reviewed_head": OLD_HEAD},
    {"repo": CORE, "status": "needs work", "guarded_head": HEAD, "reviewed_head": HEAD},
])
def test_admit_does_not_skip_independent_review_with_unrelated_queue_history(rt, gh, worktree, monkeypatch, row):
    args = admit_args(rt, worktree, monkeypatch)
    live_pr(gh, adopted=OPENED)
    gh.on(f"ls-remote --heads origin {BRANCH_REF}", f"{HEAD}\t{BRANCH_REF}\n")
    gh.on("pr diff 801", WEAKER)
    item = {"key": "plugins 801" if row["repo"] != CORE else "801", "pr": "801", "after": [], **row}
    state = json.loads(rt.state_file.read_text()) | {"items": [item]}
    rt.state_file.write_text(json.dumps(state))
    result = invoke(rt, args)
    # on integrate a flagged head of a repository without required independent review stops at the guard (it needs
    # --expected-head with --authorize-guard); either way the old queue rows never stand in for the review
    assert result.exit_code == 1 and ("an independent review first" in result.stdout or "sm head pr refused: FLAG 801" in result.stdout), result
    assert json.loads(rt.state_file.read_text())["items"] == [item]
    assert not any("git push" in line or "pr create" in line for line in gh.lines())


def test_pr_refuses_a_worktree_whose_origin_is_another_repository(rt, gh, worktree):
    gh.on("remote get-url origin", "https://github.com/someone/plugins.git\n")
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 2 and f"origin is not {CORE}" in out.stderr and not published(gh), out


def test_pr_refuses_when_the_head_has_commits_the_preflight_did_not_check(rt, gh, worktree):
    gh.on("rev-list --count origin/main.." + HEAD, "3\n")  # the preflight saw 1 (no local origin/main, say)
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1 and "not every commit was checked" in out.stderr and not published(gh), out


def test_pr_with_a_reason_pins_the_ship_step_to_the_pushed_sha(rt, gh, worktree, monkeypatch):
    live_pr(gh)
    seen = []
    monkeypatch.setattr(deps, "ship", lambda number, reason="", reviewed_head=None, authorize=None: seen.append((number, reason, reviewed_head)) or deps.Done(0, "queued 801\n"))
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--reason", "independent review r", "--live"])
    assert out.exit_code == 0 and seen == [("801", "independent review r", HEAD)], out


@pytest.mark.parametrize(("needle", "answer", "code", "message"), [
    ("rev-parse --abbrev-ref HEAD", "main\n", 1, "not a work branch"),
    ("status --porcelain", "?? scratch.txt\n", 1, "uncommitted changes"),
    ("merge-base --is-ancestor origin/main " + HEAD, Result(1, "", ""), 2, "behind origin/main"),
    ("ls-remote --heads origin refs/heads/fix/x", "a" * 40 + "\trefs/heads/fix/x\n", 2, "never rebases and never forces. Nothing was pushed. Either bring them in (git merge origin/fix/x"),
])
def test_pr_refuses_before_any_push(rt, gh, worktree, needle, answer, code, message):
    gh.on(needle, answer).on("merge-base --is-ancestor " + "a" * 40, Result(1, "", "")).on("fetch --quiet origin fix/x", "")
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == code and message in out.stderr, out
    assert not any("git push" in " ".join(c) for c in gh.calls) and not gh.writes()


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("problems", [["title: not a conventional commit subject -> use type(scope): text"], ["body: a confidential term (line 3) -> remove it"]])
def test_pr_publishes_nothing_when_the_title_or_the_body_must_not_be_published(rt, gh, worktree, monkeypatch, live, problems):
    """Publishing is irreversible: a violating title or body means zero writes, also in a dry run, and the output
    carries the check's own lines only."""
    seen = {}
    monkeypatch.setattr(preflight_area, "texts_check", lambda rt, worktree, *, title, body="": seen.update(title=title, body=body) or problems)
    out = invoke(rt, ["head", "pr", "abc", "Fixes stuff", "--body-file", str(worktree), *(["--live"] if live else [])])
    assert out.exit_code == 1 and problems[0] in out.stderr and "nothing was pushed or opened" in out.stderr
    assert seen == {"title": "Fixes stuff", "body": "What changed for users.\n"}
    assert not gh.writes() and not any("git push" in " ".join(c) or c[:3] == ["gh", "pr", "create"] for c in gh.calls)
    assert not any(c[:2] == ["gh", "pr"] and c[2] in ("create", "merge", "edit") for c in gh.calls)


REAL_TEXTS_CHECK = preflight_area.texts_check
REAL_COMMIT_META = deps.commit_meta


@pytest.fixture
def checked(tmp_path, worktree, monkeypatch, gh):
    """A worktree that has the head's confidentiality checker; the preflight area's real `texts_check` runs, the
    checker itself answers from the scripted runner."""
    head = tmp_path / "wt"
    (head / "scripts").mkdir(parents=True)
    (head / "scripts" / "check_confidentiality.py").write_text("# stand-in: the runner is scripted\n")
    monkeypatch.setattr(preflight_area, "texts_check", REAL_TEXTS_CHECK)
    monkeypatch.setenv("CONFIDENTIAL_TERMS", TERM)

    def run_bytes(argv, cwd, timeout, env, input=None):
        result = gh.run(argv, cwd=cwd, timeout=timeout, env=env)
        return result.rc, result.out.encode()

    monkeypatch.setattr(gh, "run_bytes", run_bytes, raising=False)
    gh.on("rev-parse --is-shallow-repository", "false\n")
    gh.on("rev-parse --verify --end-of-options", HEAD + "\n")
    gh.on("rev-list " + HEAD, HEAD + "\n")
    gh.on("diff-tree --stdin", HEAD + "\0a.py\0").on("rev-list --objects", HEAD + "\n").on("cat-file --batch", "")
    gh.on("cat-file commit " + HEAD, "author Public <test@example.invalid> 1 +0000\ncommitter Public <test@example.invalid> 1 +0000\n\nfix: clean\n")
    return head


def published(gh) -> bool:
    return bool(gh.writes()) or any("git push" in " ".join(c) or c[:3] == ["gh", "pr", "create"] or c[:3] == ["gh", "pr", "merge"] for c in gh.calls)


@pytest.mark.parametrize("live", [False, True])
def test_pr_with_a_bad_title_writes_nothing(rt, gh, worktree, checked, live):
    gh.on("--commit-msg", "", "")  # no term in the title nor in the body
    out = invoke(rt, ["head", "pr", "abc", "Fixes stuff", "--body-file", str(worktree), "--worktree", str(checked), *(["--live"] if live else [])])
    assert out.exit_code == 1 and "PR title: not conventional" in out.stderr and "nothing was pushed or opened" in out.stderr, out
    assert "Fixes stuff" not in out.stderr  # the check names the rule, not the text
    assert not published(gh) and not any("fetch" in c or "ls-remote" in c for c in gh.calls)


@pytest.mark.parametrize("live", [False, True])
def test_pr_with_a_confidential_term_in_the_body_writes_nothing_and_never_prints_the_term(rt, gh, worktree, checked, live):
    worktree.write_text("What changed for users.\nNothing else.\nPrepared for ACME-INTERNAL.\n")
    gh.on("--commit-msg", "", Result(1, "", "text:3: confidential term #2\n"))  # title clean, body: a term on line 3
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--worktree", str(checked), *(["--live"] if live else [])])
    assert out.exit_code == 1 and "PR body: contains a confidential term (line 3)" in out.stderr and "nothing was pushed or opened" in out.stderr, out
    assert "ACME" not in out.stdout + out.stderr
    assert len([c for c in gh.calls if "--commit-msg" in c]) == 2 and not published(gh)


def test_pr_publishes_nothing_when_the_check_itself_refuses(rt, gh, worktree, monkeypatch):
    """The check raises a refusal when it could not check (no checker, no terms): that is never read as "clean"."""
    def unchecked(rt, worktree, *, title, body=""):
        raise Refuse("title and body were not checked, nothing may be published: no terms are loaded", "sm self config")

    monkeypatch.setattr(preflight_area, "texts_check", unchecked)
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1 and "nothing may be published" in out.stderr and "nothing was pushed or opened" in out.stderr
    assert not gh.writes() and not any("git push" in " ".join(c) or c[:3] == ["gh", "pr", "create"] for c in gh.calls)


def test_pr_checks_the_default_body_too(rt, gh, worktree, monkeypatch):
    seen = []
    monkeypatch.setattr(preflight_area, "texts_check", lambda rt, worktree, *, title, body="": seen.append(body) or [])
    assert invoke(rt, ["head", "pr", "abc", "fix: x"]).exit_code == 0
    assert seen == ["Bead abc.\n"]


def test_pr_refuses_a_long_title_an_empty_body_ci_meta_problems_and_a_push_gate_wait(rt, gh, worktree, monkeypatch):
    long = invoke(rt, ["head", "pr", "abc", "x" * 73, "--live"])
    assert long.exit_code == 1 and "title is 73 chars" in long.stderr
    worktree.write_text("  \n")
    assert invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"]).exit_code == 2
    worktree.write_text("body\n")
    monkeypatch.setattr(deps, "commit_meta", lambda worktree, pr=None, ref="": (["commit 1 subject (1 = newest): not conventional -> reword"], 1))
    meta = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert meta.exit_code == 1 and "fix the CI meta problems BEFORE pushing" in meta.stderr and "nothing was pushed or opened" in meta.stderr
    assert not any("git push" in " ".join(c) for c in gh.calls)


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("field", ["title", "body", "branch", "subject", "adopted title", "adopted body"])
def test_pr_never_prints_a_term_from_any_field(rt, gh, tmp_path, worktree, checked, monkeypatch, field, live):
    """Blocker: a term in a commit subject or the branch name was quoted by the meta lines, the branch was printed
    before any check, an adopted PR's title was printed unchecked. The real checks run (the checker scripted); the
    term is put in one field at a time and must be in no output and no file of the sandbox; nothing is shipped."""
    if field in ("adopted title", "adopted body") and not live:
        pytest.skip("a PR is adopted only by a live run")
    monkeypatch.setattr(deps, "commit_meta", REAL_COMMIT_META)
    gh.on("--commit-msg", term_checker)
    branch = f"fix/{TERM}" if field == "branch" else "fix/x"
    gh.on("rev-parse --abbrev-ref HEAD", branch + "\n").on("merge-base origin/main", "b" * 40 + "\n")
    gh.on("log --format=%s", "fix(web): keep the draft\n" + (f"Add {TERM} export\n" if field == "subject" else ""))
    gh.on("rev-list --count origin/main.." + HEAD, "1\n")
    title = f"fix(web): keep the {TERM} draft" if field == "title" else "fix(web): keep the draft"
    worktree.write_text(f"What changed.\nPrepared for {TERM.upper()}.\n" if field == "body" else "What changed for users.\n")
    adopted = {**OPENED, "title": f"fix: ship {TERM}" if field == "adopted title" else OPENED["title"],
               "body": f"Made for {TERM}.\n" if field == "adopted body" else OPENED["body"]}
    live_pr(gh, adopted=adopted, **adopted)
    out = invoke(rt, ["head", "pr", "abc", title, "--body-file", str(worktree), "--worktree", str(checked), *(["--live"] if live else [])])
    assert out.exit_code == 1, out
    assert not leaked(tmp_path, out.stdout, out.stderr, skip=(worktree,)), out
    assert "confidential term" in out.stderr and keys(rt) == []
    if field.startswith("adopted"):
        assert "PR #801 must not be merged as it is; it is not shipped" in out.stderr and not any("pr diff 801" in line for line in gh.lines())
    else:
        assert "nothing was pushed or opened" in out.stderr and not published(gh)


def test_a_cleared_guard_counts_for_the_same_repository_and_the_exact_head_only():
    """Review F2: guard_cleared matched the PR number alone; another repository or a moved head is not cleared."""
    from steuermaschine_heinzel.native.queue_lib import known_failures

    row = {"pr": "801", "repo": CORE, "status": "queued", "reviewed_head": "", "guarded_head": HEAD}
    assert known_failures.guard_cleared("801", [row], CORE, HEAD)
    assert not known_failures.guard_cleared("801", [row], CORE, "f" * 40)
    assert not known_failures.guard_cleared("801", [row], CORE + "-plugins", HEAD)
    assert not known_failures.guard_cleared("801", [row], CORE, "")
    assert not known_failures.guard_cleared("801", [{**row, "status": "needs work"}], CORE, HEAD)


PLUGINS = "helmut-hoffer-von-ankershoffen/heinzel-plugins"


def test_pr_works_for_a_plugins_worktree_the_repository_is_read_from_its_origin(rt, gh, worktree):
    """qtz6 (a): a worktree whose origin is heinzel-plugins opens a plugins PR; the PR is looked up and would be opened there."""
    gh.on("remote get-url origin", f"git@github.com:{PLUGINS}.git\n").on("pr list -R " + PLUGINS + " --head fix/x", [])
    out = invoke(rt, ["--format", "json", "head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree)])
    assert out.exit_code == 0 and doc(out).verdict == "dry_run", out
    assert any(line.startswith("pr list -R " + PLUGINS) for line in gh.lines())  # the push gate still reads core's main CI


def test_the_ship_step_of_a_plugins_pr_gets_the_plugins_key():
    from steuermaschine_heinzel.native.ship_lib import repos

    assert repos.pr_key(PLUGINS, 38) == "plugins 38" and repos.pr_key(CORE, 801) == "801"
    assert repos.known_repo("https://github.com/Helmut-Hoffer-von-Ankershoffen/heinzel-plugins.git") == PLUGINS
    assert repos.known_repo("git@github.com:someone/plugins.git") is None
    with pytest.raises(ValueError, match="not supported by the merge queue"):
        repos.pr_key("helmut-hoffer-von-ankershoffen/steuermaschine", 11)  # no queue key: the PR merges on green checks (repos.queued)
    assert repos.known_repo("git@github.com:helmut-hoffer-von-ankershoffen/steuermaschine.git") == "helmut-hoffer-von-ankershoffen/steuermaschine"
    assert repos.known_repo("https://github.com/helmut-hoffer-von-ankershoffen/heinzel-management.git") == "helmut-hoffer-von-ankershoffen/heinzel-management"
    assert not repos.queued("helmut-hoffer-von-ankershoffen/steuermaschine") and repos.queued(CORE) and repos.queued(PLUGINS)
    assert repos.known_repo("git@github.com:helmut-hoffer-von-ankershoffen/steuermaschine.git", ship=False) is None  # a bare PR number keeps the queue's meaning


@pytest.mark.parametrize("live", [False, True])
def test_pr_refuses_an_unsupported_repository_before_publication(rt, gh, worktree, live, monkeypatch):
    repo = "helmut-hoffer-von-ankershoffen/some-other-repository"
    gh.on("remote get-url origin", f"git@github.com:{repo}.git\n")
    configure = deps.configure
    monkeypatch.setattr(deps, "configure", lambda: {**configure(), "repo": repo})
    out = invoke(rt, ["head", "pr", "abc", "fix: keep the draft", "--body-file", str(worktree), *(["--live"] if live else [])])
    assert out.exit_code == 2 and "not supported by the merge queue" in out.stderr
    assert not published(gh) and keys(rt) == []


def test_a_steuermaschine_worktree_opens_its_pr_and_ends_without_a_queue_entry(rt, gh, worktree, monkeypatch):
    """The public tool repository ships like the others, but has no merge queue: the PR merges when its required checks are green."""
    sm = "helmut-hoffer-von-ankershoffen/steuermaschine"
    configure = deps.configure
    monkeypatch.setattr(deps, "configure", lambda: {**configure(), "repo": sm})
    gh.on("remote get-url origin", f"git@github.com:{sm}.git\n")
    opened = {**OPENED, "headRepository": {"name": "steuermaschine"}}
    gh.on("pr list -R " + sm + " --head fix/x", [], [], [opened])
    gh.on("gate run --max-wait", "pushed\n").on("pr create", "https://example.invalid/pull/801\n").on("pr view 801 -R " + sm + " --json number", opened)
    out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 0 and "has no merge queue: the queue loop squashes PR #801 when its required checks are green" in out.stdout, out
    assert f"{sm}#801" in rt.providers.store.load("direct-merge", "pending")
    assert out.stdout.splitlines()[-1] == "801" and not any("pr diff 801" in line for line in gh.lines()) and keys(rt) == []  # no guard, no queue entry


@pytest.fixture
def sm_pr(gh, worktree, monkeypatch):
    """A steuermaschine worktree whose push opens PR #801."""
    sm = hzlib.SM
    configure = deps.configure
    monkeypatch.setattr(deps, "configure", lambda: {**configure(), "repo": sm})
    gh.on("remote get-url origin", f"git@github.com:{sm}.git\n")
    opened = {**OPENED, "headRepository": {"name": "steuermaschine"}}

    asked = f"api --method POST repos/{sm}/issues/801/labels -f labels[]={direct.LABEL}"
    gh.on(asked, [{"name": direct.LABEL}])
    monkeypatch.setattr(direct, "read", lambda repo, number: {"labels": [{"name": direct.LABEL}] if asked in gh.lines() else [], "headRefName": "fix/x", "headRefOid": HEAD})

    def script(adopted=False, push="pushed\n", **view):
        gh.on("pr list -R " + sm + " --head fix/x", *([[opened]] if adopted else [[], [], [opened]]))
        gh.on("gate run --max-wait", push).on("pr create", "https://example.invalid/pull/801\n")
        gh.on("pr view 801 -R " + sm + " --json", {**opened, **view})
        return ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live"]
    return script


@pytest.mark.parametrize("adopted", [False, True])
def test_ship_notes_what_the_change_does_only_from_the_text_it_published(rt, sm_pr, worktree, adopted):
    """The first sentence of the description goes into the flow record; that of an open pull request is not checked yet at that point."""
    from steuermaschine_heinzel.native.flow_lib import record

    worktree.write_text("## What\n\nThe draft of a mail stays when hz restarts. It was lost.\n")
    out = invoke(rt, sm_pr(adopted=adopted, body="Somebody else wrote this by hand."))
    assert out.exit_code == 0, out
    [line] = [row for row in record.lines() if row["step"] == "review"]
    assert line["pr"] == 801 and line.get("says") == (None if adopted else "The draft of a mail stays when hz restarts")


def held_records(rt):
    return rt.providers.store.load("direct-merge", "held") or {}


def test_ship_hold_opens_the_pr_and_only_a_pinned_queue_add_releases_that_head(rt, gh, sm_pr, real_hold):
    """steuermaschine #281 (21 Dec 2026) merged green before the findings of its review were fixed."""
    out = invoke(rt, [*sm_pr(), "--hold"])
    assert out.exit_code == 0 and f"PR #801 is held: nothing of sm merges it until sm queue add sm 801 --expected-head {HEAD}" in out.stdout, out
    assert not rt.providers.store.load("direct-merge", "pending") and held_records(rt) == {f"{hzlib.SM}#801": {"head": HEAD, "released": ""}}
    unpinned = invoke(rt, ["queue", "add", "sm", "801"])
    assert unpinned.exit_code == 1 and "held by sm ship --hold; release it: sm queue add sm 801 --expected-head SHA" in unpinned.stderr and keys(rt) == []
    moved = invoke(rt, ["queue", "add", "sm", "801", "--expected-head", "f" * 40])
    assert moved.exit_code == 1 and held_records(rt)[f"{hzlib.SM}#801"]["released"] == "", moved  # a refused release releases nothing
    done = invoke(rt, ["queue", "add", "sm", "801", "--expected-head", HEAD])
    assert done.exit_code == 0 and f"at {HEAD[:12]}, no other head" in done.stdout and len(keys(rt)) == 1, done
    assert held_records(rt)[f"{hzlib.SM}#801"]["released"] == HEAD


@pytest.mark.parametrize("push", [Result(75, "", "busy"), Result(1, "", "rejected")])
@pytest.mark.parametrize("adopted", [True, False])
def test_the_hold_is_written_before_the_push_and_survives_its_failure(rt, gh, sm_pr, real_hold, push, adopted):
    """Review B1.1: a push that gave up on the run lock left the open PR unheld, and it merged green."""
    out = invoke(rt, [*sm_pr(adopted=adopted, push=push), "--hold"])
    assert out.exit_code != 0, out
    assert set(held_records(rt)) == ({f"{hzlib.SM}#801"} if adopted else {f"{hzlib.SM}:fix/x"})
    assert "sm ship --hold" in direct.refusal(rt.providers.store, hzlib.SM, 801)
    if adopted:
        order = [" ".join(c) for c in gh.calls]
        assert next(i for i, c in enumerate(order) if "issues/801/labels" in c) < next(i for i, c in enumerate(order) if "gate run" in c)


def test_a_label_that_cannot_be_put_on_the_pr_stops_before_the_push(rt, gh, sm_pr, real_hold):
    argv = [*sm_pr(adopted=True), "--hold"]
    gh.on(f"api --method POST repos/{hzlib.SM}/issues/801/labels -f labels[]={direct.LABEL}", Result(1, "", "HTTP 403"))
    out = invoke(rt, argv)
    assert out.exit_code == 1 and "could not be put on it" in out.stderr and held_records(rt)
    assert not any("gate run" in " ".join(c) for c in gh.calls)


def test_shipping_a_held_pr_again_keeps_it_held(rt, gh, sm_pr, real_hold):
    invoke(rt, [*sm_pr(), "--hold"])
    gh.on("ls-remote --heads origin refs/heads/fix/x", f"{HEAD}\trefs/heads/fix/x\n")
    again = invoke(rt, sm_pr(adopted=True))
    assert again.exit_code == 0 and "is held since an earlier sm ship --hold" in again.stdout, again
    assert not rt.providers.store.load("direct-merge", "pending")


def test_hold_switches_an_armed_auto_merge_off_before_the_push_or_says_so(rt, gh, sm_pr, real_hold):
    armed = {"autoMergeRequest": {"enabledAt": "x"}}
    gh.on("--disable-auto", Result(1, "", "no"), "")
    failed = invoke(rt, [*sm_pr(adopted=True, **armed), "--hold"])
    assert failed.exit_code == 1 and "could not be switched off" in failed.stderr and held_records(rt)
    assert not any("gate run" in " ".join(c) for c in gh.calls)
    assert invoke(rt, [*sm_pr(adopted=True, **armed), "--hold"]).exit_code == 0
    gh.on("ls-remote --heads origin refs/heads/fix/x", f"{HEAD}\trefs/heads/fix/x\n")
    gone = invoke(rt, [*sm_pr(adopted=True, state="MERGED"), "--hold"])
    assert gone.exit_code == 1 and "may have merged before the hold" in gone.stderr


def test_hold_refuses_a_queued_pr_and_a_repository_with_a_queue_before_anything_is_pushed(rt, gh, sm_pr, worktree, monkeypatch):
    _put(rt, key="sm #801", repo=hzlib.SM, pr="801")
    queued = invoke(rt, [*sm_pr(adopted=True), "--hold"])
    assert queued.exit_code == 1 and "sm queue drop sm 801" in queued.stderr, queued
    configure = deps.configure
    monkeypatch.setattr(deps, "configure", lambda: {**configure(), "repo": CORE})
    gh.on("remote get-url origin", f"git@github.com:{CORE}.git\n")
    core = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--live", "--hold"])
    assert core.exit_code == 2 and "--no-queue opens the PR" in core.stderr
    assert not any("gate run" in " ".join(c) for c in gh.calls) and not rt.providers.store.load("direct-merge", "held")
    from steuermaschine_heinzel.native.ship_lib import pr as ship_pr

    monkeypatch.setattr(ship_pr.repos, "queued", lambda repo: False)
    assert "has no word for o/unknown" in ship_pr.unholdable("o/unknown")


def test_a_guard_authorization_for_a_repository_without_a_queue_is_refused_before_anything_is_published(rt, gh, worktree, monkeypatch):
    """steuermaschine #138 (2026-12-08): the authorization was dropped without a word and the flagged PR waited."""
    sm = "helmut-hoffer-von-ankershoffen/steuermaschine"
    configure = deps.configure
    monkeypatch.setattr(deps, "configure", lambda: {**configure(), "repo": sm})
    gh.on("remote get-url origin", f"git@github.com:{sm}.git\n")
    for live in ([], ["--live"]):
        out = invoke(rt, ["head", "pr", "abc", "fix(web): keep the draft", "--body-file", str(worktree), "--authorize-guard", "fixture text", *live])
        assert out.exit_code == 2 and "cannot pass --authorize-guard" in out.stderr and "sm review dispatch" not in out.stderr, out
        assert f"sm queue add sm N --expected-head {HEAD} --authorize-guard" in out.stderr
    assert not any("pr create" in line or "push" in line.split() for line in gh.lines()) and not rt.providers.store.load("direct-merge", "pending")
    from steuermaschine_heinzel.native.ship_lib import pr as ship_pr
    from steuermaschine_heinzel.native.ship_lib import repos

    records = repos.UNQUEUED[1]  # a review rule, no queue word: the review is the route
    assert f"sm review dispatch N -R {records} --live" in ship_pr.unqueued_authorization(records, HEAD) and "queue add" not in ship_pr.unqueued_authorization(records, HEAD)


def test_head_pr_refuses_another_agents_branch_naming_the_owner_and_nothing_is_published(rt, gh, worktree, monkeypatch, tmp_path):
    """nn5m: one writer per branch, enforced by the tool."""
    from steuermaschine_heinzel import state as statedir
    from steuermaschine_heinzel.native import branch_owner

    monkeypatch.setattr(statedir, "path", lambda name, under=None: tmp_path / "owners" / name)
    gh.on("rev-parse --git-common-dir", str(tmp_path / ".git") + "\n").on("symbolic-ref --short refs/remotes/origin/HEAD", "origin/main\n")
    gh.on("rev-parse --abbrev-ref HEAD", "fix/x\n")
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "agent-1")
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree)])  # a dry run by the first writer: nothing recorded
    assert out.exit_code == 0 and not (tmp_path / "owners").exists(), out
    branch_owner.claim(gh, Path("."), "agent-1")  # the first writer owns it
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "agent-2")
    out = invoke(rt, ["head", "pr", "abc", "fix: x", "--body-file", str(worktree), "--live"])
    assert out.exit_code == 1 and "belongs to agent agent-1" in out.stderr and not published(gh), out


def _put(rt, **item):
    data = json.loads(rt.state_file.read_text())
    data["items"].append({"after": [], "status": "queued", "detail": "", "reruns": 0, "noted": "", "added": 1, "reviewed_head": "", **item})
    rt.state_file.write_text(json.dumps(data))


def test_a_bare_number_of_a_merged_core_pr_is_refused_and_names_the_open_entry_of_another_repo(rt, gh):
    """`sm ship 136` meant plugins #136 but queued the long-merged Core #136 ("queued 136"); the plugins entry kept its
    stale reviewed head and the PR sat for two hours."""
    _put(rt, key="plugins #801", repo=PLUGINS, pr="801", status="needs work", reviewed_head="1" * 40)
    gh.on(f"pr view 801 -R {CORE} --json state", {"state": "MERGED"})
    out = invoke(rt, ["queue", "add", "801"])
    assert out.exit_code == 1 and "refused 801: the PR is merged, nothing queued; did you mean plugins #801?" in out.stderr
    assert not any(i["key"] == "801" for i in json.loads(rt.state_file.read_text())["items"] if i.get("added") != 1 and i["status"] == "queued")


def test_a_new_reviewed_head_replaces_the_stale_entry_of_the_same_pr(rt, gh):
    _put(rt, key="plugins #801", repo=PLUGINS, pr="801", status="needs work", reviewed_head="1" * 40, detail="reviewed at 11111111")
    out = invoke(rt, ["queue", "add", "plugins", "801", "--reviewed", "review: R.md", "--reviewed-head", HEAD])
    assert out.exit_code == 0 and "queued plugins #801" in out.stdout, out
    rows = [i for i in json.loads(rt.state_file.read_text())["items"] if i["key"] == "plugins #801"]
    assert len(rows) == 1 and rows[0]["status"] == "queued" and rows[0]["reviewed_head"] == HEAD and rows[0]["guarded_head"] == HEAD
    from steuermaschine_heinzel.native.queue_lib import queue_daemon

    assert rows[0]["guard_digest"] == queue_daemon.findings_digest([])  # what the guard read when it was queued: a later re-pin must match it


def test_an_operator_authorization_combines_with_a_review_pinned_to_the_same_head(rt, gh):
    gh.on("pr diff 801", WEAKER).on("--json baseRefOid", {"baseRefOid": "b" * 40})
    mixed = invoke(rt, ["queue", "add", "plugins", "801", "--authorize-guard", "triage", "--expected-head", HEAD, "--reviewed", "review: R.md",
                        "--reviewed-head", "f" * 40])
    assert mixed.exit_code == 1 and "--expected-head with --reviewed needs --reviewed-head naming the same full SHA" in mixed.stderr
    short = invoke(rt, ["queue", "add", "plugins", "801", "--authorize-guard", "triage", "--expected-head", "abc"])
    assert short.exit_code == 1 and "needs the head SHA: the full 40 characters, or at least 7" in short.stderr
    both = invoke(rt, ["queue", "add", "plugins", "801", "--authorize-guard", "triage", "--expected-head", HEAD, "--reviewed", "review: R.md",
                       "--reviewed-head", HEAD])
    assert both.exit_code == 0, both
    row = [i for i in json.loads(rt.state_file.read_text())["items"] if i["key"] == "plugins #801"][-1]
    assert row["reviewed_head"] == HEAD and row["expected_head"] == HEAD and row["guard_authorization"]["head"] == HEAD
