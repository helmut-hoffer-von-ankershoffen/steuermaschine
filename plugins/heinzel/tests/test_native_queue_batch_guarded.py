"""Merge throughput (throughput review of 2026-12-21, change 2): guard-authorized PRs batch, and their authorization
carries over clean merges of main.

`sm queue batch` said "alone: #1417: queued with guard_authorization": every protected-path PR merged one at a time,
each after its own branch update and CI run. Now (a) a PR whose operator authorization covers its head joins a batch,
and the batch merges only while each protected file of the combined diff is byte-identical to an authorized one;
(b) the authorization moves to a new head that only merged main cleanly with the same own (and protected) diff, in the
audit log; (c) with a ruleset that does not require an up-to-date branch, a diverged member waits for the batch instead
of a branch update of its own."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_native_queue_batch import BATCH_HEAD, CORE, HEADS, MAIN, Queue, entry, gh, red, writes  # noqa: F401 - fixtures
from test_native_queue_rebind import Repo

from steuermaschine_heinzel.native.queue_lib import auto_arm, batch_queue, hzlib, main_plan, overrides, own_diff, rebind

WORKFLOW = ".github/workflows/ci.yml"
BLOB = "b" * 40
CLEAN = "digest"  # Queue.findings_digest: the digest of no findings


def auth(pr: str = "902", **fields: Any) -> dict[str, Any]:
    return {"head": HEADS[pr], "base": MAIN, "digest": CLEAN, "reason": "operator read the workflow change", "findings": [],
            "own_diff": "d" * 64, **fields}


def guarded(pr: str = "902", **fields: Any) -> dict[str, Any]:
    return entry(pr, guard_authorization=auth(pr), **fields)


@pytest.fixture
def protected(gh, monkeypatch):  # noqa: F811
    monkeypatch.setattr(hzlib, "requires_independent_review", lambda repo: False)
    monkeypatch.setattr(main_plan, "protected_blobs", lambda pr, head, base: {WORKFLOW: BLOB} if pr == "902" else {})
    return gh


def audit() -> list[dict[str, Any]]:
    path = overrides.auto_log_path()
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# ----------------------------------------------------------------------------- (a) a guard PR joins a batch
def test_a_guard_authorized_pr_joins_a_batch_with_its_protected_files_covered(protected):
    q = Queue([entry("901"), guarded()])
    assert batch_queue.plain(q.row("902"), clean=CLEAN, guard_ok=True) == ""
    assert batch_queue.plain(q.row("902"), clean=CLEAN) == "queued with guard_authorization"  # RC preparation keeps it alone
    assert batch_queue.form_batch(q, 0) == "950"
    batch = q.row("950")
    assert [m["pr"] for m in batch["batch_members"]] == ["901", "902"] and batch["batch_authorized"] == {WORKFLOW: BLOB}
    assert q.row("902")["in_batch"] == "950"
    [line] = audit()
    assert line["action"] == "batch-guard-authorization" and line["members"] == [{"pr": "902", "head": HEADS["902"], "paths": [WORKFLOW]}]


def test_a_plain_batch_has_no_authorized_files_and_writes_no_audit(gh):  # noqa: F811
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "950" and "batch_authorized" not in q.row("950") and audit() == []


@pytest.mark.parametrize(("fields", "review", "why"), [
    ({"head": "9" * 40}, False, "queued with guard_authorization"),  # the authorization covers another head
    ({"own_diff": ""}, False, "queued with guard_authorization"),  # bound to its head only (no own-diff digest)
    ({"digest": "findings"}, False, "queued with guard_authorization"),  # given over diff guard findings: alone
    ({}, True, "queued with guard_authorization"),  # an independent review is required: only a verdict counts
])
def test_an_authorization_that_does_not_cover_the_head_goes_alone(protected, monkeypatch, fields, review, why):
    monkeypatch.setattr(hzlib, "requires_independent_review", lambda repo: review)
    q = Queue([entry("901"), entry("902", guard_authorization=auth(**fields)), entry("903")])
    assert batch_queue.plain(q.row("902"), clean=CLEAN, guard_ok=True) == why
    assert batch_queue.form_batch(q, 0) == "950" and [m["pr"] for m in q.row("950")["batch_members"]] == ["901", "903"]
    assert "batch_authorized" not in q.row("950") and audit() == []


# ----------------------------------------------------------------------------- findings the operator read
GONE = ("tests/unit/a_test.py", 12, "deleted", "test removed: def test_old():")
SKIP = ("tests/unit/b_test.py", 3, "skip", "@pytest.mark.skipif(not DARWIN)")
FILES = {"902": {GONE[0]: "a" * 40}, "903": {SKIP[0]: "b" * 40, "src/x.py": "c" * 40}}


def read(pr: str, *found: Any, **fields: Any) -> dict[str, Any]:
    """A PR queued with --authorize-guard past FOUND, as `sm queue add` writes it."""
    digest = Queue([]).findings_digest(list(found))
    return entry(pr, guard_digest=digest, guard_authorization=auth(pr, digest=digest, findings=sorted({f[2] for f in found})), **fields)


@pytest.fixture
def flagged(protected, monkeypatch):
    """#902 and #903 with read findings, #901 clean; the combined diff #950 has both findings in the very same files."""
    blobs = {**FILES, "950": {**FILES["902"], **FILES["903"]}}
    monkeypatch.setattr(main_plan, "protected_blobs", lambda pr, head, base: {})
    monkeypatch.setattr(main_plan, "changed_blobs", lambda pr, head, base: dict(blobs[pr]))
    monkeypatch.setattr(main_plan, "gap", lambda *a, **k: "")
    q = Queue([entry("901"), read("902", GONE), read("903", SKIP)])
    q.found = {"902": [GONE], "903": [SKIP], "950": [GONE, SKIP]}
    q.blobs = blobs
    return q


def test_prs_with_findings_the_operator_read_share_one_run(flagged):
    """22 Dec 2026: 11 of 12 packages carried read findings; each would have gone alone, whatever else was ready."""
    q = flagged
    assert batch_queue.form_batch(q, 0) == "950"
    batch = q.row("950")
    assert [m["pr"] for m in batch["batch_members"]] == ["901", "902", "903"] and batch["batch_findings"] == ["deleted", "skip"]
    [line] = audit()
    assert [m.get("findings") for m in line["members"]] == [["tests/unit/a_test.py:12 deleted"], ["tests/unit/b_test.py:3 skip"]]
    batch_queue.settle_batch(q)
    assert not batch.get("batch_done") and auto_arm.merge_rule(q, batch, BATCH_HEAD) == ("", False)
    q.found["950"] = [GONE, SKIP, ("src/x.py", 1, "coe", "continue-on-error: true")]
    assert "not the ones that were read" in auto_arm.merge_rule(q, batch, BATCH_HEAD)[0]
    q.found["950"] = None
    assert "cannot be read" in auto_arm.merge_rule(q, batch, BATCH_HEAD)[0]
    assert batch_queue.plain(q.row("902"), clean=CLEAN) == "queued with guard_authorization"  # RC preparation keeps it alone


def closed_with(q, *alone):
    assert batch_queue.form_batch(q, 0) == "" and "950" not in [r["key"] for r in q.items] and audit() == []
    assert [q.row(n).get("batch_solo") for n in ("901", "902", "903")] == [HEADS[n] if n in alone else None for n in ("901", "902", "903")]


def test_a_finding_that_only_the_combined_diff_has_was_read_by_nobody(flagged):
    flagged.found["950"] = [GONE, SKIP, ("src/x.py", 9, "timeout", "TIMEOUT: 10 -> 60")]
    closed_with(flagged, "902", "903")


def test_a_flagged_file_that_another_change_touched_too_is_read_again_alone(flagged):
    flagged.blobs["950"][GONE[0]] = "e" * 40  # main or another member changed the file: the line stands among other lines now
    closed_with(flagged, "902")
    flagged.blobs["950"][GONE[0]] = FILES["902"][GONE[0]]
    flagged.found["950"] = [("tests/unit/a_test.py", 13, *GONE[2:]), SKIP]
    flagged.update("902", batch_solo=None)
    closed_with(flagged, "902")


def test_an_unreadable_combined_diff_or_a_changed_finding_joins_nothing(flagged, monkeypatch):
    del flagged.blobs["950"]
    closed_with(flagged, "902", "903")
    q = Queue([entry("901"), read("902", GONE), entry("904")])
    q.found = {"902": None}  # GitHub does not answer: this tick only
    assert batch_queue.form_batch(q, 0) == "950" and [m["pr"] for m in q.row("950")["batch_members"]] == ["901", "904"]
    assert "batch_solo" not in q.row("902") and "joins the next batch" in batch_queue.held_by_batch(q, q.row("902"), q.items)


@pytest.mark.parametrize(("found", "why"), [
    ([(GONE[0], 40, "skip", "@pytest.mark.skip")], "are not the ones that were authorized"),  # another finding, in a file the operator did read
    ([], "are not the ones that were authorized"),  # a guard rule that is gone since
    ([GONE], "name tests/unit/a_test.py, which is not among its changed files")])
def test_a_pr_whose_findings_are_not_the_authorized_ones_goes_alone_and_waits_behind_no_batch(flagged, found, why):
    """Review of e791fef, S1: it was held behind every batch as "its evidence is unreadable", and nobody was asked to read it."""
    q = Queue([entry("901"), read("902", GONE), entry("904")])
    q.found = {"902": found}
    if "name" in why:
        flagged.blobs["902"] = {"src/other.py": "a" * 40}
    assert why in dict(batch_queue.plan(q, q.items).alone)["902"]
    assert batch_queue.form_batch(q, 0) == "950" and [m["pr"] for m in q.row("950")["batch_members"]] == ["901", "904"]
    assert q.row("902")["batch_solo"] == HEADS["902"] and batch_queue.held_by_batch(q, q.row("902"), q.items) == ""


def test_findings_without_an_authorization_for_them_go_alone(protected):
    row = {**read("902", GONE), "guard_authorization": None}
    assert batch_queue.plain(row, clean=CLEAN, guard_ok=True) == "queued past diff guard findings"
    assert batch_queue.plain({**read("902", GONE), "guard_digest": CLEAN}, clean=CLEAN, guard_ok=True) == "queued with guard_authorization"


def test_a_member_queued_again_over_other_findings_releases_the_batch(flagged):
    batch_queue.form_batch(flagged, 0)
    flagged.update("902", **{k: read("902", GONE, SKIP)[k] for k in ("guard_digest", "guard_authorization")})
    batch_queue.settle_batch(flagged)
    assert flagged.row("950")["batch_done"] and "without the guard authorization" in flagged.row("950")["detail"]


def test_the_changed_files_are_read_whole_or_not_at_all(monkeypatch):
    counts = iter([2, 2, 2, 3])
    monkeypatch.setattr(main_plan, "_snapshot", lambda pr, head, main: next(counts))
    monkeypatch.setattr(main_plan, "_changed", lambda pr, count: {"a": "1" * 40, "b": "removed"})
    assert main_plan.changed_blobs("902", HEADS["902"], MAIN) == {"a": "1" * 40, "b": "removed"}
    with pytest.raises(ValueError, match="changed during collection"):
        main_plan.changed_blobs("902", HEADS["902"], MAIN)


def test_two_members_changing_one_protected_file_differently_are_not_covered():
    members = [{"protected": {WORKFLOW: BLOB, "Makefile": "m" * 40}}, {"protected": {WORKFLOW: "c" * 40}}, {}]
    assert batch_queue.covered_blobs(members) == {"Makefile": "m" * 40}
    assert main_plan.covered({WORKFLOW: BLOB}, {WORKFLOW: BLOB, "Makefile": "x"})
    assert not main_plan.covered({WORKFLOW: "c" * 40}, {WORKFLOW: BLOB})  # the combined file is not the authorized one
    assert not main_plan.covered({"uv.lock": "u" * 40}, {WORKFLOW: BLOB})  # a protected file nobody authorized
    assert not main_plan.covered({}, {WORKFLOW: BLOB}) and not main_plan.covered({WORKFLOW: BLOB}, None)


def test_the_batch_merge_rule_reads_the_members_authorized_files(protected, monkeypatch):
    q = Queue([entry("901"), guarded()])
    batch_queue.form_batch(q, 0)
    asked = []
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", **kw: asked.append((pr, head, kw)) or "")
    assert auto_arm.merge_rule(q, q.row("950"), BATCH_HEAD) == ("", False)
    assert asked == [("950", BATCH_HEAD, {"authorized_blobs": {WORKFLOW: BLOB}})]


@pytest.mark.parametrize(("blobs", "authorized"), [({WORKFLOW: BLOB}, True), ({WORKFLOW: "c" * 40}, False), ({}, True)])
def test_gap_lets_a_covered_batch_through_and_asks_a_verdict_otherwise(real_main_plan, monkeypatch, blobs, authorized):
    monkeypatch.setattr(hzlib, "requires_independent_review", lambda repo: False)
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: {"headRefOid": BATCH_HEAD, "statusCheckRollup": [{"name": "CI OK", "conclusion": "SUCCESS"}]}
                        if a[:2] == ("pr", "view") else {"status": "ahead"})
    monkeypatch.setattr(main_plan, "main_tip", lambda: MAIN)
    monkeypatch.setattr(main_plan, "required_checks", lambda: {"CI OK"})
    monkeypatch.setattr(main_plan, "_protected", lambda pr, head, main, bases=(): (blobs, blobs, set()))
    monkeypatch.setattr(main_plan, "_verdict", lambda head, found, scope, pr="": "no verdict is recorded")
    reason = main_plan.gap("950", BATCH_HEAD, authorized_blobs={WORKFLOW: BLOB})
    assert (reason == "") is authorized and (authorized or "no verdict is recorded" in reason)


def test_a_red_batch_with_a_guard_member_sends_its_members_alone_as_before(protected):
    q = Queue([entry("901"), guarded()])
    batch_queue.form_batch(q, 0)
    red(q)
    batch_queue.settle_batch(q)
    assert all(q.row(n)["batch_solo"] == HEADS[n] and q.row(n)["in_batch"] is None for n in ("901", "902"))
    assert q.row("902")["guard_authorization"] == auth()  # the single path takes it with its authorization intact
    assert batch_queue.plain(q.row("902"), clean=CLEAN, guard_ok=True) == "goes alone after a batch"


# ----------------------------------------------------------------------------- (c) a diverged member waits for the batch
def rules(strict: Any) -> list[dict[str, Any]]:
    return [{"type": "pull_request"}, {"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": "CI OK"}], "strict_required_status_checks_policy": strict}}]


@pytest.mark.parametrize(("ruleset", "waits"), [(rules(False), True), (rules(True), False), (rules(None), False), (None, False)])
def test_a_diverged_member_joins_the_next_batch_only_without_a_strict_ruleset(protected, ruleset, waits):
    protected.on(f"repos/{CORE}/rules/branches/main", ruleset if ruleset is not None else 404)
    q = Queue([entry("901"), guarded()])
    detail = batch_queue.joins_batch(q, q.row("902"), q.items, 1000.0)
    assert bool(detail) is waits
    if waits:
        assert "joins the next batch" in detail and q.row("902")["batch_join"] == {"head": HEADS["902"], "at": 1000}


def test_the_wait_for_a_batch_is_bounded_then_the_queue_updates_it(protected):
    protected.on(f"repos/{CORE}/rules/branches/main", rules(False))
    q = Queue([entry("901"), guarded()])
    assert batch_queue.joins_batch(q, q.row("902"), q.items, 1000.0)
    assert batch_queue.joins_batch(q, q.row("902"), q.items, 1000.0 + batch_queue.JOIN_SECONDS - 1)
    assert batch_queue.joins_batch(q, q.row("902"), q.items, 1000.0 + batch_queue.JOIN_SECONDS) == ""


@pytest.mark.parametrize("setup", ["alone", "off", "stopped", "solo"])
def test_a_row_that_cannot_batch_is_updated_as_before(protected, monkeypatch, setup):
    protected.on(f"repos/{CORE}/rules/branches/main", rules(False))
    q = Queue([entry("901"), guarded()])
    if setup == "alone":
        q.items.pop(0)
    elif setup == "off":
        monkeypatch.setattr(batch_queue, "limit", lambda: 0)
    elif setup == "stopped":
        q.extra["batch_stop"] = {"stopped": "2 red batches in a row"}
    else:
        q.update("902", batch_solo=HEADS["902"])
    assert batch_queue.joins_batch(q, q.row("902"), q.items, 1000.0) == ""


# ----------------------------------------------------------------------------- (b) the authorization carries
NEW = "2d2cd2f2" + "0" * 32
OPEN = {"state": "OPEN", "isDraft": False, "isCrossRepository": False, "headRefOid": NEW}


def held(**fields: Any) -> dict[str, Any]:
    head = HEADS["902"]
    return {**guarded(), "status": "needs work", "detail": f"head moved from {head[:8]} after the diff guard read it; ship it again", **fields}


def test_only_a_row_held_by_its_moved_authorized_head_is_a_carry_candidate():
    assert rebind.guard_candidate(held()) and not rebind.candidate(held())
    assert not rebind.guard_candidate(held(guard_authorization=auth(own_diff="")))  # bound to the head: `sm queue add` again
    assert not rebind.guard_candidate(held(reviewed_head=HEADS["902"]))
    assert not rebind.guard_candidate(held(fix_forward=True))
    assert not rebind.guard_candidate(held(detail="checks failed: Test"))
    assert not rebind.guard_candidate(held(guarded_head="9" * 40))


@pytest.mark.parametrize(("carried", "own", "found", "verdict", "why"), [
    ("", "d" * 64, CLEAN, "rebind", "only main merged in"),
    ("x is a hand-made merge", "d" * 64, CLEAN, "hold", "hand-made merge"),
    ("x is not a clean merge of a and b (a conflict, resolved by hand)", "d" * 64, CLEAN, "hold", "conflict"),
    ("", "e" * 64, CLEAN, "hold", "not the one the operator authorized"),
    ("", "", CLEAN, "hold", "cannot be read"),
    ("", "d" * 64, "other", "hold", "than when it was authorized"),
])
def test_the_carry_decision(carried, own, found, verdict, why):
    got, reason = rebind.decide(held(), OPEN, lambda repo, old, new: carried, lambda: (found, NEW), CLEAN, lambda repo, head: own)
    assert got == verdict and why in reason


class Rebinding(Queue):
    def __init__(self, rows: list[dict[str, Any]], why: str = "", own: str = "d" * 64, base: str = "3" * 40) -> None:
        super().__init__(rows)
        self.why, self.own, self.base = why, own, base

    def own_change_carried(self, repo: str, old: str, new: str) -> str:
        return self.why

    def own_diff_digest(self, repo: str, head: str) -> str:
        return self.own

    def guard_base(self, repo: str, number: str) -> str:
        return self.base

    def pr_head(self, repo: str, number: str) -> str:
        return NEW


@pytest.fixture
def opened(monkeypatch):
    monkeypatch.setattr(hzlib, "ghj", lambda *args, default=None: dict(OPEN))
    monkeypatch.setattr(hzlib, "note", lambda text: None)


def test_a_clean_main_merge_carries_the_authorization_and_audits_it(opened):
    q = Rebinding([held()])
    rebind.tick(q, 1_797_900_000.0)
    row = q.row("902")
    assert (row["status"], row["guarded_head"], row["expected_head"]) == ("queued", NEW, NEW)
    moved = row["guard_authorization"]
    assert (moved["head"], moved["base"], moved["own_diff"], moved["reason"]) == (NEW, "3" * 40, "d" * 64, auth()["reason"])
    assert moved["carried"] == [{"from": HEADS["902"], "to": NEW, "base": "3" * 40}]
    assert row["detail"].startswith(f"guard authorization carried from {HEADS['902'][:8]} to {NEW[:8]}")
    [line] = audit()
    assert line["action"] == "carry-guard-authorization" and (line["old"], line["new"], line["pr"]) == (HEADS["902"], NEW, "902")


@pytest.mark.parametrize(("why", "own", "base"), [
    ("x is a hand-made merge", "d" * 64, "3" * 40), ("", "e" * 64, "3" * 40), ("", "d" * 64, ""),
])
def test_anything_but_a_clean_merge_with_the_same_diff_stays_held(opened, why, own, base):
    q = Rebinding([held()], why=why, own=own, base=base)
    rebind.tick(q, 1_797_900_000.0)
    row = q.row("902")
    assert row["status"] == "needs work" and row["guard_authorization"] == auth() and audit() == []
    assert "stays bound to the authorized head" in q.logs[0]


# ----------------------------------------------------------------------------- (b) from Git: merge tree and protected diff
@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def judged(repo: Repo, main: str, new: str) -> tuple[str, str]:
    item = held(guard_authorization=auth(head=repo.reviewed, own_diff=own_diff.digest_in(repo.path, main, repo.reviewed)),
                guarded_head=repo.reviewed, expected_head=repo.reviewed)
    return rebind.decide(item, {**OPEN, "headRefOid": new}, lambda _r, old, head: own_diff.carried_in(repo.path, main, old, head),
                         lambda: (CLEAN, new), CLEAN, lambda _r, head: own_diff.digest_in(repo.path, main, head))


def test_git_a_clean_merge_with_an_identical_diff_carries(repo):
    main, merged = repo.merge_main("app.py", "line_2 = 2\n", "line_2 = 2\nmain = True\n")
    assert judged(repo, main, merged)[0] == "rebind"


def test_git_a_hand_made_merge_stays_held(repo):
    repo.git("checkout", "--quiet", "main")
    repo.edit("other.py", "x = 1", "x = 2")
    main = repo.commit("main moves")
    repo.git("checkout", "--quiet", "pr")
    repo.git("merge", "--quiet", "--no-ff", "--no-commit", "main")
    repo.edit("other.py", "x = 2", "x = 2\ny = 3")  # an extra line inside the merge: not the mechanical merge
    repo.git("add", "-A")
    repo.git("commit", "--quiet", "-m", "chore: merge origin/main")
    verdict, why = judged(repo, main, repo.git("rev-parse", "HEAD"))
    assert verdict == "hold" and "hand-made merge" in why


def test_git_a_conflict_resolved_by_hand_stays_held(repo):
    repo.git("checkout", "--quiet", "main")
    repo.edit("ci.yml", "      - run: make\n", "      - run: make lint\n")
    main = repo.commit("main touches the protected line")
    repo.git("checkout", "--quiet", "pr")
    with pytest.raises(Exception):  # noqa: B017 - git exits non-zero on the conflict
        repo.git("merge", "--quiet", "main")
    (repo.path / "ci.yml").write_text("jobs:\n  test:\n    steps:\n      - run: make lint\n        continue-on-error: false\n")
    repo.git("add", "-A")
    repo.git("commit", "--quiet", "-m", "chore: merge origin/main")
    verdict, why = judged(repo, main, repo.git("rev-parse", "HEAD"))
    assert verdict == "hold" and "not a clean merge" in why


def test_git_a_changed_protected_diff_stays_held(repo):
    main, _merged = repo.merge_main()
    repo.edit("ci.yml", "continue-on-error: false", "continue-on-error: true")
    changed = repo.commit("ci: let it pass")
    verdict, why = judged(repo, main, changed)
    assert verdict == "hold" and "a commit of its own" in why
    assert own_diff.digest_in(repo.path, main, changed) != own_diff.digest_in(repo.path, main, repo.reviewed)


# ----------------------------------------------------------------------------- review of af895140
def protected_files(monkeypatch, by_pr: dict[str, dict[str, str]]) -> None:
    monkeypatch.setattr(main_plan, "protected_blobs", lambda pr, head, base: dict(by_pr.get(pr, {})))


def test_f1_two_guarded_members_on_one_protected_file_go_alone_before_any_ci(protected, monkeypatch):
    protected_files(monkeypatch, {"902": {WORKFLOW: BLOB}, "903": {WORKFLOW: "c" * 40}, "950": {WORKFLOW: "e" * 40}})
    q = Queue([entry("901"), guarded("902"), guarded("903"), entry("904")])
    assert batch_queue.form_batch(q, 0) == ""
    assert any(w.startswith("pr close 950") for w in writes(protected)) and "950" not in [r["key"] for r in q.items]
    assert [q.row(n).get("batch_solo") for n in ("901", "902", "903", "904")] == [None, HEADS["902"], HEADS["903"], None]
    assert audit() == []  # no batch was queued
    protected.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    assert batch_queue.form_batch(q, 0) == "951" and [m["pr"] for m in q.row("951")["batch_members"]] == ["901", "904"]


def test_f1_a_stale_guarded_member_under_a_main_that_changed_its_protected_file_goes_alone(protected, monkeypatch):
    lock = {"uv.lock": BLOB}
    protected_files(monkeypatch, {"902": lock, "950": {"uv.lock": "e" * 40}})  # main changed uv.lock: the merged blob is new
    q = Queue([entry("901"), guarded("902"), entry("903")])
    assert batch_queue.form_batch(q, 0) == "" and q.row("902")["batch_solo"] == HEADS["902"]
    assert "batch_solo" not in q.row("901") and "batch_solo" not in q.row("903")
    protected.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    assert batch_queue.form_batch(q, 0) == "951" and [m["pr"] for m in q.row("951")["batch_members"]] == ["901", "903"]


def test_f1_a_covered_combined_diff_is_queued(protected, monkeypatch):
    protected_files(monkeypatch, {"902": {WORKFLOW: BLOB}, "950": {WORKFLOW: BLOB}})
    q = Queue([entry("901"), guarded("902")])
    assert batch_queue.form_batch(q, 0) == "950" and q.row("950")["batch_authorized"] == {WORKFLOW: BLOB}


def test_f1_an_unreadable_combined_diff_sends_the_guarded_members_alone(protected, monkeypatch):
    def blobs(pr, head, base):
        if pr == "950":
            raise ValueError("incomplete PR file inventory")
        return {WORKFLOW: BLOB} if pr == "902" else {}

    monkeypatch.setattr(main_plan, "protected_blobs", blobs)
    q = Queue([entry("901"), guarded("902"), entry("903")])
    assert batch_queue.form_batch(q, 0) == "" and q.row("902")["batch_solo"] == HEADS["902"] and "batch_solo" not in q.row("901")


def test_f6_an_uncovered_batch_never_asks_to_authorize_the_batch_pr(real_main_plan, monkeypatch):
    monkeypatch.setattr(hzlib, "requires_independent_review", lambda repo: False)
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: {"headRefOid": BATCH_HEAD, "statusCheckRollup": [{"name": "CI OK", "conclusion": "SUCCESS"}]}
                        if a[:2] == ("pr", "view") else {"status": "ahead"})
    monkeypatch.setattr(main_plan, "main_tip", lambda: MAIN)
    monkeypatch.setattr(main_plan, "required_checks", lambda: {"CI OK"})
    monkeypatch.setattr(main_plan, "_protected", lambda pr, head, main, bases=(): ({WORKFLOW: "c" * 40}, {}, set()))
    monkeypatch.setattr(main_plan, "_verdict", lambda head, found, scope, pr="": "no verdict is recorded")
    reason = main_plan.gap("950", BATCH_HEAD, authorized_blobs={WORKFLOW: BLOB})
    assert "its members go alone" in reason and "--authorize-guard" not in reason


def test_f2_an_audit_that_cannot_be_written_queues_no_guarded_batch(protected, monkeypatch):
    monkeypatch.setattr(overrides, "auto_audit", lambda action, **fields: (_ for _ in ()).throw(OSError("disk full")))
    q = Queue([entry("901"), guarded()])
    assert batch_queue.form_batch(q, 0) == ""
    assert "950" not in [r["key"] for r in q.items] and "in_batch" not in q.row("902")
    assert any(w.startswith("pr close 950") for w in writes(protected))


def test_f2_a_carry_whose_audit_cannot_be_written_stays_held(opened, monkeypatch):
    monkeypatch.setattr(overrides, "auto_audit", lambda action, **fields: (_ for _ in ()).throw(OSError("disk full")))
    q = Rebinding([held()])
    rebind.tick(q, 1_797_900_000.0)
    row = q.row("902")
    assert row["status"] == "needs work" and row["guard_authorization"] == auth() and row["guarded_head"] == HEADS["902"]
    assert "re-bind of its moved head failed" in q.logs[-1]


def test_f3_a_member_queued_again_without_its_authorization_releases_the_batch(protected):
    q = Queue([entry("901"), guarded()])
    batch_queue.form_batch(q, 0)
    q.update("902", guard_authorization=None)  # `sm queue add 902` at the same head, without --authorize-guard
    batch_queue.settle_batch(q)
    assert q.row("950")["batch_done"] and q.row("902")["in_batch"] is None
    assert "without the guard authorization" in q.row("950")["detail"]


def test_f3_an_unchanged_authorization_keeps_the_batch_open(protected):
    q = Queue([entry("901"), guarded()])
    batch_queue.form_batch(q, 0)
    batch_queue.settle_batch(q)
    assert not q.row("950").get("batch_done")


def test_f4_no_carry_where_an_independent_review_is_required(monkeypatch):
    monkeypatch.setattr(hzlib, "requires_independent_review", lambda repo: True)
    assert not rebind.guard_candidate(held())
