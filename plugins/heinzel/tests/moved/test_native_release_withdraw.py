"""Release 0.9.77: `sm release resume V --withdraw --reason R` takes back an unpublished, untagged release, also after
its release PR opened and while its candidate runs; a pause before the release PR no longer leaves the local release
branch of the release checkout behind. A tag, a GitHub release, PyPI or a merged release PR refuses before any change."""

import json
import urllib.error
from types import SimpleNamespace

import pytest

VERSION = "1.2.4"
HEAD, OTHER = "c" * 40, "d" * 40
BRANCH = f"release/v{VERSION}"
REASON = "the owner holds this release to add scope"
WITHDRAW = [VERSION, "--withdraw", "--reason", REASON]


class World:
    """Fake GitHub, PyPI and release checkout: the typed replies the withdrawal proves from, and every write."""

    def __init__(self):
        self.tag = self.release = None
        self.branch = HEAD  # the remote branch head, or None
        self.prs = [{"number": 1116, "state": "OPEN", "headRefName": BRANCH, "headRefOid": HEAD}]
        self.pypi = 404
        self.active = [4242]  # candidate runs on the release branch that have not completed
        self.local, self.current, self.dirty = HEAD, BRANCH, ""
        self.writes, self.git = [], []

    def gh(self, *args):
        if args[:2] == ("api", "graphql") and any("updateRefs(" in arg for arg in args):
            self.writes.append(("delete-ref", next(arg for arg in args if arg.startswith("before="))))
            if self.branch is None or f"before={self.branch}" not in args:
                return 1, json.dumps({"errors": [{"message": "ref changed"}]})
            self.branch = None
            return 0, json.dumps({"data": {"updateRefs": {"clientMutationId": None}}})
        if args[0] == "api" and "/actions/runs?" in args[1]:
            runs = [{"id": run, "head_branch": BRANCH, "status": "in_progress"} for run in self.active] if "status=in_progress" in args[1] else []
            return 0, json.dumps({"total_count": len(runs), "workflow_runs": runs})
        if args[:2] == ("api", "graphql"):
            prs = [{"isCrossRepository": False, "baseRefName": "main", "autoMergeRequest": None} | pr for pr in self.prs]
            branch = None if self.branch is None else {"name": BRANCH, "target": {"oid": self.branch}}
            return 0, json.dumps({"data": {"repository": {"id": "fixture-repository", "ref": self.tag, "branch": branch,
                                                          "release": self.release, "pullRequests": {"nodes": prs}}}})
        self.writes.append(args)
        if args[:2] == ("pr", "close"):
            for pr in self.prs:
                pr["state"] = "CLOSED"
        return 0, ""

    def sleep(self, _seconds):
        self.active = []  # the cancelled runs complete

    def urlopen(self, url, **_kw):
        assert url == f"https://pypi.org/pypi/heinzel/{VERSION}/json"
        if isinstance(self.pypi, BaseException):
            raise self.pypi
        if self.pypi != 200:
            raise urllib.error.HTTPError(url, self.pypi, "reply", {}, None)
        return SimpleNamespace(__enter__=lambda self: self, __exit__=lambda *a: False)

    def run(self, argv, **_kwargs):
        self.git.append(argv)
        args = argv[3:]
        if args[0] == "ls-remote":
            return SimpleNamespace(returncode=0, stdout=f"{self.branch}\trefs/heads/{BRANCH}\n" if self.branch else "", stderr="")
        if args[:2] == ["rev-parse", "--verify"]:
            return SimpleNamespace(returncode=0 if self.local else 1, stdout=self.local + "\n", stderr="")
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return SimpleNamespace(returncode=0, stdout=self.current + "\n", stderr="")
        if args[0] == "status":
            return SimpleNamespace(returncode=0, stdout=self.dirty, stderr="")
        if args[0] == "switch":
            self.current = "main"
        if args[0] == "update-ref":
            assert args[:3] == ["update-ref", "-d", f"refs/heads/{BRANCH}"]
            if args[3] != self.local:
                return SimpleNamespace(returncode=1, stdout="", stderr="moved")
            self.local = ""
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class Reply:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@pytest.fixture
def rel(tool, home, monkeypatch, tmp_path):
    """A default-path release whose PR is open and whose candidate runs: the receipt pins the PR, the sentinel is set."""
    r = tool("hz-release")
    w = World()
    r.world = w
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(r.hzlib, "gh", w.gh)
    monkeypatch.setattr(r.hzlib, "sleep", w.sleep)
    monkeypatch.setattr(r.urllib.request, "urlopen", lambda url, **kw: w.urlopen(url, **kw) and Reply())
    monkeypatch.setattr(r.wire, "run", w.run)
    monkeypatch.setattr(r.wire, "release_dir", lambda: str(work))
    monkeypatch.setattr(r, "refuse_tag_on_main", lambda version, action: None)
    r.remember(version=VERSION)
    r.paths()[0].touch()
    r.remember(release_pr_opened={"pr": 1116, "head": HEAD, "at": "2026-12-08T15:04:58Z"})
    return r


def archives(rel):
    root = rel.dropped_dir()
    return sorted(root.glob("*.json")) if root.exists() else []


def untouched(rel):
    w = rel.world
    return (not w.writes and not any(argv[3] in ("switch", "update-ref") for argv in w.git) and rel.paths()[0].exists()
            and rel.state().get("version") == VERSION and archives(rel) == [])


def test_a_running_candidate_is_withdrawn_and_a_fresh_release_starts_clean(rel, capsys):
    assert rel.main(WITHDRAW) == 0
    w = rel.world
    comment = next(call for call in w.writes if call[:2] == ("pr", "comment"))
    assert REASON in comment[-1] and HEAD in comment[-1]
    kinds = [call[:2] for call in w.writes]
    assert kinds == [("pr", "comment"), ("run", "cancel"), ("pr", "close"), ("delete-ref", f"before={HEAD}")]
    assert ("run", "cancel", "4242", "-R", rel.CORE) in w.writes
    assert w.branch is None and w.local == "" and w.current == "main", "both branches are deleted at the recorded head"
    assert not rel.paths()[0].exists() and not rel.hzlib.merge_frozen(), "the freeze is lifted"
    assert rel.state() == {}, "a later resume starts from an empty receipt"
    record = json.loads(archives(rel)[0].read_text())["drop"]
    assert record["reason"] == f"withdraw: {REASON}" and record["evidence"]["branch_deleted_by_drop"]
    out = capsys.readouterr().out
    assert f"WITHDRAWN {VERSION}: release PR #1116 closed" in out and f"the local-only {BRANCH} was deleted at {HEAD}" in out


def test_a_release_owned_hold_is_removed_and_an_incident_sentinel_stays(rel, capsys):
    rel.paths()[0].write_text("incident: main is broken")
    rel.acquire_snapshot_freeze(VERSION)
    hold = rel.snapshot_hold_path()
    assert rel.main(WITHDRAW) == 0
    assert not hold.exists() and rel.paths()[0].read_text() == "incident: main is broken"
    assert "other merge holds remain" in capsys.readouterr().out


def test_a_receipt_that_records_an_operator_override_is_still_before_the_tag(rel):
    rel.remember(overrides=[{"gate": "settle-timeout", "reason": "the macOS queue is slow today", "identities": {"version": VERSION, "pr": 1116}}])
    assert rel.main(WITHDRAW) == 0 and rel.state() == {}
    assert json.loads(archives(rel)[0].read_text())["overrides"][0]["gate"] == "settle-timeout", "the archive keeps the record"


def test_an_incident_freeze_of_the_default_path_is_kept(rel, capsys):
    rel.paths()[0].write_text("incident: main is broken")
    assert rel.main(WITHDRAW) == 0
    assert rel.paths()[0].exists() and "an incident freeze" in capsys.readouterr().out and rel.state() == {}


@pytest.mark.parametrize("change, unmet", [
    (lambda w: setattr(w, "tag", {"name": f"v{VERSION}"}), "tag v1.2.4 exists"),
    (lambda w: setattr(w, "release", {"tagName": f"v{VERSION}"}), "GitHub release v1.2.4 exists"),
    (lambda w: setattr(w, "pypi", 200), "is on PyPI"),
    (lambda w: setattr(w, "pypi", urllib.error.URLError("offline")), "cannot prove 1.2.4 is absent from PyPI"),
    (lambda w: w.prs[0].update(state="MERGED"), "is merged"),
    (lambda w: w.prs[0].update(headRefOid=OTHER), "not the exact eligible release PR"),
    (lambda w: setattr(w, "branch", OTHER), "does not point to the exact candidate"),
    (lambda w: setattr(w, "local", OTHER), "is not at the recorded candidate head"),
    (lambda w: setattr(w, "dirty", " M CHANGELOG.md\n"), "release checkout is dirty"),
])
def test_a_published_or_differing_release_refuses_before_any_change(rel, capsys, change, unmet):
    change(rel.world)
    assert rel.main(WITHDRAW) == 1
    assert unmet in capsys.readouterr().err and untouched(rel)


def test_a_receipt_past_the_tag_or_of_another_release_refuses(rel, capsys):
    rel.remember(pypi_dispatched="2026-12-08T16:00:00Z")
    assert rel.main(WITHDRAW) == 1 and "steps after the tag" in capsys.readouterr().err and untouched(rel)
    rel.write_state({"version": "1.2.3"})
    assert rel.main(WITHDRAW) == 1 and "not the unfinished 1.2.4" in capsys.readouterr().err


def test_a_withdrawal_that_stopped_while_runs_were_still_active_continues_with_the_same_command(rel, monkeypatch, capsys):
    monkeypatch.setattr(rel, "WITHDRAW_SETTLE", -1)
    monkeypatch.setattr(rel.hzlib, "sleep", lambda _seconds: None)
    assert rel.main(WITHDRAW) == 1 and "timed out" in capsys.readouterr().err
    assert rel.paths()[0].exists() and rel.world.branch == HEAD, "the freeze and the branch stay until the runs are gone"
    rel.world.active = []
    assert rel.main(WITHDRAW) == 0 and rel.state() == {} and not rel.paths()[0].exists() and rel.world.local == ""


def test_a_withdrawal_whose_drop_already_deleted_the_branch_finishes(rel):
    w = rel.world
    w.prs[0]["state"], w.branch, w.active = "CLOSED", None, []
    rel.remember(drop_attempt={"pr": 1116, "head": HEAD})
    assert rel.main(WITHDRAW) == 0 and rel.state() == {} and w.local == ""
    assert w.writes == [], "nothing is commented, cancelled, closed or deleted twice"


def test_a_cut_that_never_pushed_is_withdrawn_with_its_local_branch(rel, capsys):
    w = rel.world
    w.prs, w.branch, w.active = [], None, []
    rel.write_state({"version": VERSION})
    assert rel.main(WITHDRAW) == 0
    assert w.writes == [] and w.local == "" and not rel.paths()[0].exists() and rel.state() == {}
    assert "it had no release PR or remote branch" in capsys.readouterr().out


def test_withdraw_needs_a_reason_and_no_other_action(rel):
    with pytest.raises(SystemExit):
        rel.main([VERSION, "--withdraw"])
    with pytest.raises(SystemExit):
        rel.main([*WITHDRAW, "--pause"])
    with pytest.raises(SystemExit):
        rel.main(["patch", "--withdraw", "--reason", REASON])
    assert rel.main([VERSION, "--withdraw", "--reason", "short"]) == 1 and untouched(rel)


def test_pause_names_the_withdrawal_once_the_release_pr_is_open(rel, capsys):
    assert rel.main([VERSION, "--pause"]) == 1
    assert f"sm release resume {VERSION} --withdraw --reason TEXT" in capsys.readouterr().err and untouched(rel)


# ----------------------------------------------------------------------------- pause: the local-only branch
@pytest.fixture
def cut(rel):
    """A cut stopped before its push and then held: a bare receipt, the sentinel, and the local branch checked out."""
    w = rel.world
    w.prs, w.branch, w.active = [], None, []
    rel.paths()[0].unlink()
    rel.write_state({"version": VERSION})
    rel.paths()[0].touch()  # the driver writes the receipt, then sets the freeze
    return rel


def test_pause_before_the_release_pr_deletes_the_local_only_branch_at_its_head(cut, capsys):
    assert cut.main([VERSION, "--pause"]) == 0
    w = cut.world
    assert w.local == "" and w.current == "main" and ["git", "-C", cut.wire.release_dir(), "update-ref", "-d", f"refs/heads/{BRANCH}", HEAD] in w.git
    out = capsys.readouterr().out
    assert f"PAUSED {VERSION}" in out and f"the local-only {BRANCH} was deleted at {HEAD}" in out
    assert cut.state() == {"version": VERSION}, "the receipt stays: the original command resumes it"


def test_a_pause_by_an_older_tool_is_cleaned_up_by_pausing_again(cut, capsys):
    cut.paths()[0].unlink()
    assert cut.main([VERSION, "--pause"]) == 0
    assert cut.world.local == "" and "(already)" in capsys.readouterr().out


def test_pause_of_a_release_owned_hold_deletes_the_local_only_branch_too(cut, capsys):
    cut.paths()[0].unlink()
    cut.acquire_snapshot_freeze(VERSION)
    assert cut.main([VERSION, "--pause"]) == 0
    assert cut.world.local == "" and not cut.snapshot_hold_path().exists()
    assert f"the local-only {BRANCH} was deleted at {HEAD}" in capsys.readouterr().out


@pytest.mark.parametrize("change, kept", [
    (lambda w: setattr(w, "dirty", " M CHANGELOG.md\n"), "the checkout is dirty or unreadable"),
    (lambda w: setattr(w, "local", "not-a-sha"), "its head cannot be read"),
])
def test_pause_keeps_a_local_branch_it_cannot_prove_and_says_so(cut, capsys, change, kept):
    change(cut.world)
    assert cut.main([VERSION, "--pause"]) == 0
    assert cut.world.local and kept in capsys.readouterr().out and not any("update-ref" in argv for argv in cut.world.git)


def test_the_local_branch_is_kept_when_the_remote_has_it_or_it_moved(cut):
    w = cut.world
    w.branch = HEAD
    assert "the remote branch exists" in cut.remove_local_release_branch(VERSION) and w.local == HEAD
    w.branch = None
    assert "not the recorded head" in cut.remove_local_release_branch(VERSION, OTHER) and w.local == HEAD
    w.local = ""
    assert cut.remove_local_release_branch(VERSION) == ""


@pytest.mark.parametrize("close", [True, False])
def test_drop_removes_only_the_local_candidate_proven_by_the_closed_pr(rel, capsys, close):
    w = rel.world
    w.active = []
    w.prs[0]["state"] = "CLOSED"
    if not close:
        w.branch = None
    assert rel.main([VERSION, "--drop-candidate", "--reason", REASON] + (["--close-pr"] if close else [])) == 0
    assert archives(rel) and w.branch is None and w.local == "" and w.current == "main"
    assert w.git[-1][3:] == ["update-ref", "-d", f"refs/heads/{BRANCH}", HEAD]
    assert f"the local-only {BRANCH} was deleted at {HEAD}" in capsys.readouterr().out


@pytest.mark.parametrize("change", ["dirty", "moved", "remote", "unpinned"])
def test_drop_preserves_local_work_without_all_the_proofs(rel, change, capsys):
    w = rel.world
    w.active, w.branch, w.prs[0]["state"] = [], None, "CLOSED"
    if change == "dirty":
        w.dirty = " M README.md"
    if change == "moved":
        w.local = OTHER
    if change == "remote":
        run = w.run

        def returned(argv, **kwargs):
            if argv[3] == "ls-remote":
                w.branch = HEAD
            return run(argv, **kwargs)

        rel.wire.run = returned
    if change == "unpinned":
        rel.write_state({"version": VERSION})
    assert rel.main([VERSION, "--drop-candidate", "--reason", REASON]) == 0
    assert archives(rel) and w.local and w.current == BRANCH
    assert not any(argv[3] in ("switch", "update-ref") for argv in w.git)
    if change != "unpinned":
        assert "was kept" in capsys.readouterr().out


def test_drop_preserves_a_replacement_local_branch_even_after_the_initial_proof(rel, capsys, monkeypatch):
    w = rel.world
    w.active, w.branch, w.prs[0]["state"] = [], None, "CLOSED"
    run = w.run

    def moved(argv, **kwargs):
        if argv[3] == "update-ref":
            w.local = OTHER
        return run(argv, **kwargs)

    monkeypatch.setattr(rel.wire, "run", moved)
    assert rel.main([VERSION, "--drop-candidate", "--reason", REASON]) == 0
    assert w.local == OTHER and "moved off" in capsys.readouterr().out
