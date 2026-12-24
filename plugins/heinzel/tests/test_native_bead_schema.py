"""The bead schema (docs/bead-schema.md): the vocabulary, the lint rules, `sm work add|set|triage|confirm|verify|lint|
backfill|schema`. The tracker (bd) and git are the fake process runner's: no bead is created or changed."""

import json
import tomllib

import pytest
from coord_kit import NOW, app_runtime, ok

from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, invoke
from steuermaschine_heinzel.native.tasks_lib import fields, repair, schema

P = "heinzel-management-"
TAGS = "v0.9.57 1795000000\nv0.9.58 1799000000\nv0.9.59.dev1 1799000001\n"  # git tag --format; NOW is 1800000000
V = schema.load()
WHO = ["--by", "claude", "--as", "checker-3"]


def good(**over):
    """A bead that passes every rule (phase clarified)."""
    row = {"id": P + "abc", "title": "Calendar pane shows yesterday after midnight", "status": "open", "priority": 2, "issue_type": "bug",
           "description": "Owner words.\n\n## Steps to Reproduce\n1. Open it\n\n## Expected\nToday\n\n## Actual\nYesterday",
           "acceptance_criteria": "- the pane shows today", "created_at": "2027-01-14T08:00:00Z", "updated_at": "2027-01-15T07:00:00Z", "created_by": "claude/coordinator",
           "labels": ["bug", "phase:clarified", "size:s", "sev:minor", "core", "calendar", "confirmed"], "comment_count": 1,
           "metadata": {"schema": "1", "by": "claude", "via": "work", "source": "#796", "found_in": "0.9.58", "confirmed_in": "0.9.58"}}
    return {**row, **over}


def ctx(*rows):
    return schema.Context(now=NOW, releases=schema.Releases.parse(TAGS), rows={r["id"]: r for r in rows}, cutover=schema.stamp("2026-11-30T00:00:00Z") or 0, prefix=P)


def rules(row, *others):
    return sorted({f.rule for f in schema.lint(row, V, ctx(row, *others)) if f.level == "error"})


def world(rows=(), shown=None, export=()):
    c = FakeCommands()
    c.on(["bd"], ok("updated\n"))
    c.on(["bd", "create"], ok(P + "new\n"))
    c.on(["bd", "close"], ok("closed\n"))
    c.on(["bd", "list"], ok(list(rows)))
    by_id = {r["id"]: r for r in [*rows, *(shown or [])]}
    c.on(["bd", "show"], lambda argv: ok([by_id.get(argv[2], {"id": argv[2]})]))
    c.on(["bd", "export"], ok("\n".join(json.dumps(r) for r in export)))
    c.on(["git"], ok(""))
    c.on(["git", "-C"], lambda argv: ok("") if "--no-merged" in argv else ok(TAGS) if "tag" in argv else ok("abcdef1\n"))
    return c


def bd(c, verb=None):
    return [call for call in c.calls if call[0] == "bd" and (verb is None or call[1] == verb)]


def run(tmp_path, c, argv, **env):
    return invoke(app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core")), argv)


# -- vocabulary

def test_the_vocabulary_is_package_data_with_a_version_and_exports_unchanged(tmp_path):
    assert V.version == 1 and V.group_of("bug") == "kind" and V.group_of("sev:major") == "severity" and V.group_of("merged-12") == "extra"
    assert V.group_of("heinzel-issues") == "extra" and V.group_of("step14") is None and V.kinds["spike"]["type"] == "spike"
    shown = run(tmp_path, world(), ["work", "schema"])
    assert shown.exit_code == 0 and "bead schema 1" in shown.stdout and "sev:critical" in shown.stdout
    out = run(tmp_path, world(), ["work", "schema", "--export", str(tmp_path)])
    assert out.exit_code == 0 and tomllib.loads((tmp_path / "bead-schema.toml").read_text())["schema"] == 1
    assert (tmp_path / "bead-schema.toml").read_text() == schema.schema_text()


def test_releases_read_the_core_tags_and_answer_newest_at_and_after():
    r = schema.Releases.parse(TAGS)
    assert r.newest() == "0.9.58" and r.published("0.9.58+37") and not r.published("0.9.59")
    assert r.at(1796000000) == "0.9.57" and r.at(1) == "0.9.57" and r.at(None) == "0.9.58"
    assert r.after(1796000000) == "0.9.58" and r.after(NOW) == "0.9.59" and schema.Releases().after(NOW) is None
    assert schema.vkey("0.9.58+37") > schema.vkey("0.9.58") and schema.well_formed("main@abcdef1") and not schema.well_formed("v0.9.58")


# -- lint rules

def test_a_complete_bead_has_no_finding():
    assert schema.lint(good(), V, ctx(good())) == []


def test_each_rule_finds_its_fault():
    assert rules(good(title="ui: short")) == ["title"]
    assert rules(good(labels=[*good()["labels"], "step14"])) == ["labels"]
    assert rules(good(labels=[x for x in good()["labels"] if x != "size:s"])) == ["labels"]
    assert rules(good(issue_type="task")) == ["kind"]
    assert rules(good(priority=4)) == ["priority"]
    assert rules(good(status="in_progress")) == ["phase"]
    assert rules(good(metadata={**good()["metadata"], "by": "robot"})) == ["origin"]
    assert rules(good(metadata={**good()["metadata"], "found_in": "0.9.99"})) == ["versions"]
    assert rules(good(metadata={**good()["metadata"], "schema": "0"})) == ["schema"]
    assert rules(good(description="Only words")) == ["description"]
    assert rules(good(labels=[x for x in good()["labels"] if x != "sev:minor"])) == ["bug"]
    assert rules(good(labels=[x for x in good()["labels"] if x != "confirmed"])) == ["bug"]
    assert rules(good(comment_count=0)) == ["checked"]
    ready = good(labels=[*(x for x in good()["labels"] if x != "phase:clarified"), "phase:ready", "needs-device"], acceptance_criteria="")
    assert rules(ready) == ["ready"]
    old_idea = good(labels=[*(x for x in good()["labels"] if x != "phase:clarified"), "phase:idea"], created_at="2026-12-01T00:00:00Z")
    assert rules(old_idea) == ["unclear"]
    assert rules(good(labels=[*(x for x in good()["labels"] if x != "size:s"), "size:xl"])) == ["epic"]
    child = good(id=P + "kid", parent=P + "abc")
    assert rules(good(), child) == ["epic"]
    blocker = good(id=P + "blk")
    blocked = good(labels=[*(x for x in good()["labels"] if x != "phase:clarified"), "phase:ready"], dependencies=[{"type": "blocks", "depends_on_id": P + "blk"}])
    assert rules(blocked, blocker) == ["ready"]


def at(phase, **over):
    """good() moved to PHASE with the fields that phase needs."""
    extra = {"building": {"status": "in_progress", "assignee": "builder-1"}, "review": {"status": "in_progress", "notes": "PR #12 open"},
             "shipped": {"status": "in_progress"}}.get(phase, {})
    row = {**good(labels=[*(x for x in good()["labels"] if x != "phase:clarified"), f"phase:{phase}"], **extra), **over}
    if phase == "building":  # a bead in building names its worktree (rule worktree)
        row["metadata"] = {"worktree": "mini:/work/heinzel-abc", **row["metadata"]}
    return row


def test_the_ready_entry_criteria_hold_only_at_ready():
    unconfirmed = [x for x in good()["labels"] if x not in ("phase:clarified", "confirmed")]
    meta = {k: v for k, v in good()["metadata"].items() if k != "confirmed_in"}
    for phase in ("building", "review", "shipped"):
        later = at(phase, labels=[*unconfirmed, f"phase:{phase}", "needs-screenshot"], priority=1, metadata={**meta, "fixed_in": "0.9.58"})
        assert rules(later) == [], phase  # waiting for a post-release check, never confirmed, no target: fine after ready
        assert rules(at(phase, metadata={**good()["metadata"], "fixed_in": "0.9.58"}, acceptance_criteria="")) == ["ready"], phase
    assert rules(at("ready", labels=[*unconfirmed, "phase:ready"], metadata=meta)) == ["ready"]
    assert rules(at("ready", labels=[*at("ready")["labels"], "needs-device"])) == ["ready"]
    assert rules(at("ready", priority=1)) == ["ready"]


def test_target_is_asked_only_before_fixed_in():
    shipped = at("shipped", priority=1, metadata={**good()["metadata"], "fixed_in": "0.9.58", "target": "0.9.58"})
    assert rules(shipped) == []  # fixed_in in a published release is the version fact; the old target is history
    assert rules(at("ready", priority=1, metadata={**good()["metadata"], "target": "0.9.58"})) == ["versions"]
    assert rules(at("ready", priority=1, metadata={**good()["metadata"], "target": "0.9.59"})) == []


def test_warnings_and_beads_before_the_cut_over():
    found = schema.lint(good(priority=0, metadata={**good()["metadata"], "inferred": "by"}), V, ctx(good()))
    assert {f.rule for f in found} == {"stale"} and all(f.level == "warn" for f in found) and len(found) == 2
    before = good(created_at="2026-11-01T00:00:00Z", created_by="Somebody", metadata={**good()["metadata"], "source": ""})
    assert rules(before) == []  # source and created_by are asked only after the cut-over
    assert rules(good(created_by="Somebody")) == ["origin"]


# -- the owner's board in hz

BOARD = {"labels": ["from-hz", "wish"], "comment_count": 0, "issue_type": "feature", "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z",
         "metadata": {"schema": "1", "by": "claude", "via": "hz-issues", "found_in": "0.9.58"}}


def test_what_the_owner_sent_from_hz_is_never_stale_and_its_gaps_are_one_warning_for_all():
    old = good(id=P + "one", **BOARD)
    bug = good(id=P + "two", **{**BOARD, "issue_type": "bug", "labels": ["from-hz", "bug", "phase:idea", "core", "needs-device"], "description": "It does not play"})
    late = schema.Context(now=NOW + 90 * schema.DAY, rows={r["id"]: r for r in (old, bug)}, cutover=schema.stamp("2026-11-30T00:00:00Z") or 0, prefix=P)
    assert [f.line() for row in (old, bug) for f in schema.lint(row, V, late)] == []
    line = schema.gap_line([old, bug, good()], V, P)
    assert line and line.level == "warn" and line.message == (
        "2 from the owner's board lack a field: one kind, phase, size, repo, area; two size, area, severity, ## Steps to Reproduce, ## Expected, ## Actual")
    assert schema.gap_line([good(), good(**{**BOARD, "status": "closed"})], V, P) is None
    same = {**BOARD, "labels": ["phase:idea", "feature", "size:s", "core", "ui"]}
    assert "unclear" in {f.rule for f in schema.lint(good(id=P + "ours", **same), V, late)}  # a bead of ours is asked for after 7 days


def test_lint_says_the_gaps_once_and_never_as_an_error(tmp_path):
    rows = [good(id=P + n, **BOARD) for n in ("one", "two", "six")]
    out = run(tmp_path, world(rows), ["work", "lint"])
    assert out.exit_code == 0 and len(out.stdout.splitlines()) == 1 and "3 from the owner's board lack a field" in out.stdout, out
    assert run(tmp_path, world(rows), ["work", "lint", "--errors"]).stdout == ""


def test_next_goes_first_within_its_priority_the_oldest_wish_first():
    def row(name, priority, at=None):
        return good(id=name, priority=priority, labels=["next"] if at is not None else [], metadata={"next_at": at} if at else {})

    rows = [row("b", 1), row("a", 2), row("c", 2, "2026-12-24T15:00:00Z"), row("d", 2, "2026-12-24T15:00:00+01:00"), row("e", 2, ""), row("f", None), row("g", None, "")]
    assert [r["id"] for r in schema.work_order(rows)] == ["b", "d", "c", "e", "a", "g", "f"]
    assert [r["id"] for r in schema.work_order([row("low", 3), row("old", 1)])] == ["low", "old"]  # without a wish the tracker's own order stands


def test_work_list_ready_follows_the_owners_order(tmp_path):
    rows = [good(id=P + "top", priority=0), good(id=P + "old"), good(id=P + "his", labels=[*good()["labels"], "next"], metadata={**good()["metadata"], "next_at": "2026-12-24T15:00:00Z"})]
    c = world(rows)
    c.on(["bd", "ready"], ok(rows))
    assert [line.split()[0] for line in run(tmp_path, c, ["work", "list", "ready"]).stdout.splitlines()] == ["top", "his", "old"]


def test_set_next_writes_when_and_takes_it_away_again(tmp_path):
    c = world([good()])
    assert run(tmp_path, c, ["work", "set", "abc", "+next"]).exit_code == 0
    (call,) = bd(c, "update")
    assert "next" in call and any(x.startswith("next_at=20") and x.endswith("Z") for x in call)
    c = world([good(labels=[*good()["labels"], "next"], metadata={**good()["metadata"], "next_at": "2026-12-24T15:00:00Z"})])
    assert run(tmp_path, c, ["work", "set", "abc", "--", "-next"]).exit_code == 0
    (call,) = bd(c, "update")
    assert call[call.index("--unset-metadata") + 1] == "next_at"
    assert "not a time with its zone" in run(tmp_path, world([good()]), ["work", "set", "abc", "next_at=tomorrow"]).stderr


# -- how many bugs are open?

def test_the_bug_line_counts_the_open_bugs_and_names_p0_and_p1():
    rows = [good(id=P + "one", priority=0), good(id=P + "two", priority=1), good(id=P + "six", priority=1), good(id=P + "low"), good(id=P + "end", priority=0, status="closed"),
            good(id=P + "his", labels=["from-hz"], priority=1), good(id=P + "wsh", labels=["from-hz", "wish"], priority=0), good(id=P + "job", labels=["chore"], issue_type="chore")]
    assert schema.bug_line(rows, V, P) == "BUGS     5 open; P0 one; P1 two, six, his; sm work list bugs"
    assert schema.bug_line([good()], V, P) == "BUGS     1 open; P0 none; P1 none; sm work list bugs" and schema.bug_line([], V, P) == "BUGS     none open"
    assert "P1 b0, b1, b2, b3, b4, b5, b6, b7 and 2 more;" in schema.bug_line([good(id=f"{P}b{n}", priority=1) for n in range(10)], V, P)


@pytest.mark.parametrize(("what", "shown"), [("bugs", ["abc"]), ("bug", ["abc"]), ("features", ["fea", "wsh"]), ("chores", [])])
def test_work_list_takes_a_kind(tmp_path, what, shown):
    c = world([good(), good(id=P + "fea", labels=["feature"], issue_type="feature"), good(id=P + "wsh", labels=["from-hz", "wish"], issue_type="task")])
    out = run(tmp_path, c, ["work", "list", what])
    assert out.exit_code == 0 and [line.split()[0] for line in out.stdout.splitlines()] == shown
    assert all("--status" not in call for call in bd(c, "list"))


def test_work_list_refuses_an_unknown_word_before_the_tracker_is_asked(tmp_path):
    c = world([good()])
    out = run(tmp_path, c, ["work", "list", "wishes"])
    assert out.exit_code == 2 and "'wishes' names no beads; these words do: ready, all, bugs, features, open, in_progress, blocked, deferred, closed, pinned, hooked, documentation" in out.stderr
    assert c.calls == []
    assert run(tmp_path, c, ["work", "list", "open,blocked"]).exit_code == 0 and "open,blocked" in bd(c, "list")[0]


# -- add

def test_add_refuses_with_every_missing_field_at_once_and_creates_nothing(tmp_path):
    c = world()
    done = run(tmp_path, c, ["work", "add", "ui: x", "-k", "bug", "--by", "codex"])
    assert done.exit_code == 2 and not bd(c, "create")
    for part in ("TITLE", "-p 0-3", "--size", "--repo", "--area", "-d TEXT", "--sev", "--repro STEP --expected TEXT --actual TEXT", "--via", "--source"):
        assert part in done.stderr, part
    spike = run(tmp_path, c, ["work", "add", "How fast is the new kernel", "-k", "spike", "-p", "2", "--size", "s", "--repo", "core", "--area", "kernel",
                              "-d", "q", "--via", "sweep", "--source", "ADR-0147", *WHO])
    assert spike.exit_code == 2 and "--goal" in spike.stderr and "--due" in spike.stderr


def test_add_refuses_a_duplicate_title_unless_new_and_dry_run_creates_nothing(tmp_path):
    args = ["work", "add", "Calendar pane shows yesterday after midnight!", "-k", "feature", "-p", "2", "--size", "s", "--repo", "core", "--area", "calendar",
            "-d", "words", "--from", "abc", *WHO]
    c = world([good()])
    dup = run(tmp_path, c, args)
    assert dup.exit_code == 2 and "same title" in dup.stderr and not bd(c, "create")
    dry = run(tmp_path, c, [*args, "--new", "--dry-run"])
    command = json.loads(dry.stdout)
    assert dry.exit_code == 0 and not bd(c, "create") and command[:2] == ["bd", "create"] and f"discovered-from:{P}abc" in command
    assert json.loads(command[command.index("--metadata") + 1]) == {"schema": "1", "by": "claude", "via": "work", "source": P + "abc", "found_in": "0.9.58"}
    child = json.loads(run(tmp_path, c, [*args, "--new", "--dry-run", "--parent", "abc"]).stdout)
    assert child[child.index("--parent"):][:3] == ["--parent", P + "abc", "--no-inherit-labels"]  # bd would add the epic's kind and size
    made = run(tmp_path, c, [*args, "--new", "--found-in", "main"])
    assert made.exit_code == 0 and "found in main@abcdef1" in made.stdout


@pytest.mark.parametrize(("more", "kept"), [
    (["--via", "work", "--source", "x"], {}),  # nobody named a version: what sm filled in stays without `named_in`
    (["--via", "work", "--source", "x", "--found-in", "0.9.57"], {"found_in": "0.9.57", "named_in": "0.9.57"}),
    (["--via", "owner", "--source", "owner 2027-01-15"], {"inferred": "found_in"}), (["--via", "owner", "--source", "owner 2027-01-15", "--found-in", "0.9.58"], {"named_in": "0.9.58"})])
def test_a_version_somebody_named_is_told_from_the_one_sm_filled_in(tmp_path, more, kept):
    """`sm release promote` believes only the first: the newest release, filled in, says nothing about Stable."""
    done = run(tmp_path, world([good()]), ["work", "add", "Another pane is empty", "-k", "feature", "-p", "2", "--size", "s", "--repo", "core", "--area", "calendar", "-d", "words",
                                           "--dry-run", *more, *WHO])
    command = json.loads(done.stdout)
    meta = json.loads(command[command.index("--metadata") + 1])
    assert {k: meta[k] for k in ("found_in", "named_in", "inferred") if k in meta} == {"found_in": "0.9.58", **kept}


def test_who_is_detected_from_the_host():
    assert fields.who(env={"CLAUDECODE": "1"}, tty=False) == fields.Who("claude", "unknown")
    assert fields.who(env={}, tty=True) == fields.Who("human", "owner")
    assert fields.who(env={"SM_AGENT": "coordinator"}, tty=False).actor == ""
    assert fields.who("codex", "builder-ios", env={}, tty=False).actor == "codex/builder-ios"


# -- set, triage, confirm, verify

def test_set_replaces_a_kind_and_needs_why_for_a_waiting_tag(tmp_path):
    c = world([good()])
    done = run(tmp_path, c, ["work", "set", "abc", *WHO, "--", "+feature", "-calendar", "+ui", "size=m"])
    assert done.exit_code == 2  # size=m is not a key: size is a label
    done = run(tmp_path, c, ["work", "set", "abc", *WHO, "--", "+feature", "-calendar", "+ui", "+size:m", "target=0.9.60"])
    update = bd(c, "update")[-1]
    assert done.exit_code == 0 and update[update.index("--type") + 1] == "feature" and "bug" in update and "size:s" in update and "target=0.9.60" in update
    wait = run(tmp_path, c, ["work", "set", "abc", "+needs-device", *WHO])
    assert wait.exit_code == 2 and "needs WHY" in wait.stderr
    ok_ = run(tmp_path, c, ["work", "set", "abc", "+needs-device", "only on a real iPhone", *WHO])
    assert ok_.exit_code == 0 and bd(c, "comments")[-1][4].endswith("needs-device. only on a real iPhone. Remains: nothing.")
    assert run(tmp_path, c, ["work", "set", "abc", "+nonsense", *WHO]).exit_code == 2
    assert run(tmp_path, c, ["work", "set", "abc", "found_in=v1", *WHO]).exit_code == 2


def test_only_the_coordinator_sets_ready_and_only_when_the_rule_passes(tmp_path):
    c = world([good()])
    assert "only the coordinator" in run(tmp_path, c, ["work", "set", "abc", "phase=ready", *WHO]).stderr
    unready = good(acceptance_criteria="")
    c2 = world([unready])
    refused = run(tmp_path, c2, ["work", "set", "abc", "phase=ready", "--as", "coordinator", "--by", "claude"])
    assert refused.exit_code == 2 and "no acceptance criteria" in refused.stderr
    done = run(tmp_path, c, ["work", "set", "abc", "phase=ready", "--as", "coordinator", "--by", "claude"])
    assert done.exit_code == 0 and "phase:clarified" in bd(c, "update")[-1] and "phase:ready" in bd(c, "update")[-1]
    assert run(tmp_path, c, ["work", "set", "abc", "phase=building", *WHO]).exit_code == 2
    back = run(tmp_path, c, ["work", "set", "abc", "phase=idea", *WHO])
    assert back.exit_code == 2 and "needs WHY" in back.stderr
    assert run(tmp_path, c, ["work", "set", "abc", "phase=idea", "two readings", *WHO]).exit_code == 0
    assert "phase clarified -> idea" in bd(c, "comments")[-1][4]


def test_triage_writes_the_comment_moves_the_phase_and_drops_confirmed_names_from_inferred(tmp_path):
    idea = good(labels=[*(x for x in good()["labels"] if x != "phase:clarified"), "phase:idea"], metadata={**good()["metadata"], "inferred": "found_in,by"})
    c = world([idea])
    done = run(tmp_path, c, ["work", "triage", "abc", "valid", "--evidence", "core@1a2b3c4 web/Pane.tsx:88", "found_in=0.9.57", "+ui", *WHO])
    update = bd(c, "update")[-1]
    assert done.exit_code == 0 and "phase:clarified" in update and "phase:idea" in update and "inferred=by" in update and "found_in=0.9.57" in update and "named_in=0.9.57" in update
    assert bd(c, "comments")[-1][4] == "Triage 2027-01-15: valid. core@1a2b3c4 web/Pane.tsx:88. Remains: nothing."
    ask = run(tmp_path, c, ["work", "triage", "abc", "ask: which pane? 1. day 2. week", "--evidence", "the title", *WHO])
    assert ask.exit_code == 0 and "needs-owner" in bd(c, "update")[-1] and "--due" in bd(c, "update")[-1]
    closed = run(tmp_path, c, ["work", "triage", "abc", "duplicate of xyz", "--evidence", "same steps", *WHO])
    close = bd(c, "close")[-1]
    assert closed.exit_code == 0 and close[close.index("--reason") + 1] == "Not fixed: duplicate of xyz. same steps"
    assert run(tmp_path, c, ["work", "triage", "abc", "maybe", "--evidence", "x", *WHO]).exit_code == 2
    own = run(tmp_path, c, ["work", "triage", "abc", "valid", "--evidence", "x", "--by", "claude", "--as", "coordinator"])
    assert own.exit_code == 2 and "never triages a bead it filed" in own.stderr


def test_confirm_and_not_reproduced(tmp_path):
    c = world([good(labels=[x for x in good()["labels"] if x != "confirmed"], metadata={k: v for k, v in good()["metadata"].items() if k != "confirmed_in"})])
    done = run(tmp_path, c, ["work", "confirm", "abc", "repro", "steps on 0.9.58+37", "--in", "0.9.58+37", *WHO])
    assert done.exit_code == 0 and bd(c, "update")[-1][3:7] == ["--add-label", "confirmed", "--set-metadata", "confirmed_in=0.9.58+37"]
    assert "confirmed in 0.9.58+37 by repro" in bd(c, "comments")[-1][4]
    assert run(tmp_path, c, ["work", "confirm", "abc", "reading", "code", *WHO]).exit_code == 2
    tried = run(tmp_path, c, ["work", "confirm", "abc", "--not", "followed the steps on 0.9.58", *WHO])
    assert tried.exit_code == 0 and "needs-owner" in bd(c, "update")[-1] and "not reproduced in 0.9.58" in bd(c, "comments")[-1][4]
    assert run(tmp_path, world([good(labels=["feature"])]), ["work", "confirm", "abc", "repro", "x", *WHO]).exit_code == 2


def test_confirm_by_ci_of_a_flaky_bug_needs_two_distinct_runs(tmp_path):
    flaky = good(labels=[*(x for x in good()["labels"] if x != "confirmed"), "flaky"], metadata={k: v for k, v in good()["metadata"].items() if k != "confirmed_in"})
    url = "https://github.com/o/r/actions/runs/"
    for ref in (url + "4600000001", f"{url}4600000001/job/77 {url}4600000001", "4600000001, 4600000001"):
        c = world([flaky])
        refused = run(tmp_path, c, ["work", "confirm", "abc", "ci", ref, *WHO])
        assert refused.exit_code == 2 and "two or more failing runs" in refused.stderr and not bd(c, "update"), ref
    c = world([flaky])
    done = run(tmp_path, c, ["work", "confirm", "abc", "ci", f"{url}4600000001 {url}4600000002/job/9", *WHO])
    assert done.exit_code == 0 and "confirmed" in bd(c, "update")[-1]
    assert fields.run_refs("4600000001 and 4600000002") == {"4600000001", "4600000002"}
    c = world([good(labels=[x for x in good()["labels"] if x != "confirmed"])])
    assert run(tmp_path, c, ["work", "confirm", "abc", "ci", url + "4600000001", *WHO]).exit_code == 0  # not flaky: one run


def test_set_due_takes_a_bare_date_as_end_of_that_day(tmp_path):
    import time

    want = time.strftime("%Y-%m-%dT%H:%M:00Z", time.gmtime(time.mktime(time.strptime("2027-01-20 23:59", "%Y-%m-%d %H:%M"))))
    assert fields.iso("2027-01-20", NOW) == want
    c = world([good()])
    assert run(tmp_path, c, ["work", "set", "abc", "due=2027-01-20", *WHO]).exit_code == 0
    assert want in bd(c, "update")[-1]
    bad = run(tmp_path, c, ["work", "set", "abc", "due=soon", *WHO])
    assert bad.exit_code == 2 and "YYYY-MM-DD" in bad.stderr and "due=10:30" not in bad.stderr


def test_verify_closes_or_moves_back_to_ready(tmp_path):
    shipped = good(labels=[*(x for x in good()["labels"] if x != "phase:clarified"), "phase:shipped"], status="in_progress", metadata={**good()["metadata"], "fixed_in": "0.9.58"})
    c = world([shipped])
    done = run(tmp_path, c, ["work", "verify", "abc", "repro", "steps on 0.9.58+40", "--in", "0.9.58", *WHO])
    assert done.exit_code == 0 and "verified_in=0.9.58" in bd(c, "update")[-1] and "phase:shipped" in bd(c, "update")[-1] and bd(c, "close")
    assert run(tmp_path, c, ["work", "verify", "abc", "repro", "x", "--in", "0.9.57", *WHO]).exit_code == 2  # before fixed_in
    assert run(tmp_path, c, ["work", "verify", "abc", "repro", "x", "--in", "0.9.60", *WHO]).exit_code == 2  # not released
    c = world([shipped])
    still = run(tmp_path, c, ["work", "verify", "abc", "--still", "--in", "0.9.58", *WHO])
    update = bd(c, "update")[-1]
    assert still.exit_code == 0 and "phase:ready" in update and "--unset-metadata" in update and "confirmed_in=0.9.58" in update and not bd(c, "close")


# -- lint and backfill on the tracker

def test_lint_exits_1_on_errors_summary_is_silent_when_unchanged_and_fix_repairs(tmp_path):
    bad = good(id=P + "bad", issue_type="task", labels=[*good()["labels"], "plugins", "due-20270120-0900"], status="in_progress")
    c = world([good(), bad])
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    done = invoke(rt, ["work", "lint"])
    assert done.exit_code == 1 and "bad kind bd type is task" in done.stdout and "abc " not in done.stdout
    assert invoke(rt, ["work", "lint", "abc"]).exit_code == 0
    assert invoke(rt, ["work", "lint", "--rule", "kind"]).stdout.count("\n") == 1
    first = invoke(rt, ["work", "lint", "--summary"])
    assert "2 beads" in first.stdout and invoke(rt, ["work", "lint", "--summary"]).stdout == ""
    assert invoke(rt, ["work", "lint", "--since", "2027-02-01"]).exit_code == 0
    assert invoke(rt, ["work", "lint", "--rule", "nope"]).exit_code == 2
    invoke(rt, ["work", "lint", "--fix"])
    fix = bd(c, "update")[-1]
    for part in (["--add-label", "plugin"], ["--remove-label", "plugins"], ["--remove-label", "due-20270120-0900"], ["--type", "bug"], ["--status", "open"]):
        assert any(fix[i:i + 2] == part for i in range(len(fix))), part
    assert fix[fix.index("--due") + 1].endswith("Z")
    report = json.loads(invoke(rt, ["--format", "json", "work", "lint"]).stdout)
    assert report["findings"][0]["bead"] == "bad" and {"rule", "message", "fix", "level"} <= set(report["findings"][0])


OLD = {"id": P + "old", "title": "ui: calendar pane: owner wants week view", "status": "open", "priority": 1, "issue_type": "task",
       "description": "Owner report 2026-11-28 20:52: it is wrong in 0.9.57", "created_at": "2026-11-20T00:00:00Z", "created_by": "Somebody",
       "labels": ["owner-report", "059", "due-20261201-1030", "plugins", "bug"], "comment_count": 1}
SIZED = {**OLD, "id": P + "sized", "title": "flaky: Coverage job", "labels": ["flaky", "size:m", "backlog"], "metadata": {"by": "codex", "via": "review"},
         "description": "", "notes": "08:00 PR #12 merged"}


def test_backfill_fills_only_what_is_absent():
    p = repair.backfill(OLD, V, schema.Releases.parse(TAGS), [{"text": "Triage 2026-11-29: valid. Size: L. [core]", "created_at": "x"}], P)
    assert p.meta == {"schema": "1", "by": "claude", "via": "owner", "source": "owner 2026-11-28 20:52", "found_in": "0.9.57", "target": "0.9.59", "confirmed_in": "0.9.57"}
    # the renamed plugin is a repo already, so the comment's [core] is not added
    assert set(p.add) == {"plugin", "ui", "confirmed", "size:l", "phase:idea"} and p.title == "Calendar pane: owner wants week view"
    assert p.type == "" and repair.fix(OLD, V).type == "bug"  # the kind label is there: its type is lint --fix's
    assert set(p.remove) == {"plugins", "owner-report", "059", "due-20261201-1030"} and p.due == "2026-12-01 10:30" and set(p.inferred) == {"by", "confirmed_in"}
    q = repair.backfill(SIZED, V, schema.Releases.parse(TAGS), [], P)
    assert "by" not in q.meta and "via" not in q.meta and "size:s" not in q.add and q.status == "deferred" and "phase:shipped" in q.add
    assert q.meta["fixed_in"] == "0.9.59" and "fixed_in" in q.inferred and q.title == "Coverage job" and "bug" in q.add
    spike = repair.backfill({**OLD, "labels": ["research"]}, V, schema.Releases.parse(TAGS), [], P)
    assert "spike" in spike.add and "research" in spike.remove and spike.type == "spike"
    done = repair.backfill({**good(), "metadata": {**good()["metadata"]}}, V, schema.Releases.parse(TAGS), [], P)
    assert done.empty()


def test_backfill_is_a_dry_run_unless_apply_and_rereads_each_bead_before_writing(tmp_path):
    c = world([OLD, SIZED], export=[{**OLD, "comments": [{"text": "Triage x: size:s", "created_at": "1"}]}])
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    dry = invoke(rt, ["work", "backfill"])
    assert dry.exit_code == 0 and "would write 2 of 2 beads" in dry.stdout and "+size:s" in dry.stdout and not bd(c, "update")
    sized_now = {**SIZED, "labels": [*SIZED["labels"], "phase:idea"]}  # a checker wrote the phase meanwhile
    c = world([OLD, SIZED], shown=[sized_now], export=[])
    c.on(["bd", "show"], lambda argv: ok([sized_now if argv[2] == P + "sized" else OLD]))
    applied = invoke(app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core")), ["work", "backfill", "--apply"])
    assert applied.exit_code == 0 and bd(c, "backup") and len(bd(c, "update")) == 2
    assert "phase:shipped" not in bd(c, "update")[1]


def test_backfill_plans_without_the_trackers_lock_and_reads_again_only_what_changes(tmp_path):
    """186 beads were read one by one under the lock to change 6 of them; a `sm ship` waited five minutes (24 December 2026)."""
    from steuermaschine_heinzel.native.tasks_lib import sync

    fine, held = {**good(), "metadata": {**good()["metadata"]}}, []
    c = world([fine, OLD, SIZED], export=[])
    answer = c.run

    def run_(argv, **kwargs):
        if argv[0] == "bd" and argv[1] in ("list", "export", "backup", "show", "update"):
            held.append((argv[1], sync.writing()))
        return answer(argv, **kwargs)

    c.run = run_
    applied = invoke(app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core")), ["work", "backfill", "--apply"])
    assert applied.exit_code == 0 and "wrote 2 of 3 beads" in applied.stdout
    first = held.index(("backup", True))
    assert {name for name, _ in held[:first]} == {"list", "export"} and not any(locked for _, locked in held[:first])
    assert [x for x in held[first:] if x[0] in ("backup", "show", "update")] == [("backup", True), *[("show", True), ("update", True)] * 2]
    c = world([fine])
    assert "wrote 0 of 1 beads" in invoke(app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core")), ["work", "backfill", "--apply"]).stdout and not bd(c, "backup")


@pytest.mark.parametrize(("said", "told"), [
    ("Error: no backup destination configured. Run 'bd backup init <path>' first", "bd backup init FOLDER"), ("Error: disk full", "disk full")])
def test_backfill_writes_nothing_without_a_backup(tmp_path, said, told):
    c = world([OLD])
    c.on(["bd", "backup"], Result(1, "", said))
    done = run(tmp_path, c, ["work", "backfill", "--apply"])
    assert done.exit_code == 1 and told in done.stderr and not bd(c, "update")


def test_a_tracker_failure_during_backfill_refuses(tmp_path):
    c = world([OLD])
    c.on(["bd", "export"], Result(1, "", "boom"))
    assert run(tmp_path, c, ["work", "backfill"]).exit_code == 1


def phase(name, row=None):
    row = row or good()
    return [*(x for x in row["labels"] if not x.startswith("phase:")), f"phase:{name}"]


MESSAGES = [  # (changes to the good bead, a fragment of the one error or warning)
    ({"description": ""}, "no description"),
    ({"metadata": {k: v for k, v in good()["metadata"].items() if k != "schema"}}, "no metadata `schema`"),
    ({"status": "closed"}, "a closed bead keeps a phase label"),
    ({"labels": [x for x in good()["labels"] if x != "calendar"]}, "no area label"),
    ({"labels": phase("building"), "status": "in_progress"}, "building without an assignee"),
    ({"labels": phase("review"), "status": "in_progress", "assignee": "b"}, "without a `PR #N open` note"),
    ({"labels": phase("shipped"), "status": "in_progress", "assignee": "b", "notes": "PR #1 merged"}, "shipped without fixed_in"),
    ({"metadata": {**good()["metadata"], "source": ""}}, "no source"),
    ({"metadata": {k: v for k, v in good()["metadata"].items() if k != "found_in"}}, "no found_in"),
    ({"metadata": {**good()["metadata"], "target": "soon"}}, "target=soon is not a version"),
    ({"metadata": {**good()["metadata"], "target": "0.9.57"}}, "target 0.9.57 is already published"),
    ({"metadata": {**good()["metadata"], "fixed_in": "0.9.58", "verified_in": "0.9.57"}}, "verified_in 0.9.57 is before fixed_in 0.9.58"),
    ({"labels": [*(x for x in good()["labels"] if x not in ("bug", "confirmed")), "feature"], "issue_type": "feature", "description": "Words",
      "metadata": {k: v for k, v in good()["metadata"].items() if k != "confirmed_in"}}, "severity sev:minor on a feature"),
    ({"labels": [*(x for x in phase("ready") if x != "confirmed")], "metadata": {k: v for k, v in good()["metadata"].items() if k != "confirmed_in"}}, "an unconfirmed bug"),
    ({"labels": phase("ready"), "priority": 1}, "a P0/P1 without target"),
    ({"labels": [*good()["labels"], "needs-owner"], "due_at": ""}, "needs-owner without due_at"),
    ({"labels": [*good()["labels"], "needs-owner"], "due_at": "2027-01-01T00:00:00Z"}, "needs-owner past its due_at"),
    ({"labels": [*good()["labels"], "needs-device"], "updated_at": "2026-12-01T00:00:00Z"}, "waiting and untouched"),
    ({"labels": phase("review"), "status": "in_progress", "notes": "PR #3 open", "updated_at": "2027-01-01T00:00:00Z"}, "in review for more than"),
    ({"labels": phase("shipped"), "status": "in_progress", "metadata": {**good()["metadata"], "fixed_in": "0.9.57"}}, "is live for more than"),
]


def test_every_rule_names_its_fault_with_a_fix():
    for change, fragment in MESSAGES:
        row = good(**change)
        found = schema.lint(row, V, ctx(row))
        assert any(fragment in f.message and f.fix for f in found), (fragment, [f.line() for f in found])
    epic = good(labels=[*(x for x in good()["labels"] if x not in ("bug", "confirmed", "sev:minor")), "epic"], issue_type="epic", description="Goal",
                metadata={k: v for k, v in good()["metadata"].items() if k != "confirmed_in"})
    assert [f.message for f in schema.lint(epic, V, ctx(epic))] == ["an epic without open children"]
    spike = good(labels=[*(x for x in good()["labels"] if x not in ("bug", "confirmed", "sev:minor")), "spike"], issue_type="spike", description="## Goal\nq",
                 metadata={k: v for k, v in good()["metadata"].items() if k != "confirmed_in"})
    assert [f.message for f in schema.lint(spike, V, ctx(spike))] == ["a spike without due_at"]
    assert schema.metadata({"metadata": '{"by": "claude"}'}) == {"by": "claude"} and schema.metadata({"metadata": "{bad"}) == {} and schema.stamp("nope") is None


def test_problems_word_every_wrong_field():
    def said(**over):
        base = {"title": "A good title for a bead", "kind": "feature", "priority": "2", "size": "s", "repo": ["core"], "area": ["ui"], "description": "d", "by": "claude",
                "via": "work", "source": "#1", "found_in": "0.9.58"}
        return " | ".join(schema.problems(schema.NewBead(**{**base, **over}), V))

    assert said() == ""
    assert "epics only" in said(size="xl") and "bugs only" in said(tags=["flaky"]) and "--sev is for bugs only" in said(severity="minor")
    assert "--options" in said(kind="decision", due="10:00") and "--by KIND" in said(by="") and "--target VERSION" in said(target="soon")
    assert "unknown: nope" in said(area=["nope"]) and "--tag" in said(tags=["confirmed"]) and said(via="hz-issues", source="") == ""
    assert "sev:major suggests 1" in said(kind="bug", priority="", severity="major")
    text = schema.description_of(schema.NewBead(title="t", kind="decision", description="d", options="1. a"))
    assert "## Alternatives Considered\n\n1. a" in text and "## Goal\n\nq" in schema.description_of(schema.NewBead(title="t", kind="spike", goal="q"))


def test_backfill_reads_prefixes_versions_notes_and_comments():
    r = schema.Releases.parse(TAGS)

    def fill(**over):
        base = {"id": P + "x", "title": "A plain title for a bead", "status": "open", "priority": 2, "issue_type": "task", "description": "", "labels": [],
                "created_at": "2026-11-20T00:00:00Z"}
        return repair.backfill({**base, **over}, V, r, over.pop("comments", None) if "comments" in over else None, P)

    adr = fill(title="adr 0147: Split the kernel")
    assert adr.title == "Split the kernel" and "architecture" in adr.add and adr.meta["source"] == "ADR-0147"
    assert fill(title="arch step 14 follow-up: Move the queue").meta["source"] == "arch step 14"
    slack = fill(title="heinzel-slack: Threads are lost")
    assert {"plugin", "connectors"} <= set(slack.add) and slack.title == "Threads are lost"
    assert fill(title="weird thing: Kept as it is").title == "" and fill(title="ui: x" + "y" * 30, labels=["web"]).add.count("ui") == 0
    assert fill(issue_type="decision").add[:1] == ["decision"] and "research" in fill(labels=["research"]).remove
    assert fill(labels=["rel-0.9.60"]).meta["target"] == "0.9.60" and "target" not in fill(labels=["rel-0.9.57"]).meta
    assert fill(notes="released_in: v0.9.58 released_at=x").meta["fixed_in"] == "0.9.58" and fill(labels=["in-059"]).meta["fixed_in"] == "0.9.59"
    assert "phase:review" in fill(notes="PR #4 open").add and "phase:building" in fill(status="in_progress", assignee="b").add
    comments = [{"text": "Triage 2026-11-29: valid. (plugins) NEEDS-DEVICE", "created_at": "2"}, {"text": "a note", "created_at": "3"}]
    seen = repair.backfill({"id": P + "x", "title": "A plain title for a bead", "status": "open", "labels": [], "issue_type": "task"}, V, r, comments, P)
    assert {"plugin", "needs-device"} <= set(seen.add)
    assert fill(description="see https://github.com/o/r/pull/12 and #13").meta["source"] == "https://github.com/o/r/pull/12"
    assert fill(description=f"after {P}abc").meta["source"] == f"{P}abc"


def test_stats_count_open_and_closed_and_break_the_open_ones_down_from_one_read(tmp_path):
    shipped = good(id=P + "s", labels=phase("shipped"), status="in_progress", priority=1, metadata={**good()["metadata"], "target": "0.9.59", "fixed_in": "0.9.59"})
    loose = {"id": P + "l", "title": "x", "status": "open", "priority": 3, "labels": ["flaky", "needs-owner"]}
    rows = [good(), shipped, loose, {"id": P + "c1", "status": "closed", "closed_at": "2027-01-15T07:00:00Z"},
            {"id": P + "c2", "status": "closed", "closed_at": "2027-01-10T07:00:00Z"}, {"id": P + "c3", "status": "closed", "closed_at": "2026-12-01T07:00:00Z"}]
    c = world(rows)
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    done = invoke(rt, ["work", "stats"])
    assert done.exit_code == 0 and done.stdout.splitlines()[0] == "beads: 3 open, 3 closed (1 today, 2 this week)"
    assert [c_ for c_ in c.calls if c_[0] == "bd"] == [["bd", "list", "--all", "--json", "--limit", "0"]] and not bd(c, "update")
    data = json.loads(invoke(rt, ["work", "stats", "--json"]).stdout)
    assert data["by"]["priority"] == {"P1": 1, "P2": 1, "P3": 1} and data["by"]["phase"] == {"clarified": 1, "none": 1, "shipped": 1}
    assert data["by"]["severity"] == {"sev:minor": 2} and data["by"]["tags"] == {"needs-owner": 1, "confirmed": 2, "flaky": 1}
    assert data["by"]["target"] == {"unscheduled": 2, "0.9.59": 1} and data["failing"] == 1 and data["lint_errors"] >= 3
    one = invoke(rt, ["work", "stats", "--by", "kind", "--release", "0.9.59"])
    assert one.stdout == "kind      bug 1\n"
    assert invoke(rt, ["work", "stats", "--by", "nope"]).exit_code == 2
    c.on(["bd", "list"], ok("not json"))
    assert invoke(rt, ["work", "stats"]).exit_code == 1


# -- the metadata `worktree` (where a bead is built)

TREE = "mini:/work/heinzel-abc"


def test_lint_asks_a_building_bead_for_its_worktree_and_flags_a_stale_one():
    building = at("building")
    assert rules(building) == []
    bare = {**building, "metadata": {k: v for k, v in building["metadata"].items() if k != "worktree"}}
    found = [f for f in schema.lint(bare, V, ctx(bare)) if f.rule == "worktree"]
    assert [(f.level, f.message) for f in found] == [("error", "phase building without a worktree")] and "worktree=HOST:/PATH" in found[0].fix
    old = {**bare, "created_at": "2026-11-20T00:00:00Z"}
    before = schema.Context(now=NOW, releases=schema.Releases.parse(TAGS), rows={old["id"]: old}, cutover=0, prefix=P,
                            worktree_cutover=schema.stamp("2026-12-01T00:00:00Z") or 0)
    assert [(f.rule, f.level) for f in schema.lint(old, V, before) if f.rule == "worktree"] == [("worktree", "warn")]
    stale = good(metadata={**good()["metadata"], "worktree": TREE})
    warn = [f for f in schema.lint(stale, V, ctx(stale)) if f.rule == "worktree"]
    assert rules(stale) == [] and [f.level for f in warn] == ["warn"] and warn[0].fix == "sm work set abc worktree=" and "phase clarified" in warn[0].message
    assert rules(at("review", metadata={**good()["metadata"], "worktree": TREE})) == []  # review keeps it
    assert rules(at("building", metadata={**good()["metadata"], "worktree": "just-a-dir"})) == ["worktree"]
    assert "worktree" in schema.RULES and V.worktree_phases == ("building", "review")


def test_the_schema_names_worktree_and_set_writes_checks_and_clears_it(tmp_path):
    raw = tomllib.loads(schema.schema_text())
    assert "worktree" in raw["metadata"]["keys"] and raw["limits"]["worktree_cutover"]
    shown = run(tmp_path, world(), ["work", "schema"])
    assert "worktree  optional <host>:<absolute path>, kept in phase building and review" in shown.stdout and "keys" in shown.stdout
    c = world([at("building")])
    assert run(tmp_path, c, ["work", "set", "abc", "worktree=mini:/work/other", *WHO]).exit_code == 0
    assert "worktree=mini:/work/other" in bd(c, "update")[-1]
    bad = run(tmp_path, c, ["work", "set", "abc", "worktree=nowhere", *WHO])
    assert bad.exit_code == 2 and "<host>:<absolute path>" in bad.stderr
    assert run(tmp_path, c, ["work", "set", "abc", "worktree=", *WHO]).exit_code == 0
    assert bd(c, "update")[-1][3:5] == ["--unset-metadata", "worktree"]
    back = run(tmp_path, c, ["work", "set", "abc", "phase=ready", "builder stopped", "--as", "coordinator", "--by", "claude"])
    update = bd(c, "update")[-1]
    assert back.exit_code == 0 and "phase:ready" in update and update[update.index("--unset-metadata") + 1] == "worktree"


def test_the_phase_moves_set_and_clear_the_worktree(tmp_path, monkeypatch):
    monkeypatch.setattr(fields.socket, "gethostname", lambda: "mini.local")
    assert fields.where("/work/x/../heinzel-abc") == "mini:/work/heinzel-abc" and fields.where("/w", host="") == "localhost:/w"
    ready = at("ready")
    c = world([ready])
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    assert invoke(rt, ["work", "claim", "abc", "builder-1", "--worktree", str(tmp_path / "wt")]).exit_code == 0
    assert f"worktree=mini:{(tmp_path / 'wt').resolve()}" in bd(c, "update")[-1]
    review = at("review", metadata={**good()["metadata"], "worktree": TREE})
    c = world([review])
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    assert invoke(rt, ["work", "pr", "abc", "12", "merged"]).exit_code == 0
    merged = bd(c, "update")[-1]
    assert "phase:shipped" in merged and merged[merged.index("--unset-metadata") + 1] == "worktree"
    assert invoke(rt, ["work", "pr", "abc", "12", "open"]).exit_code == 0
    assert "--unset-metadata" not in bd(c, "update")[-1]  # review keeps it
    assert invoke(rt, ["work", "done", "abc", "live in 0.9.58"]).exit_code == 0
    assert "--unset-metadata" in bd(c, "update")[-1] and bd(c, "close")
    c = world([review])
    assert run(tmp_path, c, ["work", "triage", "abc", "obsolete", "--evidence", "gone", *WHO]).exit_code == 0
    assert any("--unset-metadata" in call for call in bd(c, "update"))
    shipped = at("shipped", metadata={**good()["metadata"], "fixed_in": "0.9.58", "worktree": TREE})
    c = world([shipped])
    assert run(tmp_path, c, ["work", "verify", "abc", "--still", "--in", "0.9.58", *WHO]).exit_code == 0
    assert bd(c, "update")[-1].count("--unset-metadata") == 2  # fixed_in and worktree


def test_ship_records_the_worktree_on_a_bead_in_building_or_review_only(tmp_path, monkeypatch):
    from steuermaschine_heinzel.native import ship_driver

    monkeypatch.setattr(fields.socket, "gethostname", lambda: "mini")
    for phase_name, written in (("building", True), ("review", True), ("ready", False)):
        c = world([at(phase_name, metadata={**good()["metadata"]})])
        s = fields.Schema(app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core")))
        said = fields.mark_worktree(s, "abc", str(tmp_path))
        assert bool(bd(c, "update")) == written and (f"worktree=mini:{tmp_path.resolve()}" in bd(c, "update")[-1] if written else "phase ready" in said), phase_name
    same = at("building", metadata={**good()["metadata"], "worktree": f"mini:{tmp_path.resolve()}"})
    c = world([same])
    assert "recorded" not in fields.mark_worktree(fields.Schema(app_runtime(tmp_path, c)), "abc", str(tmp_path)) and not bd(c, "update")
    rt = app_runtime(tmp_path, world([at("building")]))
    assert ship_driver.mark_bead(rt, "abc", str(tmp_path), live=False) == [] and ship_driver.mark_bead(rt, "none", str(tmp_path), live=True) == []
    broken = FakeCommands()
    broken.on(["bd"], Result(1, "", "no database"))
    assert "worktree not recorded on abc" in ship_driver.mark_bead(app_runtime(tmp_path, broken), "abc", str(tmp_path), live=True)[0]


def test_show_and_stats_display_the_worktree(tmp_path):
    building = at("building", id=P + "bld")
    c = world([good(), building])
    c.on(["bd", "show"], ok([building]))
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    shown = invoke(rt, ["work", "show", "bld"]).stdout.splitlines()
    assert shown[:2] == [f"{P}bld  {building['title']}  [P2 in_progress]", f"worktree: {TREE}"] and "DESCRIPTION" in shown
    out = invoke(rt, ["work", "stats", "--by", "worktree"]).stdout.splitlines()
    assert out[0] == "worktree  mini 1" and out[1].split() == ["bld", "building", "builder-1", TREE]
    data = json.loads(invoke(rt, ["work", "stats", "--json"]).stdout)
    assert data["by"]["worktree"] == {"mini": 1} and data["building"] == []


def test_lint_fix_moves_an_open_beads_published_target_to_the_next_patch(tmp_path):
    missed = good(id=P + "late", metadata={**good()["metadata"], "target": "0.9.57"})
    c = world([missed])
    rt = app_runtime(tmp_path, c, core_repo_dir=str(tmp_path / "core"))
    invoke(rt, ["work", "lint", "--fix"])
    assert any(call[2] == P + "late" and "target=0.9.59" in call for call in bd(c, "update"))
