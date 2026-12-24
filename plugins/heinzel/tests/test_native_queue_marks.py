"""A PR that is queued again keeps what the command does not name: `--fixes-main` and the operator's guard authorization in
both orders, and what a new head ends (queue_lib/marks.py)."""

from __future__ import annotations

import json
import shlex
import subprocess

import pytest
from test_native_queue_rebind import Repo

from steuermaschine.testing import fake_providers
from steuermaschine_heinzel.native import pr_update
from steuermaschine_heinzel.native.queue_lib import auto_arm, direct, hzlib, main_plan, main_red, own_diff, revert_recovery, sonar_main
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

HEAD, NEXT, BASE = "a" * 40, "b" * 40, "c" * 40
FINDING = [["tests/x.py", 1, "skip"]]
AUTHORIZED = ["--expected-head", HEAD, "--authorize-guard", "diff read"]
RED = {"databaseId": 7, "headSha": "d" * 40}
SONAR = {"alarm": True, "sha": "d" * 40, "run": 9}
OVERRIDE = ["--expected-head", HEAD, "--override"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A queue whose Core PR 812 stands at `head`; the diff guard reads `found` there."""
    now = {"head": HEAD, "found": FINDING}
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(qd, "state_path", lambda: tmp_path / "queue.json")
    monkeypatch.setattr(hzlib, "ghj", lambda *args, default=None: {"title": "fix: x", "body": "one fix"} if "title,body" in args else default)
    monkeypatch.setattr(hzlib, "note", lambda text: None)
    monkeypatch.setattr(main_plan, "queue_gap", lambda pr, head: "")
    monkeypatch.setattr(qd, "pr_head", lambda repo, number: now["head"])
    monkeypatch.setattr(qd, "pr_open_state", lambda repo, number: "OPEN")
    monkeypatch.setattr(qd, "guard_findings", lambda repo, number: (now["found"], "FLAG skip" if now["found"] else "PASS"))
    monkeypatch.setattr(qd, "guard_base", lambda repo, number: BASE)
    monkeypatch.setattr(qd, "own_diff_digest", lambda repo, head: "own")
    return now


def add(*words):
    return qd.main(["add", *words, "812"])


def row():
    (item,) = qd.load()["items"]
    return item


def test_the_repair_that_is_authorized_later_stays_the_repair(world, capsys):
    world["found"] = []  # a repair with protected paths: nothing to refuse, the merge asks for the authorization
    assert add("--fixes-main", "--bead", "abc", "--after", "811") == 0
    assert add(*AUTHORIZED) == 0
    item = row()
    assert item["fixes_main"] and item["guard_authorization"]["reason"] == "diff read" and item["expected_head"] == HEAD
    assert (item["after"], item["bead"]) == (["811"], "abc")
    assert "812 keeps what it was queued with: --fixes-main, --after 811, --bead abc" in capsys.readouterr().out


@pytest.mark.parametrize("found", [FINDING, []])
def test_the_authorized_pr_that_becomes_the_repair_stays_authorized(world, capsys, found):
    world["found"] = found
    assert add(*AUTHORIZED) == 0
    before = row()["guard_authorization"]
    assert add("--fixes-main") == 0
    item = row()
    assert item["fixes_main"] and item["guard_authorization"] == before and item["expected_head"] == HEAD
    assert "812 keeps what it was queued with: --authorize-guard" in capsys.readouterr().out


def test_what_the_command_names_replaces_what_was_there(world):
    assert add(*AUTHORIZED, "--after", "811", "--bead", "abc") == 0
    assert add("--expected-head", HEAD, "--authorize-guard", "read again", "--after", "810", "--bead", "def") == 0
    item = row()
    assert (item["guard_authorization"]["reason"], item["after"], item["bead"]) == ("read again", ["810"], "def")


def test_other_findings_at_the_same_head_end_the_authorization(world, capsys):
    """Main moved, and the guard reads the diff against another base: the operator has not seen this."""
    assert add(*AUTHORIZED, "--fixes-main") == 0
    world["found"] = [*FINDING, ["tests/y.py", 2, "skip"]]
    assert add("--fixes-main") == 1
    assert row()["guard_authorization"] and row()["guard_digest"] == qd.findings_digest(FINDING)  # refused: the row stays as it was
    assert f'sm queue add 812 --fixes-main --expected-head {HEAD} --authorize-guard "REASON"' in capsys.readouterr().err
    world["found"] = []
    assert add("--fixes-main") == 0
    assert "guard_authorization" not in row() and "the diff guard reads other findings now" in capsys.readouterr().err


@pytest.mark.parametrize(("given", "now", "why"), [
    ({"main_failure": RED}, {}, ""),
    ({sonar_main.STATE: SONAR}, {}, ""),
    ({"main_failure": RED}, {"main_failure": {}}, "its head is new and no red main is recorded"),
    ({"main_failure": RED}, {"main_failure": {**RED, "databaseId": 99}}, "its head is new, and the mark was given for run 7, but main is red by run 99"),
    ({"main_failure": RED}, {"main_failure": {}, sonar_main.STATE: {**SONAR, "run": 7}}, "for run 7, but main is red by the Sonar ratings of run 7"),
    ({}, {"main_failure": RED}, "the mark was given for no recorded run, but main is red by run 7")])
def test_a_new_head_loses_the_authorization_and_is_the_repair_only_of_the_same_red_run(world, capsys, given, now, why):
    """The mark lets the PR merge on a red main: for another failure nobody said that this PR repairs it."""
    world["found"], repair = [], not why
    qd.update(**given)
    assert add(*AUTHORIZED, "--fixes-main", "--after", "811") == 0
    qd.update(**now)
    world["head"] = NEXT
    assert add("--expected-head", NEXT) == 0
    item, said = row(), capsys.readouterr()
    assert item["fixes_main"] is repair and item["guarded_head"] == NEXT
    assert "guard_authorization" not in item and "expected_head" not in item and item["after"] == []
    flag = " --fixes-main" if repair else ""
    assert f'it was given for {HEAD[:12]}, not for {NEXT[:12]}; read the diff, then: sm queue add 812{flag} --expected-head {NEXT} --authorize-guard "REASON"' in said.err
    assert ("no longer queued as the repair of main" in said.err) is not repair and why in said.err
    assert repair or f"{why}; if it is the repair: sm queue add 812 --fixes-main\n" in said.err
    assert ("812 keeps what it was queued with: --fixes-main\n" in said.out) is repair


def test_a_new_head_with_findings_is_refused_under_the_old_authorization(world, capsys):
    assert add(*AUTHORIZED) == 0
    world["head"] = NEXT
    assert add("--fixes-main") == 1
    assert row()["guarded_head"] == HEAD and "refused 812" in capsys.readouterr().err


def test_an_override_stays_at_its_head_and_ends_with_it(world, capsys):
    world["found"] = []
    assert add("--expected-head", HEAD, "--override", "merge-freeze", "--reason", "the fix of the freeze") == 0
    record = row()["override"]
    assert add("--fixes-main") == 0
    assert row()["override"] == record and row()["expected_head"] == HEAD
    world["head"] = NEXT
    assert add("--expected-head", NEXT) == 0
    assert "override" not in row() and "the override of merge-freeze is dropped" in capsys.readouterr().err


def test_the_run_a_mark_was_given_for_stays_with_it_at_the_same_head(world):
    """Queued again for another reason while another run is red: that is not a new word on what the PR repairs."""
    world["found"] = []
    qd.update(main_failure=RED)
    assert add("--fixes-main") == 0
    qd.update(main_failure={**RED, "databaseId": 99})
    assert add("--expected-head", HEAD) == 0
    assert row()["fixes_main"] and row()["fixes_run"] == "run 7"
    world["head"] = NEXT
    assert add("--expected-head", NEXT) == 0
    assert not row()["fixes_main"]
    assert add("--fixes-main") == 0
    assert row()["fixes_run"] == "run 99"


@pytest.mark.parametrize("change", ["drop", "findings"])
def test_an_authorization_that_goes_away_while_the_diff_is_read_lets_nothing_in(world, monkeypatch, capsys, change):
    """`sm queue drop` takes an authorization back. The add read it before, and saves after."""
    assert add(*AUTHORIZED) == 0
    capsys.readouterr()
    released = []
    monkeypatch.setattr(qd.direct, "release", lambda *a: released.append(a))

    def meanwhile(pr, head):
        data = qd.load()
        if change == "drop":
            data["items"] = []
        else:
            data["items"][0]["guard_authorization"]["digest"] = "other"
        qd.save(data)
        return ""

    monkeypatch.setattr(main_plan, "queue_gap", meanwhile)
    assert add("--expected-head", HEAD) == 1
    said = capsys.readouterr()
    assert "queued 812" not in said.out and not released
    assert "refused 812: the authorization in its queue entry went away while the diff was read; nothing queued" in said.err
    assert f'sm queue add 812 --expected-head {HEAD} --authorize-guard "REASON"' in said.err
    assert qd.load()["items"] == [] if change == "drop" else row()["guard_authorization"]["digest"] == "other"


def test_the_other_prs_of_the_same_command_are_queued(world, monkeypatch, capsys):
    assert add(*AUTHORIZED) == 0
    monkeypatch.setattr(qd, "guard_findings", lambda repo, number: (FINDING, "FLAG skip") if number == "812" else ([], "PASS"))
    monkeypatch.setattr(main_plan, "queue_gap", lambda pr, head: qd.save({**qd.load(), "items": []}) or "")
    assert qd.main(["add", "812", "813"]) == 1
    assert [i["key"] for i in qd.load()["items"]] == ["813"]
    assert "queued 813" in capsys.readouterr().out


@pytest.mark.parametrize(("now", "why"), [
    (RED, ""), ({**RED, "databaseId": 99}, "it was given for run 7, and main is red by run 99"), ({}, "it was given for run 7, and main is red by no recorded run")])
def test_an_override_of_a_red_main_stays_only_for_its_own_run(world, monkeypatch, capsys, now, why):
    world["found"] = []
    monkeypatch.setattr(main_red, "publication_problem", lambda repo, number: "")
    monkeypatch.setattr(qd, "main_red_jobs", lambda: {"run": 7, "sha": "d" * 40, "jobs": ["unit"]})
    qd.update(main_failure=RED)
    assert add(*OVERRIDE, "main-red", "--reason", "another part of the code") == 0
    qd.update(main_failure=now)
    assert add("--expected-head", HEAD, "--bead", "abc") == 0
    assert ("override" not in row()) is bool(why)
    again = f'; to give it again: sm queue add 812 --expected-head {HEAD} --override main-red --reason "REASON"' if now else ""  # none for a green main
    assert (f"the override of main-red is dropped: {why}{again}\n" in capsys.readouterr().err) is bool(why)


@pytest.mark.parametrize(("status", "stays"), [("queued", True), ("needs work", False)])
def test_an_override_stays_only_in_the_queue(world, capsys, status, stays):
    """A PR that left the queue may come back in another freeze, which the operator did not see."""
    world["found"] = []
    assert add(*OVERRIDE, "merge-freeze", "--reason", "the fix of the freeze") == 0
    qd.save({**qd.load(), "items": [{**row(), "status": status}]})
    assert add("--expected-head", HEAD) == 0
    assert ("override" in row()) is stays
    assert ("the override of merge-freeze is dropped: the PR had left the queue" in capsys.readouterr().err) is not stays


REVERT = {"key": "812", "repo": hzlib.CORE, "pr": "812", "after": [], "status": "queued", "detail": "auto-revert", "fixes_main": True, "revert_run": "7",
          "reviewed_head": "", "guarded_head": HEAD, "bead": ""}


@pytest.mark.parametrize(("words", "head", "both"), [
    (["--expected-head", HEAD], HEAD, True), (["--bead", "abc"], HEAD, True), (["--expected-head", NEXT], NEXT, False),
    (AUTHORIZED, HEAD, False), (["--after", "811"], HEAD, False)], ids=["again", "bead", "new head", "authorized", "after"])
def test_an_automatic_revert_keeps_its_mark_only_with_its_source_run(world, capsys, words, head, both):
    """The mark alone would arm the revert after the run it reverts had turned green."""
    world["found"], world["head"] = [], head
    record = {"pr": "812", "head": HEAD, "queued": True, "sha": "d" * 40, "attempt": 1}
    qd.save({**qd.load(), "items": [REVERT], "main_failure": RED, "auto_reverts": {"7": record}})
    assert add(*words) == 0
    assert (row()["fixes_main"], row().get("revert_run")) == ((True, "7") if both else (False, None))
    assert revert_recovery._same_queue(qd.load(), "7", record) is both  # sm still sees the revert as its own
    assert ("no longer queued as the repair of main" in capsys.readouterr().err) is not both


def test_a_review_that_ends_is_said_with_the_command_that_gives_it_again(world, capsys):
    world["found"] = []
    assert add("--fixes-main", "--reviewed", "review: R", "--reviewed-head", HEAD) == 0
    assert add(*AUTHORIZED) == 0
    assert not row()["reviewed_head"] and row()["fixes_main"]
    said = capsys.readouterr().err
    command = f'sm queue add 812 --fixes-main --reviewed "REVIEW" --reviewed-head {HEAD}'
    assert f"812: the independent review at {HEAD[:12]} is not kept; to give it again: {command}\n" in said
    assert qd.main(shlex.split(command)[2:]) == 0
    assert row()["reviewed_head"] == HEAD and row()["fixes_main"] and row()["guard_authorization"]["reason"] == "diff read"
    assert "is not kept" not in capsys.readouterr().err


def test_a_main_failure_lane_that_ends_is_said(world, capsys):
    lane = ["--diagnostics-main", "log more", "--reviewed", "review: R", "--diagnostic-head", HEAD]
    assert add(*lane) == 0
    assert add(*lane) == 0
    assert "is not kept" not in capsys.readouterr().err
    assert add("--fixes-main", "--reviewed", "review: R", "--reviewed-head", HEAD) == 0
    assert (f"--diagnostics-main with its review at {HEAD[:12]} is not kept; to give it again: "
            f'sm queue add 812 --diagnostics-main "PURPOSE" --diagnostic-head {HEAD} --reviewed "REVIEW"') in capsys.readouterr().err


def updated(world, head=NEXT):
    """What `sm pr update` does after its push: the new head adds nothing but main to the one before."""
    old, world["head"] = world["head"], head
    words, why = pr_update.requeue_argv(row(), "core", 812, head, True, old)
    assert not why
    return qd.main(["add", *words])


def test_an_update_takes_the_repair_over_with_the_run_it_was_given_for(world, capsys):
    """The queue updates by itself on a red main: then nobody says that the PR repairs what is red now."""
    world["found"] = []
    qd.update(main_failure=RED)
    assert add("--fixes-main", "--after", "811", "--bead", "abc") == 0
    qd.update(main_failure={**RED, "databaseId": 99})
    assert updated(world) == 0
    item = row()
    assert (item["fixes_main"], item["fixes_run"], item["guarded_head"], item["after"], item["bead"]) == (True, "run 7", NEXT, ["811"], "abc")
    assert "812 keeps what it was queued with: --fixes-main\n" in capsys.readouterr().out
    world["head"] = "e" * 40  # a change of the PR's own, queued without the flag
    assert add("--expected-head", "e" * 40) == 0
    assert not row()["fixes_main"] and "the mark was given for run 7, but main is red by run 99" in capsys.readouterr().err


def test_an_update_of_another_head_than_the_queued_one_takes_nothing_over(world):
    """A commit was pushed before the update: the entry stands at a head that this one adds more to than main."""
    world["found"] = []
    qd.update(main_failure=RED)
    assert add("--fixes-main") == 0
    qd.update(main_failure={**RED, "databaseId": 99})
    world["head"] = "e" * 40
    assert updated(world) == 0
    assert not row()["fixes_main"] and row()["guarded_head"] == NEXT


@pytest.mark.parametrize(("head", "revert"), [(HEAD, True), ("e" * 40, False)], ids=["its own", "another"])
def test_an_update_takes_an_automatic_revert_over_with_its_source_run(world, head, revert):
    world["found"] = []
    record = {"pr": "812", "head": head, "queued": True, "sha": "d" * 40, "attempt": 1}
    qd.save({**qd.load(), "items": [REVERT], "main_failure": {**RED, "databaseId": 99}, "auto_reverts": {"7": record}})
    assert updated(world) == 0
    assert row()["fixes_main"] and row()["revert_run"] == "7"
    assert qd.load()["auto_reverts"]["7"]["head"] == (NEXT if revert else head)
    assert revert_recovery._same_queue(qd.load(), "7", qd.load()["auto_reverts"]["7"]) is revert  # still sm's own, and still watched


@pytest.mark.parametrize(("run", "status", "detail", "why"), [
    (7, "queued", "", ""), (7, "needs work", f"head moved from {HEAD[:8]} after the diff guard read it; ship it again", ""),
    (99, "queued", "", "it was given for run 7, and main is red by run 99"), (7, "needs work", "2 checks failed", "the PR had left the queue")],
    ids=["same run", "seen by the loop", "another run", "out"])
def test_an_update_never_gives_an_override_for_another_run(world, monkeypatch, capsys, run, status, detail, why):
    world["found"], written = [], []
    monkeypatch.setattr(main_red, "publication_problem", lambda repo, number: "")
    monkeypatch.setattr(qd, "main_red_jobs", lambda: {"run": 7, "sha": "d" * 40, "jobs": ["unit"]})
    monkeypatch.setattr(qd.overrides, "audit", written.append)
    qd.update(main_failure=RED)
    assert add(*OVERRIDE, "main-red", "--reason", "another part of the code") == 0
    given = row()["override"]
    qd.save({**qd.load(), "items": [{**row(), "status": status, "detail": detail}], "main_failure": {**RED, "databaseId": run}})
    monkeypatch.setattr(qd, "main_red_jobs", lambda: pytest.fail("an update gives nothing anew"))
    assert updated(world) == 0
    if why:
        assert "override" not in row() and f"the override of main-red is dropped: {why}" in capsys.readouterr().err and written == [given]
        return
    record = row()["override"]
    assert (record["identities"], record["reason"]) == ({**given["identities"], "head": NEXT}, given["reason"])
    assert (record["carried_from"], record["given_at"], row()["expected_head"]) == (HEAD, given["at"], NEXT)
    assert main_red.record_applies(row()) and written == [given, record]
    assert add("--expected-head", NEXT, "--bead", "abc") == 0
    assert row()["override"] == record and len(written) == 2  # queued again at the same head: not carried a second time


def conflict(repo):
    """Main and the PR change the same place; somebody resolves it, with a line of his own."""
    repo.git("checkout", "--quiet", "main")
    repo.edit("app.py", "if x:\n    pass\n", "if x:\n    pass\n    main_line()\n")
    repo.commit("main touches the PR's spot")
    repo.git("checkout", "--quiet", "pr")
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("merge", "--quiet", "--no-ff", "main")
    (repo.path / "app.py").write_text("resolved = True\n")


def edited(repo):
    """A merge without a conflict, and a new file inside it."""
    repo.merge_main()
    repo.git("reset", "--quiet", "--hard", repo.reviewed)
    repo.git("merge", "--quiet", "--no-ff", "--no-commit", "main")
    (repo.path / "new.py").write_text("nobody = 'read this'\n")


def pushed_merge(repo, how):
    """What `sm pr update` pushed: the merge that it found with its own subject, after HOW, or its own clean one."""
    if how in (conflict, edited):
        how(repo)
        repo.commit(pr_update.SUBJECT)
    else:
        repo.merge_main()
    main, head = repo.git("rev-parse", "main"), repo.git("rev-parse", "HEAD")
    if how == "lost":  # the merge is right, but the commit that main was at is missing
        (repo.path / ".git" / "objects" / main[:2] / main[2:]).unlink()
    return main, pr_update.PrUpdated(repo=hzlib.CORE, number=812, worktree=str(repo.path), before=repo.reviewed, after=head, merged=True, pushed=True)


@pytest.mark.parametrize("mark", ["--fixes-main", "main-red", "merge-freeze"])
@pytest.mark.parametrize(("how", "why"), [
    (None, ""), (conflict, "(a conflict, resolved by hand)"), (edited, "is a hand-made merge: its tree is not the merge of"), ("lost", "cannot be read")],
    ids=["clean", "conflict", "edited", "unreadable"])
def test_a_merge_that_somebody_made_takes_no_mark_along(world, tmp_path, monkeypatch, capsys, mark, how, why):
    """Review B4: after a conflict sm asks for a merge commit with its own subject, and takes it over on the next run."""
    (tmp_path / "repo").mkdir()
    repo = Repo(tmp_path / "repo")
    world["found"], world["head"] = [], repo.reviewed
    monkeypatch.setattr(main_red, "publication_problem", lambda repo, number: "")
    monkeypatch.setattr(qd, "main_red_jobs", lambda: {"run": 7, "sha": "d" * 40, "jobs": ["unit"]})
    qd.update(main_failure=RED)
    given = [mark] if mark == "--fixes-main" else ["--expected-head", repo.reviewed, "--override", mark, "--reason", "another part of the code"]
    assert add(*given, "--bead", "abc", "--after", "811") == 0
    if mark == "--fixes-main":  # with the run it was given for, the repair stays at any new head
        qd.update(main_failure={**RED, "databaseId": 99})
    main, out = pushed_merge(repo, how)
    made = pr_update.by_hand(out, main)
    assert why in made and bool(made) is bool(why)
    words, refused = pr_update.requeue_argv(row(), "core", 812, out.after, True, out.before, made)
    world["head"] = out.after
    capsys.readouterr()
    assert not refused and qd.main(["add", *words]) == 0
    item, said = row(), capsys.readouterr().err
    assert (item["guarded_head"], item["bead"], item["after"], item["status"]) == (out.after, "abc", ["811"], "queued")
    assert bool(item.get("fixes_main") or item.get("override")) is not bool(why)
    if not why:
        assert "dropped" not in said and "no longer" not in said
        return
    (line,) = [line for line in said.splitlines() if "is dropped" in line or "no longer queued" in line]
    again = line.partition(": sm ")[2]
    assert f"({made})" in line and qd.main([word.replace("REASON", "another part of the code") for word in shlex.split(again)[1:]]) == 0
    assert row().get("fixes_main") or row()["override"]["gate"] == mark  # the command in the line gives it again


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 120), FileNotFoundError("git"), UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")])
def test_a_merge_that_cannot_be_compared_counts_as_made_by_hand(monkeypatch, error):
    def fails(*args):
        raise error

    monkeypatch.setattr(own_diff, "beyond_main", fails)
    out = pr_update.PrUpdated(repo=hzlib.CORE, number=812, worktree="/w", before=HEAD, after=NEXT)
    assert pr_update.by_hand(out, "c" * 40) == f"whether {NEXT[:8]} adds only main cannot be read ({type(error).__name__})"


def test_the_two_words_of_an_update_never_go_together(world, capsys):
    world["found"] = []
    assert add("--expected-head", HEAD, "--updated-from", NEXT, "--by-hand", "a hand-made merge") == 1
    assert "--updated-from is not for a person" in capsys.readouterr().err and not qd.load()["items"]


def test_an_override_whose_audit_line_cannot_be_written_is_not_carried(world, monkeypatch, capsys):
    world["found"] = []
    assert add(*OVERRIDE, "merge-freeze", "--reason", "the fix of the freeze") == 0
    monkeypatch.setattr(qd.overrides, "audit", lambda record: (_ for _ in ()).throw(OSError("full")))
    assert updated(world) == 1
    said = capsys.readouterr()
    assert row()["guarded_head"] == HEAD and "refused 812: the audit log cannot be written" in said.err and "queued 812" not in said.out.splitlines()[1:]


def test_the_repair_with_an_override_is_queued_again_after_a_merge_of_main(world):
    """`sm pr update` pushes first: were its own `sm queue add` refused, the PR would drop out of the queue."""
    world["found"] = []
    qd.update(main_failure=RED)
    assert add("--fixes-main", *OVERRIDE, "merge-freeze", "--reason", "the fix of the freeze") == 0
    assert updated(world) == 0
    assert row()["fixes_main"] and row()["override"]["identities"]["head"] == NEXT == row()["expected_head"]


def test_a_repair_whose_new_findings_are_refused_after_an_update_names_the_whole_command(world, capsys):
    world["found"] = []
    assert add("--fixes-main") == 0
    world["found"] = FINDING
    assert updated(world) == 1
    assert f'sm queue add 812 --fixes-main --expected-head {NEXT} --authorize-guard "REASON"' in capsys.readouterr().err


def test_only_an_update_says_which_head_it_started_from(world, capsys):
    world["found"] = []
    for words, why in ((["--updated-from", HEAD], "--updated-from is not for a person"), (["--expected-head", HEAD, "--updated-from", "abc"], "--updated-from is not for a person"),
                       (["--expected-head", HEAD, "--updated-from", HEAD, "813"], "takes exactly one PR")):
        assert add(*words) == 1
        assert why in capsys.readouterr().err and not qd.load()["items"]
    with pytest.raises(SystemExit):
        qd.main(["add", "--help"])
    assert "updated-from" not in capsys.readouterr().out


def test_an_override_is_not_pinned_by_the_head_of_a_main_failure_lane(world, capsys):
    assert add("--diagnostics-main", "log more", "--reviewed", "review: R", "--diagnostic-head", HEAD, *OVERRIDE, "merge-freeze", "--reason", "the fix of the freeze") == 1
    assert "is only the pin of --authorize-guard" in capsys.readouterr().err and not qd.load()["items"]


def test_a_review_without_a_head_does_not_replace_an_authorization_that_went_away(world, monkeypatch, capsys):
    """In Core only a review of the exact head lets findings pass, so this one passed by the entry too."""
    assert add(*AUTHORIZED) == 0
    monkeypatch.setattr(main_plan, "queue_gap", lambda pr, head: qd.save({**qd.load(), "items": []}) or "")
    assert add("--reviewed", "looked at it") == 1
    assert not qd.load()["items"] and "went away while the diff was read" in capsys.readouterr().err


@pytest.mark.parametrize("how", [["--updated-from", HEAD], ["--by-hand", "a hand-made merge"]])
def test_an_update_of_an_entry_that_was_dropped_meanwhile_queues_nothing(world, monkeypatch, capsys, how):
    """Review S9: `sm queue drop` while the new head is read, the last moment before the entry is written."""
    world["found"] = []
    assert add(*AUTHORIZED) == 0
    world["head"] = NEXT

    def base(repo, number):
        assert qd.main(["drop", "812"]) == 0
        return BASE

    monkeypatch.setattr(qd, "guard_base", base)
    assert add("--expected-head", NEXT, *how, "--authorize-guard", "diff read") == 1
    said = capsys.readouterr()
    assert not qd.load()["items"] and f"queued 812 at {NEXT[:8]}" not in said.out
    assert "refused 812: it left the queue while its new head was read; nothing queued. To queue it: sm queue add 812\n" in said.err


@pytest.mark.parametrize(("released", "how", "merges"), [
    (False, ["--updated-from", HEAD], False), (False, ["--by-hand", "a hand-made merge"], False),
    (True, ["--updated-from", HEAD], True), (True, ["--by-hand", "a hand-made merge"], False)])
def test_an_update_releases_no_pr_that_was_held_after_it_was_queued(world, monkeypatch, capsys, released, how, merges):
    """`sm ship --hold` stops a queued PR too. An update moves a release that a person gave for the old head, and gives none."""
    world["found"] = []
    store, clock = fake_providers().store, fake_providers().clock
    monkeypatch.setattr(direct, "running", lambda: (store, clock))
    monkeypatch.setattr(direct, "read", lambda repo, number: {"labels": [], "headRefName": "fix/x", "headRefOid": world["head"]})
    assert qd.main(["add", *AUTHORIZED, "sm", "9"]) == 0
    direct.hold(store, clock, hzlib.SM, HEAD, number=9)
    if released:
        direct.release(store, clock, hzlib.SM, 9, HEAD)
    world["head"] = NEXT
    assert qd.main(["add", "--expected-head", NEXT, *how, "--authorize-guard", "diff read", "sm", "9"]) == 0
    assert (direct.refusal(store, hzlib.SM, 9) == "") is merges
    assert ("; not merged: held by sm ship --hold" in capsys.readouterr().out) is not merges
    assert row()["guarded_head"] == NEXT


def test_a_dropped_pr_and_a_merged_one_give_nothing_on(world):
    world["found"] = []
    assert add(*AUTHORIZED, "--fixes-main") == 0
    assert qd.main(["drop", "812"]) == 0
    assert add("--expected-head", HEAD) == 0
    assert not row()["fixes_main"] and "guard_authorization" not in row()
    assert add(*AUTHORIZED, "--fixes-main") == 0
    qd.save({**qd.load(), "items": [{**row(), "status": "merged"}]})
    assert add("--expected-head", HEAD) == 0
    assert not row()["fixes_main"] and "guard_authorization" not in row()


def test_a_main_failure_lane_takes_the_place_of_the_repair(world):
    assert add("--fixes-main", *AUTHORIZED) == 0
    assert add("--diagnostics-main", "log more", "--reviewed", "review: R", "--diagnostic-head", HEAD) == 0
    assert row()["diagnostics_main"] == "log more" and not row()["fixes_main"] and row()["guard_authorization"]


@pytest.mark.parametrize("queued", [{}, {"reviewed_head": HEAD}])
def test_the_printed_command_can_be_typed_for_every_repository(world, tmp_path, queued):
    """`plugins #38` is the key of a row; `sm queue add` takes `plugins 38`."""
    command = auto_arm.authorize_command({"key": "plugins #38", "pr": "38", "guarded_head": HEAD, **queued})
    words = shlex.split(command)[3:]
    assert words[:2] == ["plugins", "38"]
    assert qd.main(["add", *words]) == 0
    item = json.loads((tmp_path / "queue.json").read_text())["items"][0]
    assert item["guard_authorization"]["head"] == HEAD and item["reviewed_head"] == queued.get("reviewed_head", "")
