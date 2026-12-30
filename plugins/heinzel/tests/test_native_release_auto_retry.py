"""Failures of the forge or a runner are retried by sm itself (learnings from the 0.9.62 release)."""

import json
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.release_lib import runner


def answers(monkeypatch, *replies):
    calls, queue = [], list(replies)
    pauses = []
    monkeypatch.setattr(hzlib, "sleep", pauses.append)

    def process(*args, timeout=None):
        calls.append(args)
        code, out, err = queue.pop(0) if len(queue) > 1 else queue[0]
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    monkeypatch.setattr(hzlib, "_gh_process", process)
    return calls, pauses


def test_a_read_answered_with_a_server_error_is_tried_again(monkeypatch):
    calls, pauses = answers(monkeypatch, (1, "", "gh: Server Error (HTTP 502)"), (0, "{}", ""))
    assert hzlib.gh("api", "repos/o/r") == (0, "{}")
    assert len(calls) == 2 and pauses == [hzlib.GH_RETRY_PAUSES[0]]


def test_retries_are_bounded(monkeypatch):
    calls, _ = answers(monkeypatch, (1, "", "gh: Server Error (HTTP 502)"))
    assert hzlib.gh("run", "view", "1")[0] == 1
    assert len(calls) == len(hzlib.GH_RETRY_PAUSES) + 1


@pytest.mark.parametrize(("args", "error"), [
    (("api", "--method", "POST", "repos/o/r/x"), "gh: Server Error (HTTP 502)"),
    (("pr", "merge", "1"), "gh: Server Error (HTTP 502)"),
    (("api", "repos/o/r"), "gh: Not Found (HTTP 404)"),
])
def test_writes_and_other_errors_are_not_repeated(monkeypatch, args, error):
    calls, _ = answers(monkeypatch, (1, "", error))
    assert hzlib.gh(*args)[0] == 1
    assert len(calls) == 1


def candidate(monkeypatch, *, attempt=1, jobs=("End-to-end web-2 (macos-latest)",), runs=1, conclusion="failure"):
    run = {"id": 7, "run_attempt": attempt, "status": "completed", "conclusion": conclusion}
    posted = []

    def ghj(*args, default=None):
        path = args[1] if args[0] == "api" else ""
        if args[:2] == ("pr", "view"):
            return {"headRefOid": "a" * 40}
        if "/workflows/" in path:
            return {"workflow_runs": [run] * runs}
        if path.endswith("/jobs?per_page=30&page=1"):
            return {"total_count": len(jobs), "jobs": [{"name": name, "conclusion": "failure"} for name in jobs]}
        return {**run, "status": "queued", "run_attempt": attempt + 1} if posted else run

    monkeypatch.setattr(hzlib, "ghj", ghj)
    monkeypatch.setattr(hzlib, "gh", lambda *args: posted.append(args) or (0, ""))
    monkeypatch.setattr(runner.core_facts, "ci_file", lambda: "workflow.yml")
    monkeypatch.setattr(runner.core_facts, "aggregate", lambda: "Aggregate")
    return posted


@pytest.fixture
def receipts(tmp_path, monkeypatch):
    """The release receipt, its sidecars and the audit log in a directory of this test."""
    monkeypatch.setattr(runner, "global_receipt", lambda: tmp_path / "release.json")
    monkeypatch.setattr(runner.overrides, "log_path", lambda: tmp_path / "overrides.jsonl")
    monkeypatch.setattr(runner, "OVERRIDE", None)
    runner._APPLIED.clear()
    return tmp_path


RERUN = [("api", "--method", "POST", f"repos/{runner.CORE}/actions/runs/7/rerun-failed-jobs")]


def test_a_failed_first_attempt_is_rerun_once_and_a_resume_never_reruns_again(monkeypatch, receipts, capsys):
    """0.9.77: two resumes each reran the failed jobs, so run 48109946724 reached attempt 3."""
    posted = candidate(monkeypatch)
    assert runner.rerun_failed_candidate("v1.2.3", 5) and posted == RERUN
    assert json.loads((receipts / "release-rerun.json").read_text()) | {"at": ""} == {"head": "a" * 40, "run": 7, "attempt": 1, "at": ""}
    posted.clear()  # the resume: GitHub still shows attempt 1 as failed (the rerun was refused, or the read is stale)
    assert not runner.rerun_failed_candidate("v1.2.3", 5) and posted == []
    assert "a rerun already happened" in capsys.readouterr().out


def test_a_candidate_that_was_rerun_by_anyone_is_not_rerun_by_sm(monkeypatch, receipts, capsys):
    posted = candidate(monkeypatch, attempt=2)
    assert not runner.rerun_failed_candidate("v1.2.3", 5) and posted == []
    assert "--override first-attempt --reason TEXT" in capsys.readouterr().out


def test_the_operator_override_allows_one_recorded_rerun_more(monkeypatch, receipts, capsys):
    posted = candidate(monkeypatch, attempt=2)
    (receipts / "release.json").write_text(json.dumps({"version": "1.2.3"}))
    monkeypatch.setattr(runner, "OVERRIDE", {"gate": "first-attempt", "reason": "macOS runners were starved, no test failed"})
    assert runner.rerun_failed_candidate("v1.2.3", 5) and posted == RERUN
    line = json.loads((receipts / "overrides.jsonl").read_text())
    assert line["gate"] == "first-attempt" and line["reason"] == "macOS runners were starved, no test failed" and line["command"] == "sm release resume"
    assert line["identities"] == {"version": "1.2.3", "pr": 5, "head": "a" * 40, "run": 7, "attempt": 2} and line["at"].endswith("Z")
    assert json.loads((receipts / "release.json").read_text())["overrides"] == [line], "the receipt holds the same record"
    assert "OVERRIDE first-attempt by the operator" in capsys.readouterr().out


def test_another_gates_override_never_reruns(monkeypatch, receipts):
    posted = candidate(monkeypatch, attempt=2)
    monkeypatch.setattr(runner, "OVERRIDE", {"gate": "settle-timeout", "reason": "the macOS queue is slow today"})
    assert not runner.rerun_failed_candidate("v1.2.3", 5) and posted == [] and not (receipts / "overrides.jsonl").exists()


def test_an_override_whose_audit_log_cannot_be_written_holds_the_gate(monkeypatch, receipts):
    posted = candidate(monkeypatch, attempt=2)
    monkeypatch.setattr(runner, "OVERRIDE", {"gate": "first-attempt", "reason": "macOS runners were starved, no test failed"})
    monkeypatch.setattr(runner.overrides, "log_path", lambda: receipts / "missing" / "deeper" / ".." / ".." / "release.json" / "x")
    (receipts / "release.json").write_text(json.dumps({"version": "1.2.3"}))
    with pytest.raises(runner.Stop, match="audit log cannot be written"):
        runner.rerun_failed_candidate("v1.2.3", 5)
    assert posted == []


def merging(monkeypatch, details):
    """merge_release_pr with a train that answers `details` in turn; returns the calls of the rerun."""
    reruns = []
    monkeypatch.setattr(runner, "release_pr", lambda tag: {"number": 5, "state": "OPEN"})
    monkeypatch.setattr(runner, "disarm_core_auto_merge", lambda: None)
    monkeypatch.setattr(runner, "pending_waiver", lambda version: None)
    monkeypatch.setattr(runner, "rerun_failed_candidate", lambda tag, number: reruns.append(number) or False)
    answers = iter(details)
    monkeypatch.setattr(hzlib, "load", lambda name: SimpleNamespace(train=lambda *a, **k: next(answers)))
    return reruns


SETTLE = "checks did not settle within 60 min; requeue once they complete"


def test_checks_still_running_stop_without_a_rerun_and_the_same_command_waits_on(monkeypatch, receipts):
    reruns = merging(monkeypatch, [(False, SETTLE)])
    with pytest.raises(runner.Stop, match="Nothing was changed and nothing is rerun: the same command waits on"):
        runner.merge_release_pr("v1.2.3")
    assert reruns == [], "a wait that ran out is no failed candidate"


def test_the_settle_override_waits_on_in_the_same_call_and_is_recorded_once(monkeypatch, receipts):
    reruns = merging(monkeypatch, [(False, SETTLE), (False, SETTLE), (True, "abc12345")])
    (receipts / "release.json").write_text(json.dumps({"version": "1.2.3"}))
    monkeypatch.setattr(runner, "OVERRIDE", {"gate": "settle-timeout", "reason": "the macOS queue is slow today"})
    runner.merge_release_pr("v1.2.3")
    lines = (receipts / "overrides.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["identities"] == {"version": "1.2.3", "pr": 5} and reruns == []
    monkeypatch.setattr(runner, "OVERRIDE_SETTLE", -1)  # the six hours are bounded too
    merging(monkeypatch, [(False, SETTLE)])
    with pytest.raises(runner.Stop, match="still running"):
        runner.merge_release_pr("v1.2.3")


@pytest.mark.parametrize(("argv", "refused"), [
    (["1.2.3", "--override", "first-attempt"], "needs --reason"),
    (["1.2.3", "--override", "first-attempt", "--reason", "short"], "needs --reason"),
    (["1.2.3", "--override", "merge-freeze", "--reason", "a long enough reason"], "takes one of: first-attempt, waiver-attempt, settle-timeout"),
    (["1.2.3", "--override", "acceptance", "--reason", "a long enough reason"], "publication integrity"),
    (["1.2.3", "--override", "signing", "--reason", "a long enough reason"], "is never skipped"),
    (["patch", "--override", "first-attempt", "--reason", "a long enough reason"], "exact core version"),
    (["1.2.3", "--override", "first-attempt", "--reason", "a long enough reason", "--pause"], "no other release action"),
    (["1.2.3", "--override", "first-attempt", "--reason", "a long enough reason", "--withdraw"], "no other release action"),
])
def test_an_override_names_one_skippable_gate_a_reason_and_an_exact_resume(argv, refused, capsys):
    with pytest.raises(SystemExit):
        runner.main(argv)
    assert refused in capsys.readouterr().err


def test_the_override_table_holds_no_gate_of_publication_integrity():
    assert set(runner.overrides.GATES) == {"first-attempt", "waiver-attempt", "settle-timeout", "merge-freeze", "main-red"}
    assert runner.overrides.gates_of(runner.overrides.QUEUE) == ["merge-freeze", "main-red"]
    for word in ("tag", "sign", "pypi", "hash", "accept", "tree"):
        assert not any(word in gate for gate in runner.overrides.GATES)


def test_the_override_of_a_call_is_cleared_when_the_call_ends(monkeypatch, receipts):
    seen = []
    monkeypatch.setattr(runner, "acquire_global_lock", lambda: None)
    monkeypatch.setattr(runner, "state", lambda: {})
    monkeypatch.setattr(runner, "rejection_guard", lambda version: None)
    monkeypatch.setattr(runner, "release_core", lambda *a, **k: seen.append(dict(runner.OVERRIDE)) or 0)
    assert runner.main(["1.2.3", "--override", "settle-timeout", "--reason", "the macOS queue is slow today"]) == 0
    assert seen == [{"gate": "settle-timeout", "reason": "the macOS queue is slow today"}] and runner.OVERRIDE is None


@pytest.mark.parametrize("change", [
    {"attempt": 3}, {"runs": 2}, {"conclusion": "success"}, {"jobs": ("Aggregate", "Browser journey (Xvfb)")},
])
def test_no_rerun_without_an_attempt_or_a_blocking_failure(monkeypatch, receipts, change):
    posted = candidate(monkeypatch, **change)
    assert not runner.rerun_failed_candidate("v1.2.3", 5)
    assert posted == []


@pytest.mark.parametrize(("until", "stops"), [("2020, 1, 1, 0, 0", True), ("2999, 1, 1, 0, 0", False)])
def test_an_expired_price_window_stops_before_the_freeze(monkeypatch, until, stops):
    source = f"CHECKED = 1\nFRESH_UNTIL = datetime({until}, tzinfo=UTC)\n"
    monkeypatch.setattr(hzlib, "gh", lambda *args: (0, source))
    if stops:
        with pytest.raises(runner.Stop, match="price review window"):
            runner.require_fresh_prices()
    else:
        runner.require_fresh_prices()


def test_an_unreadable_price_table_is_left_to_the_release_script(monkeypatch):
    monkeypatch.setattr(hzlib, "gh", lambda *args: (1, json.dumps({"message": "Not Found"})))
    runner.require_fresh_prices()


def test_candidate_capacity_without_its_identities_prints_each_one_and_the_whole_command(monkeypatch, receipts, capsys):
    """It answered "requires exact version/run/receipt/hold identities" and named none of them."""
    import hashlib

    raw = json.dumps({"version": "1.2.3", "freeze_token": "a" * 32})
    (receipts / "release.json").write_text(raw)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    candidate(monkeypatch, attempt=1)
    monkeypatch.setattr(runner, "release_pr", lambda tag: {"number": 5, "state": "OPEN"})
    with pytest.raises(SystemExit):
        runner.main(["1.2.3", "--candidate-capacity", "prepare"])
    err = capsys.readouterr().err
    assert f"--candidate-run 7   (release PR #5 at {'a' * 12}, attempt 1, completed/failure)" in err
    assert f"--expected-receipt-sha256 {digest}" in err and f"--expected-freeze-token {'a' * 32}" in err
    assert f"then: sm release resume 1.2.3 --candidate-capacity prepare --candidate-run 7 --expected-receipt-sha256 {digest} --expected-freeze-token {'a' * 32}" in err
    with pytest.raises(SystemExit):
        runner.main(["1.2.3", "--candidate-capacity", "request", "--candidate-run", "9"])
    err = capsys.readouterr().err
    assert "--candidate-run 9\n" in err and "--expected-audit-sha256 SHA   (the digest `--candidate-capacity prepare` printed" in err


def test_candidate_capacity_guidance_says_when_the_release_owns_no_hold_or_is_another(monkeypatch, receipts, capsys):
    (receipts / "release.json").write_text(json.dumps({"version": "1.2.3"}))
    monkeypatch.setattr(runner, "release_pr", lambda tag: None)
    with pytest.raises(SystemExit):
        runner.main(["1.2.3", "--candidate-capacity", "prepare"])
    err = capsys.readouterr().err
    assert "this release owns no hold" in err and "--candidate-run RUN   (not found" in err
    with pytest.raises(SystemExit):
        runner.main(["1.2.4", "--candidate-capacity", "prepare"])
    assert "the receipt is for 1.2.3" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        runner.main(["patch", "--candidate-capacity", "prepare"])
    assert "takes an exact version X.Y.Z and only:" in capsys.readouterr().err


def test_the_merge_guard_records_the_waiver_override_before_the_merge(monkeypatch, receipts):
    waiver = {"job": "Job", "bead": "0bb", "owner_quote": "Release it, the flake is known."}
    seen = []

    def verify(number, given=None, **kw):
        seen.append(kw)
        record = {"job": "Job", "bead": "0bb", "run_id": 7, "run_attempt": 3 if kw.get("any_attempt") else 2}
        return {"run_id": 7, "head": "a" * 40, "owner_waiver": record}

    monkeypatch.setattr(runner, "release_pr", lambda tag: {"number": 5, "state": "OPEN"})
    monkeypatch.setattr(runner, "disarm_core_auto_merge", lambda: None)
    monkeypatch.setattr(runner, "pending_waiver", lambda version: waiver)
    monkeypatch.setattr(runner, "main_moved_refusal", lambda number, tag: None)
    monkeypatch.setattr(runner, "base_lanes_waiting", lambda number: None)  # test_native_release_base_lanes.py
    monkeypatch.setattr(runner.release_candidate_policy, "verify_pr", verify)
    monkeypatch.setattr(hzlib, "load", lambda name: SimpleNamespace(train=lambda *a, pre_merge_guard, **k: (pre_merge_guard(), "abc12345")))
    (receipts / "release.json").write_text(json.dumps({"version": "1.2.3"}))
    runner.merge_release_pr("v1.2.3")
    assert seen == [{}] and not (receipts / "overrides.jsonl").exists(), "a plain resume keeps the attempt-2 rule and records nothing"
    monkeypatch.setattr(runner, "OVERRIDE", {"gate": "waiver-attempt", "reason": "attempt 2 was starved of macOS runners"})
    runner.merge_release_pr("v1.2.3")
    line = json.loads((receipts / "overrides.jsonl").read_text())
    assert seen[-1] == {"any_attempt": True} and line["gate"] == "waiver-attempt"
    assert line["identities"] == {"version": "1.2.3", "pr": 5, "head": "a" * 40, "run": 7, "attempt": 3}
    receipt = json.loads((receipts / "release.json").read_text())
    assert receipt["overrides"] == [line] and receipt["candidate_ci"]["owner_waiver"]["run_attempt"] == 3
