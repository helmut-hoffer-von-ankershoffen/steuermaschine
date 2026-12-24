"""queue_lib.main_runs: the bounded GitHub readers and the inventory of main's CI runs at one commit, on fakes."""

from types import SimpleNamespace

import policy_kit as kit
import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.queue_lib import main_runs as mc
from steuermaschine_heinzel.native.queue_lib import release_candidate as rc

HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture(autouse=True)
def main_policy(monkeypatch):
    """Core's release policy at each main commit names the workflow whose runs are read; here the kit's."""
    monkeypatch.setattr(mc.core_policy, "at_commit_api", lambda api, sha: kit.policy(commit=sha))


def test_get_requires_evidence(monkeypatch):
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: {"ok": a[1]})
    assert mc.get("x") == {"ok": f"repos/{hzlib.CORE}/x"}
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: None)
    with pytest.raises(rc.CandidateError, match="unavailable"):
        mc.get("x")


def test_download_bounds_output(monkeypatch):
    def run(payload, rc_code=0):
        def fake(argv, stdout, **kw):
            stdout.write(payload)
            return SimpleNamespace(returncode=rc_code)
        return fake

    monkeypatch.setattr(mc.wire, "run", run(b"zipdata"))
    assert mc.download("a", 100) == b"zipdata"
    monkeypatch.setattr(mc.wire, "run", run(b"x" * 200))
    with pytest.raises(rc.CandidateError, match="oversized"):
        mc.download("a", 100)
    monkeypatch.setattr(mc.wire, "run", run(b"", 1))
    with pytest.raises(rc.CandidateError, match="unavailable"):
        mc.download("a", 100)


def ci_row(identifier, event="push", created="2026-11-13T10:00:00+00:00", status="completed", conclusion="success", **more):
    return {"id": identifier, "head_sha": HEAD, "head_branch": "main", "path": kit.WORKFLOW, "repository": {"full_name": rc.REPOSITORY}, "event": event,
            "workflow_id": 3, "run_attempt": 1, "status": status, "conclusion": conclusion, "created_at": created, "head_repository": {"full_name": rc.REPOSITORY}, **more}


def inventory(rows, total=None):
    return lambda path: {"workflow_runs": rows, "total_count": len(rows) if total is None else total}


def test_actual_main_ci_accepts_the_canonical_push_and_skips_pull_request_rows():
    rows = [ci_row(1, "pull_request", head_repository=None), ci_row(2, created="2026-11-13T10:00:00+00:00"), ci_row(3, "schedule", created="2026-11-13T09:00:00+00:00", status="queued", conclusion=None)]  # noqa: E501
    runs = mc.actual_main_ci(inventory(rows), HEAD, 2)
    assert set(runs) == {2, 3}


@pytest.mark.parametrize("rows,total,push,message", [
    ("notdict", None, 2, "invalid actual-main CI response"),
    ([], None, 2, "incomplete"),
    ([ci_row(2)], 2, 2, "incomplete"),
    (["x"], None, 2, "invalid actual-main CI run"),
    ([ci_row(2), ci_row(2)], None, 2, "mismatched"),
    ([ci_row(2, head_sha=BASE)], None, 2, "mismatched"),
    ([ci_row(2, path="other")], None, 2, "mismatched"),
    ([ci_row(2, repository=None)], None, 2, "mismatched"),
    ([ci_row(2, event="release")], None, 2, "invalid actual-main CI run metadata"),
    ([ci_row(2, head_repository={"full_name": "x/y"})], None, 2, "invalid actual-main CI run metadata"),
    ([ci_row(2, workflow_id=0)], None, 2, "invalid actual-main CI run metadata"),
    ([ci_row(2, status="weird")], None, 2, "invalid actual-main CI run metadata"),
    ([ci_row(2, status="queued", conclusion="success")], None, 2, "invalid actual-main CI run metadata"),
    ([ci_row(2, created=5)], None, 2, "invalid actual-main CI run metadata"),
    ([ci_row(2, created="2026-11-13T10:00:00")], None, 2, "no timezone"),
    ([ci_row(2)], None, 9, "canonical push absent"),
    ([ci_row(2, conclusion="failure")], None, 2, "disagrees"),
    ([ci_row(2), ci_row(3, "schedule", workflow_id=4)], None, 2, "disagrees"),
    ([ci_row(2), ci_row(3, "schedule", created="2026-11-13T11:00:00+00:00", status="in_progress", conclusion=None)], None, 2, "at or after the canonical push is in_progress"),
    ([ci_row(2), ci_row(3, "schedule", created="2026-11-13T11:00:00+00:00", conclusion="failure")], None, 2, "is failure"),
])
def test_actual_main_ci_refusals(rows, total, push, message):
    api = (lambda path: rows) if rows == "notdict" else inventory(rows, total)
    with pytest.raises(rc.CandidateError, match=message):
        mc.actual_main_ci(api, HEAD, push)


def test_actual_main_ci_allows_a_later_green_run():
    rows = [ci_row(2), ci_row(3, "workflow_dispatch", created="2026-11-13T11:00:00+00:00")]
    assert set(mc.actual_main_ci(inventory(rows), HEAD, 2)) == {2, 3}
