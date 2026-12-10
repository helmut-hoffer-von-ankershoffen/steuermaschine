"""The private adapter consumes reviewed public evidence without changing any live release state."""

import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import policy_kit as kit  # noqa: E402
from steuermaschine_heinzel.native.queue_lib import release_candidate
from steuermaschine_heinzel.native.release_lib import candidate_policy as policy

HEAD, TREE = "a" * 40, "b" * 40
NAMES = policy.api_check_runs(kit.policy())
REAL_AT_COMMIT_API = policy.core_policy.at_commit_api
RUNS = kit.policy().workflow_runs  # the policy's required contexts but the aggregate


@pytest.fixture(autouse=True)
def reviewed_policy(monkeypatch):
    """Core's release policy at the release head: read through at_commit_api, replaced by the kit's old shape."""
    seen = []
    monkeypatch.setattr(policy.core_policy, "at_commit_api", lambda get, sha: seen.append(sha) or kit.policy(commit=sha))
    return seen


def test_adapter_passes_frozen_head_tree_and_reviewed_pins_to_the_public_reader(monkeypatch, reviewed_policy):
    calls = []
    def ghj(*args, **kwargs):
        calls.append(args)
        if args[1].endswith("pulls/17"):
            return {"head": {"sha": HEAD}}
        if args[1].endswith("commits/" + HEAD):
            return {"commit": {"tree": {"sha": TREE}}}
        raise AssertionError(args)
    monkeypatch.setattr(policy.hzlib, "ghj", ghj)
    monkeypatch.setattr(release_candidate, "discover", lambda get, head, policy: 99 if head == HEAD else pytest.fail("wrong head"))
    def verify(get, download, expected, pins):
        assert expected == release_candidate.ExpectedCandidate(99, 17, HEAD, TREE)
        assert pins.commit == HEAD and pins.workflow == kit.WORKFLOW
        return {"run_id": 99, "run_attempt": 1, "head": HEAD, "tree": TREE}
    monkeypatch.setattr(release_candidate, "verify", verify)
    assert policy.verify_pr(17)["run_id"] == 99
    assert len(calls) == 2 and reviewed_policy == [HEAD]  # the policy of the exact release head, nothing else


def test_verify_pr_refuses_a_release_head_without_a_reviewed_policy(monkeypatch):
    """The real reader: the policy comes from the contents API at the release head; none there refuses."""
    monkeypatch.setattr(policy.core_policy, "at_commit_api", REAL_AT_COMMIT_API)
    answers = {"pulls/17": {"head": {"sha": HEAD}}, f"commits/{HEAD}": {"commit": {"tree": {"sha": TREE}}}}

    def api(path):
        if path not in answers:
            raise release_candidate.CandidateError("candidate API evidence unavailable")
        return answers[path]

    monkeypatch.setattr(policy, "_api", api)
    monkeypatch.setattr(release_candidate, "discover", lambda *_: pytest.fail("discovery before the policy"))
    with pytest.raises(release_candidate.CandidateError, match="unavailable"):
        policy.verify_pr(17)
    answers.update(kit.contents_routes(HEAD, kit.files("new")))
    monkeypatch.setattr(release_candidate, "discover", lambda get, head, policy: 99)
    seen = {}
    monkeypatch.setattr(release_candidate, "verify", lambda get, download, expected, pins: seen.update(pins=pins) or {})
    policy.verify_pr(17)
    assert seen["pins"].commit == HEAD and len(seen["pins"].test_jobs) == 4
    answers.update(kit.contents_routes(HEAD, kit.files("new", policy=b"{garbled\n")))
    with pytest.raises(release_candidate.CandidateError, match="not valid JSON"):
        policy.verify_pr(17)


def test_unavailable_candidate_api_does_not_dispatch_or_substitute_evidence(monkeypatch):
    monkeypatch.setattr(policy.hzlib, "ghj", lambda *args, **kwargs: None)
    with pytest.raises(release_candidate.CandidateError, match="unavailable"):
        policy.verify_pr(17)


def test_bad_head_stops_before_any_run_discovery(monkeypatch):
    monkeypatch.setattr(policy.hzlib, "ghj", lambda *args, **kwargs: {"head": {"sha": "unknown"}})
    monkeypatch.setattr(release_candidate, "discover", lambda *args: pytest.fail("discovery after malformed head"))
    with pytest.raises(release_candidate.CandidateError, match="exact source head"):
        policy.verify_pr(17)


def test_candidate_artifact_download_failure_is_not_accepted(monkeypatch):
    monkeypatch.setattr(policy.hzlib, "ghj", lambda *args, **kwargs: {"head": {"sha": HEAD}, "commit": {"tree": {"sha": TREE}}})
    monkeypatch.setattr(release_candidate, "discover", lambda *args: 99)
    monkeypatch.setattr(policy.edge, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=b""))
    monkeypatch.setattr(release_candidate, "verify", lambda get, download, *args: download(1))
    with pytest.raises(release_candidate.CandidateError, match="artifact unavailable"):
        policy.verify_pr(17)


# --- owner waiver (v0.9.29): one KNOWN flaky job, green on the attempt-2 rerun of failed jobs only ------------------
JOB = "Test (macos-latest, Python 3.14, integration)"
WAIVER = {"job": JOB, "bead": "0bb", "owner_quote": "Release it. 0.23s are not a reason to spend hours of CI time!"}


def _job(name, attempt, conclusion, runner=7):
    return {"name": name, "run_attempt": attempt, "head_sha": HEAD, "status": "completed", "conclusion": conclusion,
            "runner_id": runner, "steps": [{"n": 1}], "id": hash((name, attempt)) & 0xFFFF}


def _world(attempt=2, current="success", one=None, two=None):
    one = one if one is not None else [_job("Build", 1, "success"), _job(JOB, 1, "failure"), _job("CI OK", 1, "failure")]
    two = two if two is not None else [_job("Build", 2, "success", 0), _job(JOB, 2, "success"), _job("CI OK", 2, "success")]
    pages = {
        "actions/workflows/ci.yml/runs?head_sha=" + HEAD + "&per_page=100&page=1": {"total_count": 1, "workflow_runs": [
            {"id": 99, "head_sha": HEAD, "run_attempt": attempt, "status": "completed", "conclusion": current}]},
        "actions/runs/99/attempts/1": {"id": 99, "run_attempt": 1, "head_sha": HEAD, "status": "completed", "conclusion": "failure"},
        "actions/runs/99/attempts/1/jobs?per_page=100&page=1": {"total_count": len(one), "jobs": one},
        "actions/runs/99/attempts/2/jobs?per_page=100&page=1": {"total_count": len(two), "jobs": two},
    }
    return lambda path: pages[path]


KNOWN = lambda run, attempt: ("known", f"{JOB}=KNOWN(0bb) via 1 failing test(s)")  # noqa: E731


def test_waiver_shows_attempt_one_with_only_the_waived_jobs_passing():
    reader, record = policy.waived_view(_world(), HEAD, WAIVER, KNOWN, aggregate="CI OK", runs=RUNS)
    assert reader("actions/runs/99")["run_attempt"] == 1 and reader("actions/runs/99")["conclusion"] == "success"
    listing = reader("actions/workflows/ci.yml/runs?head_sha=" + HEAD + "&per_page=100&page=1")
    assert release_candidate.discover(reader, HEAD, kit.policy()) == 99 and listing["workflow_runs"][0]["run_attempt"] == 1
    jobs = {j["name"]: j for j in reader("actions/runs/99/attempts/1/jobs?per_page=100&page=1")["jobs"]}
    assert all(j["conclusion"] == "success" and j["run_attempt"] == 1 for j in jobs.values())
    assert record["bead"] == "0bb" and record["attempt1_failed"] == ["CI OK", JOB] and record["run_attempt"] == 2


@pytest.mark.parametrize("why, kwargs, waiver, classify, match", [
    ("unknown flake", {}, WAIVER, lambda r, a: ("unknown", "UNKNOWN"), "KNOWN failure"),
    ("other bead", {}, WAIVER | {"bead": "9kk"}, KNOWN, "KNOWN failure"),
    ("another job failed too", {"one": [_job("Build", 1, "failure"), _job(JOB, 1, "failure"), _job("CI OK", 1, "failure")]},
     WAIVER, KNOWN, "not exactly the waived jobs"),
    ("rerun still red", {"current": "failure"}, WAIVER, KNOWN, "attempt 2 is not green"),
    ("third attempt", {"attempt": 3}, WAIVER, KNOWN, "exactly attempt 2"),
    ("first attempt", {"attempt": 1}, WAIVER, KNOWN, "exactly attempt 2"),
    ("rerun never ran", {"two": [_job("Build", 2, "success"), _job(JOB, 2, "success", 0), _job("CI OK", 2, "success")]},
     WAIVER, KNOWN, "never ran on a runner"),
    ("aggregate only", {}, WAIVER | {"job": "CI OK"}, KNOWN, "named waived jobs"),
    ("duplicate jobs", {}, WAIVER | {"job": [JOB, JOB]}, KNOWN, "named waived jobs"),
    ("no owner words", {}, WAIVER | {"owner_quote": ""}, KNOWN, "owner's own words"),
])
def test_waiver_refuses_everything_else(why, kwargs, waiver, classify, match):
    with pytest.raises(release_candidate.CandidateError, match=match):
        policy.waived_view(_world(**kwargs), HEAD, waiver, classify, aggregate="CI OK", runs=RUNS)


@pytest.mark.parametrize("bead", ["4yen", "0kzf3", "heinzel-management-8ku3"])
def test_waiver_takes_a_bd_id_longer_than_three_characters(bead):
    """Bead 8ku3: bd ids have 2 to 6 characters (the KNOWN registry's rule); a 4- or 5-character id is waivable."""
    known = lambda run, attempt: ("known", f"{JOB}=KNOWN({bead}) via 1 failing test(s)")  # noqa: E731
    _, record = policy.waived_view(_world(), HEAD, WAIVER | {"bead": bead}, known, aggregate="CI OK", runs=RUNS)
    assert record["bead"] == bead


@pytest.mark.parametrize("bead", ["", "a", "abcdefg", "ABC", "ab c", "0bb; rm"])
def test_waiver_refuses_what_is_no_bd_id(bead):
    with pytest.raises(release_candidate.CandidateError, match="bead id"):
        policy.waived_view(_world(), HEAD, WAIVER | {"bead": bead}, KNOWN, aggregate="CI OK", runs=RUNS)


def test_record_waiver_takes_a_four_character_bead(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native.release_lib import runner

    monkeypatch.setattr(runner, "waiver_path", lambda: tmp_path / "release-waiver.json")
    monkeypatch.setattr(runner.hzlib, "say", lambda *_a, **_k: None)
    runner.record_waiver("0.9.59", f"{JOB}=4yen", "waive this one job once")
    assert runner.pending_waiver("0.9.59") == {"job": JOB, "bead": "4yen", "owner_quote": "waive this one job once"}
    with pytest.raises(runner.Stop, match="JOB NAME=bead"):
        runner.record_waiver("0.9.59", f"{JOB}=abcdefg", "waive this one job once")


E2E = "End-to-end cli (macos-latest)"
TWO = {"one": [_job("Build", 1, "success"), _job(JOB, 1, "failure"), _job(E2E, 1, "failure"), _job("CI OK", 1, "failure")],
       "two": [_job("Build", 2, "success", 0), _job(JOB, 2, "success"), _job(E2E, 2, "success"), _job("CI OK", 2, "success")]}
BOTH = lambda run, attempt: ("known", f"{JOB}=KNOWN(omr0c), {E2E}=KNOWN(omr0c) via per-job failing tests")  # noqa: E731


def test_waiver_covers_several_named_jobs_each_known_to_the_bead():
    waiver = WAIVER | {"job": [JOB, E2E], "bead": "omr0c"}
    reader, record = policy.waived_view(_world(**TWO), HEAD, waiver, BOTH, aggregate="CI OK", runs=RUNS)
    jobs = reader("actions/runs/99/attempts/1/jobs?per_page=100&page=1")["jobs"]
    assert all(j["conclusion"] == "success" for j in jobs)
    assert record["attempt1_failed"] == ["CI OK", E2E, JOB] and len(record["rerun_job_ids"]) == 2


@pytest.mark.parametrize("waiver, classify, match", [
    (WAIVER | {"job": [JOB], "bead": "omr0c"}, BOTH, "not exactly the waived jobs"),
    (WAIVER | {"job": [JOB, E2E], "bead": "omr0c"},
     lambda r, a: ("known", f"{JOB}=KNOWN(omr0c), {E2E}=KNOWN(9kk)"), "every waived job"),
])
def test_several_job_waiver_refuses_a_partial_match(waiver, classify, match):
    with pytest.raises(release_candidate.CandidateError, match=match):
        policy.waived_view(_world(**TWO), HEAD, waiver, classify, aggregate="CI OK", runs=RUNS)


def _pr_world(monkeypatch, verify):
    def ghj(*args, **kwargs):
        if args[1].endswith("pulls/17"):
            return {"head": {"sha": HEAD}}
        if args[1].endswith("commits/" + HEAD):
            return {"commit": {"tree": {"sha": TREE}}}
        raise AssertionError(args)
    monkeypatch.setattr(policy.hzlib, "ghj", ghj)
    monkeypatch.setattr(release_candidate, "discover", lambda get, head, policy: 99)
    monkeypatch.setattr(release_candidate, "verify", verify)


def test_a_recorded_waiver_is_not_read_when_the_latest_attempt_is_green_by_itself(monkeypatch):
    """0.9.77: the waiver was recorded at attempt 2, the run went green at attempt 3 and every resume refused it."""
    _pr_world(monkeypatch, lambda get, download, expected, pins: {"run_id": 99, "run_attempt": 3, "head": HEAD})
    monkeypatch.setattr(policy, "waived_view", lambda *a, **kw: pytest.fail("the waiver was read for a green candidate"))
    assert policy.verify_pr(17, WAIVER) == {"run_id": 99, "run_attempt": 3, "head": HEAD}  # no owner_waiver record


def test_a_recorded_waiver_still_decides_a_candidate_that_is_not_green_by_itself(monkeypatch):
    seen = []

    def verify(get, download, expected, pins):
        seen.append(get)
        if len(seen) == 1:
            raise release_candidate.CandidateError("attempt 1 failed")
        return {"run_id": 99, "run_attempt": 1, "head": HEAD}
    _pr_world(monkeypatch, verify)
    record = {"job": JOB, "bead": "0bb", "run_id": 99}
    monkeypatch.setattr(policy, "waived_view", lambda get, head, waiver, classify, **kw: (get, record))
    assert policy.verify_pr(17, WAIVER)["owner_waiver"] == record and len(seen) == 2


def test_a_waiver_the_live_evidence_refuses_still_refuses(monkeypatch):
    def verify(get, download, expected, pins):
        raise release_candidate.CandidateError("attempt 1 failed")
    _pr_world(monkeypatch, verify)
    monkeypatch.setattr(policy, "waived_view", lambda *a, **kw: policy._require(False, "the run must be at exactly attempt 2"))
    with pytest.raises(release_candidate.CandidateError, match="owner waiver refused: the run must be at exactly attempt 2"):
        policy.verify_pr(17, WAIVER)


def test_a_rerun_candidate_is_found_without_a_waiver():
    assert release_candidate.discover(_world(), HEAD, kit.policy()) == 99


# merge-gate.yml POSTs merge-gate/coverage-floor check runs; GitHub may list them as jobs of the CI run (v0.9.32).
RUN = 42480597872
REPO_URL = f"https://github.com/{release_candidate.REPOSITORY}"


def _real(name: str, ident: int, conclusion: str) -> dict:
    ran = conclusion == "success"
    return {"id": ident, "run_id": RUN, "run_attempt": 1, "name": name, "status": "completed", "conclusion": conclusion,
            "html_url": f"{REPO_URL}/actions/runs/{RUN}/job/{ident}", "labels": ["ubuntu-24.04"],
            "runner_id": 7 if ran else None, "runner_name": "GitHub Actions 7" if ran else None,
            "steps": [{"name": "Set up job"}] if ran else []}


def _api_check(name: str, ident: int) -> dict:
    return {"id": ident, "run_id": RUN, "run_attempt": 1, "name": name, "status": "completed", "conclusion": "success",
            "html_url": f"{REPO_URL}/runs/{ident}", "check_run_url": f"https://api.github.com/check-runs/{ident}",
            "labels": [], "runner_id": None, "runner_name": None, "steps": []}


def _candidate_jobs() -> list[dict]:
    inventory = kit.expected_jobs("pull_request")
    return [_real(name, 1000 + i, want) for i, (name, want) in enumerate(sorted(inventory.items()))]


def _pages(jobs: list[dict], per_page: int = 100):
    def get(path: str):
        prefix = f"actions/runs/{RUN}/attempts/1/jobs?per_page=100&page="
        assert path.startswith(prefix), path
        page = int(path[len(prefix):])
        return {"total_count": len(jobs), "jobs": jobs[(page - 1) * per_page: page * per_page]}
    return get


def _inventory_ok(get) -> bool:
    """The reviewed reader's exact inventory rule (release_candidate.validate)."""
    jobs = release_candidate.job_inventory(get, RUN)
    inventory = kit.expected_jobs("pull_request")
    return len(jobs) == len(inventory) and {job.get("name") for job in jobs} == set(inventory)


def test_api_check_runs_listed_as_candidate_jobs_no_longer_refuse_the_inventory():
    jobs = _candidate_jobs() + [_api_check("merge-gate", 5001), _api_check("coverage-floor", 5002)]
    assert len(jobs) == 71
    assert not _inventory_ok(_pages(jobs))  # the old behaviour: "missing, extra or short-matrix candidate jobs"
    assert _inventory_ok(policy.without_api_check_runs(_pages(jobs), NAMES))
    assert _inventory_ok(policy.without_api_check_runs(_pages(jobs, per_page=30), NAMES))  # raw pagination still exhausted
    assert _inventory_ok(policy.without_api_check_runs(_pages(_candidate_jobs()), NAMES))  # 0.9.31 shape unchanged


@pytest.mark.parametrize("why, mutate", [
    ("other API check run name", lambda jobs: jobs + [_api_check("Sonar", 5001)]),
    ("merge-gate that acquired a runner", lambda jobs: jobs + [_api_check("merge-gate", 5001) | {"runner_id": 9}]),
    ("merge-gate with steps", lambda jobs: jobs + [_api_check("merge-gate", 5001) | {"steps": [{"name": "x"}]}]),
    ("merge-gate with labels", lambda jobs: jobs + [_api_check("merge-gate", 5001) | {"labels": ["ubuntu-24.04"]}]),
    ("merge-gate that is a real job of the run", lambda jobs: jobs + [_real("merge-gate", 5001, "skipped")]),
    ("merge-gate of another run", lambda jobs: jobs + [_api_check("merge-gate", 5001) | {"run_id": RUN + 1}]),
    ("missing job hidden behind API check runs", lambda jobs: jobs[1:] + [_api_check("merge-gate", 5001)]),
    ("short matrix", lambda jobs: [j for j in jobs if "Python 3.15" not in j["name"]] + [_api_check("coverage-floor", 5002)]),
    ("renamed matrix cell", lambda jobs: [j | {"name": "merge-gate"} if j["name"] == "Build" else j for j in jobs]),
])
def test_everything_else_still_refuses_the_inventory(why, mutate):
    assert not _inventory_ok(policy.without_api_check_runs(_pages(mutate(_candidate_jobs())), NAMES))


def test_filtered_reader_keeps_raw_integrity_checks_and_passes_other_paths():
    jobs = _candidate_jobs() + [_api_check("merge-gate", 1000)]  # duplicate ID of a real job
    with pytest.raises(release_candidate.CandidateError, match="duplicate"):
        policy.without_api_check_runs(_pages(jobs), NAMES)(f"actions/runs/{RUN}/attempts/1/jobs?per_page=100&page=1")
    with pytest.raises(release_candidate.CandidateError, match="pagination"):
        policy.without_api_check_runs(_pages(jobs), NAMES)(f"actions/runs/{RUN}/attempts/1/jobs?per_page=100&page=2")
    assert policy.without_api_check_runs(lambda path: {"path": path}, NAMES)("pulls/17") == {"path": "pulls/17"}


def test_verify_pr_reads_jobs_through_the_api_check_run_filter(monkeypatch):
    jobs = _pages(_candidate_jobs() + [_api_check("merge-gate", 5001)])
    monkeypatch.setattr(policy, "_api", lambda path: jobs(path) if "/jobs?" in path else
                        ({"head": {"sha": HEAD}} if path.startswith("pulls/") else {"commit": {"tree": {"sha": TREE}}}))
    monkeypatch.setattr(release_candidate, "discover", lambda get, head, policy: RUN)
    seen = {}
    monkeypatch.setattr(release_candidate, "verify", lambda get, download, expected, pins: seen.update(ok=_inventory_ok(get)))
    policy.verify_pr(17)
    assert seen["ok"]


def test_the_candidate_reader_compares_no_source_checksum(monkeypatch):
    """The reviewed head and its tree bind the executed sources: verify reads no source blob."""
    import io
    import json
    import zipfile

    proof = {key: HEAD for key in ("source_commit", "head", "base", "tree")} | {"sources": {"anything": "else"}}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(release_candidate.PROOF_FILE, json.dumps(proof))
    artifact = {"id": 1, "name": release_candidate.ARTIFACT, "expired": False, "workflow_run": {"id": 99, "head_sha": HEAD}}

    def get(path):
        assert not path.startswith("contents/"), path
        if path == "actions/runs/99":
            return {"status": "completed"}
        if path == "actions/runs/99/artifacts?per_page=100":
            return {"total_count": 1, "artifacts": [artifact]}
        return {}

    monkeypatch.setattr(release_candidate, "job_inventory", lambda *_: [])
    monkeypatch.setattr(release_candidate, "validate", lambda *_: {"source_boundary": "passed"})
    expected = release_candidate.ExpectedCandidate(99, 17, HEAD, TREE)
    assert release_candidate.verify(get, lambda _: buffer.getvalue(), expected, kit.policy(commit=HEAD)) == {"source_boundary": "passed"}


def test_a_waiver_bead_must_be_a_member_of_the_known_tag_never_a_prefix():
    """Review of #107: `KNOWN(wz` matched `KNOWN(wzd)`; the bead list of the tag is parsed and matched exactly."""
    prefix = lambda run, attempt: ("known", f"{JOB}=KNOWN(wzd) via 1 failing test(s)")  # noqa: E731
    with pytest.raises(release_candidate.CandidateError, match="every waived job"):
        policy.waived_view(_world(), HEAD, WAIVER | {"bead": "wz"}, prefix, aggregate="CI OK", runs=RUNS)
    several = lambda run, attempt: ("known", f"{JOB}=KNOWN(0bb, wz) via 1 failing test(s)")  # noqa: E731
    _, record = policy.waived_view(_world(), HEAD, WAIVER | {"bead": "wz"}, several, aggregate="CI OK", runs=RUNS)
    assert record["bead"] == "wz"
    assert policy.known_beads(f"{E2E}=KNOWN(a), {JOB}=KNOWN(b,c)", JOB) == {"b", "c"} and policy.known_beads("x", JOB) == set()


# --- the operator's recorded override of the waiver's attempt count (0.9.77) ------------------------------------------
def _third_attempt_world(current="success", job_attempt=2, job_conclusion="success"):
    """Attempt 2 reran the failed jobs (the waived one passed), attempt 3 reran what attempt 2 still failed."""
    world = _world(attempt=3, current=current)
    three = [_job("Build", 1, "success"), _job(JOB, job_attempt, job_conclusion), _job("CI OK", 3, "success")]
    pages = {"actions/runs/99/attempts/3/jobs?per_page=100&page=1": {"total_count": len(three), "jobs": three}}
    return lambda path: pages[path] if path in pages else world(path)


def test_the_waiver_override_reads_the_latest_attempt_as_the_rerun_and_records_it():
    with pytest.raises(release_candidate.CandidateError, match="exactly attempt 2"):
        policy.waived_view(_third_attempt_world(), HEAD, WAIVER, KNOWN, aggregate="CI OK", runs=RUNS)
    reader, record = policy.waived_view(_third_attempt_world(), HEAD, WAIVER, KNOWN, aggregate="CI OK", runs=RUNS, any_attempt=True)
    assert record["run_attempt"] == 3 and record["attempt1_failed"] == ["CI OK", JOB]
    jobs = {j["name"]: j for j in reader("actions/runs/99/attempts/1/jobs?per_page=100&page=1")["jobs"]}
    assert all(j["conclusion"] == "success" for j in jobs.values())


@pytest.mark.parametrize(("world", "match"), [
    (_third_attempt_world(current="failure"), "attempt 3 is not green"),
    (_third_attempt_world(job_conclusion="failure"), "did not pass on attempt 3"),
    (_third_attempt_world(job_attempt=1), "did not pass on attempt 3"),
    (_world(attempt=1), "must have been rerun"),
])
def test_the_waiver_override_skips_the_attempt_count_and_nothing_else(world, match):
    with pytest.raises(release_candidate.CandidateError, match=match):
        policy.waived_view(world, HEAD, WAIVER, KNOWN, aggregate="CI OK", runs=RUNS, any_attempt=True)
    with pytest.raises(release_candidate.CandidateError, match="not an in-date KNOWN failure"):
        policy.waived_view(_third_attempt_world(), HEAD, WAIVER, lambda run, attempt: ("unknown", ""), aggregate="CI OK", runs=RUNS, any_attempt=True)
