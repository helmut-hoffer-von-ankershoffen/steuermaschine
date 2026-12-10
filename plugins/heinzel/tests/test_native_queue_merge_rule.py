"""The merge rule of a Core PR (`queue_lib/main_plan.gap`), driven at the process boundary: a scripted `gh`, the real verdict store,
the real protected-path matcher. Nothing in the queue or the rule is replaced.

Rule: the checks main's ruleset requires green on the PINNED head; main's tip an ancestor of it; a recorded protected-review
verdict for the content of the protected files the head changes.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from test_pipeline_head_admit import native, runtime

from steuermaschine import verdicts
from steuermaschine_heinzel.native import protected
from steuermaschine_heinzel.native.queue_lib import hzlib, main_plan, merge_train

HEAD = "a" * 40
MAIN = "b" * 40
GREEN = [{"name": n, "status": "COMPLETED", "conclusion": "SUCCESS"} for n in ("CI OK", "SonarCloud Code Analysis")]
# the legacy checks are not required by the ruleset, but a red one still holds a merge (coverage-floor was red while CI OK was green)
LEGACY_RED = [{"name": n, "status": "COMPLETED", "conclusion": "FAILURE"} for n in ("coverage-floor", "merge-gate")]
# main's ruleset today (`rules/branches/main`)
RULESET = [
    {
        "type": "required_status_checks",
        "ruleset_id": 25762292,
        "parameters": {
            "strict_required_status_checks_policy": False,
            "required_status_checks": [{"context": "CI OK", "integration_id": 15368}, {"context": "SonarCloud Code Analysis", "integration_id": 12526}],
        },
    },
    {"type": "pull_request", "parameters": {}},
]
TOML = '[project]\nname = "x"\ndependencies = ["a"]\n[tool.coverage.report]\nfail_under = 90\n[tool.pytest.ini_options]\naddopts = "-q"\n'
# Core's scripts/focused_plan.py at main (the part that names the protected files)
CORE_PLAN = """PLAN_VARIABLE = "FOCUSED_CI_PLANS"
PROTECTED_FILES = (
    ".github/workflows/ci.yml",
    "scripts/bootstrap-pyyaml.sh",
    "scripts/focused_plan.py",
    "src/heinzel/bootstrap_pyyaml.py",
    "uv.lock",
)
MAX_PLAN = 48 * 1024
"""
NOT_FOUND = (1, '{"message":"Not Found","status":"404"}')


def blob(path: str, version: str = "1") -> str:
    return hashlib.sha1(f"{path}:{version}".encode()).hexdigest()


class World:
    """Core on GitHub, as `gh` answers: the PR, main's ref and ruleset, the compare, the changed files and raw file texts at a ref."""

    def __init__(self, files=("src/heinzel/a.py",), rollup=None, status="ahead", head=HEAD, texts=None, ruleset=None, version="1"):
        self.files, self.rollup, self.status, self.head = list(files), GREEN if rollup is None else rollup, status, head
        self.texts, self.ruleset, self.version = texts or {}, RULESET if ruleset is None else ruleset, version

    def __call__(self, *args):
        text = " ".join(args)
        if args[:2] == ("pr", "view"):
            return 0, json.dumps({"headRefOid": self.head, "statusCheckRollup": self.rollup})
        if "git/ref/heads/main" in text:
            return 0, json.dumps({"object": {"sha": MAIN}})
        if "rules/branches/main" in text:
            return (1, "") if self.ruleset == "unreadable" else (0, json.dumps(self.ruleset))
        if "/compare/" in text:
            return 0, json.dumps({"status": self.status})
        if text.endswith("/pulls/803"):
            return 0, json.dumps({"state": "open", "head": {"sha": self.head}, "base": {"sha": MAIN, "ref": "main"}, "changed_files": len(self.files)})
        if "/pulls/" in text and "/files" in text:
            return 0, json.dumps([[{"filename": name, "sha": blob(name, self.version), "status": "modified"} for name in self.files]])
        if "contents/" in text:
            path, _, ref = text.split("contents/")[1].partition("?ref=")
            found = self.texts.get((path, ref))
            return (0, found) if found is not None else NOT_FOUND
        return 1, ""


@pytest.fixture
def gap(monkeypatch, tmp_path, real_main_plan):
    """`gap(world)`: the rule with `world` as GitHub, under a native runtime whose store holds the verdicts."""
    rt = runtime(tmp_path)

    def run(world, head=HEAD, **options):
        monkeypatch.setattr(hzlib, "gh", world)
        with native(rt):
            return main_plan.gap("803", head, **options)

    run.rt = rt
    return run


def approve(rt, paths, version="1", reviewer="reviewer-1", verdict="approve", authors=(), head=HEAD):
    """Record a verdict for the digest of PATHS at HEAD (the verdict belongs to one commit: `sm review verdict --head`)."""
    digest, _ = protected.record({p: blob(p, version) for p in paths})
    verdicts.record_head_verdict(rt.providers.store, digest, head, {"verdict": verdict, "reviewer": reviewer})
    for author in authors:
        verdicts.register(rt.providers.store, digest, "sm head admit", author=author)
    return digest


def test_a_fresh_pr_with_ci_ok_and_sonar_green_is_admitted_although_the_legacy_checks_are_red(gap):
    assert gap(World()) == ""


@pytest.mark.parametrize(
    "rollup",
    [
        [GREEN[0]],  # Sonar absent
        [GREEN[0], {"name": "SonarCloud Code Analysis", "status": "COMPLETED", "conclusion": "FAILURE"}],
        [{"name": "CI OK", "status": "IN_PROGRESS", "conclusion": ""}, GREEN[1]],
        [GREEN[1]],
        [],
    ],
)
def test_a_check_the_ruleset_requires_that_is_not_green_on_the_head_refuses_and_names_it(gap, rollup):
    reason = gap(World(rollup=rollup))
    assert reason.startswith("merge rule:") and "required checks not green" in reason


@pytest.mark.parametrize(
    "ruleset",
    [
        "unreadable",
        [],
        [{"type": "pull_request", "parameters": {}}],
        [{"type": "required_status_checks", "parameters": {"required_status_checks": []}}],
        [{"type": "required_status_checks", "parameters": {}}],
    ],
)
def test_an_unreadable_or_empty_ruleset_refuses(gap, ruleset):
    reason = gap(World(ruleset=ruleset))
    assert reason.startswith("merge rule:") and "required status checks of main's ruleset" in reason


def test_a_head_behind_or_diverged_from_main_is_refused_never_merged(gap):
    for status in ("behind", "diverged", None):
        reason = gap(World(status=status))
        assert reason.startswith("merge rule:") and "update the branch" in reason
    assert gap(World(status="identical")) == ""


def test_the_pinned_head_must_be_the_current_head(gap):
    assert "not the pinned head aaaaaaaa" in gap(World(head="c" * 40), head=HEAD)


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "Makefile",
        "uv.lock",
        ".pre-commit-config.yaml",
        "sonar-project.properties",
        "scripts/merge_gate.py",
        "scripts/release_candidate.py",
        "tests/conftest.py",
        "quarantine.toml",
    ],
)
def test_a_protected_path_needs_the_recorded_verdict_of_its_content(gap, path):
    world = World(files=["src/heinzel/a.py", path])
    reason = gap(world)
    assert reason.startswith("merge rule:") and "no verdict is recorded" in reason and path in reason
    approve(gap.rt, [path], version="2")  # a verdict on other content of the same file
    assert "no verdict is recorded" in gap(world)
    approve(gap.rt, [path])
    assert gap(world) == ""


def test_an_update_of_the_branch_needs_a_new_verdict_for_its_new_head(gap):
    approve(gap.rt, ["uv.lock"])
    assert gap(World(files=["uv.lock", "src/heinzel/a.py"], head=HEAD), head=HEAD) == ""
    moved = "c" * 40  # the branch was updated: another head, the same protected content: the old verdict does not count
    assert "no verdict is recorded" in gap(World(files=["uv.lock", "src/heinzel/other.py"], head=moved), head=moved)
    approve(gap.rt, ["uv.lock"], head=moved)
    assert gap(World(files=["uv.lock", "src/heinzel/other.py"], head=moved), head=moved) == ""


def test_a_verdict_for_other_paths_or_a_rejection_or_the_authors_own_does_not_count(gap):
    both = World(files=["uv.lock", "Makefile"])
    approve(gap.rt, ["Makefile"])  # the digest names the files: a verdict on fewer files is another digest
    assert "no verdict is recorded" in gap(both)
    rejected = World(files=["uv.lock"])
    approve(gap.rt, ["uv.lock"], verdict="reject")
    assert "'reject'" in gap(rejected)
    own = World(files=[".pre-commit-config.yaml"])
    approve(gap.rt, [".pre-commit-config.yaml"], reviewer="builder-1", authors=["builder-1"])
    assert "who also produced these bytes" in gap(own)
    approve(gap.rt, ["Makefile", "uv.lock"], reviewer="reviewer-1")
    assert gap(both) == ""


def test_lowering_the_coverage_floor_is_protected_and_a_dependency_bump_is_not(gap):
    lowered = World(files=["pyproject.toml"], texts={("pyproject.toml", MAIN): TOML, ("pyproject.toml", HEAD): TOML.replace("= 90", "= 50")})
    assert "no verdict is recorded" in gap(lowered) and "pyproject.toml" in gap(lowered)
    bump = World(files=["pyproject.toml"], texts={("pyproject.toml", MAIN): TOML, ("pyproject.toml", HEAD): TOML.replace('["a"]', '["a", "b"]')})
    assert gap(bump) == ""
    unreadable = World(files=["pyproject.toml"], texts={("pyproject.toml", MAIN): TOML})  # no text at the head: fail closed
    assert "no verdict is recorded" in gap(unreadable)


def test_core_own_protected_files_are_read_from_its_focused_plan_at_main(gap):
    """Core's real list: the two bootstrap files match no pattern of ours, only Core's own list protects them."""
    plan = {("scripts/focused_plan.py", MAIN): CORE_PLAN}
    for path in ("scripts/bootstrap-pyyaml.sh", "src/heinzel/bootstrap_pyyaml.py"):
        world = World(files=[path], texts=plan)
        assert "no verdict is recorded" in gap(world) and path in gap(world)
        approve(gap.rt, [path])
        assert gap(world) == ""
    assert gap(World(files=["src/heinzel/a.py"], texts=plan)) == ""


def test_a_focused_plan_without_the_literal_list_refuses_and_an_absent_one_protects_nothing_extra(gap):
    for text in ("PROTECTED_FILES = tuple(compute())\n", "OTHER = 1\n", "this is not python(\n", "PROTECTED_FILES = ()\n"):
        reason = gap(World(files=["src/heinzel/bootstrap_pyyaml.py"], texts={("scripts/focused_plan.py", MAIN): text}))
        assert reason.startswith("merge rule: cannot check") and "PROTECTED_FILES" in reason
    assert gap(World(files=["src/heinzel/bootstrap_pyyaml.py"])) == ""  # Core dropped the file: nothing to read, nothing to copy


def test_a_focused_plan_that_cannot_be_read_for_another_reason_refuses(gap, monkeypatch):
    world = World(files=["src/heinzel/a.py"])
    real = world.__call__

    def broken(*args):
        if "contents/scripts/focused_plan.py" in " ".join(args):
            return 1, "gateway timeout"
        return real(*args)

    reason = gap(broken)
    assert reason.startswith("merge rule:") and "protected files are unknown" in reason


def test_unreadable_facts_fail_closed_with_the_rule_named(gap):
    class Broken(World):
        def __call__(self, *args):
            return 1, ""

    assert gap(Broken()).startswith("merge rule: cannot check #803")
    assert "empty or unreadable" in gap(World(files=[]))


def test_the_protected_matcher_and_digest_are_one_definition():
    assert protected.matches(["Makefile", "src/a.py", "docs/Makefile.md"]) == {"Makefile"}
    assert protected.execution_inputs('PROTECTED_FILES = ("a", "b")') == {"a", "b"} and protected.execution_inputs(None) == set()
    for bad in ("syntax error(", "OTHER = 1", "PROTECTED_FILES = ()", "PROTECTED_FILES = f()"):
        with pytest.raises(ValueError, match="PROTECTED_FILES"):
            protected.execution_inputs(bad)
    one, text = protected.record({"b": "2", "a": "1"})
    assert one == protected.record({"a": "1", "b": "2"})[0] and '"a": "1"' in text
    assert protected.record({"a": "1", "b": "3"})[0] != one


def test_operator_authorization_applies_only_to_current_green_head_and_base(gap, monkeypatch):
    world = World(files=[".github/workflows/ci.yml"])
    assert gap(world, authorized_base=MAIN) == ""
    assert "no verdict is recorded" in gap(world, authorized_base="c" * 40)
    assert "not the pinned head" in gap(World(files=world.files, head="c" * 40), authorized_base=MAIN)
    assert "required checks not green" in gap(World(files=world.files, rollup=[]), authorized_base=MAIN)
    monkeypatch.setattr(hzlib, "requires_independent_review", lambda _repo: True)
    assert "no verdict is recorded" in gap(world, authorized_base=MAIN)


GATE_RULESET = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "CI OK"}, {"context": "Gate review"}]}}]
GATE_GREEN = [{"name": n, "status": "COMPLETED", "conclusion": "SUCCESS"} for n in ("CI OK", "Gate review")]


def test_a_ruleset_that_requires_gate_review_does_not_replace_the_recorded_verdict(monkeypatch, tmp_path, real_main_plan):
    """Gate review finding 1 of PR 70: a check is matched by name and a PR can add a job of that name: the verdict is never skipped."""
    rt = runtime(tmp_path)
    world = World(files=["src/heinzel/a.py", ".github/workflows/ci.yml"], ruleset=GATE_RULESET, rollup=GATE_GREEN)
    monkeypatch.setattr(hzlib, "gh", world)
    with native(rt):
        assert "no verdict is recorded" in main_plan.gap("803", HEAD)
    approve(rt, [".github/workflows/ci.yml"])
    with native(rt):
        assert main_plan.gap("803", HEAD) == ""


def test_hosted_registration_needs_independent_scoped_verdict_and_matching_base(gap, monkeypatch):
    from steuermaschine_heinzel.native import release_read
    from steuermaschine_heinzel.native.release_lib import candidate_policy

    world = World(files=["uv.lock"])
    tree = "c" * 40
    digest = protected.record({"uv.lock": blob("uv.lock")})[0]
    from steuermaschine_heinzel.native.release_lib import exact_queue
    from steuermaschine_heinzel.pipelines import full_ci

    monkeypatch.setattr(exact_queue, "source_producers", lambda *args: ("1.2.3", {"source-builder"}))
    monkeypatch.setattr(full_ci, "validate_generated_release", lambda *args: {})
    evidence = dict(head=HEAD, base=MAIN, tree=tree, run_id=1234, run_attempt=1, job_count=40)
    monkeypatch.setattr(candidate_policy, "verify_pr", lambda number: evidence)
    monkeypatch.setattr(hzlib, "gh", world)
    store = gap.rt.providers.store
    with native(gap.rt):
        for args in [(HEAD, MAIN, tree, "d" * 64), (MAIN, MAIN, tree, digest),
                     (HEAD, HEAD, tree, digest), (HEAD, MAIN, HEAD, digest)]:
            with pytest.raises(release_read.Refuse):
                release_read.prepare_protected(803, *args)
        registration = release_read.prepare_protected(803, HEAD, MAIN, tree, digest)
    assert gap(world) and verdicts.check_receipt(store, HEAD)[0] is None
    verdicts.record_head_verdict(store, digest, HEAD, {"reviewer": "source-builder", "verdict": "approve", "scope": registration.scope})
    assert "missing independent" in gap(world)
    data = {"reviewer": "independent", "verdict": "approve", "scope": registration.scope}
    verdicts.record_head_verdict(store, digest, HEAD, data)
    assert gap(world) == ""

    def truncated(*args):
        return (0, "[[]]") if "/files?" in " ".join(args) else world(*args)

    assert "incomplete" in gap(truncated)
    assert verdicts.head_verdict(store, digest, HEAD) is None
    assert verdicts.head_verdict(store, digest, HEAD, main_plan.release_scope("803", tree)) is None
    verdicts.record_head_verdict(store, digest, HEAD, {"reviewer": "another", "verdict": "reject"})
    assert "reject" in gap(world)

@pytest.mark.parametrize("old,new", [("Makefile", "other.txt"), ("other.txt", "Makefile")])
def test_rename_review_includes_protected_source_and_destination(gap, monkeypatch, old, new):
    world = World(files=[new, "uv.lock"])
    rows = [{"filename": new, "previous_filename": old, "sha": blob(new), "status": "renamed"},
            {"filename": "uv.lock", "sha": blob("uv.lock"), "status": "modified"}]

    def renamed(*args):
        return (0, json.dumps([rows])) if "/files?" in " ".join(args) else world(*args)

    assert "Makefile" in gap(renamed)
    with native(gap.rt):
        blobs = main_plan.protected_blobs("803", HEAD, MAIN)
    assert blobs == {"Makefile": "removed" if old == "Makefile" else blob(new), "uv.lock": blob("uv.lock")}
    approve(gap.rt, ["uv.lock"])
    assert "no verdict is recorded" in gap(renamed)
    digest, _ = protected.record(blobs)
    verdicts.record_head_verdict(gap.rt.providers.store, digest, HEAD, {"verdict": "approve", "reviewer": "reader"})
    assert gap(renamed) == ""


@pytest.mark.parametrize("field", ["head", "base", "changed_files"])
def test_inventory_movement_during_file_collection_refuses(gap, field):
    world = World()
    snapshots = 0

    def moving(*args):
        nonlocal snapshots
        rc, data = world(*args)
        if " ".join(args).endswith("/pulls/803"):
            snapshots += 1
            if snapshots == 2:
                updated = json.loads(data)
                updated[field] = 2 if field == "changed_files" else {"sha": "c" * 40}
                data = json.dumps(updated)
        return rc, data

    assert "changed during" in gap(moving)


# Core's scripts/focused_gate.py at main (the part that names its full PR execution inputs)
CORE_GATE = 'from scripts.focused_plan import PROTECTED_FILES\nFULL_EXECUTION_INPUTS = (*PROTECTED_FILES, "Makefile", "pyproject.toml")\n'


def obligate(rt, head=HEAD):
    """The exact-head local check receipt that left the whole suite to PR CI (full_pr.required)."""
    rt.providers.store.put_receipt("checks", head, {"head": head, "green": True, "requires_full_pr": True})


def test_an_obligated_head_that_changes_a_full_pr_input_is_refused_even_with_operator_authorization(gap):
    """1061: Core rejects the full PR run of a head that changes its execution inputs (only a reviewed full-PR record in
    its registry admits a Makefile change, and sm writes none), so --authorize-guard must not look like it covers it."""
    texts = {("scripts/focused_plan.py", MAIN): CORE_PLAN, ("scripts/focused_gate.py", MAIN): CORE_GATE}
    world = World(files=["Makefile", "src/heinzel/a.py"], texts=texts)
    assert gap(world, authorized_base=MAIN) == ""  # no obligation: the operator authorization covers the Makefile
    obligate(gap.rt)
    refusal = gap(world, authorized_base=MAIN)
    assert refusal.startswith("merge rule: #803 (aaaaaaaa) changes Makefile, ") and main_plan.FULL_PR_MARK in refusal
    assert "cannot" not in refusal and "required checks not green" not in refusal  # a refusal, not a wait
    assert gap(World(files=["src/heinzel/a.py"], texts=texts)) == ""  # obligated, but no execution input changed
    assert "uv.lock" in gap(World(files=["uv.lock"], texts=texts), authorized_base=MAIN)  # Core's own PROTECTED_FILES
    no_gate = World(files=["Makefile"], texts={("scripts/focused_plan.py", MAIN): CORE_PLAN})
    assert gap(no_gate, authorized_base=MAIN) == ""  # Core without the gate file has no full PR check to refuse it


def test_queue_gap_names_the_unmergeable_head_before_it_is_queued(gap, monkeypatch):
    texts = {("scripts/focused_plan.py", MAIN): CORE_PLAN, ("scripts/focused_gate.py", MAIN): CORE_GATE}
    monkeypatch.setattr(hzlib, "gh", World(files=["Makefile"], texts=texts))
    with native(gap.rt):
        assert main_plan.queue_gap("803", HEAD) == ""  # no obligation: nothing read
        obligate(gap.rt)
        assert "changes Makefile" in main_plan.queue_gap("803", HEAD)
        monkeypatch.setattr(hzlib, "gh", World(files=["Makefile"], texts={("scripts/focused_plan.py", MAIN): CORE_PLAN,
                                                                          ("scripts/focused_gate.py", MAIN): "FULL_EXECUTION_INPUTS = f()\n"}))
        assert "is unknown: " in main_plan.queue_gap("803", HEAD)  # an unreadable list never reads as clear
        monkeypatch.setattr(hzlib, "gh", lambda *_args: (1, "boom"))
        assert "is unknown: " in main_plan.queue_gap("803", HEAD)


@pytest.mark.parametrize(("text", "expected"), [
    (None, set()),
    ('FULL_EXECUTION_INPUTS = (*PROTECTED_FILES, "Makefile")\n', {"a", "Makefile"}),
    ('FULL_EXECUTION_INPUTS = ["Makefile"]\n', {"Makefile"}),
])
def test_core_full_pr_inputs_are_read_from_its_gate(text, expected):
    assert protected.full_execution_inputs(text, {"a"}) == expected


@pytest.mark.parametrize("text", ["X = 1\n", "FULL_EXECUTION_INPUTS = f()\n", "FULL_EXECUTION_INPUTS = (*OTHER,)\n",
                                  "FULL_EXECUTION_INPUTS = (1,)\n", "FULL_EXECUTION_INPUTS = (\n"])
def test_an_unreadable_full_pr_input_list_refuses(text):
    with pytest.raises(ValueError, match="FULL_EXECUTION_INPUTS"):
        protected.full_execution_inputs(text, {"a"})


@pytest.mark.parametrize(("after", "merges"), [(MAIN, True), ("c" * 40, False), ("", False)])
def test_the_train_reads_main_again_right_before_the_merge(monkeypatch, tmp_path, real_main_plan, after, merges):
    """heinzel-management-at55: main may move after the rule compared it, and the ruleset does not require an up-to-date branch."""
    world, tips, merged = World(), [MAIN, after], []

    def gh(*args):
        if "git/ref/heads/main" in " ".join(args):
            tip = tips.pop(0)
            return (0, json.dumps({"object": {"sha": tip}})) if tip else (1, "")
        return world(*args)

    def train_gh(*args):
        if args[:2] == ("pr", "view"):
            return 0, json.dumps({"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "mergeStateStatus": "CLEAN", "statusCheckRollup": GREEN})
        if args[:2] == ("pr", "merge"):
            merged.append(args)
        return 0, ""

    monkeypatch.setattr(hzlib, "gh", gh)
    monkeypatch.setattr(merge_train, "gh", train_gh)
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: {"review"})
    monkeypatch.setattr(hzlib, "tool_required_checks", lambda repo: set())
    monkeypatch.setattr(hzlib, "merge_frozen", lambda legacy=None: False)
    with native(runtime(tmp_path)):
        done, detail = merge_train.train(hzlib.CORE, "803", queue_core=True, expected_head=HEAD,
                                         pre_merge_guard=lambda: main_plan.gap("803", HEAD) == "")
    assert done is merges and bool(merged) is merges and not tips
    if not merges:
        assert detail.startswith(f"merge rule: main moved from {MAIN[:8]}")


def test_the_queue_makes_the_digest_it_asks_a_verdict_for_reviewable(gap, monkeypatch):
    """0.9.76: the queue demanded a verdict for a digest that `sm review verdict` refused ("no run is waiting ... no command
    registered it"): with review optional no ship step registers it. The queue registers it when it records the refusal."""
    from steuermaschine.testing import invoke

    world = World(files=[".github/workflows/ci.yml"])
    digest, _ = protected.record({".github/workflows/ci.yml": blob(".github/workflows/ci.yml")})
    record = ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1", "--model", "m", "--head", HEAD]
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    reason = gap(world)
    assert f"sm review verdict {digest} --approve --reviewer NAME --model M --head {HEAD}" in reason and "keeps those options" in reason
    assert "cannot" not in reason and "required checks not green" not in reason  # a refusal, not a wait
    refused = invoke(gap.rt, record)
    assert refused.exit_code == 2 and "no run is waiting" in refused.stderr  # the read-only rule alone registers nothing (`sm why`)
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "coordinator")
    with native(gap.rt):
        assert main_plan.register_review("803") == digest and main_plan.register_review("804") == ""
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    assert invoke(gap.rt, record).exit_code == 0
    assert gap(world) == ""
    with native(gap.rt):
        assert main_plan.register_review("803") == ""  # a rule that holds leaves nothing to register
