"""Assignment → PR timing uses two recorded clocks and a repository-scoped identity."""

import json
from datetime import UTC, datetime

import pytest
from coord_kit import NOW, app_runtime
from test_native_bead_schema import TREE, WHO, P, at, bd, good, run, world
from test_native_status_activity import NOW as ACTIVITY_NOW
from test_native_status_activity import H, iso, listing, open_pr, pr_node, search

from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import ship_driver
from steuermaschine_heinzel.native.queue_lib import hzlib
from steuermaschine_heinzel.native.ship_lib import prepare
from steuermaschine_heinzel.native.status_lib import activity, table
from steuermaschine_heinzel.native.tasks_lib import fields, handoffs

BRANCH = "fix/brief"
ASSIGNED = "2027-01-15T07:22:13Z"


def test_claim_set_and_ship_stamp_the_assignment_in_the_existing_update(tmp_path, monkeypatch):
    monkeypatch.setattr(fields.socket, "gethostname", lambda: "builder.example")
    tree = str(tmp_path / "work")
    raw = f"builder:{tree}"
    c = world([at("ready")])
    rt = app_runtime(tmp_path, c)
    assert invoke(rt, ["work", "tasks", "claim", "abc", "builder-1", "--worktree", tree]).exit_code == 0
    assert len(bd(c, "update")) == 1
    assert f"worktree={raw}" in bd(c, "update")[0]
    assert "worktree_assigned=2027-01-15T08:00:00Z" in bd(c, "update")[0]

    c = world([at("building")])
    assert run(tmp_path, c, ["work", "set", "abc", f"worktree={raw}", *WHO]).exit_code == 0
    assert "worktree_assigned=2027-01-15T08:00:00Z" in bd(c, "update")[0]
    key = handoffs.branch_key(hzlib.CORE, BRANCH)
    plan = prepare.Plan(repo=hzlib.CORE, branch=BRANCH)
    c = world([at("building")])
    ship_driver.mark_bead(app_runtime(tmp_path, c), "abc", tree, True, plan)
    assert len(bd(c, "update")) == 1
    assert f"worktree={raw}" in bd(c, "update")[0]
    assert f"worktree_assigned=2027-01-15T08:00:00Z|{key}" in bd(c, "update")[0]
    assert BRANCH not in str(bd(c, "update"))

    c = world([at("review", metadata={"worktree": raw, "worktree_assigned": ASSIGNED})])
    ship_driver.mark_bead(app_runtime(tmp_path, c), "abc", tree, True, plan)
    assert f"worktree_assigned={ASSIGNED}|{key}" in bd(c, "update")[0]
    assert f"worktree={raw}" not in bd(c, "update")[0]


def test_retry_does_not_restart_the_clock_or_launder_a_different_branch():
    key = handoffs.branch_key(hzlib.CORE, BRANCH)
    named = {"worktree": TREE, "worktree_assigned": f"{ASSIGNED}|{key}"}
    assert handoffs.record(named, TREE, NOW, key) == {}
    assert handoffs.record(named, TREE, NOW) == {}
    assert handoffs.record(named, "", NOW, key) == {}
    assert handoffs.record({"worktree": TREE}, TREE, NOW, key) == {}  # old assignment with no clock
    changed = handoffs.record(named, TREE, NOW, handoffs.branch_key(hzlib.CORE, "fix/changed"))
    assert changed == {"worktree_assigned": f"{ASSIGNED}|-"}
    assert handoffs.record({**named, **changed}, TREE, NOW, key) == {}
    assert handoffs.record(named, "builder:/work/new", NOW) == {"worktree_assigned": "2027-01-15T08:00:00Z"}


def test_stats_keeps_completed_assignments_without_exporting_a_path_or_subject(tmp_path):
    key = handoffs.branch_key(hzlib.CORE, BRANCH)
    closed = good(id=P + "old", status="closed", metadata=json.dumps({"worktree_assigned": f"{ASSIGNED}|{key}"}))
    rows = [closed, at("building"), good(metadata={"worktree_assigned": "2027-01-15T08:59:59+01:00|/private/branch"})]
    c = world(rows)
    out = run(tmp_path, c, ["work", "stats", "--by", "worktree", "--format", "json"])
    assert out.exit_code == 0, out.stdout
    assert len(bd(c)) == 1 and not bd(c, "update")
    data = json.loads(out.stdout)
    assert data["assignments"] == [
        {"bead": "abc", "created_at": "2027-01-14T08:00:00Z", "assigned_at": "2027-01-15T07:59:59Z", "branch_key": ""},
        {"bead": "old", "created_at": "2027-01-14T08:00:00Z", "assigned_at": ASSIGNED, "branch_key": key},
    ]
    assert json.loads(run(tmp_path, c, ["work", "stats", "--by", "phase", "--json"]).stdout)["assignments"] == []


@pytest.mark.parametrize("changes", [
    {"created_at": None}, {"created_at": "2027-01-15T07:30:00Z"}, {"created_at": "2027-01-15 05:22"},
    {"metadata": {"worktree_assigned": "2027-01-15T08:00:01Z"}}, {"metadata": {"worktree_assigned": "bad"}},
    {"metadata": {"worktree_assigned": "2027-01-15T06:00:00"}}, {"id": "other-abc"}, {"id": P + "secret/name"},
])
def test_stats_excludes_unverifiable_assignments(changes):
    row = good(metadata={"worktree_assigned": ASSIGNED})
    assert handoffs.recent([{**row, **changes}], P, NOW) == []


def test_stats_limits_the_list_by_assignment_time_including_closed_rows():
    rows = [good(id=f"{P}b{i:03}", metadata={"worktree_assigned": datetime.fromtimestamp(NOW - i, UTC).isoformat()}) for i in reversed(range(102))]
    assert [r.bead for r in handoffs.recent(rows, P, NOW)] == [f"b{i:03}" for i in range(100)]


def test_activity_uses_only_opening_times_and_same_repository_heads():
    from steuermaschine.github import Gh
    from steuermaschine.github.testing import FakeGh

    head = {"headRefName": BRANCH, "isCrossRepository": False}
    merged = [{**pr_node("heinzel", 1, merged=H, created=2 * H), **head},
              {**pr_node("heinzel", 2, merged=H, created=0), **head, "isCrossRepository": True}]
    fake = FakeGh()
    fake.on("q=is:pr is:merged", search(merged))
    fake.on("q=created:", search([]))
    items = [{**open_pr(3, age=H), **head}, {**open_pr(4), "createdAt": None, "headRefName": BRANCH},
             {**open_pr(5), "createdAt": iso(-H), **head, "isCrossRepository": True}]
    opened = listing(*items)["data"]["repository"]["pullRequests"]["nodes"]
    prs, _, _ = activity.pull_requests(Gh(fake), [hzlib.CORE], ACTIVITY_NOW, lambda *_: ([table.normalise(node) for node in opened], ""))
    key = handoffs.branch_key(hzlib.CORE, BRANCH)
    assert len(key) == 64 and key == handoffs.branch_key(hzlib.CORE.upper(), BRANCH)
    assert key != handoffs.branch_key(hzlib.PLUGINS, BRANCH)
    assert key != handoffs.branch_key(hzlib.CORE, BRANCH.upper())
    assert not handoffs.branch_key("other/repo", BRANCH)
    assert not handoffs.branch_key(hzlib.CORE, None)
    assert all("headRefName isCrossRepository" in query for query in (activity.SEARCH, table.QUERY))
    assert {m.number: (m.opened_at, m.branch_key) for m in prs.merged_list} == {1: (activity.utc(ACTIVITY_NOW - 2 * H), key), 2: ("", "")}
    assert {p.number: (p.opened_at, p.branch_key) for p in prs.open_list} == {3: (activity.utc(ACTIVITY_NOW - H), key), 4: ("", ""), 5: ("", "")}
    assert BRANCH not in prs.model_dump_json()
