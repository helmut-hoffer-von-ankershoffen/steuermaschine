"""The batch queue (research ci-15min, Proposal): ready Core PRs merge in one batch/* PR, one CI run; no gate weakened.
Off by default (queue_batch_max 0); the fixture switches it on. `gh` is scripted; the queue is an in-memory stand-in for
queue_daemon's functions (no `assess`: the batch queue reads a member's checks itself and writes nothing while planning)."""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from typing import Any

import pytest

from steuermaschine.github.testing import FakeGh
from steuermaschine.protocols import Result
from steuermaschine_heinzel.native.queue_lib import auto_arm, batch_queue, bead_stamp, combine_notes, core_facts, full_pr, hzlib, main_plan, queue_daemon, wire

CORE = hzlib.CORE
MAIN = "1" * 40
HEADS = {n: f"{n:0>40}"[-40:].replace("0", "a") for n in ("901", "902", "903", "904", "905", "906")}
MERGED = {n: f"{i}" * 40 for i, n in enumerate(HEADS, start=2)}
BATCH_HEAD = "f" * 40
FREEZE = auto_arm.freeze_without_candidate  # the real one, before the fixture replaces it


class Queue:
    """The queue functions batch_queue calls, over a list of rows."""

    FAILED_TEST = queue_daemon.FAILED_TEST

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.items, self.logs, self.state = rows, [], "green"
        self.findings: list[Any] | None = []  # of every PR without its own in `found`
        self.found: dict[str, list[Any] | None] = {}
        self.head = BATCH_HEAD
        self.extra: dict[str, Any] = {}
        self.alarms: dict[str, str] = {}
        self.wire = SimpleNamespace(raise_alarm=lambda key, level, text: self.alarms.__setitem__(key, text),
                                    clear_alarm=lambda key: self.alarms.pop(key, None))

    def load(self) -> dict[str, Any]:
        return {"items": self.items, **self.extra}

    def save(self, data: dict[str, Any]) -> None:
        self.items = data["items"]

    @contextlib.contextmanager
    def state_lock(self):
        yield

    def update(self, key: str | None = None, **fields: Any) -> None:
        if key is None:
            self.extra.update(fields)
            return
        for row in self.items:
            if row["key"] == key:
                row.update(fields)

    def log(self, text: str) -> None:
        self.logs.append(text)

    def stuck_or_merged(self, item: dict[str, Any], status: str, detail: str) -> None:
        self.update(item["key"], status=status, detail=detail)

    def main_state(self) -> str:
        return self.state

    def deps_met(self, item: dict[str, Any], items: list[dict[str, Any]]) -> bool:
        return True

    def guard_findings(self, repo: str, number: str):
        return self.found.get(number, self.findings), ""

    def findings_digest(self, found: list[Any]) -> str:
        return f"read {sorted(found)}" if found else "digest"

    def pr_head(self, repo: str, number: str) -> str:
        return self.head

    def row(self, key: str) -> dict[str, Any]:
        return next(r for r in self.items if r["key"] == key)


def entry(pr: str, **fields: Any) -> dict[str, Any]:
    """A Core row as `sm ship` writes it (the shape of a recorded row of 2026-12-13): the ship pin equals the guarded head."""
    return {"key": pr, "repo": CORE, "pr": pr, "after": [], "status": "queued", "detail": "", "reruns": 0, "noted": "", "added": 1797185896,
            "fixes_main": False, "diagnostics_main": "", "safety_fix_main": "", "mitigation_main": "", "mitigation_evidence": "",
            "reviewed_progress_main": "", "progress_anchor": {}, "reviewed_head": "", "guarded_head": HEADS[pr], "bead": f"b{pr}",
            "guard_digest": "digest", "expected_head": HEADS[pr], **fields}


def pull(pr: str, title: str = "", ref: str = "", base: str = MAIN) -> dict[str, Any]:
    return {"state": "open", "draft": False, "title": title or f"fix(web): change {pr}", "user": {"login": hzlib.OWNER},
            "head": {"sha": HEADS[pr], "ref": ref or f"fix/change-{pr}", "repo": {"full_name": CORE}}, "base": {"ref": "main", "sha": base}}


def checks(pr: str, conclusion: str = "SUCCESS") -> dict[str, Any]:
    return {"headRefOid": HEADS[pr], "statusCheckRollup": [{"name": "CI OK", "conclusion": conclusion, "status": "COMPLETED"}]}


def refused(message: str) -> Result:
    """`gh api` prints GitHub's answer and ends with 1."""
    return Result(1, json.dumps({"message": message, "status": "422"}), f"gh: {message}")


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh().on("pr list", [])
    for pr in HEADS:
        fake.on(f"repos/{CORE}/pulls/{pr}", pull(pr)).on(f"head={HEADS[pr]}", BATCH_HEAD)
        fake.on(f"pr view {pr} -R {CORE} --json state,headRefOid", {"state": "OPEN", "headRefOid": HEADS[pr]})
        fake.on(f"pr view {pr} -R {CORE} --json headRefOid,statusCheckRollup", checks(pr))
    for pr in ("950", "951", "952"):
        fake.on(f"pr view {pr} -R {CORE} --json state,headRefOid", {"state": "OPEN", "headRefOid": BATCH_HEAD})
        fake.on(f"pr view {pr} -R {CORE} --json state", {"state": "CLOSED"})  # the read-back after the queue's close
    fake.on("--disable-auto", "")
    fake.on("git/refs", {}).on("pr create", "https://github.com/x/heinzel/pull/950\n").on("pr close", "")

    def gh_call(*args: str) -> tuple[int, str]:
        done = fake.run(["gh", *args])
        return done.rc, done.out

    monkeypatch.setattr(hzlib, "gh", gh_call)
    monkeypatch.setattr(hzlib, "tool_required_checks", lambda repo: {"CI OK"})
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: set())
    monkeypatch.setattr(wire, "setting", lambda name: 5 if name == "queue_batch_max" else None)
    monkeypatch.setattr(batch_queue, "squash_body", lambda: True)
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
    into = [c[2:] for c in gh.calls if c[1] == "into"]
    assert into == [[f"base={branch}", f"head={HEADS[pr]}", f"message=Merge #{pr} into {branch}: fix(web): change {pr}", f"email={hzlib.OWNER_EMAIL}"]
                    for pr in ("901", "902")]
    create = next(c for c in gh.calls if c[1:3] == ["pr", "create"])
    title, body = create[create.index("--title") + 1], create[create.index("--body") + 1]
    assert title == "fix: combine of 2 queued changes: #901, #902"
    assert body.splitlines()[:2] == ["Combines #901 fix(web): change 901", "Combines #902 fix(web): change 902"]
    assert combine_notes.problems(title, body) == []  # Core's changelog_combines.py expands it to one entry per member
    batch = q.row("950")
    assert (batch["status"], batch["guarded_head"], batch["batch_base"], batch["batch_round"]) == ("queued", BATCH_HEAD, MAIN, 0)
    assert [m["pr"] for m in batch["batch_members"]] == ["901", "902"]
    assert q.row("901")["in_batch"] == q.row("902")["in_batch"] == "950"
    assert batch_queue.held_by_batch(q, q.row("901"), q.items) and not batch_queue.held_by_batch(q, batch, q.items)


def test_a_batch_on_an_unproven_tip_counts_as_one_that_took_it_in(gh, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import beside_lane

    noted = []
    monkeypatch.setattr(beside_lane, "note", lambda q, key: noted.append(key))
    assert batch_queue.form_batch(Queue([entry("901"), entry("902")]), 0) == "950" and noted == ["950"]


def test_at_most_five_members_and_a_feature_names_the_batch(gh):
    gh.on(f"repos/{CORE}/pulls/903", pull("903", "feat: new thing (#903)"))
    q = Queue([entry(n) for n in HEADS])
    assert batch_queue.form_batch(q, 0) == "950"
    members = q.row("950")["batch_members"]
    assert [m["pr"] for m in members] == ["901", "902", "903", "904", "905"] and "in_batch" not in q.row("906")
    create = next(c for c in gh.calls if c[1:3] == ["pr", "create"])
    assert create[create.index("--title") + 1].startswith("feat: combine of 5 queued changes")
    assert "Combines #903 feat: new thing" in create[create.index("--body") + 1].splitlines()


@pytest.mark.parametrize("fields", [{"fixes_main": True}, {"guard_authorization": {"head": "x"}}, {"expected_head": "9" * 40},
                                    {"override": {"gate": "main-red"}}, {"reviewed_head": HEADS["902"]}, {"after": ["800"]},
                                    {"diagnostics_main": "why"}, {"repo": "o/other"}, {"guard_digest": "findings past the guard"}])
def test_a_pr_queued_with_a_guard_flag_lane_or_pin_is_never_batched(gh, fields):
    q = Queue([entry("901"), entry("902", **fields)])
    assert batch_queue.form_batch(q, 0) == "" and not writes(gh)
    assert batch_queue.plan(q, q.items, dry=True).blocked == "fewer than two plain queued Core PRs"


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
        gh.on(f"pr view 902 -R {CORE} --json headRefOid,statusCheckRollup", checks("902", "FAILURE"))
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
    (lambda q, m: m.setattr(wire, "setting", lambda name: 1), "off"),
    (lambda q, m: m.setattr(wire, "setting", lambda name: None), "off"),
    (lambda q, m: m.setattr(batch_queue, "squash_body", lambda: False), "changelog"),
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


def test_a_batch_that_github_refuses_for_the_address_names_the_setting(gh):
    gh.on(f"head={HEADS['901']}", refused("Invalid email address"))
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "" and "batch_solo" not in q.row("901")
    assert any("Invalid email address" in line and "Keep my email addresses private" in line for line in q.logs)


def test_no_batch_is_begun_while_the_account_refuses_the_address(gh, monkeypatch):
    monkeypatch.setattr(batch_queue.merge_author, "closed", lambda repo, email: batch_queue.merge_author.CLOSED)
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "" and not writes(gh)
    assert q.logs[-1] == f"batch: {batch_queue.merge_author.CLOSED}"


def test_a_conflicting_member_stays_alone_and_a_batch_of_one_is_not_opened(gh):
    gh.on(f"head={HEADS['902']}", Result(1, "merge conflict in web/app.ts", ""))
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == ""
    assert q.row("902")["batch_solo"] == HEADS["902"] and not any("pr create" in w for w in writes(gh))
    assert writes(gh)[-1] == f"api -X DELETE repos/{CORE}/git/refs/heads/batch/{MAIN[:8]}-901-902"
    assert batch_queue.plain(q.row("902")) == "goes alone after a batch" and batch_queue.plain(q.row("901")) == ""


@pytest.mark.parametrize(("answer", "alone"), [
    (batch_queue.merge_author.made_merge.NOTHING_NEW, True),
    (refused("Something went wrong"), False),  # nobody knows: no batch this tick, and the member keeps its turn
    ({}, False),
])
def test_only_a_member_that_adds_nothing_is_sent_alone(gh, answer, alone):
    gh.on(f"head={HEADS['902']}", answer)
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "" and not any("pr create" in w for w in writes(gh))
    assert q.row("902").get("batch_solo") == (HEADS["902"] if alone else None)


def test_without_a_noreply_address_no_batch_is_merged(gh, monkeypatch):
    monkeypatch.setattr(hzlib, "OWNER_EMAIL", "someone@example.com")
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "" and not any(c[1] == "into" for c in gh.calls)
    assert all("batch_solo" not in row for row in q.items)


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
    merged(gh)
    q.update("950", status="merged")
    batch_queue.settle_batch(q)
    for pr in ("901", "902"):
        row = q.row(pr)
        assert (row["status"], row["detail"], row["merge_sha"], row["in_batch"]) == ("merged", "via batch #950", MERGED["906"][:8], None)
    assert stamps == [("b901", f"merged_in: PR #901 via #950 sha={MERGED['906'][:8]} at=2026-12-13T12:00:00Z", "merged-950")]
    closes = [w for w in writes(gh) if w.startswith("pr close")]
    assert closes == [f"pr close {pr} -R {CORE} --comment Merged via #950 at {MERGED['906'][:9]} (batch of the queue)." for pr in ("901", "902")]
    assert q.row("950")["batch_done"] and batch_queue.open_batch(q.items) is None


def test_a_member_that_moved_after_its_batch_merged_is_not_closed(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    monkeypatch.setattr(batch_queue, "stamp_member", lambda *a: None)
    gh.on("pr view 950 -R", {"mergeCommit": {"oid": MERGED["906"]}})
    gh.on(f"pr view 902 -R {CORE} --json state,headRefOid", {"state": "OPEN", "headRefOid": "9" * 40})
    merged(gh)
    q.update("950", status="merged")
    batch_queue.settle_batch(q)
    assert q.row("902")["status"] == "needs work" and "head moved" in q.row("902")["detail"]
    assert [w for w in writes(gh) if w.startswith("pr close")] == [f"pr close 901 -R {CORE} --comment Merged via #950 at {MERGED['906'][:9]} (batch of the queue)."]


def test_an_unreadable_merge_commit_waits_for_the_next_tick(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    merged(gh)
    q.update("950", status="merged")
    batch_queue.settle_batch(q)
    assert q.row("901")["status"] == "queued" and not q.row("950").get("batch_done")


def merged(gh: FakeGh, pr: str = "950") -> None:
    gh.on(f"pr view {pr} -R {CORE} --json state,headRefOid", {"state": "MERGED", "headRefOid": BATCH_HEAD})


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
    assert batch_queue.form_batch(q, 0) == ""  # two red batches in a row: the stop rule
    assert q.extra["batch_stop"]["stopped"] == "2 red batches in a row (#950, #951)" and "queue-batch-stop" in q.alarms
    assert batch_queue.blocked(q, q.items).startswith("stopped: ")
    assert batch_queue.resume(q).startswith("2 red") and "queue-batch-stop" not in q.alarms
    assert batch_queue.form_batch(q, 0) == "952" and [m["pr"] for m in q.row("952")["batch_members"]] == ["903", "904"]


def test_a_red_batch_of_three_drops_the_failing_half_once(gh):
    q = Queue([entry(n) for n in ("901", "902", "903")])
    batch_queue.form_batch(q, 0)
    red(q)
    batch_queue.settle_batch(q)
    gh.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    assert batch_queue.form_batch(q, 0) == "951"
    assert [m["pr"] for m in q.row("951")["batch_members"]] == ["902", "903"] and q.row("901")["batch_solo"] == HEADS["901"]
    assert batch_queue.plain(q.row("901")) == "goes alone after a batch"


def test_a_red_batch_of_two_sends_every_member_alone(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    red(q)
    batch_queue.settle_batch(q)
    assert all(q.row(n)["batch_solo"] == HEADS[n] and "goes alone" in q.row(n)["detail"] for n in ("901", "902"))
    assert batch_queue.form_batch(q, 0) == ""


FAILED_LOG = "2026-12-25T07:18:00.1234567Z FAILED tests/unit/clock_test.py::test_drag - AssertionError\n"


def running(gh: FakeGh, conclusion: str = "FAILURE", log: Any = FAILED_LOG) -> None:
    """The batch's CI: one gating job has ended, others still run."""
    rollup = [{"name": "Test (unit)", "status": "COMPLETED", "conclusion": conclusion, "detailsUrl": f"https://github.com/{CORE}/actions/runs/7/job/71"},
              {"name": "End-to-end web-1", "status": "IN_PROGRESS", "conclusion": ""}, {"name": "CI OK", "status": "QUEUED", "conclusion": ""}]
    gh.on(f"pr view 950 -R {CORE} --json state,headRefOid,statusCheckRollup", {"state": "OPEN", "headRefOid": BATCH_HEAD, "statusCheckRollup": rollup})
    gh.on("actions/jobs/71/logs", log)


def changes(gh: FakeGh, **files: list[str]) -> None:
    for pr, names in files.items():
        gh.on(f"repos/{CORE}/pulls/{pr[1:]}/files", [[{"filename": name} for name in names]])


def test_a_batch_with_a_red_member_is_built_again_without_it_while_other_jobs_still_run(gh):
    """25 December 2026: one red test kept four other PRs waiting up to 40 minutes for jobs that could no longer help."""
    q = Queue([entry(n) for n in ("901", "902", "903", "904", "905")])
    batch_queue.form_batch(q, 0)
    running(gh)
    changes(gh, p901=["src/a.py"], p902=["src/b.py", "tests/unit/b_test.py"], p903=["src/clock.py", "tests/unit/clock_test.py"], p904=["src/d.py"], p905=["src/e.py"])
    gh.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    batch_queue.batch_tick(q)  # one tick: it closes the red one and opens the next
    assert any(w.startswith("pr close 950") for w in writes(gh))
    assert [m["pr"] for m in q.row("951")["batch_members"]] == ["901", "902", "904", "905"]
    assert q.row("903")["batch_solo"] == HEADS["903"] and "tests/unit/clock_test.py" in q.row("903")["detail"]
    assert q.extra["batch_stop"]["red"] == ["950"]  # it counts as a red batch like any other


@pytest.mark.parametrize(("files", "why"), [
    ({"p901": ["tests/unit/clock_test.py"], "p902": ["tests/unit/clock_test.py"], "p903": ["c"], "p904": ["d"]}, "two members changed it"),
    ({"p901": ["a"], "p902": ["b"], "p903": ["c"], "p904": ["d"]}, "no member changed it"),
    ({"p901": ["tests/unit/clock_test.py"], "p902": ["b"], "p903": ["c"]}, "a member cannot be read"),
])
def test_a_red_batch_that_points_to_nobody_is_split_as_before_but_at_once(gh, files, why):
    q = Queue([entry(n) for n in ("901", "902", "903", "904")])
    batch_queue.form_batch(q, 0)
    running(gh)
    for pr in ("901", "902", "903", "904"):
        gh.on(f"repos/{CORE}/pulls/{pr}/files", refused("Not Found"))
    changes(gh, **files)
    batch_queue.settle_batch(q)
    assert q.row("950")["batch_done"], why
    assert [q.row(n)["batch_group"] for n in ("901", "902", "903", "904")] == ["950a", "950a", "950b", "950b"]


@pytest.mark.parametrize(("conclusion", "log"), [
    ("SUCCESS", FAILED_LOG),
    ("CANCELLED", FAILED_LOG),  # nobody's verdict: it may run again
    ("TIMED_OUT", FAILED_LOG),  # a slow machine is no red test
    ("FAILURE", ""),  # it never had a runner: the queue reruns it once the run has ended
    ("FAILURE", refused("Not Found")),  # the log cannot be read
    ("FAILURE", "the machine went away\n"),  # no failing test says why
])
def test_a_batch_whose_failure_is_not_proven_waits_for_its_last_job(gh, conclusion, log):
    q = Queue([entry("901"), entry("902"), entry("903")])
    batch_queue.form_batch(q, 0)
    running(gh, conclusion, log)
    before = len(writes(gh))
    batch_queue.settle_batch(q)
    assert len(writes(gh)) == before and not q.row("950").get("batch_done")


def test_an_advisory_failure_never_ends_a_batch(gh, monkeypatch):
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: {"Test (unit)"})
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    running(gh)
    batch_queue.settle_batch(q)
    assert not q.row("950").get("batch_done")


def test_a_finished_red_batch_names_its_member_too(gh):
    q = Queue([entry(n) for n in ("901", "902", "903")])
    batch_queue.form_batch(q, 0)
    red(q)  # as the arms record it: "checks CI OK; tests tests/test_x.py::test_y"
    changes(gh, p901=["src/a.py"], p902=["tests/test_x.py"], p903=["src/c.py"])
    batch_queue.settle_batch(q)
    assert q.row("902")["batch_solo"] == HEADS["902"]
    assert not any(q.row(n).get("batch_solo") or q.row(n).get("batch_group") for n in ("901", "903"))


def test_a_batch_taken_out_of_the_queue_is_closed_and_its_members_batch_again(gh):
    """25 December 2026: the row of batch #1572 was gone, its PR and branch were not, and for an hour no batch could be made."""
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    branch = f"batch/{MAIN[:8]}-901-902"
    q.items = [r for r in q.items if r["key"] != "950"]
    gh.on(f"pr view 950 -R {CORE} --json state,headRefName,headRefOid", {"state": "OPEN", "headRefName": branch, "headRefOid": BATCH_HEAD})
    gh.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    batch_queue.batch_tick(q)
    done = writes(gh)
    assert any(w.startswith("pr close 950") for w in done) and f"api -X DELETE repos/{CORE}/git/refs/heads/{branch}" in done
    assert q.row("901")["in_batch"] == q.row("902")["in_batch"] == "951"


@pytest.mark.parametrize(("left", "closed"), [([{"number": 950, "headRefOid": BATCH_HEAD}], ["pr close 950"]), ([], []), (refused("Bad gateway"), None)])
def test_a_branch_left_by_an_earlier_batch_blocks_one_tick_not_every_one(gh, left, closed):
    """Both members were queued again, so no row names the batch that left the branch."""
    q, branch = Queue([entry("901"), entry("902")]), f"batch/{MAIN[:8]}-901-902"
    gh.on("git/refs -f", refused("Reference already exists"), {}).on(f"pr list -R {CORE} --head {branch}", left)
    gh.on(f"pr view 950 -R {CORE} --json state", {"state": "CLOSED"})
    batch_queue.batch_tick(q)
    assert batch_queue.open_batch(q.items) is None
    done = [" ".join(w.split()[:3]) for w in writes(gh) if w.startswith("pr close")]
    assert done == (closed or [])
    assert (f"api -X DELETE repos/{CORE}/git/refs/heads/{branch}" in writes(gh)) is (closed is not None)  # unreadable: nothing is touched
    if closed is not None:
        batch_queue.batch_tick(q)
        assert batch_queue.open_batch(q.items)["batch_branch"] == branch


@pytest.mark.parametrize(("answer", "closes", "held"), [
    ({"state": "MERGED", "headRefName": "batch/11111111-901-902", "headRefOid": BATCH_HEAD}, False, False),
    ({"state": "OPEN", "headRefName": "feat/mine", "headRefOid": BATCH_HEAD}, False, False),  # never a PR the queue did not make
    (502, False, True),  # asked again at the next tick
])
def test_only_the_queues_own_lost_batch_is_closed(gh, answer, closes, held):
    q = Queue([entry("901", in_batch="950")])
    gh.on(f"pr view 950 -R {CORE} --json state,headRefName,headRefOid", answer)
    batch_queue.settle_batch(q)
    assert any(w.startswith("pr close") for w in writes(gh)) is closes
    assert (q.row("901")["in_batch"] == "950") is held


def test_a_bisected_half_that_cannot_form_goes_alone(gh):
    q = Queue([entry("901", batch_group="950a"), entry("902", batch_group="950a", status="needs work"), entry("903"), entry("904")])
    assert [m["pr"] for m in batch_queue.choose(q, q.items)[0]] == ["903", "904"]
    assert q.row("901")["batch_solo"] == HEADS["901"] and q.row("901")["batch_group"] is None


def test_a_batch_behind_main_closes_and_its_members_batch_again(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    q.update("950", status="needs work", detail="merge rule: #950 (ffffffff) is behind against main 22222222: update the branch")
    batch_queue.settle_batch(q)
    assert all("batch_solo" not in q.row(n) and q.row(n)["in_batch"] is None for n in ("901", "902"))
    gh.on("pr create", "https://github.com/x/heinzel/pull/951\n")
    assert batch_queue.form_batch(q, 0) == "951"


def batch_run_setup(gh):
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "950"
    q.update("950", status="needs work", detail="behind against main")
    branch = q.row("950")["batch_branch"]
    policy = core_facts.at(BATCH_HEAD)
    repo = {"full_name": CORE}
    base = {"ref": "main", "repo": repo}
    head = {"ref": branch, "sha": BATCH_HEAD, "repo": repo}
    run = {"id": 71, "run_attempt": 1, "event": "pull_request", "head_branch": branch, "head_sha": BATCH_HEAD, "path": policy.workflow,
           "repository": repo, "head_repository": repo, "status": "in_progress", "conclusion": None,
           "pull_requests": [{"number": 950, "head": head, "base": base}]}
    pull = {"number": 950, "state": "closed", "merged": False, "merged_at": None, "base": base, "head": head}
    listing = f"repos/{CORE}/{policy.workflow_runs}?event=pull_request&branch={branch.replace('/', '%2F')}&head_sha={BATCH_HEAD}&per_page=100"
    gh.on(listing, {"total_count": 1, "workflow_runs": [run]})
    gh.on(f"repos/{CORE}/pulls/950", pull)
    gh.on(f"repos/{CORE}/actions/runs/71", run)
    gh.on(f"api -X POST repos/{CORE}/actions/runs/71/cancel", "")
    return q, run, pull, listing


def test_obsolete_batch_cancels_its_exact_active_run_after_the_confirmed_close(gh):
    q, run, _, listing = batch_run_setup(gh)
    gh.on(listing, {"total_count": 3, "workflow_runs": [run, {**run, "id": 72, "status": "completed", "conclusion": "success"},
                                                      {**run, "id": 73, "head_branch": "main", "event": "push"}]})
    batch_queue.settle_batch(q)
    lines = gh.lines()
    cancel = f"api -X POST repos/{CORE}/actions/runs/71/cancel"
    deleted = f"api -X DELETE repos/{CORE}/git/refs/heads/{q.row('950')['batch_branch']}"
    assert len([line for line in writes(gh) if "/cancel" in line]) == 1
    assert lines.index(f"pr view 950 -R {CORE} --json state") < lines.index(f"api repos/{CORE}/pulls/950") < lines.index(cancel) < lines.index(deleted)
    assert q.row("950")["batch_done"] and q.row("901")["in_batch"] is None
    assert any("cancellation requested for CI run 71" in log for log in q.logs)


@pytest.mark.parametrize("override", [
    {"id": 72}, {"run_attempt": 2}, {"event": "push"}, {"head_branch": "main"}, {"head_branch": "fix/member"},
    {"head_sha": MAIN}, {"path": ".github/workflows/release.yml"}, {"status": "completed"}, {"conclusion": "cancelled"},
    {"repository": {"full_name": "other/repo"}}, {"head_repository": {"full_name": "other/repo"}},
    {"pull_requests": [{"number": 901}]}, {"pull_requests": []},
])
def test_the_run_read_back_must_still_match_the_listed_active_batch_attempt(gh, override):
    q, run, _, _ = batch_run_setup(gh)
    gh.on(f"repos/{CORE}/actions/runs/71", {**run, **override})
    batch_queue.settle_batch(q)
    assert not any("/cancel" in line for line in writes(gh))
    assert q.row("950")["batch_done"]


@pytest.mark.parametrize(("target", "answer"), [
    ("close", {"state": "OPEN"}), ("close", {"state": "MERGED"}), ("pull", {"state": "open"}),
    ("pull", {"merged": True}), ("pull", {"number": 901}), ("pull", {"head": {"ref": "main"}}), ("pull", 502),
    ("list", 502), ("list", {"total_count": 2, "workflow_runs": []}), ("list", "multiple"),
    ("detail", 502), ("cancel", 409),
])
def test_failed_or_ambiguous_evidence_is_best_effort_without_holding_a_closed_batch(gh, target, answer):
    q, run, pull, listing = batch_run_setup(gh)
    endpoints = {"close": f"pr view 950 -R {CORE} --json state", "pull": f"repos/{CORE}/pulls/950", "list": listing,
                 "detail": f"repos/{CORE}/actions/runs/71", "cancel": f"api -X POST repos/{CORE}/actions/runs/71/cancel"}
    if target == "pull" and isinstance(answer, dict):
        answer = {**pull, **answer}
    elif answer == "multiple":
        answer = {"total_count": 2, "workflow_runs": [run, {**run, "id": 72}]}
    gh.on(endpoints[target], answer)
    batch_queue.settle_batch(q)
    assert sum("/cancel" in line for line in writes(gh)) == (target == "cancel")
    assert bool(q.row("950").get("batch_done")) == (target != "close")
    if target == "cancel":
        assert any("could not request cancellation" in log for log in q.logs)


def test_unexpected_error_during_cancellation_does_not_stop_batch_retirement(gh):
    q, _, _, listing = batch_run_setup(gh)

    def unreadable(_):
        raise OSError("temporary GitHub failure")

    gh.on(listing, unreadable)
    batch_queue.settle_batch(q)
    assert q.row("950")["batch_done"] and q.row("901")["in_batch"] is None
    assert not any("/cancel" in line for line in writes(gh))
    assert any("cancellation could not be checked" in log for log in q.logs)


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


def test_the_arms_hold_members_and_plain_rows_while_a_batch_is_open(gh, monkeypatch):
    q = Queue([entry("901"), entry("902"), entry("903", fixes_main=True)])
    batch_queue.form_batch(q, 0)
    q.items.append(entry("904"))
    deps = []
    q.deps_met = lambda item, items: deps.append(item["key"]) and False
    for key in ("901", "902", "904", "903", "950"):
        auto_arm.one(q, q.row(key), q.items)
    assert deps == ["903", "950"]  # a main fix and the batch itself go on through every rule
    assert q.row("901")["detail"] == "in batch #950" and q.row("904")["detail"] == "not armed: waits for batch #950, then joins the next batch"
    q.update("950", batch_done=True)
    assert batch_queue.held_by_batch(q, q.row("904"), q.items) == ""


def test_the_batch_stamp_never_raises(monkeypatch):
    monkeypatch.setattr(bead_stamp, "pr_facts", lambda pr, repo: 1 / 0)
    assert batch_queue.stamp_member("b1", "901", "950") is None
    monkeypatch.setattr(bead_stamp, "pr_facts", lambda pr, repo: None)
    assert batch_queue.stamp_member("b1", "901", "950") is None


def test_the_setting_bounds_the_batch_and_is_off_by_default(monkeypatch):
    from steuermaschine_heinzel.native.queue import QueueSettings

    assert QueueSettings.model_fields["queue_batch_max"].default == 0
    for value in (None, 0, 1, "x"):
        monkeypatch.setattr(wire, "setting", lambda name, v=value: v)
        assert batch_queue.limit() == value if value in (0, 1) else batch_queue.limit() == 0
    monkeypatch.setattr(wire, "setting", lambda name: 3)
    assert batch_queue.limit() == 3
    monkeypatch.setattr(wire, "setting", lambda name: 9)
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


@pytest.mark.parametrize("answer", ["not json", 500, 403, 404])
def test_a_merge_api_failure_forms_no_batch_and_pins_nobody(gh, answer):
    gh.on(f"head={HEADS['901']}", answer)
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "" and all("batch_solo" not in q.row(n) for n in ("901", "902"))
    assert writes(gh)[-1] == f"api -X DELETE repos/{CORE}/git/refs/heads/batch/{MAIN[:8]}-901-902"


def test_a_member_behind_main_joins_and_one_that_diverged_goes_alone_to_the_queues_update(gh):
    gh.on(f"repos/{CORE}/pulls/902", pull("902", base="2" * 40))  # behind main: the batch is built on main's tip anyway
    gh.on(f"head={HEADS['903']}", Result(1, "merge conflict in web/app.ts", ""))  # conflicts with main: the single path (and its branch update) takes it
    q = Queue([entry("901"), entry("902"), entry("903")])
    assert batch_queue.form_batch(q, 0) == "950"
    assert [m["pr"] for m in q.row("950")["batch_members"]] == ["901", "902"] and q.row("903")["batch_solo"] == HEADS["903"]
    assert batch_queue.held_by_batch(q, q.row("903"), q.items) == ""


def test_a_row_whose_branch_the_queue_updates_is_never_batched(gh):
    q = Queue([entry("901"), entry("902"), entry("903")])
    q.extra["branch_update"] = {"key": "902", "pr": "902", "pid": 1, "from": HEADS["902"]}
    found = batch_queue.plan(q, q.items)
    assert [m["pr"] for m in found.members] == ["901", "903"] and ("902", "the queue updates its branch") in found.alone


@pytest.mark.parametrize("ref", ["release/0.9.99", "integrate/099", "batch/11111111-1-2"])
def test_a_release_integration_or_batch_branch_is_never_batched(gh, ref):
    gh.on(f"repos/{CORE}/pulls/902", pull("902", "chore(release): 0.9.99", ref=ref))
    q = Queue([entry("901"), entry("902"), entry("903")])
    assert batch_queue.form_batch(q, 0) == "950"
    assert [m["pr"] for m in q.row("950")["batch_members"]] == ["901", "903"] and q.row("902")["batch_solo"] == HEADS["902"]


def test_an_open_release_pr_forms_no_batch(gh, monkeypatch):
    monkeypatch.setattr(auto_arm, "freeze_without_candidate", FREEZE)
    monkeypatch.setattr(hzlib, "merge_frozen", lambda: False)
    gh.on("pr list", [{"number": 990, "headRefName": "release/0.9.99"}])
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.blocked(q, q.items) == "release PR #990 is open" and batch_queue.form_batch(q, 0) == ""


def test_a_persistent_refusal_goes_alone_and_is_not_held_behind_batches(gh, monkeypatch):
    monkeypatch.setattr(main_plan, "protected_blobs", lambda pr, head, base: {"Makefile": "b"} if pr == "903" else {})
    q = Queue([entry("901"), entry("902"), entry("903")])
    batch_queue.form_batch(q, 0)
    assert q.row("903")["batch_solo"] == HEADS["903"] and batch_queue.held_by_batch(q, q.row("903"), q.items) == ""


def test_the_plan_reads_only_and_shows_a_switched_off_queue_what_it_would_batch(gh, monkeypatch):
    monkeypatch.setattr(wire, "setting", lambda name: None)
    q = Queue([entry("901"), entry("902"), entry("903", fixes_main=True)])
    gh.on(f"pr view 902 -R {CORE} --json headRefOid,statusCheckRollup", checks("902", "PENDING"))
    assert batch_queue.form_batch(q, 0) == ""
    gh.on(f"pr view 902 -R {CORE} --json headRefOid,statusCheckRollup", checks("902"))
    found = batch_queue.plan(q, q.items, dry=True)
    assert [m["pr"] for m in found.members] == ["901", "902"] and not writes(gh) and "batch_solo" not in q.row("903")
    assert found.lines() == ["batch queue: off (setting queue_batch_max below 2)",
                             "would batch: #901 fix(web): change 901, #902 fix(web): change 902", "alone: #903: queued with fixes_main"]
    q.state = "red"
    assert batch_queue.plan(q, q.items, dry=True).lines()[1] == "no batch now: main is not green"


def test_main_moving_under_an_open_batch_closes_it_and_its_members_batch_again(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    monkeypatch.setattr(main_plan, "main_tip", lambda: "2" * 40)
    batch_queue.settle_batch(q)
    assert any(w.startswith("pr close 950") for w in writes(gh)) and q.row("950")["batch_done"]
    assert all("batch_solo" not in q.row(n) and "batches again" in q.row(n)["detail"] for n in ("901", "902"))


def test_a_batch_merged_before_the_arms_saw_it_merges_its_members_and_never_frees_them(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    monkeypatch.setattr(batch_queue, "stamp_member", lambda *a: None)
    monkeypatch.setattr(main_plan, "main_tip", lambda: MERGED["906"])
    gh.on(f"pr view 950 -R {CORE} --json state,headRefOid", {"state": "MERGED", "headRefOid": BATCH_HEAD})
    gh.on(f"pr view 950 -R {CORE} --json mergeCommit", {"mergeCommit": {"oid": MERGED["906"]}})
    batch_queue.settle_batch(q)
    assert [q.row(n)["status"] for n in ("901", "902", "950")] == ["merged", "merged", "merged"]


@pytest.mark.parametrize(("answer", "outcome"), [(None, "held"), ({"state": "CLOSED", "headRefOid": BATCH_HEAD}, "alone"),
                                                 ({"state": "OPEN", "headRefOid": "9" * 40}, "again")])
def test_an_unreadable_batch_holds_a_closed_one_frees_its_members_alone(gh, answer, outcome):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    gh.on(f"pr view 950 -R {CORE} --json state,headRefOid", answer if answer else 404)
    batch_queue.settle_batch(q)
    row = q.row("901")
    if outcome == "held":
        assert row["in_batch"] == "950" and not q.row("950").get("batch_done")
    elif outcome == "alone":
        assert row["batch_solo"] == HEADS["901"] and row["in_batch"] is None
    else:
        assert "batch_solo" not in row and "batches again" in row["detail"]


@pytest.mark.parametrize(("repo", "ok"), [({"squash_merge_commit_message": "PR_BODY", "squash_merge_commit_title": "PR_TITLE"}, True),
                                          ({"squash_merge_commit_message": "COMMIT_MESSAGES", "squash_merge_commit_title": "PR_TITLE"}, False),
                                          (404, False)])
def test_the_changelog_needs_core_to_squash_with_the_pr_body(monkeypatch, repo, ok):
    fake = FakeGh().on(f"api repos/{CORE}", repo)
    monkeypatch.setattr(hzlib, "gh", lambda *args: (lambda r: (r.rc, r.out))(fake.run(["gh", *args])))
    assert batch_queue.squash_body() is ok


def test_b1_a_batch_whose_close_fails_is_out_of_every_arm_and_holds_its_members_until_closed(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    q.items = [r for r in q.items if r["key"] != "902"]  # the operator dropped a member: the batch must never merge now
    gh.on(f"pr view 950 -R {CORE} --json state", {"state": "OPEN"})  # the close did not take (API error, rate limit)
    for tick in range(1, 4):
        batch_queue.settle_batch(q)
        batch = q.row("950")
        assert (batch["status"], batch["detail"], batch.get("batch_done")) == ("needs work", "batch closed: #902 left the queue or was queued again at another head", None)
        assert batch["batch_release"]["tries"] == tick and batch_queue.held_by_batch(q, q.row("901"), q.items) == "in batch #950"
    assert "queue-batch:950" in q.alarms and sum(w.startswith("pr merge 950") and "--disable-auto" in w for w in writes(gh)) == 3
    q.deps_met = lambda item, items: (_ for _ in ()).throw(AssertionError("armed"))
    for row in (q.row("901"), q.row("950")):  # the arms read queued rows only; the member says why it waits
        if row["status"] == "queued":
            auto_arm.one(q, row, q.items)
    gh.on(f"pr view 950 -R {CORE} --json state", {"state": "CLOSED"})
    batch_queue.settle_batch(q)
    assert q.row("950")["batch_done"] and q.row("901")["in_batch"] is None and "queue-batch:950" not in q.alarms


def test_b1_a_red_decision_survives_a_failed_close(gh):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    red(q)
    gh.on(f"pr view 950 -R {CORE} --json state", {"state": "OPEN"}, {"state": "CLOSED"})
    batch_queue.settle_batch(q)
    assert not q.row("950").get("batch_done") and q.row("950")["batch_release"]["red"] is True
    batch_queue.settle_batch(q)
    assert all(q.row(n)["batch_solo"] == HEADS[n] for n in ("901", "902"))


@pytest.mark.parametrize(("change", "why"), [
    ({"user": {"login": "stranger"}}, "auto_queue_authors"), ({"user": None}, "auto_queue_authors"),
    ({"head": {"sha": HEADS["902"], "ref": "fix/x", "repo": {"full_name": "stranger/heinzel"}}}, "fork"),
    ({"head": {"sha": HEADS["902"], "ref": "fix/x"}}, "fork"),
])
def test_b2_a_member_from_another_author_or_a_fork_is_never_batched(gh, change, why):
    gh.on(f"repos/{CORE}/pulls/902", {**pull("902"), **change})
    q = Queue([entry("901"), entry("902"), entry("903")])
    facts = batch_queue.member_facts(q, q.row("902"))
    assert isinstance(facts, str) and why in facts
    assert batch_queue.form_batch(q, 0) == "950" and [m["pr"] for m in q.row("950")["batch_members"]] == ["901", "903"]


def test_b3_a_batch_recorded_red_that_github_merged_merges_its_members(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    monkeypatch.setattr(batch_queue, "stamp_member", lambda *a: None)
    red(q)
    merged(gh)
    gh.on(f"pr view 950 -R {CORE} --json mergeCommit", {"mergeCommit": {"oid": MERGED["906"]}})
    batch_queue.settle_batch(q)
    assert [q.row(n)["status"] for n in ("901", "902", "950")] == ["merged", "merged", "merged"]
    assert all("batch_solo" not in q.row(n) for n in ("901", "902")) and not any(w.startswith("pr close 950") for w in writes(gh))


def test_b3_closed_rows_never_drops_an_open_batch_row(gh, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import closed_rows

    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    red(q)
    merged(gh)
    gh.on("--json state", {"state": "MERGED"})
    closed_rows.tick(q)
    assert q.row("950")["batch_members"] and batch_queue.open_batch(q.items)["key"] == "950"


def test_s2_an_unreadable_member_after_the_merge_is_recorded_next_tick(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 0)
    monkeypatch.setattr(batch_queue, "stamp_member", lambda *a: None)
    merged(gh)
    gh.on(f"pr view 950 -R {CORE} --json mergeCommit", {"mergeCommit": {"oid": MERGED["906"]}})
    gh.on(f"pr view 902 -R {CORE} --json state,headRefOid", 502, {"state": "OPEN", "headRefOid": HEADS["902"]})
    batch_queue.settle_batch(q)
    assert q.row("901")["status"] == "merged" and q.row("902")["status"] == "queued" and not q.row("950").get("batch_done")
    batch_queue.settle_batch(q)
    assert q.row("902")["status"] == "merged" and q.row("950")["batch_done"]
    assert sum(w.startswith("pr close 901") for w in writes(gh)) == 1


def test_s1_an_open_batch_past_its_age_is_released_with_an_alert(gh, monkeypatch):
    q = Queue([entry("901"), entry("902")])
    batch_queue.form_batch(q, 1000)
    monkeypatch.setattr(batch_queue.time, "time", lambda: 1000 + batch_queue.OPEN_SECONDS - 1)
    batch_queue.settle_batch(q)
    assert not q.row("950").get("batch_done")
    monkeypatch.setattr(batch_queue.time, "time", lambda: 1000 + batch_queue.OPEN_SECONDS + 1)
    batch_queue.settle_batch(q)
    assert q.row("950")["batch_done"] and "queue-batch-age:950" in q.alarms and q.row("901")["batch_solo"] == HEADS["901"]


def test_a_ship_pin_other_than_the_guarded_head_keeps_a_row_alone():
    assert batch_queue.plain(entry("901")) == ""
    assert "expected head" in batch_queue.plain(entry("901", expected_head="9" * 40))


def test_guarded_solo_cannot_invalidate_running_batch_and_gets_a_normal_turn(gh, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import revert_recovery

    q = Queue([entry("901"), entry("902"), entry("903", guard_authorization={"head": HEADS["903"]})])
    assert batch_queue.form_batch(q, 0) == "950"
    solo = q.row("903")
    assert batch_queue.competing_batch(solo, q.items) == "950"
    monkeypatch.setattr(hzlib, "ghj", lambda *a, **k: {"author": {"login": "test"}, "state": "OPEN", "headRefOid": HEADS["903"]})
    monkeypatch.setattr(auto_arm, "authors", lambda: {"test"})
    monkeypatch.setattr(auto_arm, "green_checks", lambda *a: False)
    monkeypatch.setattr(auto_arm.exact_queue, "queue_candidate", lambda *a: None)
    for module, name in [(auto_arm, "hold_reason"), (auto_arm, "main_hold"), (revert_recovery, "hold")]:
        monkeypatch.setattr(module, name, lambda *a: "")
    monkeypatch.setattr(hzlib, "tool_required_checks", lambda repo: set())
    monkeypatch.setattr(auto_arm, "merge_rule", lambda *a: ("", False))
    q.assess = lambda *a: "wait"
    auto_arm.one(q, solo, q.items)
    assert not batch_queue.turns(q.items)
    q.assess = lambda *a: "ready"
    auto_arm.one(q, solo, q.items)
    assert solo["detail"] == "not armed: waits for batch #950, then goes alone"
    assert batch_queue.turns(q.items) == [solo]
    assert batch_queue.turns([{**solo, "guarded_head": MAIN}]) == []
    assert batch_queue.blocked(q, q.items) == "a batch is open"
    q.update("950", batch_done=True)
    monkeypatch.setattr(batch_queue, "limit", lambda: 5)
    monkeypatch.setattr(auto_arm, "freeze_without_candidate", lambda repo: "")
    monkeypatch.setattr(auto_arm, "armed_on_github", lambda repo: [])
    monkeypatch.setattr(batch_queue, "squash_body", lambda: True)
    q.state = "pending"
    assert batch_queue.choose(q, q.items) == ([], 0)
    assert batch_queue.turns(q.items) == [solo]
    q.state = "green"
    assert batch_queue.plan(q, q.items, dry=True).blocked == batch_queue.SOLO_TURN
    assert batch_queue.turns(q.items) == [solo]
    assert batch_queue.choose(q, q.items) == ([], 0)
    assert not batch_queue.turns(q.items)
    assert batch_queue.blocked(q, q.items) == ""


@pytest.mark.parametrize("fields", [{"fixes_main": True}, {"reviewed_progress_main": "urgent"}, {"override": {"gate": "main-red"}}, {"repo": "o/other"}])
def test_main_repairs_overrides_and_other_repositories_do_not_wait_for_core_batches(gh, fields):
    q = Queue([entry("901"), entry("902")])
    assert batch_queue.form_batch(q, 0) == "950"
    assert not batch_queue.competing_batch(entry("903", **fields), q.items)
    assert not batch_queue.competing_batch(q.row("950"), q.items)
