"""The batch queue (research ci-15min, Proposal): ready Core PRs merge in one batch/* PR, one CI run; no gate weakened.
`gh` is scripted; the queue is an in-memory stand-in for queue_daemon's functions."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from steuermaschine.github.testing import FakeGh
from steuermaschine.protocols import Result
from steuermaschine_heinzel.native.queue_lib import auto_arm, batch_queue, bead_stamp, combine_notes, edge, full_pr, hzlib, main_plan

CORE = hzlib.CORE
MAIN = "1" * 40
HEADS = {n: f"{n:0>40}"[-40:].replace("0", "a") for n in ("901", "902", "903", "904", "905", "906")}
MERGED = {n: f"{i}" * 40 for i, n in enumerate(HEADS, start=2)}
BATCH_HEAD = "f" * 40


class Queue:
    """The queue functions batch_queue calls, over a list of rows."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.items, self.logs, self.state = rows, [], "green"
        self.findings: list[Any] | None = []
        self.head = BATCH_HEAD
        self.verdicts: dict[str, str] = {}

    def load(self) -> dict[str, Any]:
        return {"items": self.items}

    def save(self, data: dict[str, Any]) -> None:
        self.items = data["items"]

    @contextlib.contextmanager
    def state_lock(self):
        yield

    def update(self, key: str, **fields: Any) -> None:
        for row in self.items:
            if row["key"] == key:
                row.update(fields)

    def log(self, text: str) -> None:
        self.logs.append(text)

    def stuck_or_merged(self, item: dict[str, Any], status: str, detail: str) -> None:
        self.update(item["key"], status=status, detail=detail)

    def assess(self, item: dict[str, Any], merge: Any) -> str:
        return self.verdicts.get(item["key"], "ready")

    def main_state(self) -> str:
        return self.state

    def deps_met(self, item: dict[str, Any], items: list[dict[str, Any]]) -> bool:
        return True

    def guard_findings(self, repo: str, number: str):
        return self.findings, ""

    def findings_digest(self, found: list[Any]) -> str:
        return "digest"

    def pr_head(self, repo: str, number: str) -> str:
        return self.head

    def row(self, key: str) -> dict[str, Any]:
        return next(r for r in self.items if r["key"] == key)


def entry(pr: str, **fields: Any) -> dict[str, Any]:
    return {"key": pr, "repo": CORE, "pr": pr, "status": "queued", "detail": "", "after": [], "guarded_head": HEADS[pr], "reviewed_head": "",
            "bead": f"b{pr}", **fields}


def pull(pr: str, title: str = "") -> dict[str, Any]:
    return {"state": "open", "draft": False, "title": title or f"fix(web): change {pr}", "head": {"sha": HEADS[pr]}, "base": {"ref": "main", "sha": MAIN}}


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh().on("pr list", []).on("--json statusCheckRollup", {"statusCheckRollup": [{"name": "CI OK", "conclusion": "SUCCESS"}]})
    for pr in HEADS:
        fake.on(f"repos/{CORE}/pulls/{pr}", pull(pr)).on(f"head={HEADS[pr]}", {"sha": BATCH_HEAD})
        fake.on(f"pr view {pr} -R {CORE} --json state,headRefOid", {"state": "OPEN", "headRefOid": HEADS[pr]})
    fake.on("git/refs", {}).on("pr create", "https://github.com/x/heinzel/pull/950\n").on("pr close", "")

    def gh_call(*args: str) -> tuple[int, str]:
        done = fake.run(["gh", *args])
        return done.rc, done.out

    monkeypatch.setattr(hzlib, "gh", gh_call)
    monkeypatch.setattr(hzlib, "tool_required_checks", lambda repo: {"CI OK"})
    monkeypatch.setattr(edge, "setting", lambda name: None)
    monkeypatch.setattr(auto_arm, "freeze_without_candidate", lambda repo: "")
    monkeypatch.setattr(full_pr, "required", lambda head: None)
    monkeypatch.setattr(main_plan, "protected_blobs", lambda pr, head, base: {})
    monkeypatch.setattr(main_plan, "main_tip", lambda: MAIN)
    return fake


def writes(gh: FakeGh) -> list[str]:
    return gh.writes()


def test_two_ready_prs_form_one_batch_pr_with_a_changelog_line_per_member(gh):
    q = Queue([entry("901"), entry("902", bead="")])
    assert batch_queue.form_batch(q, 0) == "950"
    branch = f"batch/{MAIN[:8]}-901-902"
    assert writes(gh)[0] == f"api -X POST repos/{CORE}/git/refs -f ref=refs/heads/{branch} -f sha={MAIN}"
    assert [w.split(" -f ")[2] for w in writes(gh) if "/merges" in w] == [f"head={HEADS['901']}", f"head={HEADS['902']}"]
    create = next(c for c in gh.calls if c[1:3] == ["pr", "create"])
    title, body = create[create.index("--title") + 1], create[create.index("--body") + 1]
    assert title == "fix: combine of 2 queued changes: #901, #902"
    assert body.splitlines()[:2] == ["Combines #901 fix(web): change 901", "Combines #902 fix(web): change 902"]
    assert combine_notes.problems(title, body) == []  # Core's changelog_combines.py expands it to one entry per member
    batch = q.row("950")
    assert (batch["status"], batch["guarded_head"], batch["batch_base"], batch["batch_round"]) == ("queued", BATCH_HEAD, MAIN, 0)
    assert [m["pr"] for m in batch["batch_members"]] == ["901", "902"]
    assert q.row("901")["in_batch"] == q.row("902")["in_batch"] == "950"
    assert batch_queue.held_by_batch(q.row("901"), q.items) and not batch_queue.held_by_batch(batch, q.items)


def test_at_most_five_members_and_a_feature_names_the_batch(gh):
    gh.on(f"repos/{CORE}/pulls/903", pull("903", "feat: new thing (#903)"))
    q = Queue([entry(n) for n in HEADS])
    assert batch_queue.form_batch(q, 0) == "950"
    members = q.row("950")["batch_members"]
    assert [m["pr"] for m in members] == ["901", "902", "903", "904", "905"] and "in_batch" not in q.row("906")
    create = next(c for c in gh.calls if c[1:3] == ["pr", "create"])
    assert create[create.index("--title") + 1].startswith("feat: combine of 5 queued changes")
    assert "Combines #903 feat: new thing" in create[create.index("--body") + 1].splitlines()


@pytest.mark.parametrize("fields", [{"fixes_main": True}, {"guard_authorization": {"head": "x"}}, {"override": {"gate": "main-red"}},
                                    {"reviewed_head": HEADS["902"]}, {"after": ["800"]}, {"diagnostics_main": "why"}, {"repo": "o/other"}])
def test_a_pr_queued_with_a_lane_or_pin_goes_alone(gh, fields):
    q = Queue([entry("901"), entry("902", **fields)])
    assert batch_queue.form_batch(q, 0) == "" and not writes(gh)


@pytest.mark.parametrize(("patch", "why"), [
    ("protected", "protected"), ("obligated", "whole suite"), ("unreadable", "unreadable"), ("red", "checks"), ("title", "title"), ("tools", "tools"),
])
def test_a_member_that_fails_its_own_gate_goes_alone(gh, monkeypatch, patch, why):
    q = Queue([entry("901"), entry("902"), entry("903")])
    if patch == "protected":
        monkeypatch.setattr(main_plan, "protected_blobs", lambda pr, head, base: {".github/workflows/ci.yml": "b"} if pr == "902" else {})
    elif patch == "obligated":
        monkeypatch.setattr(full_pr, "required", lambda head: {"requires_full_pr": True} if head == HEADS["902"] else None)
    elif patch == "unreadable":
        monkeypatch.setattr(full_pr, "required", lambda head: (_ for _ in ()).throw(ValueError("bad receipt")) if head == HEADS["902"] else None)
    elif patch == "red":
        q.verdicts["902"] = "wait"
    elif patch == "title":
        gh.on(f"repos/{CORE}/pulls/902", pull("902", "combine of 3 web changes"))
    else:
        monkeypatch.setattr(hzlib, "tool_required_checks", lambda repo: {"CI OK", "Sonar"})
    facts = batch_queue.member_facts(q, q.row("902"))
    assert isinstance(facts, str) and why in facts
    if patch != "tools":
        assert batch_queue.form_batch(q, 0) == "950" and [m["pr"] for m in q.row("950")["batch_members"]] == ["901", "903"]


@pytest.mark.parametrize(("setup", "why"), [
    (lambda q, m: setattr(q, "state", "red"), "main is not green"),
    (lambda q, m: setattr(q, "state", "unknown"), "main is not green"),
    (lambda q, m: m.setattr(auto_arm, "freeze_without_candidate", lambda repo: "merge freeze is on"), "merge freeze is on"),
    (lambda q, m: m.setattr(auto_arm, "armed_on_github", lambda repo: ["800"]), "armed"),
    (lambda q, m: m.setattr(auto_arm, "armed_on_github", lambda repo: None), "armed"),
    (lambda q, m: m.setattr(edge, "setting", lambda name: 1), "off"),
    (lambda q, m: q.items.pop(), "fewer than two"),
])
def test_no_batch_forms_while_main_is_held_frozen_or_armed(gh, monkeypatch, setup, why):
    q = Queue([entry("901"), entry("902")])
    setup(q, monkeypatch)
    assert why in batch_queue.blocked(q, q.items)
    assert batch_queue.form_batch(q, 0) == "" and not writes(gh)


def test_one_batch_at_a_time(gh):
    q = Queue([entry("901"), entry("902"), entry("903"), entry("904")])
    batch_queue.form_batch(q, 0)
    assert batch_queue.blocked(q, q.items) == "a batch is open" and batch_queue.form_batch(q, 0) == ""


def test_a_conflicting_member_stays_alone_and_a_batch_of_one_is_not_opened(gh):
    gh.on(f"head={HEADS['902']}", 409)
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == ""
    assert q.row("902")["batch_solo"] == HEADS["902"] and not any("pr create" in w for w in writes(gh))
    assert writes(gh)[-1] == f"api -X DELETE repos/{CORE}/git/refs/heads/batch/{MAIN[:8]}-901-902"
    assert batch_queue.plain(q.row("902")) == "goes alone after a batch" and batch_queue.plain(q.row("901")) == ""


@pytest.mark.parametrize("findings", [None, [("x", 1, "continue-on-error")]])
def test_the_diff_guard_reads_the_combined_diff_before_the_batch_is_queued(gh, findings):
    q = Queue([entry("901"), entry("902")])
    q.findings = findings
    assert batch_queue.form_batch(q, 0) == ""
    assert "950" not in [r["key"] for r in q.items]
    assert any(w.startswith("pr close 950") for w in writes(gh)) and q.row("901")["batch_solo"] == HEADS["901"]


def test_a_merged_batch_merges_stamps_and_closes_each_member(gh, monkeypatch):
    q = Queue([entry("901"), entry("902", bead="")])
    batch_queue.form_batch(q, 0)
    stamps = []
    monkeypatch.setattr(bead_stamp, "pr_facts", lambda pr, repo: (MERGED["906"], "2026-12-13T12:00:00Z") if pr == "950" else None)
    monkeypatch.setattr(bead_stamp, "has_label", lambda bead, label: False)
    monkeypatch.setattr(bead_stamp, "stamp", lambda bead, line, label, dry=False: stamps.append((bead, line, label)) or 0)
    gh.on("pr view 950 -R", {"mergeCommit": {"oid": MERGED["906"]}})
    q.update("950", status="merged")
    batch_queue.settle_batch(q)
    for pr in ("901", "902"):
        row = q.row(pr)
        assert (row["status"], row["detail"], row["merge_sha"], row["in_batch"]) == ("merged", "via batch #950", MERGED["906"][:8], None)
    assert stamps == [("b901", f"merged_in: PR #901 via #950 sha={MERGED['906'][:8]} at=2026-12-13T12:00:00Z", "merged-901")]
    closes = [w for w in writes(gh) if w.startswith("pr close")]
    assert closes == [f"pr close {pr} -R {CORE} --comment Merged via #950 at {MERGED['906'][:9]} (batch of the queue)." for pr in ("901", "902")]
    assert q.row("950")["batch_done"] and batch_queue.open_batch(q.items) is None


def test_a_member_that_moved_after_its_batch_merged_is_not_closed(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    monkeypatch.setattr(batch_queue, "stamp_member", lambda *a: None)
    gh.on("pr view 950 -R", {"mergeCommit": {"oid": MERGED["906"]}})
    gh.on(f"pr view 902 -R {CORE} --json state,headRefOid", {"state": "OPEN", "headRefOid": "9" * 40})
    q.update("950", status="merged")
    batch_queue.settle_batch(q)
    assert q.row("902")["status"] == "needs work" and "head moved" in q.row("902")["detail"]
    assert [w for w in writes(gh) if w.startswith("pr close")] == [f"pr close 901 -R {CORE} --comment Merged via #950 at {MERGED['906'][:9]} (batch of the queue)."]


def test_an_unreadable_merge_commit_waits_for_the_next_tick(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    q.update("950", status="merged")
    batch_queue.settle_batch(q)
    assert q.row("901")["status"] == "queued" and not q.row("950").get("batch_done")


def red(q: Queue, key: str = "950") -> None:
    q.update(key, status="needs work", detail="checks CI OK; tests tests/test_x.py::test_y")


def test_a_red_batch_of_four_is_bisected_once_then_its_members_go_alone(gh):
    q = Queue([entry(n) for n in ("901", "902", "903", "904")])
    batch_queue.form_batch(q, 0)
    red(q)
    batch_queue.settle_batch(q)
    assert any(w.startswith("pr close 950") for w in writes(gh))
    assert [q.row(n)["batch_group"] for n in ("901", "902", "903", "904")] == ["950a", "950a", "950b", "950b"]
    assert all(q.row(n)["in_batch"] is None for n in ("901", "902", "903", "904"))
    gh.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    assert batch_queue.form_batch(q, 0) == "951"
    assert [m["pr"] for m in q.row("951")["batch_members"]] == ["901", "902"] and q.row("951")["batch_round"] == 1
    red(q, "951")
    batch_queue.settle_batch(q)
    assert q.row("901")["batch_solo"] == HEADS["901"] and q.row("902")["batch_solo"] == HEADS["902"]
    gh.on("pr create", "https://github.com/x/heinzel/pull/952\n")
    assert batch_queue.form_batch(q, 0) == "952" and [m["pr"] for m in q.row("952")["batch_members"]] == ["903", "904"]


def test_a_red_batch_of_two_or_three_sends_every_member_alone(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    red(q)
    batch_queue.settle_batch(q)
    assert all(q.row(n)["batch_solo"] == HEADS[n] and "goes alone" in q.row(n)["detail"] for n in ("901", "902"))
    assert batch_queue.form_batch(q, 0) == ""


def test_a_bisected_half_that_cannot_form_goes_alone(gh):
    q = Queue([entry("901", batch_group="950a"), entry("902", batch_group="950a", status="needs work")])
    batch_queue.choose(q, q.items)
    assert q.row("901")["batch_solo"] == HEADS["901"] and q.row("901")["batch_group"] is None


def test_a_batch_behind_main_closes_and_its_members_batch_again(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    q.update("950", status="needs work", detail="merge rule: #950 (ffffffff) is behind against main 22222222: update the branch")
    batch_queue.settle_batch(q)
    assert all("batch_solo" not in q.row(n) and q.row(n)["in_batch"] is None for n in ("901", "902"))
    gh.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    assert batch_queue.form_batch(q, 0) == "951"


def test_a_protected_refusal_of_the_combined_diff_sends_the_members_alone(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    q.update("950", status="needs work", detail="merge rule: #950 (ffffffff): no verdict is recorded: changed protected paths Makefile")
    batch_queue.settle_batch(q)
    assert all(q.row(n)["batch_solo"] == HEADS[n] for n in ("901", "902"))


def test_a_member_whose_head_moves_while_in_the_batch_closes_it(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    gh.on(f"pr view 901 -R {CORE} --json state,headRefOid", {"state": "OPEN", "headRefOid": "9" * 40})
    batch_queue.settle_batch(q)
    assert q.row("901")["status"] == "needs work" and "head moved" in q.row("901")["detail"]
    assert q.row("902")["in_batch"] is None and "batches again" in q.row("902")["detail"] and q.row("950")["batch_done"]


def test_a_member_dropped_from_the_queue_closes_the_batch(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    q.items = [r for r in q.items if r["key"] != "902"]
    batch_queue.settle_batch(q)
    assert q.row("950")["batch_done"] and q.row("901")["in_batch"] is None


def test_an_open_green_batch_is_left_to_the_arms(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    before = len(writes(gh))
    batch_queue.settle_batch(q)
    assert len(writes(gh)) == before and not q.row("950").get("batch_done")


def test_a_failure_in_the_batch_queue_never_stops_the_tick(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    monkeypatch.setattr(batch_queue, "settle_batch", lambda q: 1 / 0)
    batch_queue.batch_tick(q)
    assert q.logs == ["batch queue failed: ZeroDivisionError('division by zero')"]


def test_the_tick_does_not_arm_a_member_of_an_open_batch(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    seen, cleared = [], []
    monkeypatch.setattr(auto_arm, "one", lambda q, item, items, seen_=None: seen.append(item["key"]))
    monkeypatch.setattr(auto_arm, "watch_green", lambda *a: None)
    monkeypatch.setattr(batch_queue, "batch_tick", lambda q: None)
    import steuermaschine_heinzel.native.queue_lib.auto_revert as auto_revert

    monkeypatch.setattr(auto_revert, "check", lambda q: None)
    q.edge = SimpleNamespace(clear_alarm=cleared.append)
    auto_arm.tick(q)
    assert seen == ["950"] and cleared == ["queue-green:901", "queue-green:902"]


def test_the_batch_stamp_never_raises(monkeypatch):
    monkeypatch.setattr(bead_stamp, "pr_facts", lambda pr, repo: 1 / 0)
    assert batch_queue.stamp_member("b1", "901", "950") is None
    monkeypatch.setattr(bead_stamp, "pr_facts", lambda pr, repo: None)
    assert batch_queue.stamp_member("b1", "901", "950") is None


def test_the_setting_bounds_the_batch(monkeypatch):
    monkeypatch.setattr(edge, "setting", lambda name: 3)
    assert batch_queue.limit() == 3
    monkeypatch.setattr(edge, "setting", lambda name: 9)
    assert batch_queue.limit() == 5


@pytest.mark.parametrize(("change", "why"), [
    (lambda gh: gh.on(f"repos/{CORE}/pulls/902", 404), "cannot be read"),
    (lambda gh: gh.on(f"repos/{CORE}/pulls/902", {**pull("902"), "draft": True}), "not open"),
    (lambda gh: gh.on(f"repos/{CORE}/pulls/902", {**pull("902"), "base": {"ref": "release/x", "sha": MAIN}}), "not open"),
])
def test_an_unreadable_or_unmergeable_member_goes_alone(gh, change, why):
    change(gh)
    q = Queue([entry("901"), entry("902")])
    facts = batch_queue.member_facts(q, q.row("902"))
    assert isinstance(facts, str) and why in facts and batch_queue.form_batch(q, 0) == ""


def test_a_row_without_a_guarded_head_never_joins():
    assert batch_queue.plain(entry("901", guarded_head="")) == "no guarded head"


@pytest.mark.parametrize("step", ["tip", "branch", "create"])
def test_a_github_write_that_fails_forms_no_batch(gh, monkeypatch, step):
    if step == "tip":
        monkeypatch.setattr(main_plan, "main_tip", lambda: "")
    elif step == "branch":
        gh.on("git/refs", 422)
    else:
        gh.on("pr create", Result(1, "", "gh: Validation Failed"))
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "" and batch_queue.open_batch(q.items) is None
    if step == "create":
        assert writes(gh)[-1] == f"api -X DELETE repos/{CORE}/git/refs/heads/batch/{MAIN[:8]}-901-902"


def test_the_tick_settles_then_forms(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.batch_tick(q)
    assert batch_queue.open_batch(q.items)["key"] == "950"
    assert batch_queue.settle_batch(Queue([])) is None


def test_a_merge_answer_that_is_not_json_is_read_as_empty(gh):
    gh.on(f"head={HEADS['901']}", "not json")
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "" and q.row("901")["batch_solo"] == HEADS["901"]
