"""head combine status | plan | build, native. The pure tests moved with the code from the old combine tool's tests
(test_areas_and_solo_classes, test_member_subject_fits_72_and_keeps_type, test_plan_selection_rules: assertions kept,
imports renamed); the command tests run the command tree on a scripted `gh pr list`. No process, no network."""

import json
from pathlib import Path

import policy_kit as kit
import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native import combine as combine_mod
from steuermaschine_heinzel.native.combine_lib import combine as hc
from steuermaschine_heinzel.plugin import plugin

NOW = 1762589400.0  # 2026-11-08 08:10Z


@pytest.fixture(autouse=True)
def pinned_from_policy(monkeypatch):
    """The pinned files are the workflow and recorder of Core's release policy at main; here the kit's, no GitHub read."""
    pins = tuple(sorted((kit.WORKFLOW, kit.RECORDER)))
    monkeypatch.setattr(hc, "PINNED", pins)
    monkeypatch.setattr(hc, "approved_sources", lambda gh, repo: pins)


# ------------------------------------------------------------- moved: pure
def test_areas_and_solo_classes():
    assert hc.file_area("web/src/App.tsx") == "web" and hc.file_area("src/heinzel/x.py") == "system"
    assert hc.file_area(".github/workflows/ci.yml") == "tools" and hc.file_area("docs/a.md") == "neutral"
    assert hc.file_area("plugins/heinzel-clock/x.py", plugins=True) == "plugin:heinzel-clock"
    assert hc.member_area(["web/a.ts", "docs/x.md"]) == "web" and hc.member_area(["web/a.ts", "src/b.py"]) == "system"
    assert hc.solo_file("src/heinzel/heads/cli/_update.py") and hc.solo_file("src/heinzel/heads/api/_auth.py")
    assert not hc.solo_file("src/heinzel/modules/heinzel/_turn_authority_fence.py") and not hc.solo_file("docs/install.md")
    assert ".github/workflows/ci.yml" in hc.PINNED


def test_member_subject_fits_72_and_keeps_type():
    long = "feat(web): " + "very long summary words " * 6
    s = hc.member_subject(long, 1234)
    assert len(s) <= 72 and s.startswith("feat(web): very") and s.endswith(" (#1234)")
    assert hc.member_subject("fix(cli): short (#9)", 9) == "fix(cli): short (#9)"



def test_plan_selection_rules():
    def m(n, files, **kw):
        d = {"number": n, "title": f"feat(web): m{n}", "headRefName": f"feat/m{n}", "headRefOid": "s", "isDraft": True,
             "labels": [{"name": "combine:web"}], "files": [{"path": f, "additions": 5} for f in files],
             "createdAt": f"2026-11-08T08:{n:02d}:00Z", **kw}
        return hc.Member.from_gh(d)

    ms = [m(1, ["web/a.ts"]), m(2, ["web/b.ts"], isDraft=False), m(3, [".github/workflows/ci.yml", "web/c.ts"]),
          m(4, ["web/d.ts"], statusCheckRollup=[{"conclusion": "FAILURE"}]), m(5, ["web/e.ts"], baseRefName="feat/m7"),
          m(7, ["web/f.ts"]), m(8, ["web/a.ts", "web/src/api/schema.d.ts"]), m(9, ["web/g.ts"], labels=[]),
          m(10, ["web/x.ts"], baseRefName="feat/gone"), m(11, ["src/heinzel/heads/cli/_update.py", "web/u.ts"], labels=[{"name": "combine:web"}]),
          m(12, ["src/heinzel/core.py"], labels=[{"name": "combine:system"}])]
    p = hc.plan(ms, "web", inflight=[{"number": 700, "files": ["web/f.ts", "web/src/api/schema.d.ts"]}])
    assert [x.number for x in p.members] == [1, 7, 5, 8]  # stacked base 7 before 5; 8 overlaps 1, same combine
    why = {x.number: r for x, r in p.refused}
    assert "not a draft" in why[2] and "pinned" in why[3] and "failing" in why[4] and "label" in why[9]
    assert "stacked on feat/gone" in why[10] and "solo class" in why[11] and 12 not in why
    assert p.after == 700 and p.overlap == ["web/f.ts"]  # generated schema.d.ts does not count
    big = [m(20 + i, [f"web/z{i}.ts"]) for i in range(8)]
    p = hc.plan(big, "web")
    assert len(p.members) == 6 and len(p.deferred) == 2


# ------------------------------------------------------------- fixture repo



# ------------------------------------------------------------- the commands
def pr(n, files, **kw):
    return {"number": n, "title": f"feat(web): m{n}", "headRefName": f"feat/m{n}", "headRefOid": f"{n:040d}", "baseRefName": "main", "isDraft": True,
            "labels": [{"name": "combine:web"}], "mergeable": "MERGEABLE", "files": [{"path": f, "additions": 5, "deletions": 1} for f in files],
            "statusCheckRollup": [], "createdAt": f"2026-11-08T0{n % 8}:00:00Z", "body": "", **kw}


def listing(prs) -> FakeCommands:
    c = FakeCommands()
    c.on(["gh", "pr", "list"], Result(0, json.dumps(prs)))
    return c


def runtime_for(commands, **settings):
    stack = stack_of(plugin)
    validated, _ = stack.validate({"heinzel": {"repo": "o/core", **settings}}, Path("."))
    providers = fake_providers(commands=commands)
    providers.clock.t = NOW
    return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, validated, _providers=providers)


INFLIGHT = {"number": 700, "title": "feat(web): a, b (combine of 2)", "headRefName": "combine/web-0800", "isDraft": False,
            "files": [{"path": "web/z.ts"}], "body": "x\n<!-- hz-combine area=web branch=combine/web-0800 base=abc after=- members=1:aa,2:bb -->"}


def test_status_in_text_names_the_due_area_and_the_cap():
    prs = [pr(n, [f"web/s{n}.ts"]) for n in range(1, 5)] + [pr(9, ["src/x.py"], labels=[]), INFLIGHT]
    commands = listing(prs)
    out = invoke(runtime_for(commands), ["head", "combine", "status"])
    assert out.exit_code == 0, out
    lines = out.stdout.splitlines()
    assert lines[0] == "combines in flight 1/4 (hard cap 8): ok"
    assert lines[1] == "  #700 combine/web-0800 area web, 2 member(s)"
    assert "  system: 0 ready of 1 draft, oldest 0 min" in lines
    assert any(line.startswith("  web: 4 ready of 4 draft") and line.endswith("-> sm head combine build --area web") for line in lines)
    assert commands.calls == [["gh", "pr", "list", "-R", "o/core", "--state", "open", "--limit", "100", "--json", hc.PR_FIELDS]]
    assert "hz-" not in out.stdout


def test_status_in_json_validates():
    out = invoke(runtime_for(listing([pr(1, ["web/a.ts"]), INFLIGHT])), ["--format", "json", "head", "combine", "status"])
    doc = combine_mod.CombineStatus.model_validate_json(out.stdout)
    assert doc.inflight[0].members == [1, 2] and doc.drafts[0].number == 1 and doc.drafts[0].reason == "" and doc.repo == "o/core"


def test_plan_in_text_and_json():
    prs = [pr(1, ["web/a.ts"]), pr(2, ["web/b.ts"], isDraft=False), pr(3, ["web/c.ts"], mergeable="CONFLICTING")]
    out = invoke(runtime_for(listing(prs)), ["head", "combine", "plan"])
    assert out.exit_code == 0, out
    lines = out.stdout.splitlines()
    assert lines[0] == "area web: 1 member(s), 6 lines, 1 files; combines in flight 0/4 (hard cap 8): ok"
    assert lines[1].startswith("  + #1 feat(web): m1 (#1)")
    assert "  - #3 feat(web): m3: conflicts with main: merge origin/main into it" in lines and "  - not drafts (own CI, ship alone): #2" in lines
    assert lines[-1] == "next: sm head combine build --area web" and "hz-" not in out.stdout
    out = invoke(runtime_for(listing(prs)), ["--format", "json", "head", "combine", "plan", "--without", "3"])
    doc = combine_mod.CombinePlan.model_validate_json(out.stdout)
    assert [m.number for m in doc.members] == [1] and [r.number for r in doc.refused] == [2] and doc.notes


def test_plan_of_named_prs_skips_the_label_rule():
    out = invoke(runtime_for(listing([pr(1, ["web/a.ts"], labels=[]), pr(2, ["web/b.ts"], labels=[])])), ["--format", "json", "head", "combine", "plan", "1", "2"])
    assert [m.number for m in combine_mod.CombinePlan.model_validate_json(out.stdout).members] == [1, 2]


def test_refusals_name_the_setting_or_the_read():
    out = invoke(runtime_for(listing([])), ["head", "combine", "plan", "--area", "plugin"])
    assert out.exit_code == 2 and "combine_plugins_repo" in out.stdout + out.stderr
    failing = FakeCommands()
    failing.on(["gh", "pr", "list"], Result(1, "", "HTTP 502"))
    out = invoke(runtime_for(failing), ["head", "combine", "status"])
    assert out.exit_code == 1 and "gh pr list failed" in out.stdout + out.stderr
    out = invoke(runtime_for(listing([]), combine_plugins_repo="o/plugins"), ["head", "combine", "plan", "--area", "plugin"])
    assert out.exit_code == 1 and "no ready plugin members" in out.stdout + out.stderr
    out = invoke(runtime_for(listing([])), ["head", "combine", "plan", "--area", "nope"])
    assert out.exit_code == 2


# ------------------------------------------------------------- build
CLONE, WT, BASE = "/code/core", "/code/core-combine-web-1108-0810", "f" * 40


def building(prs, **answers) -> FakeCommands:
    """A scripted repository: every git call succeeds unless ANSWERS (number or word -> Result) says otherwise."""
    c = listing(prs)
    state = {"n": 0}

    def git(argv):
        words = argv[3:]
        if words == ["rev-parse", "origin/main"]:
            return Result(0, BASE + "\n")
        if words[:2] == ["fetch", "--quiet"] and words[-1].startswith("refs/pull/"):
            state["n"] = int(words[-1].split("/")[2])
            return answers.get(f"fetch{state['n']}", Result(0, ""))
        if words == ["rev-parse", "FETCH_HEAD"]:
            return answers.get(f"head{state['n']}", Result(0, f"{state['n']:040d}\n"))
        if words[:2] == ["merge", "--squash"]:
            return answers.get(f"merge{state['n']}", Result(0, ""))
        if words == ["diff", "--name-only", "--diff-filter=U"]:
            return Result(0, "web/a.ts\n")
        if words == ["diff", "--cached", "--quiet"]:
            return answers.get(f"staged{state['n']}", Result(1, ""))
        if words[:1] == ["commit"]:
            return answers.get(f"commit{state['n']}", Result(0, ""))
        if words == ["rev-parse", "HEAD"]:
            return Result(0, "e" * 40 + "\n")
        return answers.get(words[0], Result(0, ""))

    c.on(["git", "-C"], git)
    return c


def build_rt(commands):
    return runtime_for(commands, brief_code_dir="/code", brief_clones={"core": "core"})


def test_build_makes_one_squash_commit_per_member_on_a_new_branch_and_pushes_nothing():
    commands = building([pr(1, ["web/a.ts"]), pr(2, ["web/b.ts"], baseRefName="feat/m1"), pr(3, ["web/c.ts"], mergeable="CONFLICTING")])
    out = invoke(build_rt(commands), ["head", "combine", "build"])
    assert out.exit_code == 0, out
    calls = [" ".join(c) for c in commands.calls]
    assert f"git -C {CLONE} worktree add -b combine/web-1108-0810 {WT} origin/main" in calls
    assert [c for c in calls if " merge " in c] == [f"git -C {WT} merge --squash FETCH_HEAD"] * 2
    commits = [c for c in commands.calls if "commit" in c]
    assert [c[6] for c in commits] == ["feat(web): m1 (#1)", "feat(web): m2 (#2)"] and commits[0][8].startswith("Combines #1 feat(web): m1")
    assert not any(w in c for c in calls for w in (" push", "--no-verify", "--force", "gh pr edit", "gh pr create", "gh pr close"))
    text = out.stdout
    assert "2 member(s) on origin/main ffffffff, head eeeeeeee; nothing pushed" in text and "- #3: conflicts with main" in text
    assert "  Combines #1 feat(web): m1" in text and "members=1:" + f"{1:040d},2:{2:040d} -->" in text
    assert f'sm ship {WT} --live --set title="feat(web): combine of 2: #1, #2"' in text and "hz-combine area=web" in text


def test_build_of_named_ready_prs_keeps_every_rule_but_draft_and_label():
    prs = [pr(1, ["src/a.py"], isDraft=False, labels=[]), pr(2, [kit.WORKFLOW], isDraft=False), pr(4, ["src/b.py"], baseRefName="feat/m9"),
           pr(5, ["src/c.py"]), {**pr(6, ["src/d.py"]), "headRefName": "combine/system-1", "body": "<!-- hz-combine area=system members=5:aa -->"}]
    commands = building(prs)
    out = invoke(build_rt(commands), ["--format", "json", "head", "combine", "build", "1", "2", "4", "5", "8", "--area", "system", "--worktree", "/w/x"])
    assert out.exit_code == 0, out
    doc = combine_mod.CombineBuilt.model_validate_json(out.stdout)
    why = {s.number: s.reason for s in doc.skipped}
    assert [b.number for b in doc.built] == [1] and doc.worktree == "/w/x" and doc.title == "feat(system): combine of 1: #1"
    assert "pinned" in why[2] and "stacked on feat/m9" in why[4] and why[5] == "already in combine #6" and "not an open PR" in why[8]


def test_build_skips_a_member_that_conflicts_moved_adds_nothing_or_fails_its_hook():
    prs = [pr(n, [f"web/f{n}.ts"]) for n in range(1, 7)]
    commands = building(prs, merge1=Result(1, "", "CONFLICT"), head2=Result(0, "9" * 40), staged3=Result(0, ""),
                        commit4=Result(1, "", "hook: subject too long"), fetch5=Result(1, "", "no such ref"))
    out = invoke(build_rt(commands), ["--format", "json", "head", "combine", "build"])
    assert out.exit_code == 0, out
    doc = combine_mod.CombineBuilt.model_validate_json(out.stdout)
    why = {s.number: s.reason for s in doc.skipped}
    assert [b.number for b in doc.built] == [6]
    assert "conflicts with main or an earlier member in web/a.ts" in why[1] and "head moved" in why[2] and "nothing to add" in why[3]
    assert "hook: subject too long" in why[4] and "cannot be fetched" in why[5]
    assert sum(c[3:] == ["reset", "--hard", "--quiet", "HEAD"] for c in commands.calls) == 5


def test_build_asks_again_for_main_when_the_fetch_hangs(monkeypatch):
    monkeypatch.setattr(combine_mod.fetching, "PAUSE", 0)
    commands = building([pr(1, ["web/a.ts"])], fetch=Result(124, "", "timed out after 40s: git"))
    out = invoke(build_rt(commands), ["head", "combine", "build"])
    assert out.exit_code == 1 and "cannot fetch origin/main: timed out" in out.stderr, out
    assert len([c for c in commands.calls if c[3:] == ["fetch", "--quiet", "origin", "main"]]) == 3


def test_build_refuses_without_a_member_a_worktree_or_a_known_area():
    out = invoke(build_rt(building([pr(3, ["web/c.ts"], mergeable="CONFLICTING")])), ["head", "combine", "build"])
    assert out.exit_code == 1 and "no member to build" in out.stdout + out.stderr
    commands = building([pr(1, ["web/a.ts"])], worktree=Result(128, "", "already exists"))
    out = invoke(build_rt(commands), ["head", "combine", "build"])
    assert out.exit_code == 1 and "cannot add the worktree" in out.stdout + out.stderr and not any("merge" in c for c in commands.calls)
    out = invoke(build_rt(building([pr(1, ["web/a.ts"])], merge1=Result(1, "", "boom"))), ["head", "combine", "build"])
    assert out.exit_code == 1 and "no member went in" in out.stdout + out.stderr
    assert invoke(build_rt(building([])), ["head", "combine", "build", "--area", "nope"]).exit_code == 2
