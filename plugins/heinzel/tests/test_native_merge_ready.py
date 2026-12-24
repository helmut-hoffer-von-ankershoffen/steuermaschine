"""head merge-ready and mini loadguard, native. The merge-ready cases are the assertions of the old tool's test file (the
reads are a scripted `gh` instead of a patched subprocess). No test here starts a process or reads the network."""

import json
from pathlib import Path

import policy_kit as kit
import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.github.testing import FakeGh
from steuermaschine.plugins import stack_of
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.native import loadguard, merge_ready
from steuermaschine_heinzel.plugin import plugin

REPO = "helmut-hoffer-von-ankershoffen/heinzel"
HEAD = "a" * 40
KNOWN = [("e2e web-1", "9kk", "")]
REGISTRY = '[[known]]\nmatch = "Known flaky"\nbead = "9kk"\nuntil = 2099-11-11\nnote = "Private text"\n'


def chk(n, c):
    return {"name": n, "status": "COMPLETED", "conclusion": c}


def runtime_for(tmp_path, commands, registry=REGISTRY, actions: str | None = "", **settings):
    research = tmp_path / "research"
    research.mkdir(exist_ok=True)
    (research / "known-failures.toml").write_text(registry)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    table = {"legacy_state_dir": str(state), "ci_known_failures_file": str(research / "known-failures.toml"), "ci_research_dir": str(research),
             "loadguard_state_file": str(tmp_path / "stopped.json"), "status_repos": {"heinzel": "", "heinzel-plugins": "plugins "}, **settings}
    if actions is not None:
        (tmp_path / "pr-actions.toml").write_text(actions)
        table["go_pr_actions_file"] = str(tmp_path / "pr-actions.toml")
    stack = stack_of(plugin)
    validated, _ = stack.validate({"heinzel": table}, Path("."))
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, validated, _providers=fake_providers(commands=commands))


# ------------------------------------------------------------------ head merge-ready
BASE = "b" * 40


def view(**kw):
    d = dict(state="OPEN", mergeStateStatus="CLEAN", files=[{"path": "a.py"}], comments=[{"body": "Verdict: ship"}], headRefOid=HEAD,
             baseRefOid=BASE, statusCheckRollup=[{"name": n, "conclusion": "SUCCESS"} for n in ("CI OK", "merge-gate", "coverage-floor")])
    d.update(kw)
    return d


def policy_gh(fake, repo=REPO):
    """Core's release policy at the base, through the contents API; a plugin repository has none, but branch rules."""
    for path, answer in kit.contents_routes(BASE, kit.files("new")).items():
        fake.on(f"api repos/{repo}/{path}", answer)
    fake.on("rules/branches/main", [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "CI OK"}]}}])
    return fake


@pytest.fixture(autouse=True)
def no_ci_change(monkeypatch):
    """ci_changes needs a Core clone; its own tests are in test_native_core_policy. Here: no CI change unless a test says so."""
    monkeypatch.setattr(merge_ready, "ci_reasons", lambda w, repo, base, head, files: tuple(
        f"{f['path']}: CI path" for f in files if f["path"].startswith(".github/")))


def ready(tmp_path, data, *args, actions: str | None = ""):
    return invoke(runtime_for(tmp_path, policy_gh(FakeGh().on("pr view", data)), actions=actions), ["head", "merge-ready", *args])


def test_go_and_refusals(tmp_path):
    for kw, word in [({}, None), ({"mergeStateStatus": "BEHIND"}, "mergeState"),
                     ({"mergeStateStatus": "UNKNOWN"}, "still computing it; ask again"),
                     ({"files": [{"path": ".github/workflows/ci.yml"}]}, "ci.yml"),
                     ({"comments": []}, "verdict"),
                     ({"headRefOid": ""}, "checked head"),
                     ({"state": "MERGED"}, "state MERGED"),
                     ({"statusCheckRollup": [{"name": "CI OK", "conclusion": None}]}, "CI OK"),
                     ({"baseRefOid": ""}, "no exact base"),
                     ({"statusCheckRollup": [{"name": n, "conclusion": "SUCCESS"} for n in ("CI OK", "merge-gate")]}, "coverage-floor")]:
        out = ready(tmp_path, view(**kw), "1")
        assert (out.exit_code == 0 and out.stdout.strip() == "GO #1") if word is None else (out.exit_code == 1 and out.stdout.startswith("NO-GO #1: ") and word in out.stdout), (kw, out)


def test_a_review_file_counts_as_the_verdict_and_json_carries_the_checked_head(tmp_path):
    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "review-1-independent.md").write_text("ok")
    fake = policy_gh(FakeGh().on("pr view", view(comments=[])))
    out = invoke(runtime_for(tmp_path, fake), ["--format", "json", "head", "merge-ready", "1"])
    report = merge_ready.MergeReady.model_validate_json(out.stdout)
    assert out.exit_code == 0 and report.go and report.head == HEAD and report.repo == REPO and not fake.writes()
    assert [argv[1] for argv in fake.calls] == ["pr", "api"] and not fake.writes()  # it never merges


def test_a_review_file_counts_only_for_the_repository_it_names(tmp_path):
    plugins = "helmut-hoffer-von-ankershoffen/heinzel-plugins"
    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "review-1-independent.md").write_text("ok")  # Core's PR 1
    out = ready(tmp_path, view(comments=[]), "1", "--repo", plugins)
    assert out.exit_code == 1 and "no review verdict on file" in out.stdout
    (tmp_path / "research" / "review-plugins-1.md").write_text("ok")
    assert ready(tmp_path, view(comments=[]), "1", "--repo", plugins).exit_code == 0
    (tmp_path / "research" / "review-1-independent.md").unlink()  # a plugins file never counts for Core's PR 1
    out = ready(tmp_path, view(comments=[]), "1")
    assert out.exit_code == 1 and "no review verdict on file" in out.stdout
    short = {"": REPO, "core": REPO, "plugins": plugins}
    assert merge_ready.review_files(tmp_path / "research", 1, "o/elsewhere", short) == []
    assert merge_ready.review_files(tmp_path / "research", 1, f"github.com/{plugins.upper()}", short)


@pytest.mark.parametrize(("key", "repo"), [("669", REPO), ("plugins #669", "helmut-hoffer-von-ankershoffen/heinzel-plugins")])
def test_hold_refuses_green_pr(tmp_path, key, repo):
    actions = f'"{key}" = {{ hold = true }}\n'
    out = ready(tmp_path, view(), "669", "--repo", f"github.com/{repo.upper()}", actions=actions)
    assert out.exit_code == 1 and out.stdout.splitlines() == [f"NO-GO #669: held in pr-actions.toml: {key}"]
    other = REPO if "plugins" in repo else "helmut-hoffer-von-ankershoffen/heinzel-plugins"
    assert ready(tmp_path, view(), "669", "--repo", other, actions=actions).exit_code == 0


@pytest.mark.parametrize(("contents", "word"), [(None, "cannot read holds"), ("broken TOML", "cannot read holds"), ('"669" = { hold = "false" }', "invalid hold entry"),
                                                ('"nowhere #669" = { hold = true }', "unrecognized hold key")])
def test_hold_file_errors_are_a_no_go(tmp_path, contents, word):
    out = ready(tmp_path, view(), "669", actions=contents)
    assert out.exit_code == 1 and "NO-GO #669:" in out.stdout and word in out.stdout


def test_an_unreadable_pull_request_is_a_no_go(tmp_path):
    out = invoke(runtime_for(tmp_path, FakeGh().on("pr view", 502)), ["head", "merge-ready", "5"])
    assert out.exit_code == 1 and out.stdout.startswith("NO-GO #5: gh failed: ")


def test_split_key():
    short = {"": "o/core", "core": "o/core", "plugins": "o/plugins"}
    assert merge_ready.split_key("393", short) == ("o/core", "393", "393") and merge_ready.split_key(["plugins", "#38"], short) == ("o/plugins", "38", "plugins #38")
    with pytest.raises(ValueError):
        merge_ready.split_key("plugins x", short)


# ------------------------------------------------------------------ mini loadguard
def test_loadguard_lists_what_the_guard_paused(tmp_path):
    rt = runtime_for(tmp_path, FakeGh())
    assert invoke(rt, ["mini", "loadguard"]).stdout.strip() == "nothing paused"
    now = rt.providers.clock.now()
    (tmp_path / "stopped.json").write_text(json.dumps([{"pid": 4242, "cmd": "pytest tests -n 8", "pids": [4242, 4243, 4244], "at": now - 95}, "junk"]))
    out = invoke(rt, ["mini", "loadguard"])
    assert out.exit_code == 0 and out.stdout.strip() == "paused 4242 for 95s: pytest tests -n 8"
    report = loadguard.Loadguard.model_validate_json(invoke(rt, ["--format", "json", "mini", "loadguard"]).stdout)
    assert report.paused[0].processes == 3 and report.stop_above == 100.0 and report.resume_below == 40.0 and report.load_1m >= 0 and report.read_only
    (tmp_path / "stopped.json").write_text("{not json")
    assert invoke(rt, ["mini", "loadguard"]).stdout.strip() == "nothing paused"
    (tmp_path / "stopped.json").write_text('{"pid": 1}')
    assert loadguard.read_state(tmp_path / "stopped.json") == []
    out = invoke(runtime_for(tmp_path, FakeGh(), loadguard_state_file=None), ["mini", "loadguard"])
    assert out.exit_code == 1 and "loadguard_state_file is not set" in out.stderr


def test_merge_ready_without_a_research_directory_accepts_only_a_comment_verdict(tmp_path):
    rt = runtime_for(tmp_path, policy_gh(FakeGh().on("pr view", view(comments=[]))), ci_research_dir=None)
    assert "no review verdict on file" in invoke(rt, ["head", "merge-ready", "1"]).stdout
    assert invoke(runtime_for(tmp_path, policy_gh(FakeGh().on("pr view", view())), ci_research_dir=None), ["head", "merge-ready", "1"]).exit_code == 0


def test_without_a_policy_at_core_base_the_required_checks_are_unknown(tmp_path):
    out = invoke(runtime_for(tmp_path, FakeGh().on("pr view", view())), ["head", "merge-ready", "1"])
    assert out.exit_code == 1 and "required checks unknown: no reviewed release policy at base" in out.stdout


def test_the_ci_change_check_reads_core_and_another_repo_by_its_workflows(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.undo()
    world = SimpleNamespace(repo=REPO, core="")
    assert merge_ready.ci_reasons(world, REPO, BASE, HEAD, []) == ("no local Core clone (setting core_repo_dir) to judge the CI paths",)
    files = [{"path": ".github/workflows/ci.yml"}, {"path": "src/x.py"}]
    assert merge_ready.ci_reasons(world, "o/plugins", BASE, HEAD, files) == (".github/workflows/ci.yml: a workflow file",)
    seen = []
    monkeypatch.setattr(merge_ready.probes, "World", object, raising=False)
    from steuermaschine_heinzel.native.queue_lib import core_policy

    monkeypatch.setattr(core_policy, "ci_changes", lambda repo, base, head: seen.append((repo, base, head)) or ("x: CI path",))
    assert merge_ready.ci_reasons(SimpleNamespace(repo=REPO, core="/core"), REPO, BASE, HEAD, []) == ("x: CI path",)
    assert seen == [("/core", BASE, HEAD)]
