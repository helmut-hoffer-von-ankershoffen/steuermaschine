"""The preflight reads modeled authorities; any missing or contradictory identity refuses."""
import json

import pytest

from steuermaschine.engine import Refuse
from steuermaschine_heinzel.native import release_read
from steuermaschine_heinzel.native.release_lib import recovery_preflight as audit

VERSION, OBJ, COMMIT, RUN = "0.9.58", "a" * 40, "b" * 40, 77


@pytest.fixture
def evidence(monkeypatch):
    core = {"viewerPermission": "WRITE", "nameWithOwner": audit.hzlib.CORE, "release": None,
            "ref": {"target": {"__typename": "Tag", "name": "v" + VERSION, "oid": OBJ, "target": {"__typename": "Commit", "oid": COMMIT}}}}
    plugins = {"viewerPermission": "ADMIN", "nameWithOwner": audit.hzlib.PLUGINS, "release": None, "ref": None}
    owner = {"full_name": audit.hzlib.CORE}
    run = {"id": RUN, "run_attempt": 1, "path": audit.WORKFLOW, "head_branch": "main", "head_sha": COMMIT, "repository": owner,
           "head_repository": owner, "status": "completed", "conclusion": "failure", "event": "push"}
    state = {"core": core, "plugins": plugins, "runs": [run], "active": [], "acceptance": [], "pypi": False,
             "jobs": [{"name": "Tag the release", "conclusion": "success"}, {"name": "publish / Sign", "conclusion": "failure"}]}

    def graphql(*args):
        assert args[:2] == ("api", "graphql") and args[3].startswith("query=query") and "mutation" not in args[3]
        return 0, json.dumps({"data": {"core": core, "plugins": plugins}})

    def page(path, key):
        if key == "jobs":
            for run_id, jobs in state.get("jobs_by_run", {}).items():
                if f"/runs/{run_id}/" in path:
                    return jobs
            return state["jobs"]
        assert key == "workflow_runs"
        if "head_sha=" in path:
            return state["runs"]
        return state["active"] if "status=" in path else state["acceptance"]

    def api(path):
        if path.endswith("/branches/main"):
            return {"name": "main", "protected": True, "commit": {"sha": COMMIT}}
        assert "compare/" in path
        return {"status": "identical", "merge_base_commit": {"sha": COMMIT}}

    def pypi(version):
        if state["pypi"]:
            raise audit.runner.Stop("published")

    monkeypatch.setattr(audit.hzlib, "gh", graphql)
    monkeypatch.setattr(audit.rejection, "paginated", page)
    monkeypatch.setattr(audit.rejection, "api", api)
    monkeypatch.setattr(audit.runner, "verify_drop_unpublished_on_pypi", pypi)
    return state


def test_exact_unpublished_observation(evidence):
    proof = release_read.release_recovery_preflight(VERSION, OBJ, COMMIT, RUN)
    assert proof.model_dump() == {"version": VERSION, "tag_object": OBJ, "commit": COMMIT, "failed_run": RUN, "attempt": 1}


@pytest.mark.parametrize("fault", ["lightweight", "wrong_commit", "wrong_object", "draft", "denied", "app_tag", "app_release",
                                   "pypi", "accepted", "duplicate", "rerun", "wrong_event", "no_publish", "active", "malformed"])
def test_incomplete_or_consumed_identity_refuses(evidence, fault):
    core, plugins = evidence["core"], evidence["plugins"]
    target, run = core["ref"]["target"], evidence["runs"][0]
    if fault == "lightweight":
        target["__typename"] = "Commit"
    elif fault == "wrong_commit":
        target["target"]["oid"] = OBJ
    elif fault == "wrong_object":
        target["oid"] = COMMIT
    elif fault == "draft":
        core["release"] = {"id": "draft"}
    elif fault == "denied":
        core["viewerPermission"] = "READ"
    elif fault == "app_tag":
        plugins["ref"] = {"id": "published"}
    elif fault == "app_release":
        plugins["release"] = {"id": "published"}
    elif fault == "pypi":
        evidence["pypi"] = True
    elif fault == "accepted":
        evidence["acceptance"].append({"head_branch": "main", "display_title": f"Acceptance {VERSION} release-id"})
    elif fault == "duplicate":
        evidence["runs"].append(run.copy())
    elif fault == "rerun":
        run["run_attempt"] = 2
    elif fault == "wrong_event":
        run["event"] = "pull_request"
    elif fault == "no_publish":
        evidence["jobs"].pop()
    elif fault == "active":
        evidence["active"].append({"path": ".github/workflows/compose.yml", "head_branch": "main", "id": 78})
    else:
        del core["release"]
    with pytest.raises(Refuse):
        audit.verify(VERSION, OBJ, COMMIT, RUN)


def test_independent_version_pypi_does_not_block_recovery(evidence):
    evidence["active"].append({"path": ".github/workflows/pypi.yml", "head_branch": "v0.9.57", "id": 79})
    audit.verify(VERSION, OBJ, COMMIT, RUN)


def test_a_tag_that_moves_during_probes_refuses(evidence, monkeypatch):
    def move(_version):
        evidence["core"]["ref"]["target"]["oid"] = "f" * 40

    monkeypatch.setattr(audit.runner, "verify_drop_unpublished_on_pypi", move)
    with pytest.raises(Refuse, match="annotated Core tag"):
        audit.verify(VERSION, OBJ, COMMIT, RUN)


NOOP = {"name": "Tag the release", "conclusion": "success"}, {"name": "publish / Build", "conclusion": "skipped"}


def noop_run(evidence, run_id, **change):
    row = evidence["runs"][0] | {"id": run_id, "conclusion": "success", "event": "workflow_dispatch"} | change
    evidence["runs"].append(row)
    evidence.setdefault("jobs_by_run", {})[run_id] = list(NOOP)
    return row


def test_no_op_release_tag_runs_beside_the_producer_are_allowed(evidence):
    noop_run(evidence, 78, event="push")
    noop_run(evidence, 79)
    proof = release_read.release_recovery_preflight(VERSION, OBJ, COMMIT, RUN)
    assert proof.failed_run == RUN


@pytest.mark.parametrize("fault", ["active", "failed", "published"])
def test_another_release_tag_run_that_did_more_than_nothing_refuses(evidence, fault):
    row = noop_run(evidence, 79)
    if fault == "active":
        row["status"] = "in_progress"
    elif fault == "failed":
        row["conclusion"] = "failure"
    else:
        evidence["jobs_by_run"][79] = [{"name": "Tag the release", "conclusion": "success"}, {"name": "publish / Build", "conclusion": "success"}]
    with pytest.raises(Refuse):
        audit.verify(VERSION, OBJ, COMMIT, RUN)


def test_an_unreadable_or_incomplete_inventory_refuses(evidence, monkeypatch):
    monkeypatch.setattr(audit.hzlib, "gh", lambda *args: (1, ""))
    with pytest.raises(Refuse, match="inventory unavailable"):
        audit.verify(VERSION, OBJ, COMMIT, RUN)
    monkeypatch.setattr(audit.hzlib, "gh", lambda *args: (0, json.dumps({"data": {}, "errors": [{"message": "x"}]})))
    with pytest.raises(Refuse, match="incomplete release evidence"):
        audit.verify(VERSION, OBJ, COMMIT, RUN)


@pytest.mark.parametrize(("answer", "why"), [
    ({"name": "main", "protected": False, "commit": {"sha": COMMIT}}, "cannot verify protected Core main"),
    ("diverged", "outside protected main"),
])
def test_an_unprotected_main_or_a_commit_outside_it_refuses(evidence, monkeypatch, answer, why):
    def api(path):
        if path.endswith("/branches/main"):
            return answer if isinstance(answer, dict) else {"name": "main", "protected": True, "commit": {"sha": COMMIT}}
        return {"status": answer, "merge_base_commit": {"sha": COMMIT}}

    monkeypatch.setattr(audit.rejection, "api", api)
    with pytest.raises(Refuse, match=why):
        audit.verify(VERSION, OBJ, COMMIT, RUN)


def test_active_runs_of_other_versions_do_not_block_and_an_acceptance_of_this_one_does(evidence):
    other = {"id": 1, "status": "in_progress", "head_branch": "main"}
    evidence["active"] = [{**other, "path": ".github/workflows/acceptance.yml", "display_title": "Acceptance 0.9.57"},
                          {**other, "path": ".github/workflows/release-tail.yml", "display_title": "Release tail v0.9.57"},
                          {**other, "path": ".github/workflows/pypi.yml", "head_branch": "v0.9.57", "display_title": "PyPI"},
                          {**other, "path": ".github/workflows/acceptance.yml", "head_branch": "ci/mac-vm-only", "event": "pull_request",
                           "display_title": "Acceptance  "}]  # a pull request's own acceptance check (0.9.83)
    audit.verify(VERSION, OBJ, COMMIT, RUN)
    evidence["active"] = [{**other, "path": ".github/workflows/acceptance.yml", "head_branch": "main", "event": "workflow_dispatch",
                           "display_title": "Acceptance  "}]
    with pytest.raises(Refuse, match="prevents an unambiguous recovery observation"):
        audit.verify(VERSION, OBJ, COMMIT, RUN)
    evidence["active"] = []
    evidence["acceptance"] = [{"head_branch": "main", "display_title": f"Acceptance {VERSION}"}]
    with pytest.raises(Refuse, match="acceptance run already exists"):
        audit.verify(VERSION, OBJ, COMMIT, RUN)


# ----------------------------------------------------------------------------- the untagged merge (21 Dec 2026)
RC, MERGE21, RUN21 = "0.9.99rc19", "26317ba1130b4f6c7153057ef0b48c5b12e900c9", 50840431791


@pytest.fixture
def untagged(evidence, monkeypatch):
    evidence["core"]["ref"] = None
    run = evidence["runs"][0]
    run.update(id=RUN21, head_sha=MERGE21, conclusion="startup_failure")
    evidence["jobs"] = []  # a startup_failure run has no jobs
    monkeypatch.setattr(audit.rejection, "api", lambda path: {"name": "main", "protected": True, "commit": {"sha": MERGE21}}
                        if path.endswith("/branches/main") else {"status": "identical", "merge_base_commit": {"sha": MERGE21}})
    return evidence


@pytest.mark.parametrize("conclusion", ["startup_failure", "failure", "timed_out"])
def test_an_untagged_merge_whose_one_tag_run_ended_unsuccessfully_is_observed(untagged, conclusion):
    untagged["runs"][0]["conclusion"] = conclusion
    untagged["jobs"] = [{"name": "Tag the release", "conclusion": "failure"}, {"name": "publish / Build", "conclusion": "skipped"}]
    audit.verify_untagged(RC, MERGE21, RUN21)


@pytest.mark.parametrize("fault", ["tag", "two_runs", "other_run", "active_run", "success", "cancelled", "rerun", "dispatch",
                                   "tagged", "published", "pypi", "release", "active_producer", "rc0", "short"])
def test_an_untagged_observation_refuses_anything_else(untagged, fault):
    run = untagged["runs"][0]
    version, merge = RC, MERGE21
    if fault == "tag":
        untagged["core"]["ref"] = {"target": {"__typename": "Tag", "name": "v" + RC, "oid": OBJ, "target": {"__typename": "Commit", "oid": MERGE21}}}
    elif fault == "two_runs":
        untagged["runs"].append(run | {"id": 9})
    elif fault == "other_run":
        run["id"] = 9
    elif fault == "active_run":
        run.update(status="in_progress", conclusion=None)
    elif fault in ("success", "cancelled"):
        run["conclusion"] = fault
    elif fault == "rerun":
        run["run_attempt"] = 2
    elif fault == "dispatch":
        run["event"] = "workflow_dispatch"
    elif fault == "tagged":
        untagged["jobs"] = [{"name": "Tag the release", "conclusion": "success"}]
    elif fault == "published":
        untagged["jobs"] = [{"name": "publish / Build", "conclusion": "failure"}]
    elif fault == "pypi":
        untagged["pypi"] = True
    elif fault == "release":
        untagged["core"]["release"] = {"id": "draft"}
    elif fault == "active_producer":
        untagged["active"].append({"path": ".github/workflows/release-tag.yml", "head_branch": "main", "id": 78})
    elif fault == "rc0":
        version = "0.9.99rc0"
    else:
        merge = MERGE21[:12]
    with pytest.raises(Refuse):
        audit.verify_untagged(version, merge, RUN21)


def test_a_tag_that_appears_during_the_untagged_probes_refuses(untagged, monkeypatch):
    def appear(_version):
        untagged["core"]["ref"] = {"target": {"__typename": "Tag", "name": "v" + RC, "oid": OBJ, "target": {"__typename": "Commit", "oid": MERGE21}}}

    monkeypatch.setattr(audit.runner, "verify_drop_unpublished_on_pypi", appear)
    with pytest.raises(Refuse, match="no longer untagged"):
        audit.verify_untagged(RC, MERGE21, RUN21)


def test_the_tagged_observation_still_needs_a_tag_object(untagged):
    with pytest.raises(Refuse, match="expected an exact version"):
        audit.verify(RC, "", MERGE21, RUN21)
