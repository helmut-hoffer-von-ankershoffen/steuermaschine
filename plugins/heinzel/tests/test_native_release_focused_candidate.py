"""The focused release candidate (Core's `focused_jobs`): a release-bump rc on a base main's own runs tested may show
the focused inventory; a final, any other diff, an unreadable diff or an untested base keep the full one required.
The policy parses with and without the key. No network: fake GitHub reads of dicts and paths."""

import hashlib
import json
from pathlib import Path

import policy_kit as kit
import pytest
import test_native_queue_cov_a_checkpoint_chain as chain
import test_native_release_cov_b_candidate as cand

from steuermaschine_heinzel.native.queue_lib import core_policy
from steuermaschine_heinzel.native.queue_lib import release_candidate as rc
from steuermaschine_heinzel.native.release_lib import base_lanes

H, B = cand.H, cand.B
RC = "1.2.3rc1"
FOCUSED_SUCCESS = {"Main batch admission", "Changed paths", "Secret scan", "Dependency audit", "Lint, contracts and types",
                   "Build", "Plugin SDK candidate", "Release candidate source", "CI OK", "Test (ubuntu-24.04, Python 3.15, unit)"}
MATRICES = {"make setup (": "make setup (${{ matrix.os }})", "End-to-end ": "End-to-end ${{ matrix.suite }} (${{ matrix.os }})",
            "Electron (": "Electron (${{ matrix.os }})", "Consumer (": "Consumer (${{ matrix.name }})"}
RELEASE_DIFF = {"pyproject.toml": "modified", "uv.lock": "modified", "CHANGELOG.md": "modified"}
FIXTURES = Path(__file__).parent / "fixtures" / "release"
# Core's release_policy.json @ its focused-rc branch: FULL_MAIN_PUSH, FULL_MAIN_MACOS and FOCUSED_SCOPE, as generated.
BASE_PUSH = sorted({
    "Lint, contracts and types", "Dependency audit", "make setup (ubuntu-24.04)", "make setup (ubuntu-24.04-arm)",
    "Test (ubuntu-24.04, Python 3.15, unit)", "Test (ubuntu-24.04, Python 3.15, integration)", "Coverage tests (unit)",
    "Coverage tests (integration-1)", "Coverage tests (integration-2)", "Coverage", "Performance tests", "Browser image",
    *(f"End-to-end {s} (ubuntu-24.04)" for s in ("supervised", "cli", "web-1", "web-2", "web-3", "web-4")), "Build",
})
BASE_MACOS = sorted({"macOS apps and CLI end-to-end", "macOS supervised and web end-to-end", "macOS tests", "macOS web end-to-end"})
SCOPE = sorted({"CHANGELOG.md", "agent-skills/.claude-plugin/plugin.json", "pyproject.toml",
                "scripts/acceptance/run_acceptance.py", "uv.lock"})
RULE = {"focused_base_push_jobs": BASE_PUSH, "focused_base_macos_jobs": BASE_MACOS, "focused_scope": SCOPE}


def focus_of(files, base, content=None):
    return rc.Focus(files, base, content, frozenset(SCOPE))


def focused_jobs(event: str) -> dict[str, str]:
    """A focused inventory as Core's generator writes it: a few successes, every other full job skipped."""
    full = kit.expected_jobs(event, "new")
    success = {n for n in FOCUSED_SUCCESS | {"Conventional commits", "Dependency review"} if full.get(n) == "success"}
    skipped = {}
    for name in full:
        if name in success or name.startswith("Test ("):  # the unit cell runs, the other cells are left out
            continue
        prefix = next((p for p in MATRICES if name.startswith(p)), None)
        skipped[MATRICES[prefix] if prefix else name] = "skipped"  # a skipped matrix shows once, unexpanded
    return dict.fromkeys(success, "success") | skipped


def split(inventory: dict[str, str]) -> dict[str, list[str]]:
    return {c: sorted(n for n, v in inventory.items() if v == c) for c in ("skipped", "success")}


def manifest(**override):
    return kit.manifest("new", focused_jobs={e: split(focused_jobs(e)) for e in core_policy.EVENTS}, **RULE | override)


POLICY = core_policy.parse(kit.encode(manifest()), H)


# -- the policy: old (no key) and new (with key) ---------------------------------------------------------------------

def test_a_policy_without_focused_jobs_parses_and_has_no_focused_set():
    policy = core_policy.parse(kit.encode(kit.manifest("new")), H)
    assert policy.focused_jobs("pull_request") == {} and policy.focused_jobs("workflow_dispatch") == {}


def test_a_policy_with_focused_jobs_parses_and_names_them():
    for event in core_policy.EVENTS:
        assert POLICY.focused_jobs(event) == focused_jobs(event)
        assert POLICY.expected_jobs(event) == kit.expected_jobs(event, "new")
    assert POLICY.focused_base == {"push": frozenset(BASE_PUSH), "macos": frozenset(BASE_MACOS)}
    assert POLICY.focused_scope == frozenset(SCOPE) and "copier.yml" not in POLICY.focused_scope


@pytest.mark.parametrize("dropped", [(), *((key,) for key in core_policy.FOCUSED_RULE)])
def test_focused_jobs_without_cores_base_lists_and_scope_are_unavailable(dropped):
    """S1: a policy naming the focused set but not the base jobs or scope (Core main before them) keeps the full set."""
    data = manifest()
    for key in dropped or core_policy.FOCUSED_RULE:
        data.pop(key)
    policy = core_policy.parse(kit.encode(data), H)
    assert policy.focused_jobs("pull_request") == {} and policy.focused_jobs("workflow_dispatch") == {}
    assert policy.expected_jobs("pull_request") == kit.expected_jobs("pull_request", "new")


def test_core_mains_policy_without_any_focused_key_still_parses():
    data = kit.manifest("new")
    assert not set(data) & {"focused_jobs", *core_policy.FOCUSED_RULE}
    assert core_policy.parse(kit.encode(data), H).focused_jobs("pull_request") == {}


def test_a_policy_object_without_the_rule_has_no_focused_set():
    assert kit.policy(commit=H, shape="new", focused={"pull_request": {"CI OK": "success"}}).focused_jobs("pull_request") == {}
    with pytest.raises(rc.CandidateError, match="unsupported candidate event"):
        POLICY.focused_jobs("push")


@pytest.mark.parametrize(("mutate", "message"), [
    (lambda d: d["focused_jobs"].pop("workflow_dispatch"), "focused_jobs events differ"),
    (lambda d: d["focused_jobs"]["pull_request"]["success"].remove("CI OK"), "aggregate is not a focused success job"),
    (lambda d: d["focused_jobs"]["pull_request"]["skipped"].append("Quarantine plan"), "quarantine job in inventory"),
    (lambda d: d["focused_jobs"]["pull_request"]["skipped"].append("Browser journey (Xvfb)"), "non-blocking job in inventory"),
    (lambda d: d.update(other_jobs={}), "keys differ"),
    (lambda d: d.update(focused_base_push_jobs=[]), "focused base push jobs is not a list"),
    (lambda d: d.update(focused_base_macos_jobs=["macOS tests", "macOS tests"]), "focused base macOS jobs is not a list"),
    (lambda d: d.update(focused_base_macos_jobs=[*BASE_MACOS, "Build"]), "repeat across the push run and the macOS lane"),
    (lambda d: d.update(focused_scope=["CHANGELOG.md", "pyproject.toml"]), "focused scope malformed"),
    (lambda d: d.update(focused_scope=[*SCOPE, "../x"]), "focused scope malformed"),
])
def test_a_malformed_focused_set_refuses_the_policy(mutate, message):
    data = manifest()
    mutate(data)
    with pytest.raises(rc.CandidateError, match=message):
        core_policy.parse(kit.encode(data), H)


# -- validate: which inventory the jobs must meet ---------------------------------------------------------------------

def jobs_of(inventory, run_id=9):
    out = []
    for i, (name, concl) in enumerate(sorted(inventory.items()), start=1):
        job = {"id": i, "name": name, "run_id": run_id, "run_attempt": 1, "head_sha": H, "status": "completed", "conclusion": concl}
        out.append(job | ({"runner_id": 4, "steps": [{"n": 1}]} if concl == "success" else {}))
    return out


def rc_evidence(version=RC, event="pull_request", focus=focus_of(RELEASE_DIFF, None), jobs=None):
    data = cand.evidence(event, policy=POLICY)
    data["run"]["head_branch"] = f"release/v{version}"
    data["proof"]["version"] = version
    data["pr"] = cand.make_pr(head={"sha": H, "ref": f"release/v{version}", "repo": {"full_name": rc.REPOSITORY}},
                              title=f"chore(release): v{version}")
    data["jobs"] = jobs_of(POLICY.focused_jobs(event)) if jobs is None else jobs
    data["focus"] = focus
    return data


@pytest.mark.parametrize("event", core_policy.EVENTS)
def test_a_release_bump_rc_on_a_tested_base_may_show_the_focused_set(event):
    out = rc.validate(rc_evidence(event=event), cand.EXPECTED, POLICY)
    assert out["inventory"] == "focused" and out["job_count"] == len(focused_jobs(event))


def test_an_rc_showing_the_full_set_needs_no_focus_and_is_not_marked_focused():
    data = rc_evidence(focus=None, jobs=jobs_of(POLICY.expected_jobs("pull_request")))
    assert "inventory" not in rc.validate(data, cand.EXPECTED, POLICY)


@pytest.mark.parametrize(("version", "focus", "why"), [
    ("1.2.3", focus_of(RELEASE_DIFF, None), "is a final"),
    (RC, None, "no release diff or base evidence"),
    (RC, focus_of(None, None), "unreadable"),
    (RC, focus_of(RELEASE_DIFF | {"src/heinzel/app.py": "modified"}, None), "more than the release bump"),
    (RC, focus_of({"pyproject.toml": "modified"}, None), "more than the release bump"),
    (RC, focus_of({"pyproject.toml": "modified", "uv.lock": "added"}, None), "more than the release bump"),
    (RC, focus_of(RELEASE_DIFF, "main's macOS lane on the release base 333333333 has not started"), "not tested by main"),
    (RC, focus_of(RELEASE_DIFF, "main's Linux push 70 on the release base 333333333 ended failure"), "not tested by main"),
])
def test_anything_but_a_tested_release_bump_rc_needs_the_full_set(version, focus, why):
    with pytest.raises(rc.CandidateError, match=f"the full one is required: .*{why}"):
        rc.validate(rc_evidence(version, focus=focus), cand.EXPECTED, POLICY)


def test_a_final_never_gets_the_focused_set_even_with_perfect_evidence():
    """The mutation guard: an inventory choice that forgot the rc test would let a final through here."""
    assert rc.focus_refusal("1.2.3", focus_of(RELEASE_DIFF, None)) is not None
    with pytest.raises(rc.CandidateError, match="is a final"):
        rc.validate(rc_evidence("1.2.3"), cand.EXPECTED, POLICY)


def test_a_policy_without_focused_jobs_refuses_the_focused_set_as_short():
    old = kit.policy(commit=H, shape="new")
    data = rc_evidence()
    with pytest.raises(rc.CandidateError, match="short-matrix"):
        rc.validate(data, cand.EXPECTED, old)


def test_a_focused_set_with_a_failed_job_refuses():
    data = rc_evidence()
    next(j for j in data["jobs"] if j["conclusion"] == "success").update(conclusion="failure")
    with pytest.raises(rc.CandidateError, match="failed, changed"):
        rc.validate(data, cand.EXPECTED, POLICY)


# -- verify: the diff from GitHub compare, the base from base_lanes ---------------------------------------------------

def compare(files=("pyproject.toml", "uv.lock"), status="ahead", behind=0, file_status="modified"):
    return {"status": status, "behind_by": behind, "files": [{"filename": f, "status": file_status} for f in files]}


def rc_world(*, diff=None, lanes=None, version=RC, base_jobs=True, bump=None):
    ev = rc_evidence(version)
    table, _get, _download, _pins = cand.verify_world()
    table.update({"actions/runs/9": ev["run"], "pulls/5": ev["pr"],
                  "actions/runs/9/attempts/1/jobs?per_page=100&page=1": {"total_count": len(ev["jobs"]), "jobs": ev["jobs"]}})
    archive = chain.archive_bytes(ev["proof"])
    if diff is not None:
        table[f"compare/{B}...{H}"] = diff
    table.update(chain.green_lanes(B) if lanes is None else lanes)
    if base_jobs:
        table.update(base_world(B, **(base_jobs if isinstance(base_jobs, dict) else {})))
    table.update(contents_world(bump if bump is not None else BUMP, version))
    return table, (lambda p: table[p]), (lambda i: archive)


PYPROJECT = '[project]\nname = "heinzel"\nversion = "{v}"\ndependencies = ["x>=1"]\n\n[tool.bump]\ncurrent_version = "{v}"\n'
LOCK = 'version = 1\n\n[[package]]\nname = "x"\nversion = "{v}"\n\n[[package]]\nname = "heinzel"\nversion = "{v}"\n'
OLD = "1.2.2"
ACC_LAST = '    "1.2.2": ("ui", "serve"),\n'
ACC = 'FOREGROUND_UI = {\n    "1.2.1": ("ui", "serve"),\n' + ACC_LAST + '}\n'
FILES = {"pyproject.toml": PYPROJECT, "uv.lock": LOCK.replace('name = "x"\nversion = "{v}"', 'name = "x"\nversion = "9.9"'),
         "CHANGELOG.md": "# {v}\n", "scripts/acceptance/run_acceptance.py": 'A = {{"{o}": 1}}\n'}


def bump_files(extra=None):
    """The base and head text of every release file: the real bump, optionally with one file's head text replaced."""
    out = {}
    for path, text in FILES.items():
        out[path] = (text.format(v=OLD, o=OLD), text.format(v=RC, o=RC))
    out["scripts/acceptance/run_acceptance.py"] = (ACC, ACC.replace(ACC_LAST, ACC_LAST + f'    "{RC}": ("ui", "serve"),\n'))
    return out | (extra or {})


BUMP = bump_files()


def contents_world(files, version):
    import base64
    table = {}
    for path, (before, after) in files.items():
        for ref, text in ((B, before), (H, after)):
            table[f"contents/{path}?ref={ref}"] = {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
    return table


def base_world(base, push_skip=(), lane_skip=(), push=None, lane=None):
    """Jobs of main's push run (70) and macOS lane (90) on `base`: by default exactly the policy's focused base jobs."""
    def jobs(wanted, skipped):
        rows = [{"id": i, "name": n, "status": "completed", "conclusion": "skipped" if n in skipped else "success"}
                for i, n in enumerate(sorted(wanted), start=1)]
        return {"total_count": len(rows), "jobs": rows}
    push = [*BASE_PUSH, "Dispatch the coalesced macOS main run", "CI OK"] if push is None else push
    lane = [*BASE_MACOS, "CI OK"] if lane is None else lane
    return {"actions/runs/70/attempts/1/jobs?per_page=100&page=1": push if isinstance(push, dict) else jobs(push, set(push_skip)),
            "actions/runs/90/attempts/1/jobs?per_page=100&page=1": lane if isinstance(lane, dict) else jobs(lane, set(lane_skip))}


def test_verify_accepts_a_release_bump_rc_on_a_green_base(monkeypatch):
    _t, get, download = rc_world(diff=compare())
    assert rc.verify(get, download, cand.EXPECTED, POLICY)["inventory"] == "focused"


@pytest.mark.parametrize(("diff", "lanes", "why"), [
    (None, None, "unreadable"),
    (compare(status="diverged"), None, "unreadable"),
    (compare(behind=1), None, "unreadable"),
    (compare(files=()), None, "unreadable"),
    (compare(files=[f"f{i}" for i in range(300)]), None, "unreadable"),
    (compare(files=("pyproject.toml", "uv.lock", "src/x.py")), None, "more than the release bump"),
    (compare(file_status="renamed"), None, "more than the release bump"),
    (compare(), chain.green_lanes(B, macos="failure"), "not tested by main.*macOS lane 90 .* ended failure"),
    (compare(), {f"actions/workflows/ci.yml/runs?head_sha={B}&per_page=100": {"total_count": 0, "workflow_runs": []}},
     "not tested by main.*has not started"),
    (compare(), {f"actions/workflows/ci.yml/runs?head_sha={B}&per_page=100": {
        "total_count": 1, "workflow_runs": chain.green_lanes(B)[f"actions/workflows/ci.yml/runs?head_sha={B}&per_page=100"]
        ["workflow_runs"][:1]}}, "not tested by main.*macOS lane .* has not started"),
    (compare(), {f"actions/workflows/ci.yml/runs?head_sha={B}&per_page=100": None}, "not tested by main.*cannot read"),
])
def test_verify_keeps_the_full_set_required(monkeypatch, diff, lanes, why):
    _t, get, download = rc_world(diff=diff, lanes=lanes)
    with pytest.raises(rc.CandidateError, match=f"the full one is required: .*{why}"):
        rc.verify(get, download, cand.EXPECTED, POLICY)


def test_verify_reads_no_diff_for_a_final_or_a_policy_without_focused_jobs(monkeypatch):
    """A final reads neither the compare nor main's lanes (the fake GitHub has neither route) and keeps the full set."""
    seen = []
    table, _get, download = rc_world(diff=compare(), version="1.2.3")
    def get(path):
        seen.append(path)
        return table[path]
    with pytest.raises(rc.CandidateError, match="is a final"):
        rc.verify(get, download, cand.EXPECTED, POLICY)
    assert not [p for p in seen if p.startswith(("compare/", "actions/workflows/"))]
    seen.clear()
    table, _g, download = rc_world(diff=compare())
    with pytest.raises(rc.CandidateError, match="short-matrix"):
        rc.verify(get, download, cand.EXPECTED, kit.policy(commit=H, shape="new"))
    assert not [p for p in seen if p.startswith(("compare/", "actions/workflows/"))]


def test_base_tested_turns_a_raising_reader_into_a_reason(monkeypatch):
    monkeypatch.setattr(base_lanes, "rows", lambda base, api: (_ for _ in ()).throw(OSError()))
    assert rc.base_tested(lambda p: None, B, POLICY) == "OSError"
    assert rc.release_diff(lambda p: (_ for _ in ()).throw(OSError("down")), B, H) is None
    assert rc.release_diff(lambda p: compare(), "x", H) is None


# -- main_checkpoint.merged_candidate: the same choice for a merged release ------------------------------------------

def merged_world(monkeypatch, version, diff):
    real = rc.job_inventory
    data, raw, _ = chain.world(monkeypatch, proof=chain.good_proof(version=version))
    full = {"tests": "success", "optional": "skipped", "Coverage": "success"}
    focused = {"tests": "success", "optional": "skipped", "big": "skipped", "Coverage": "skipped"}
    jobs = [{"name": n, "run_id": chain.RUN, "run_attempt": 1, "head_sha": chain.HEAD, "status": "completed", "conclusion": c}
            | ({"runner_id": 3, "steps": [1]} if c == "success" else {}) for n, c in focused.items()]
    monkeypatch.setattr(rc, "release_version", lambda *a: version)
    monkeypatch.setattr(rc, "job_inventory", lambda api, run_id, attempt=1: jobs if run_id == chain.RUN else real(api, run_id, attempt))
    rule = {"focused_base": {"push": frozenset(BASE_PUSH), "macos": frozenset(BASE_MACOS)}, "focused_scope": frozenset(SCOPE)}
    monkeypatch.setattr(chain.mc.core_policy, "at_commit_api", lambda api, sha: kit.policy(
        commit=sha, jobs=full, focused={e: dict(focused) for e in core_policy.EVENTS}, **rule))
    data[f"actions/runs/{chain.RUN}"]["head_branch"] = f"release/v{version}"
    data[f"actions/runs/{chain.RUN}/attempts/1"]["head_branch"] = f"release/v{version}"
    if diff is not None:
        data[f"compare/{chain.BASE}...{chain.HEAD}"] = diff
    data.update(base_world(chain.BASE))
    bump = {path: (before.replace(OLD, "0.9.40"), after.replace(RC, version).replace(OLD, "0.9.40")) for path, (before, after) in BUMP.items()}
    data.update({k.replace(f"ref={B}", f"ref={chain.BASE}").replace(f"ref={H}", f"ref={chain.HEAD}"): v
                   for k, v in contents_world(bump, version).items()})
    return data, raw


def test_merged_candidate_accepts_a_focused_release_bump_rc(monkeypatch):
    data, raw = merged_world(monkeypatch, "0.9.41rc1", compare())
    out = chain.run_candidate(data, raw)
    assert out["jobs"] == 4 and out["artifact_sha256"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(("version", "diff", "why"), [
    ("0.9.41", compare(), "is a final"),
    ("0.9.41rc1", None, "unreadable"),
    ("0.9.41rc1", compare(files=("pyproject.toml", "uv.lock", "Makefile")), "more than the release bump"),
])
def test_merged_candidate_keeps_the_full_set_required(monkeypatch, version, diff, why):
    data, raw = merged_world(monkeypatch, version, diff)
    with pytest.raises(rc.CandidateError, match=f"the full one is required: .*{why}"):
        chain.run_candidate(data, raw)


# -- S1: the base ran Core's focused base jobs itself, by name ------------------------------------------------------

def verify_refusal(world, why):
    _t, get, download = world
    with pytest.raises(rc.CandidateError, match=f"the full one is required: .*{why}"):
        rc.verify(get, download, cand.EXPECTED, POLICY)


def recorded(kind):
    """Main's real push run or macOS lane on f56a3b66 (run 50635302105 and its lane), as the jobs API answered."""
    data = json.loads((FIXTURES / "main_runs_f56a3b66.json").read_text(encoding="utf-8"))
    rows = [job | {"id": i} for i, job in enumerate(data[kind]["jobs"], start=1)]
    return {"total_count": len(rows), "jobs": rows}


def test_the_real_base_f56a3b66_is_admitted_although_coverage_floor_is_skipped():
    """S1: main's push runs skip `Coverage floor` (a pull-request job); Core's base list does not name it, so sm admits."""
    push, lane = recorded("push"), recorded("macos")
    assert {"name": "Coverage floor", "status": "completed", "conclusion": "skipped"} in [
        {k: j[k] for k in ("name", "status", "conclusion")} for j in push["jobs"]]
    _t, get, download = rc_world(diff=compare(), base_jobs={"push": push, "lane": lane})
    assert rc.verify(get, download, cand.EXPECTED, POLICY)["inventory"] == "focused"


def test_the_real_push_run_without_its_macos_lane_jobs_is_refused():
    """The macOS jobs count only in the macOS lane: the push run's own (skipped) macOS rows never stand in."""
    verify_refusal(rc_world(diff=compare(), base_jobs={"push": recorded("push"), "lane": recorded("push")}),
                   "main's macOS lane did not run the full workload")


@pytest.mark.parametrize("skipped", ["Coverage", "Test (ubuntu-24.04, Python 3.15, integration)", "Performance tests", "Build"])
def test_a_docs_only_base_whose_push_run_skipped_the_tests_is_refused(skipped):
    """Green push run, CI OK, but a base job skipped: base_lanes.check passes, the job check must not."""
    world = rc_world(diff=compare(), base_jobs={"push_skip": [skipped]})
    verify_refusal(world, "main's Linux push run did not run the full workload")


def test_a_base_job_absent_from_the_push_run_is_refused():
    verify_refusal(rc_world(diff=compare(), base_jobs={"push": [n for n in BASE_PUSH if n != "Coverage"]}),
                   "main's Linux push run did not run the full workload")


def test_a_macos_lane_that_skipped_its_jobs_is_refused():
    verify_refusal(rc_world(diff=compare(), base_jobs={"lane_skip": ["macOS tests"]}), "main's macOS lane did not run")


def test_only_the_base_jobs_of_the_policy_are_required():
    """A job outside Core's base lists (here a consumer or the coverage floor) may be skipped or absent on the base."""
    push = [*BASE_PUSH, "Coverage floor", "Consumer (heinzel-clock)", "CI OK"]
    _t, get, download = rc_world(diff=compare(), base_jobs={"push": push, "push_skip": ["Coverage floor", "Consumer (heinzel-clock)"]})
    assert rc.verify(get, download, cand.EXPECTED, POLICY)["inventory"] == "focused"


def red_run(sha, conclusion="failure", status="completed"):
    return {"id": 60, "event": "push", "display_title": "CI", "head_sha": sha, "head_branch": "main", "status": status,
            "conclusion": conclusion, "run_attempt": 1}


@pytest.mark.parametrize("run", [red_run("5" * 40), red_run("5" * 40, None, "in_progress"), red_run("5" * 40, "success")])
def test_nothing_beneath_the_base_is_read(run):
    """S3: as Core's focused_base, the base's own runs decide; a red or running ancestor is never read."""
    table, _g, download = rc_world(diff=compare())
    table[f"actions/workflows/ci.yml/runs?head_sha={'5' * 40}&per_page=100"] = {"total_count": 1, "workflow_runs": [run]}
    seen = []
    def get(path):
        seen.append(path)
        return table[path]
    assert rc.verify(get, download, cand.EXPECTED, POLICY)["inventory"] == "focused"
    assert not [p for p in seen if "5" * 40 in p or p == f"commits/{B}"]


def daily(conclusion, event="schedule"):
    return {"id": 95, "event": event, "display_title": f"CI {B}", "head_sha": B, "head_branch": "main", "status": "completed" if conclusion else "in_progress",
            "conclusion": conclusion, "run_attempt": 1}


def with_run(world, run, jobs=None):
    table = world[0]
    path = f"actions/workflows/ci.yml/runs?head_sha={B}&per_page=100"
    runs = [run, *table[path]["workflow_runs"]]
    table[path] = {"total_count": len(runs), "workflow_runs": runs}
    if jobs is not None:
        table["actions/runs/95/attempts/1/jobs?per_page=100&page=1"] = {"total_count": len(jobs), "jobs": [
            {"id": i, "name": n, "run_id": 95, "run_attempt": 1, "head_sha": B, "status": "completed", "conclusion": c}
            for i, (n, c) in enumerate(jobs.items(), start=1)]}
    return world


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
def test_any_red_run_of_main_on_the_base_refuses(event, conclusion):
    """The two deciding runs are green, a daily or dispatched full run on the same commit is not."""
    verify_refusal(with_run(rc_world(diff=compare()), daily(conclusion, event)), f"main's {event} run 95 on the release base .* ended {conclusion}")


def test_a_cancelled_run_on_the_base_is_red_only_with_a_failed_job():
    verify_refusal(with_run(rc_world(diff=compare()), daily("cancelled"), {"Plugin template": "timed_out", "Build": "cancelled"}), "cancelled after a failed job")
    verify_refusal(with_run(rc_world(diff=compare()), daily("cancelled")), "actions/runs/95/attempts/1/jobs")  # unreadable jobs
    _t, get, download = with_run(rc_world(diff=compare()), daily("cancelled"), {"Plugin template": "success", "Build": "cancelled"})
    assert rc.verify(get, download, cand.EXPECTED, POLICY)["inventory"] == "focused"


@pytest.mark.parametrize("conclusion", ["success", None])
def test_a_green_or_running_daily_run_on_the_base_changes_nothing(conclusion):
    _t, get, download = with_run(rc_world(diff=compare()), daily(conclusion))
    assert rc.verify(get, download, cand.EXPECTED, POLICY)["inventory"] == "focused"


def test_a_red_run_on_the_base_stays_red_while_it_is_rerun():
    """Its conclusion is empty during attempt 2."""
    verify_refusal(with_run(rc_world(diff=compare()), daily(None) | {"run_attempt": 2}), "run 95 on the release base .* is being rerun")


def test_unreadable_job_pages_refuse():
    table, get, download = rc_world(diff=compare())
    del table["actions/runs/90/attempts/1/jobs?per_page=100&page=1"]
    with pytest.raises(rc.CandidateError, match="the full one is required"):
        rc.verify(get, download, cand.EXPECTED, POLICY)


def test_a_base_check_without_a_policy_or_its_base_lists_refuses():
    _t, get, _d = rc_world(diff=compare())
    assert "no focused base jobs" in rc.base_tested(get, B)
    assert "no focused base jobs" in rc.base_tested(get, B, kit.policy(commit=H, shape="new"))


# -- S2: the diff is judged by content, with Core's predicate ---------------------------------------------------------

def one(path, after):
    return bump_files({path: (BUMP[path][0], after)})


@pytest.mark.parametrize(("path", "after"), [
    ("pyproject.toml", PYPROJECT.format(v=RC).replace('"x>=1"', '"x>=2"')),
    ("pyproject.toml", PYPROJECT.format(v=RC) + "[tool.pytest]\naddopts = '-x'\n"),
    ("pyproject.toml", PYPROJECT.format(v=RC).replace('"x>=1"', f'"x>={RC}"')),
    ("uv.lock", LOCK.replace('name = "x"\nversion = "{v}"', 'name = "x"\nversion = "9.8"').format(v=RC)),
    (
        "uv.lock",
        LOCK.replace('name = "x"\nversion = "{v}"', 'name = "x"\nversion = "9.9"')
        .replace('name = "heinzel"\nversion = "{v}"', 'name = "heinzel"\nversion = "{v}"\nsource = "evil"')
        .format(v=RC),
    ),
    ("scripts/acceptance/run_acceptance.py", BUMP["scripts/acceptance/run_acceptance.py"][1] + "import os\n"),
    ("scripts/acceptance/run_acceptance.py", ACC.replace(ACC_LAST, ACC_LAST + f'    "{RC}": ("ui", "headless"),\n')),
])
def test_a_release_diff_that_changes_more_than_the_version_needs_the_full_set(path, after):
    verify_refusal(rc_world(diff=compare(files=sorted(BUMP)), bump=one(path, after)), f"{path} changes more than the version bump")


def test_a_lock_bump_of_another_package_than_the_project_is_refused():
    """Only the project's own entry may change: a bump of the line under `name = "x"` is a dependency change."""
    after = LOCK.replace('name = "x"\nversion = "{v}"', 'name = "x"\nversion = "{v}"').replace('name = "heinzel"\nversion = "{v}"', 'name = "heinzel"\nversion = "{o}"')
    before = LOCK.replace('name = "x"\nversion = "{v}"', 'name = "x"\nversion = "{o}"').format(v=OLD, o=OLD)
    after = after.format(v=RC, o=OLD)
    verify_refusal(rc_world(diff=compare(files=sorted(BUMP)), bump=bump_files({"uv.lock": (before, after)})), "uv.lock changes more than")


def test_the_real_shaped_bump_is_accepted_and_a_changelog_may_change_freely():
    files = bump_files({"CHANGELOG.md": ("old\n", "completely\ndifferent\nprose\n")})
    _t, get, download = rc_world(diff=compare(files=sorted(files)), bump=files)
    assert rc.verify(get, download, cand.EXPECTED, POLICY)["inventory"] == "focused"


def test_copier_yml_is_outside_the_focused_scope():
    files = bump_files({"copier.yml": (f'v: "{OLD}"\n', f'v: "{RC}"\n')})
    verify_refusal(rc_world(diff=compare(files=sorted(files)), bump=files), "more than the release bump")


def test_an_unreadable_file_or_a_wrong_pyproject_version_refuses():
    table, get, download = rc_world(diff=compare(files=sorted(BUMP)))
    del table[f"contents/uv.lock?ref={H}"]
    with pytest.raises(rc.CandidateError, match="release content unreadable"):
        rc.verify(get, download, cand.EXPECTED, POLICY)
    stale = bump_files({"pyproject.toml": (PYPROJECT.format(v=OLD), PYPROJECT.format(v="1.2.4rc1"))})
    verify_refusal(rc_world(diff=compare(files=sorted(BUMP)), bump=stale), "not the release version")


def test_a_focus_built_without_a_content_judgment_or_a_scope_refuses():
    assert "content" in rc.focus_refusal(RC, rc.Focus(RELEASE_DIFF, None, scope=frozenset(SCOPE)))
    assert "more than the release bump" in rc.focus_refusal(RC, rc.Focus(RELEASE_DIFF, None, None))


SHARED = json.loads((FIXTURES / "focused_bump_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", SHARED["cases"], ids=lambda case: case["name"])
def test_the_shared_bump_vectors_read_as_core_reads_them(case):
    """The same vectors, byte-identical, run against Core's release_bump_only in its repository (S2)."""
    files = case["files"]
    statuses = {path: row["status"] for path, row in files.items()}
    why = rc.bump_refusal(statuses, lambda path, side: files[path][side], case["version"], frozenset(SCOPE))
    assert ("focused" if why is None else "full") == case["expect"], why


def test_the_shared_vectors_cover_the_review_rows():
    names = {case["name"] for case in SHARED["cases"]}
    assert {"copier.yml in the diff", "plugin.json: a carriage return on the version line",
            "pyproject.toml: final newline dropped", "run_acceptance: the old entry rewritten in place, no line added",
            "run_acceptance: the one added line at the top of the file"} <= names


def test_merged_candidate_refuses_a_base_whose_push_run_skipped_the_workload(monkeypatch):
    data, raw = merged_world(monkeypatch, "0.9.41rc1", compare())
    key = "actions/runs/70/attempts/1/jobs?per_page=100&page=1"
    for job in data[key]["jobs"]:
        job["conclusion"] = "skipped"
    with pytest.raises(rc.CandidateError, match=r"the full one is required: .*did not run the full workload"):
        chain.run_candidate(data, raw)
