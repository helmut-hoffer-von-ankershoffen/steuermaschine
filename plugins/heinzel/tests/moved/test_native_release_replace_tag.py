"""`sm release resume X.Y.Z --replace-tag --reason R` (0.9.83: Publish failed after the tag, nothing published).

The owner's standing authorization of 28 November 2026: record the original tag, run a fresh first-attempt candidate of
current main, merge exactly its tested tree, let Core's Release tag run replace the expected old tag object, verify it,
then continue the normal tail. A fake GitHub and release checkout drive every refusal and the happy path."""

import io
import json
import subprocess
import zipfile
from types import SimpleNamespace

import pytest
import release_rows
from moved_support import through_sm

from steuermaschine import fetching
from steuermaschine.engine import Refuse
from steuermaschine.testing import FakeCommands
from steuermaschine_heinzel.native.release_lib import replace_tag as rt

WRITE_NOTES = rt.write_notes  # the fixture fakes it; its own test runs the real one

V, TAG = "1.2.3", "v1.2.3"
OBJ, OLD, NEW_OBJ, MERGE = "1" * 40, "2" * 40, "3" * 40, "4" * 40
BASE, HEAD, TREE, ORIGINAL_HEAD = "5" * 40, "6" * 40, "7" * 40, "8" * 40
OTHER = "9" * 40
FAILED, RUN, PUBLISHER, PR, ORIGINAL_PR = 48702852601, 4242, 5151, 1180, 1169
REASON = "signing refused our VM runners; fixed by #1170"
BRANCH = f"release/{TAG}"


class World:
    """GitHub, PyPI and the release checkout as the route sees them."""

    def __init__(self):
        self.tag = (OBJ, "tag", OLD)
        self.replace_on_merge = (NEW_OBJ, "tag", MERGE)  # what Core's Release tag run makes of the tag
        self.releases, self.pypi, self.app, self.marker, self.tail_run = [], False, False, None, None
        self.tag_runs = [{"id": FAILED, "status": "completed", "conclusion": "failure", "html_url": "https://x/run"}]
        self.preflight_refusal = None
        self.main = BASE
        self.local, self.current, self.remote, self.dirty = ORIGINAL_HEAD, BRANCH, "", ""
        self.local_tag = (OBJ, OLD)  # the release checkout's own vX: a plain fetch never moves it
        self.tag_fetch = None  # None: a fetch brings GitHub's tag; else the (object, commit) it leaves
        self.open = []
        self.pr = {"state": "OPEN", "headRefOid": HEAD, "mergeCommit": None}
        self.attempt = {"status": "completed", "conclusion": "success"}
        self.evidence = {"schema": 1, "event": "pull_request", "run_id": RUN, "run_attempt": 1, "head": HEAD, "base": BASE, "tree": TREE}
        self.merge_tree, self.merge_parents = TREE, [BASE]
        self.publisher = {"id": PUBLISHER, "status": "completed", "conclusion": "success", "head_sha": MERGE, "head_branch": "main",
                          "event": "push", "path": ".github/workflows/release-tag.yml", "repository": {"full_name": None}}
        self.retag = None  # default: the record of the replacement of OBJ
        self.message = None
        self.train_result = None
        self.calls, self.git, self.published, self.trains = [], [], [], []

    # -- GitHub
    def tag_now(self):
        return self.replace_on_merge if self.pr["state"] == "MERGED" and self.replace_on_merge else self.tag

    def ghj(self, *a, default=None):
        self.calls.append(("ghj", *a))
        path = a[1] if len(a) > 1 else ""
        obj, kind, commit = self.tag_now()
        if a[0] == "api" and path.endswith(f"git/ref/tags/{TAG}"):
            return {"object": {"sha": obj, "type": kind}}
        if a[0] == "api" and "/git/tags/" in path:
            message = self.message if self.message is not None else (
                f"{TAG}\n\nReplaces tag object {OBJ} (commit {OLD}) after failed release run {FAILED}; nothing of it was published.\n")
            return {"object": {"type": "commit", "sha": commit}, "message": message}
        if a[0] == "api" and release_rows.asks_releases(path, a):
            found = release_rows.answer([{"id": 7, **row} for row in self.releases], a[1:])
            return default if found is None else found
        if a[:2] == ("pr", "list"):
            return self.open
        if a[:2] == ("pr", "view"):
            return dict(self.pr)
        if a[0] == "api" and "release-tag.yml/runs?head_sha=" + MERGE in path:
            return {"workflow_runs": [self.publisher] if self.pr["state"] == "MERGED" else []}
        if a[0] == "api" and path.endswith(f"runs/{PUBLISHER}/artifacts"):
            return {"artifacts": [{"name": "release-retag", "id": 77}]}
        return default

    def gh(self, *a):
        self.calls.append(("gh", *a))
        if a[:2] == ("api", f"repos/{self.core}/commits/main"):
            return 0, self.main + "\n"
        if a[0] == "api" and f"repos/{self.plugins}/" in a[1]:
            found = self.app and (a[1].endswith(f"app-{TAG}"))
            return (0, "{}") if found else (1, '{"message":"Not Found","status":"404"}')
        if a[:2] == ("api", f"repos/{self.core}"):
            return 0, "R_core\n"
        if a[:2] == ("pr", "close"):
            self.open = []
        return 0, ""

    def paginated(self, endpoint, key):
        assert f"head_sha={OLD}" in endpoint and key == "workflow_runs"
        return self.tag_runs

    def api(self, endpoint):
        if endpoint.endswith(f"pulls/{PR}"):
            return {"state": "open" if self.pr["state"] == "OPEN" else "closed", "draft": False, "title": f"chore(release): {TAG}",
                    "head": {"sha": HEAD, "ref": BRANCH, "repo": {"full_name": self.core}},
                    "base": {"ref": "main", "sha": self.main}, "auto_merge": None}
        if endpoint.endswith(f"commits/{MERGE}"):
            return {"parents": [{"sha": p} for p in self.merge_parents], "commit": {"tree": {"sha": self.merge_tree},
                                                                                     "message": f"chore(release): {TAG} (#{PR})\n\nnotes"}}
        raise AssertionError(endpoint)

    def candidate_api(self, path):
        if "runs?head_sha=" in path:
            return {"workflow_runs": [{"id": RUN, "head_sha": HEAD}] if self.attempt else []}
        assert path == f"actions/runs/{RUN}/attempts/1"
        return dict(self.attempt)

    # -- the release checkout
    def run(self, argv, **kwargs):
        self.git.append(list(argv))
        if argv[0] == "gh":  # the release-retag artifact
            record = self.retag if self.retag is not None else {
                "schema": 1, "tag": TAG, "replaced_object": OBJ, "replaced_commit": OLD, "failed_run": FAILED, "commit": MERGE}
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("release-retag.json", json.dumps(record))
            return SimpleNamespace(returncode=0, stdout=buffer.getvalue(), stderr=b"")
        args = argv[3:]
        out, code = "", 0
        if args[:3] == ["rev-parse", "--verify", "-q"] and args[3].startswith("refs/tags/"):
            out = self.local_tag[1] if args[3].endswith("^{commit}") else self.local_tag[0]
        elif args[:3] == ["rev-parse", "--verify", "-q"]:
            out, code = (self.local, 0) if self.local else ("", 1)
        elif args[0] == "fetch" and args != ["fetch", "-q", "origin"]:
            assert args == ["fetch", "--no-tags", "origin", f"+refs/tags/{TAG}:refs/tags/{TAG}"]
            self.local_tag = self.tag_fetch or (self.tag_now()[0], self.tag_now()[2])
        elif args[:2] == ["rev-parse", "--abbrev-ref"]:
            out = self.current
        elif args == ["rev-parse", "HEAD"]:
            out = HEAD if self.current == BRANCH else self.main
        elif args[:1] == ["rev-list"]:
            out = f"{args[-1]} {self.main if args[-1] == HEAD else OTHER}"
        elif args[0] == "status":
            out = self.dirty
        elif args[0] == "ls-remote":
            out = f"{self.remote}\trefs/heads/{BRANCH}" if self.remote else ""
        elif args[:2] == ["switch", "-q"]:
            self.current = "main" if args[2] == "main" else args[3]
            if args[2] == "-c":
                self.local = HEAD
        elif args[0] == "checkout":
            self.dirty = ""
        elif args[0] == "update-ref":
            assert args[3] == self.local, "a branch is deleted only at its exact head"
            self.local = ""
        return SimpleNamespace(returncode=code, stdout=out + "\n" if out else "", stderr="")


@pytest.fixture
def rel(tool, home, monkeypatch, tmp_path):
    r = tool("hz-release")
    w = World()
    w.core, w.plugins = r.CORE, r.PLUGINS
    w.publisher["repository"]["full_name"] = r.CORE
    r.world, r.seen = w, []
    monkeypatch.setattr(r.hzlib, "gh", w.gh)
    monkeypatch.setattr(r.hzlib, "ghj", w.ghj)
    monkeypatch.setattr(r.hzlib, "sleep", lambda seconds: None)
    monkeypatch.setattr(r.hzlib, "main_release_gate", lambda tip: {"verdict": "ok", "why": f"green at {tip[:8]}"})
    monkeypatch.setattr(r.wire, "run", w.run)
    monkeypatch.setattr(r.wire, "release_dir", lambda: str(tmp_path / "work"))
    monkeypatch.setattr(r, "has_tag", lambda repo, tag: bool(w.tag_now()[0]))
    monkeypatch.setattr(r, "verify_drop_unpublished_on_pypi",
                        lambda version: (_ for _ in ()).throw(r.Stop(f"drop refused: heinzel {version} is on PyPI" if w.pypi is True else "cannot prove"))
                        if w.pypi else None)
    monkeypatch.setattr(r, "hosted_marker", lambda tag: w.marker)
    monkeypatch.setattr(r, "hosted_tail_run", lambda version: w.tail_run)
    monkeypatch.setattr(r, "rejection_guard", lambda version: None)
    monkeypatch.setattr(r, "refuse_tag_on_main", lambda version, action: None)
    monkeypatch.setattr(r, "disarm_core_auto_merge", lambda: r.seen.append("disarm"))
    monkeypatch.setattr(r, "main_tip_green", lambda: True)
    monkeypatch.setattr(r.release_notes_audit, "audit", lambda work, base: [])
    monkeypatch.setattr(r, "release_core", lambda version, intro, timeout, snapshot, **k: r.seen.append(("tail", version, k)) or 0)
    monkeypatch.setattr(r, "delete_drop_ref", lambda repo, ref, sha: r.seen.append(("delete", ref, sha)) or setattr(w, "remote", ""))
    monkeypatch.setattr(r, "verify_opened_release_pr", lambda tag, head, number, expected_base="": number)
    monkeypatch.setattr(r.release_candidate_policy, "_api", w.candidate_api)
    monkeypatch.setattr(r.release_candidate_policy, "verify_pr", lambda number, *a, **k: dict(w.evidence))
    monkeypatch.setattr(rt.core_policy, "at_commit_api", lambda get, head: SimpleNamespace(workflow_runs="actions/workflows/ci.yml/runs"))
    monkeypatch.setattr(rt.rejection, "paginated", w.paginated)
    monkeypatch.setattr(rt.rejection, "api", w.api)
    monkeypatch.setattr(rt, "write_notes", lambda r_, work, version: r.seen.append("notes"))
    monkeypatch.setattr(rt.recovery_pr, "local", lambda work, version, old, base, head: r.seen.append(("local", old, base, head)))
    monkeypatch.setattr(rt.recovery_pr, "remote", lambda version, old, pr, base, head, pushed: r.seen.append(("remote", pr, pushed)))

    def preflight(version, obj, commit, failed):
        r.seen.append(("preflight", w.tag_now()[0]))
        if w.preflight_refusal:
            raise Refuse(w.preflight_refusal)
        assert (obj, commit, failed) == (OBJ, OLD, FAILED)

    monkeypatch.setattr(rt.recovery_preflight, "verify", preflight)

    def publish(work, tag, head, *, recovery_guard, recovery_base):
        recovery_guard(False)
        w.remote = head
        recovery_guard(True)
        w.open = [{"number": PR, "headRefOid": head, "isCrossRepository": False}]
        w.published.append((tag, head, recovery_base))
        return PR

    monkeypatch.setattr(r, "publish_release_pr", publish)

    def train(repo, pr, **options):
        w.trains.append(options)
        if w.train_result is not None:
            return w.train_result
        if not options["pre_merge_guard"]():
            return False, "main evidence changed or unavailable after waits; reassessment required"
        w.pr.update(state="MERGED", mergeCommit={"oid": MERGE})
        w.open = []
        return True, HEAD[:8]

    monkeypatch.setattr(r.hzlib, "load", lambda name: SimpleNamespace(train=train))
    r.remember(version=V, release_pr_opened={"pr": ORIGINAL_PR, "head": ORIGINAL_HEAD, "at": "2026-12-11T02:17:43Z"},
               candidate_ci={"run_id": 48696985562, "head": ORIGINAL_HEAD}, freeze_lifted_at="2026-12-11T03:03:21Z")
    return r


def replace(rel, *extra):
    return rel.main([V, "--replace-tag", "--reason", REASON, "--candidate-gate", *extra])


def record(rel):
    return rel.state().get(rt.FIELD)


def freeze(rel):
    return rel.paths()[0]


# ----------------------------------------------------------------------------- happy path
def test_the_tag_is_replaced_after_a_first_attempt_candidate_and_the_tail_continues(rel, capsys):
    w = rel.world
    assert replace(rel) == 0
    data = rel.state()
    original = data[rt.FIELD]["original"]
    assert original | {} == {"tag": TAG, "tag_object": OBJ, "commit": OLD, "failed_run": FAILED, "failed_run_url": "https://x/run",
                             "pr": ORIGINAL_PR, "release_pr_opened": {"pr": ORIGINAL_PR, "head": ORIGINAL_HEAD, "at": "2026-12-11T02:17:43Z"},
                             "candidate_ci": {"run_id": 48696985562, "head": ORIGINAL_HEAD}}
    assert data[rt.FIELD]["reason"] == REASON
    assert data[rt.FIELD]["replaced"]["tag_object"] == NEW_OBJ and data[rt.FIELD]["replaced"]["publisher_run"] == PUBLISHER
    assert data[rt.FIELD]["merge"] == MERGE
    assert data["release_pr_opened"]["pr"] == PR and data["release_pr_opened"]["head"] == HEAD
    assert data["candidate_ci"] == w.evidence, "the tail's signing approval binds the tested replacement head"
    assert w.published == [(TAG, HEAD, BASE)]
    assert ("delete" not in str(rel.seen)) and w.local == HEAD and w.current == BRANCH, "the original local branch was cleared at its head"
    guard = w.trains[0]
    assert guard["expected_head"] == HEAD and guard["immutable_recovery"] and guard["immediate_merge"] and guard["ignore_freeze"]
    # the last preflight before the merge still saw the recorded old object: compare and swap
    assert [s for s in rel.seen if isinstance(s, tuple) and s[0] == "preflight"][-1] == ("preflight", OBJ)
    assert not freeze(rel).exists() and data[rt.FIELD]["froze"] is False
    assert rel.seen[-1] == ("tail", V, {"candidate_gate": True})
    assert w.local_tag == (NEW_OBJ, MERGE), "the release checkout holds the replaced tag before the tail reads it"
    out = capsys.readouterr().out
    assert "replaced: tag object 333333333333 on the merge 444444444444" in out
    assert "the release checkout's v1.2.3 is the replacement 333333333333 on 444444444444" in out


def test_a_release_checkout_left_on_the_old_tag_is_fetched_on_the_next_run(rel):
    w = rel.world
    assert replace(rel) == 0
    w.local_tag = (OBJ, OLD)  # replaced by an sm without the fetch (0.9.83)
    rel.seen.clear()
    assert replace(rel) == 0
    assert w.local_tag == (NEW_OBJ, MERGE) and rel.seen == [("tail", V, {"candidate_gate": True})]


def test_a_release_checkout_still_on_another_tag_after_the_fetch_stops_before_the_tail(rel, capsys):
    rel.world.tag_fetch = (OBJ, OLD)
    assert replace(rel) == 1
    assert "the release checkout's v1.2.3 is 111111111111 after the fetch, not the verified replacement" in capsys.readouterr().err
    assert ("tail", V, {"candidate_gate": True}) not in rel.seen


def test_the_same_command_after_success_changes_nothing_and_resumes_the_tail(rel):
    assert replace(rel) == 0
    w = rel.world
    before = (len(w.published), len(w.trains), rel.state())
    rel.seen.clear()
    assert replace(rel) == 0
    assert (len(w.published), len(w.trains)) == before[:2]
    assert rel.state() == before[2]
    assert rel.seen == [("tail", V, {"candidate_gate": True})]


def test_a_stop_while_the_candidate_runs_resumes_without_a_second_candidate(rel):
    w = rel.world
    w.attempt = {"status": "in_progress", "conclusion": None}
    assert replace(rel, "--timeout", "0") == 1
    assert w.published == [(TAG, HEAD, BASE)] and freeze(rel).exists(), "the freeze holds main at the candidate's base"
    assert record(rel)["candidate"]["pr"] == PR
    w.attempt = {"status": "completed", "conclusion": "success"}
    assert replace(rel) == 0
    assert len(w.published) == 1 and record(rel)["merge"] == MERGE and not freeze(rel).exists()


def test_a_merge_that_the_train_did_not_confirm_is_read_back(rel):
    w = rel.world
    w.train_result = (False, "merge state unknown")
    assert replace(rel) == 1 and record(rel).get("merged_pr") is None
    w.pr.update(state="MERGED", mergeCommit={"oid": MERGE})  # it merged after all
    assert replace(rel) == 0 and record(rel)["merge"] == MERGE


def test_the_default_path_waits_for_a_green_main_tip(rel, monkeypatch):
    calls = []
    monkeypatch.setattr(rel, "main_tip_green", lambda: calls.append("tip") or True)
    assert rel.main([V, "--replace-tag", "--reason", REASON]) == 0
    assert calls and rel.seen[-1] == ("tail", V, {"candidate_gate": False})


def test_the_train_gate_is_judged_afresh(rel, monkeypatch):
    monkeypatch.setattr(rel.hzlib, "main_release_gate", lambda tip: {"verdict": "refuse", "why": "UNKNOWN failure on main"})
    assert replace(rel) == 1
    assert rel.world.published == [] and record(rel)["original"]["tag_object"] == OBJ


# ----------------------------------------------------------------------------- refusals before any change
@pytest.mark.parametrize("change, said", [
    (lambda w: w.releases.append({"tag_name": TAG, "draft": False}), "the GitHub release"),
    (lambda w: w.releases.append({"tag_name": TAG, "draft": True}), "the GitHub release (draft)"),
    (lambda w: setattr(w, "pypi", True), "PyPI"),
    (lambda w: setattr(w, "app", True), "the Standard app"),
    (lambda w: setattr(w, "marker", {"version": V, "accepted": False}), "an acceptance marker"),
    (lambda w: setattr(w, "tail_run", {"databaseId": 1}), "a hosted release tail run"),
])
def test_a_version_on_any_surface_is_refused_and_keeps_its_tag(rel, capsys, change, said):
    change(rel.world)
    assert replace(rel) == 1
    err = capsys.readouterr().err
    assert said in err and "ship the fix as a new version" in err
    assert record(rel) is None and rel.world.published == [] and not freeze(rel).exists()


def test_an_ios_build_of_the_version_is_a_published_surface(rel, capsys):
    path = rt.ios.receipt_dir(rt.statedir.root()) / f"v{V}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": V, "build": "40"}))
    assert replace(rel) == 1 and "an iOS build" in capsys.readouterr().err and record(rel) is None


def test_an_unreadable_pypi_is_no_proof_either_way(rel, capsys):
    rel.world.pypi = "unreadable"
    err = (replace(rel), capsys.readouterr().err)[1]
    assert "cannot prove heinzel 1.2.3 is absent from PyPI" in err and "new version" not in err and record(rel) is None


def test_an_acceptance_in_the_receipt_is_a_published_surface(rel, capsys):
    rel.remember(acceptance_run=99)
    assert replace(rel) == 1 and "an acceptance marker" in capsys.readouterr().err


@pytest.mark.parametrize("change, said", [
    (lambda w: setattr(w, "tag", ("", "", "")), "does not exist"),
    (lambda w: setattr(w, "tag", (OLD, "commit", OLD)), "lightweight"),
    (lambda w: w.tag_runs.__setitem__(0, w.tag_runs[0] | {"status": "in_progress", "conclusion": None}), "still running"),
    (lambda w: w.tag_runs.append({"id": 7, "status": "completed", "conclusion": "failure"}), "2 failed release runs"),
    (lambda w: w.tag_runs.__setitem__(0, w.tag_runs[0] | {"conclusion": "success"}), "0 failed release runs"),
    (lambda w: setattr(w, "preflight_refusal", "active producer 1 prevents an unambiguous recovery observation"), "active producer"),
])
def test_anything_but_one_terminal_failed_producer_of_an_annotated_tag_refuses(rel, capsys, change, said):
    change(rel.world)
    assert replace(rel) == 1
    assert said in capsys.readouterr().err
    assert record(rel) is None and rel.world.published == [] and not freeze(rel).exists()


def test_another_unfinished_release_is_another_writer(rel, capsys):
    rel.global_receipt().write_text(json.dumps({"version": "1.2.4"}))
    # the replaced release is past its tag: its own receipt, the next one is unfinished in the global one
    tail = rel.tail_receipt(V)
    tail.parent.mkdir(parents=True, exist_ok=True)
    tail.write_text(json.dumps({"version": V, "release_pr_opened": {"pr": ORIGINAL_PR, "head": ORIGINAL_HEAD, "at": "x"}}))
    assert replace(rel) == 1
    assert "release 1.2.4 is unfinished" in capsys.readouterr().err and rel.world.published == []


def test_a_receipt_of_another_or_a_finished_release_or_without_its_pr_refuses(rel, capsys):
    rel.write_state({"version": V, "finished": True})
    assert replace(rel) == 1 and "(finished)" in capsys.readouterr().err
    rel.write_state({"version": V})
    assert replace(rel) == 1 and "pins no original release PR" in capsys.readouterr().err
    assert rel.world.published == []


def test_the_route_needs_a_reason_and_no_other_action(rel):
    with pytest.raises(SystemExit):
        rel.main([V, "--replace-tag"])
    with pytest.raises(SystemExit):
        rel.main([V, "--replace-tag", "--reason", REASON, "--recut"])
    with pytest.raises(SystemExit):
        rel.main(["patch", "--replace-tag", "--reason", REASON])
    assert rel.main([V, "--replace-tag", "--reason", "short"]) == 1


# ----------------------------------------------------------------------------- a failed candidate
def test_a_failed_first_attempt_is_closed_and_a_fresh_candidate_needs_a_new_main(rel, capsys):
    w = rel.world
    w.attempt = {"status": "completed", "conclusion": "failure"}
    assert replace(rel) == 1
    err = capsys.readouterr().err
    assert f"candidate run {RUN} ended failure on its first attempt" in err and "Fix forward on main" in err
    comment = next(c for c in w.calls if c[:3] == ("gh", "pr", "comment"))
    assert REASON in comment[-1] and OBJ in comment[-1]
    assert ("gh", "pr", "close", str(PR), "-R", rel.CORE) in w.calls
    assert ("delete", f"refs/heads/{BRANCH}", HEAD) in rel.seen and w.local == "" and w.current == "main"
    assert not freeze(rel).exists() and w.tag == (OBJ, "tag", OLD) and w.trains == []
    assert record(rel)["candidate"] is None and record(rel)["failed_candidates"][0]["run"] == RUN
    w.attempt = {"status": "completed", "conclusion": "success"}
    w.pr = {"state": "OPEN", "headRefOid": HEAD, "mergeCommit": None}
    assert replace(rel) == 1 and "where a replacement candidate failed" in capsys.readouterr().err
    assert not freeze(rel).exists(), "the fix has to merge first"
    w.main = OTHER  # a fix landed: the next candidate sits on it
    w.evidence |= {"base": OTHER}
    w.merge_parents = [OTHER]
    assert replace(rel) == 0
    assert w.published[-1] == (TAG, HEAD, OTHER) and record(rel)["failed_candidates"][0]["base"] == BASE


def test_proof_of_a_later_attempt_is_no_first_attempt(rel, capsys):
    rel.world.evidence |= {"run_attempt": 2}
    assert replace(rel) == 1
    assert "not the first attempt" in capsys.readouterr().err and rel.world.trains == []


# ----------------------------------------------------------------------------- compare and swap, merge and tag binding
def test_a_tag_that_moved_before_the_merge_merges_nothing(rel, capsys, monkeypatch):
    w = rel.world

    def moved(number, *a, **k):  # the tag is changed by someone else while the candidate passes
        w.tag = (OTHER, "tag", OLD)
        return dict(w.evidence)

    monkeypatch.setattr(rel.release_candidate_policy, "verify_pr", moved)
    assert replace(rel) == 1
    out = capsys.readouterr()
    assert "no longer the recorded tag object" in out.out and "not merged" in out.err
    assert w.pr["state"] == "OPEN" and record(rel).get("merge") is None


def test_a_tag_that_is_neither_the_original_nor_the_merge_stops(rel, capsys):
    rel.world.replace_on_merge = (NEW_OBJ, "tag", OTHER)
    assert replace(rel) == 1
    assert "neither the recorded original nor the merge" in capsys.readouterr().err
    assert record(rel).get("replaced") is None


def test_core_refusing_the_replacement_stops_with_the_old_tag(rel, capsys):
    w = rel.world
    w.replace_on_merge = None
    w.publisher |= {"conclusion": "failure"}
    assert replace(rel) == 1
    assert "Core refused the replacement" in capsys.readouterr().err and record(rel)["merge"] == MERGE


@pytest.mark.parametrize("change", [
    lambda w: setattr(w, "message", f"{TAG}\n\nReplaces tag object {OTHER} (commit {OLD}) after failed release run {FAILED}"),
    lambda w: setattr(w, "retag", {"tag": TAG, "replaced_object": OTHER, "replaced_commit": OLD, "failed_run": FAILED, "commit": MERGE}),
    lambda w: w.publisher.update(event="workflow_dispatch"),
])
def test_a_replacement_of_another_object_or_by_another_publisher_stops(rel, capsys, change):
    change(rel.world)
    assert replace(rel) == 1
    assert "replace-tag:" in capsys.readouterr().err and record(rel).get("replaced") is None


@pytest.mark.parametrize("change", [lambda w: setattr(w, "merge_tree", OTHER), lambda w: setattr(w, "merge_parents", [OTHER])])
def test_a_merge_with_another_tree_or_base_stops(rel, capsys, change):
    change(rel.world)
    assert replace(rel) == 1
    assert "is not the tested tree" in capsys.readouterr().err and record(rel).get("merge") is None


# ----------------------------------------------------------------------------- the release checkout
def test_a_foreign_local_release_branch_is_preserved(rel, capsys):
    rel.world.local = OTHER
    assert replace(rel) == 1
    assert "preserved for review" in capsys.readouterr().err and rel.world.local == OTHER


def test_an_unpushed_replacement_commit_of_a_stopped_run_is_cleared(rel):
    w = rel.world
    rel.remember(**{rt.FIELD: {"schema": 1, "reason": REASON, "original": {
        "tag": TAG, "tag_object": OBJ, "commit": OLD, "failed_run": FAILED, "pr": ORIGINAL_PR,
        "release_pr_opened": {"pr": ORIGINAL_PR, "head": ORIGINAL_HEAD}}, "preparing": BASE}})
    w.local, w.dirty = HEAD, " M CHANGELOG.md\n"
    assert replace(rel) == 0
    assert any(argv[3:] == ["checkout", "--", "CHANGELOG.md"] for argv in w.git)


def test_a_pr_opened_before_a_stop_is_adopted(rel):
    w = rel.world
    rel.remember(**{rt.FIELD: {"schema": 1, "reason": REASON, "original": {
        "tag": TAG, "tag_object": OBJ, "commit": OLD, "failed_run": FAILED, "pr": ORIGINAL_PR, "release_pr_opened": {}},
        "candidate": {"base": BASE, "head": HEAD}}})
    w.open, w.remote = [{"number": PR, "headRefOid": HEAD, "isCrossRepository": False}], HEAD
    assert replace(rel) == 0 and w.published == []


def test_a_push_without_its_pr_is_deleted_at_its_head_and_pushed_again(rel):
    w = rel.world
    rel.remember(**{rt.FIELD: {"schema": 1, "reason": REASON, "original": {
        "tag": TAG, "tag_object": OBJ, "commit": OLD, "failed_run": FAILED, "pr": ORIGINAL_PR, "release_pr_opened": {}},
        "candidate": {"base": BASE, "head": HEAD}}})
    w.remote = HEAD
    assert replace(rel) == 0
    assert ("delete", f"refs/heads/{BRANCH}", HEAD) in rel.seen and w.published == [(TAG, HEAD, BASE)]


def test_another_open_release_pr_is_preserved(rel, capsys):
    w = rel.world
    rel.remember(**{rt.FIELD: {"schema": 1, "reason": REASON, "original": {
        "tag": TAG, "tag_object": OBJ, "commit": OLD, "failed_run": FAILED, "pr": ORIGINAL_PR, "release_pr_opened": {}},
        "candidate": {"base": BASE, "head": HEAD}}})
    w.open = [{"number": 7, "headRefOid": OTHER, "isCrossRepository": False}]
    assert replace(rel) == 1 and "is open at another head" in capsys.readouterr().err


# ----------------------------------------------------------------------------- notes
CHANGELOG = """# Changelog

Intro.

## [1.2.3](https://example/v1.2.3) - 2026-12-11 02:14 UTC

What changed for users.

### Fixes

- One fix

## [1.2.2](https://example/v1.2.2) - 2026-12-10 12:45 UTC

Older.
"""


def test_the_notes_keep_the_intro_and_drop_only_the_section_to_regenerate(rel, tmp_path):
    previous, intro = rt.notes_inputs(rel, CHANGELOG, V)
    assert intro == "What changed for users." and "## [1.2.3]" not in previous and "## [1.2.2]" in previous
    with pytest.raises(rel.Stop):
        rt.notes_inputs(rel, CHANGELOG, "1.2.4")
    with pytest.raises(rel.Stop):
        rt.notes_inputs(rel, CHANGELOG.replace("What changed for users.\n", ""), V)


def test_the_notes_run_cores_own_tools_with_the_unpublished_tag_ignored(rel, tmp_path, monkeypatch):
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        assert kwargs["cwd"] == str(tmp_path)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(rel.wire, "run", run)
    WRITE_NOTES(rel, str(tmp_path), V)
    assert seen[0][5:] == ["git-cliff", "--offline", "--tag", TAG, "--ignore-tags", r"^v1\.2\.3$", "--output", "CHANGELOG.md"]
    assert seen[1][6] == "scripts/changelog_intros.py" and seen[1][8:] == ["CHANGELOG.md", "--version", V, "--intro", "What changed for users."]
    assert seen[2][6:] == ["scripts/changelog_combines.py", "CHANGELOG.md", "--version", V]
    monkeypatch.setattr(rel.wire, "run", lambda argv, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom"))
    with pytest.raises(rel.Stop, match="git-cliff failed"):
        WRITE_NOTES(rel, str(tmp_path), V)


# ----------------------------------------------------------------------------- unreadable or changed evidence
def ghj_answer(rel, monkeypatch, match, answer):
    plain = rel.world.ghj

    def ghj(*a, default=None):
        return answer if any(match in str(part) for part in a) else plain(*a, default=default)

    monkeypatch.setattr(rel.hzlib, "ghj", ghj)


@pytest.mark.parametrize("match, answer, said", [
    (f"git/ref/tags/{TAG}", {"object": None}, "cannot read the tag ref"),
    ("/git/tags/", {"object": {"type": "tree", "sha": OLD}}, "does not peel to a commit"),
    ("graphql", None, "cannot read the Core releases"),
])
def test_an_unreadable_tag_or_release_list_refuses(rel, capsys, monkeypatch, match, answer, said):
    ghj_answer(rel, monkeypatch, match, answer)
    assert replace(rel) == 1 and said in capsys.readouterr().err and record(rel) is None


def test_an_unreadable_standard_app_or_run_list_refuses(rel, capsys, monkeypatch):
    plain = rel.world.gh
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (1, "HTTP 502") if f"repos/{rel.PLUGINS}/" in str(a) else plain(*a))
    assert replace(rel) == 1 and "cannot read the Standard app release" in capsys.readouterr().err
    monkeypatch.setattr(rel.hzlib, "gh", plain)
    monkeypatch.setattr(rt.rejection, "paginated", lambda *a: (_ for _ in ()).throw(rt.rejection.InvalidRejection("partial")))
    assert replace(rel) == 1 and "runs of the tagged commit are unreadable" in capsys.readouterr().err


@pytest.mark.parametrize("change, said", [
    (lambda w: setattr(w, "remote", OTHER), "remote release/v1.2.3 exists"),
    (lambda w: setattr(w, "dirty", "?? junk\n"), "release checkout is dirty"),
])
def test_a_release_checkout_that_is_not_clean_refuses(rel, capsys, change, said):
    w = rel.world
    w.local, w.current = "", "main"
    change(w)
    assert replace(rel) == 1 and said in capsys.readouterr().err and w.published == []


def test_a_checkout_off_protected_main_or_dropped_notes_refuse(rel, capsys, monkeypatch):
    plain = rel.world.gh
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (0, OTHER + "\n") if a[:2] == ("api", f"repos/{rel.CORE}/commits/main") else plain(*a))
    assert replace(rel) == 1 and "is not protected main" in capsys.readouterr().err
    monkeypatch.setattr(rel.hzlib, "gh", plain)
    rel.world.local, rel.world.current = "", "main"
    monkeypatch.setattr(rel.release_notes_audit, "audit", lambda work, base: ["1168"])
    assert replace(rel) == 1 and "drop combine members #1168" in capsys.readouterr().err
    assert rel.world.published == []


def test_a_notes_commit_with_more_than_the_changelog_refuses(rel, capsys, monkeypatch):
    monkeypatch.setattr(rt.recovery_pr, "local", lambda *a: (_ for _ in ()).throw(Refuse("the replacement must change only the regular CHANGELOG.md")))
    assert replace(rel) == 1 and "only the regular CHANGELOG.md" in capsys.readouterr().err and rel.world.published == []


def test_a_surface_published_while_pushing_stops_the_pr(rel, capsys, monkeypatch):
    calls = {"n": 0}
    plain = rt.recovery_preflight.verify

    def verify(*a):
        calls["n"] += 1
        if calls["n"] > 1:  # the record passed; the push guard sees a release
            raise Refuse("Core already has a release for this version")
        plain(*a)

    monkeypatch.setattr(rt.recovery_preflight, "verify", verify)
    assert replace(rel) == 1 and "already has a release" in capsys.readouterr().err and rel.world.open == []


def test_unreadable_pr_and_repository_answers_stop(rel, capsys, monkeypatch):
    ghj_answer(rel, monkeypatch, "number,headRefOid,isCrossRepository", None)
    assert replace(rel) == 1 and "cannot read the open release PRs" in capsys.readouterr().err
    monkeypatch.setattr(rel.hzlib, "ghj", rel.world.ghj)
    rel.world.remote = OTHER  # an open-less remote at another head
    rel.remember(**{rt.FIELD: record(rel) | {"candidate": {"base": BASE, "head": HEAD}}})
    assert replace(rel) == 1 and "is not at the prepared head" in capsys.readouterr().err
    rel.world.remote = HEAD
    plain = rel.world.gh
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (1, "") if a[:2] == ("api", f"repos/{rel.CORE}") else plain(*a))
    assert replace(rel) == 1 and "cannot read the Core repository id" in capsys.readouterr().err


def test_candidate_runs_that_are_absent_ambiguous_or_unreadable(rel, capsys, monkeypatch):
    w = rel.world
    w.attempt = None  # no run listed yet: waits, then times out
    assert replace(rel, "--timeout", "0") == 1 and "timed out" in capsys.readouterr().err
    monkeypatch.setattr(rel.release_candidate_policy, "_api", lambda path: {"workflow_runs": [{"id": 1, "head_sha": HEAD}, {"id": 2, "head_sha": HEAD}]})
    assert replace(rel) == 1 and "2 candidate runs" in capsys.readouterr().err

    def unavailable(path):
        raise rt.release_candidate.CandidateError("candidate API evidence unavailable")

    monkeypatch.setattr(rel.release_candidate_policy, "_api", unavailable)
    assert replace(rel) == 1 and "is unreadable" in capsys.readouterr().err
    monkeypatch.setattr(rel.release_candidate_policy, "_api", w.candidate_api)
    w.attempt = {"status": "completed", "conclusion": "success"}
    monkeypatch.setattr(rel.release_candidate_policy, "verify_pr", lambda n, *a, **k: (_ for _ in ()).throw(ValueError("malformed")))
    assert replace(rel) == 1 and "candidate proof of PR #1180 is refused: malformed" in capsys.readouterr().err


def test_a_failed_candidate_whose_pr_moved_or_cannot_close_is_preserved(rel, capsys, monkeypatch):
    w = rel.world
    w.attempt = {"status": "completed", "conclusion": "failure"}
    w.pr["headRefOid"] = OTHER
    assert replace(rel) == 1 and "is not at the candidate head" in capsys.readouterr().err
    w.pr["headRefOid"] = HEAD
    plain = w.gh
    monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (1, "") if a[:2] == ("pr", "close") else plain(*a))
    assert replace(rel) == 1 and "closing the failed replacement PR" in capsys.readouterr().err
    assert record(rel)["candidate"]["pr"] == PR, "nothing is forgotten before the PR is closed"


@pytest.mark.parametrize("change, said", [
    ("pr", "the replacement PR identity"),
    ("main", "protected main moved"),
    ("proof", "the candidate proof changed"),
])
def test_the_merge_guard_rechecks_pr_main_and_proof(rel, capsys, monkeypatch, change, said):
    w = rel.world
    calls = {"n": 0}
    if change == "pr":
        plain_api = w.api
        monkeypatch.setattr(rt.rejection, "api", lambda e: plain_api(e) | {"auto_merge": {"merge_method": "squash"}} if e.endswith(f"pulls/{PR}") else plain_api(e))
    if change == "main":
        plain = w.gh
        monkeypatch.setattr(rel.hzlib, "gh", lambda *a: (0, OTHER) if a[:2] == ("api", f"repos/{rel.CORE}/commits/main") and w.trains else plain(*a))
    if change == "proof":
        def proof(n, *a, **k):
            calls["n"] += 1
            return dict(w.evidence) | ({"run_id": 1} if calls["n"] > 1 else {})

        monkeypatch.setattr(rel.release_candidate_policy, "verify_pr", proof)
    assert replace(rel) == 1
    out = capsys.readouterr()
    assert said in out.out and "not merged" in out.err and w.pr["state"] == "OPEN"


def test_unreadable_merge_and_publisher_answers_stop(rel, capsys, monkeypatch):
    ghj_answer(rel, monkeypatch, "state,headRefOid,mergeCommit", None)
    assert replace(rel) == 1 and "cannot read release PR" in capsys.readouterr().err
    monkeypatch.setattr(rel.hzlib, "ghj", rel.world.ghj)
    plain_api = rel.world.api
    monkeypatch.setattr(rt.rejection, "api", lambda e: {} if e.endswith(f"commits/{MERGE}") else plain_api(e))
    assert replace(rel) == 1 and "is unreadable" in capsys.readouterr().err
    monkeypatch.setattr(rt.rejection, "api", plain_api)
    ghj_answer(rel, monkeypatch, f"head_sha={MERGE}", None)
    assert replace(rel) == 1 and "unreadable or ambiguous" in capsys.readouterr().err


def test_a_replaced_tag_waits_for_its_record_and_an_unreadable_record_stops(rel, capsys, monkeypatch):
    ghj_answer(rel, monkeypatch, "/artifacts", {"artifacts": []})
    assert replace(rel, "--timeout", "0") == 1 and "timed out" in capsys.readouterr().err
    monkeypatch.setattr(rel.hzlib, "ghj", rel.world.ghj)
    plain = rel.world.run
    monkeypatch.setattr(rel.wire, "run", lambda argv, **k: SimpleNamespace(returncode=1, stdout=b"", stderr=b"") if argv[0] == "gh" else plain(argv, **k))
    assert replace(rel) == 1 and "record of run 5151 is unreadable" in capsys.readouterr().err


def test_a_release_tag_run_still_running_is_waited_for(rel, capsys):
    w = rel.world
    w.replace_on_merge = None
    w.publisher |= {"status": "in_progress", "conclusion": None}
    assert replace(rel, "--timeout", "0") == 1 and "replaced tag v1.2.3" in capsys.readouterr().err


def test_a_receipt_with_a_broken_record_is_preserved(rel, capsys):
    rel.remember(**{rt.FIELD: {"schema": 1}})
    assert replace(rel) == 1 and "no recorded original tag" in capsys.readouterr().err
    assert rel.world.published == []


def test_a_failing_git_command_stops_with_its_output(rel, capsys, monkeypatch):
    plain = rel.world.run
    monkeypatch.setattr(rel.wire, "run", lambda argv, **k: SimpleNamespace(returncode=1, stdout="", stderr="cannot lock ref")
                        if argv[3:4] == ["fetch"] else plain(argv, **k))
    assert replace(rel) == 1 and "release checkout preparation failed (git fetch); nothing was cut: cannot lock ref" in capsys.readouterr().err


@pytest.mark.parametrize("verb", ["drive", "resume"])
def test_a_replacement_without_an_answer_is_told_when_it_leaves_main_frozen(rel, home, monkeypatch, verb):
    """Review B1: it takes the freeze before it fetches main, so 75 ("the same command later", no gap note) would leave main frozen."""
    plain, reads = rel.world.run, []

    def silent(argv, **options):
        if argv[3:] == ["fetch", "-q", "origin"]:
            reads.append(options["timeout"])
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return plain(argv, **options)

    monkeypatch.setattr(fetching, "PAUSE", 0)
    monkeypatch.setattr(rel.wire, "run", silent)
    code, notes = through_sm(rel, monkeypatch, home, V, "--replace-tag", "--reason", REASON, "--candidate-gate", verb=verb)
    assert (code, reads, freeze(rel).exists(), rel.hzlib.merge_frozen()) == (1, [40, 40, 300], True, True)
    assert len(notes) == 1 and notes[0].startswith(f"sm gap: `sm release {verb} {V}` exited 1: release checkout preparation failed (git fetch); nothing was cut: GitHub did not answer")


# ----------------------------------------------------------------------------- the native command
def test_the_native_command_passes_the_route_under_the_cut_lock_and_allows_live(monkeypatch):
    import contextlib
    import inspect

    from steuermaschine_heinzel.native import release
    from steuermaschine_heinzel.native.queue_lib import wire as queue_wire

    params = inspect.signature(release.release_resume).parameters
    options = {n: getattr(p.default, "default", p.default) for n, p in params.items() if n not in ("version", "live")}
    options |= {"replace_tag": True, "reason": REASON, "candidate_gate": True}
    seen = []

    class Store:
        @contextlib.contextmanager
        def lock(self, name):
            seen.append(f"lock {name}")
            yield

    monkeypatch.setattr(release, "runtime", lambda: type("R", (), {"providers": type("P", (), {"store": Store()})()})())
    monkeypatch.setattr(queue_wire, "require_records", lambda: seen.append("records"))
    monkeypatch.setattr(release, "runner", lambda: type("Runner", (), {})())
    monkeypatch.setattr(release, "run", lambda module, argv, *, before_actions: seen.append(" ".join(argv)) or (1, [], ["STOPPED: waiting"]))
    monkeypatch.setattr(release, "receipt_of", lambda module, v: ("tail", {}))
    monkeypatch.setattr(release, "world", lambda: type("W", (), {"commands": FakeCommands()})())
    monkeypatch.setattr(release.mini, "held_back", lambda gh, version: "")  # a release, not a candidate
    done = release.release_resume(V, **options, live=True)
    assert seen == ["records", "lock release.cut.1.2.3", f"1.2.3 --candidate-gate --replace-tag --reason {REASON}"]
    assert done.action == "replace-tag" and done.stopped == "waiting"


# ----------------------------------------------------------------------------- the local tag, in real git
def test_the_release_checkout_tag_is_force_fetched_to_the_replacement_in_real_git(rel, tmp_path, monkeypatch):
    import subprocess

    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    origin, work = tmp_path / "origin", tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    git(origin, "commit", "-q", "--allow-empty", "-m", "old")
    git(origin, "tag", "-a", TAG, "-m", "old")
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    git(origin, "commit", "-q", "--allow-empty", "-m", "replacement")
    git(origin, "tag", "-f", "-a", TAG, "-m", "replacement")
    new_obj, merge = git(origin, "rev-parse", TAG), git(origin, "rev-parse", f"{TAG}^{{commit}}")
    git(work, "fetch", "-q", "origin")  # a plain fetch keeps the old tag: the 0.9.83 checkout
    assert git(work, "rev-parse", f"{TAG}^{{commit}}") != merge
    monkeypatch.setattr(rel.wire, "run", subprocess.run)
    monkeypatch.setattr(rel.wire, "release_dir", lambda: str(work))
    rel.remember(**{rt.FIELD: {"schema": 1, "original": {"tag_object": OBJ, "commit": OLD},
                               "replaced": {"tag_object": new_obj, "commit": merge}}})
    rt.sync_local_tag(rel, V)
    assert (git(work, "rev-parse", TAG), git(work, "rev-parse", f"{TAG}^{{commit}}")) == (new_obj, merge)
    rel.remember(**{rt.FIELD: rel.state()[rt.FIELD] | {"replaced": {"tag_object": OBJ, "commit": merge}}})
    with pytest.raises(rel.Stop, match="not the verified replacement"):
        rt.sync_local_tag(rel, V)


def at_tag_receipt(revision=OLD, published=False, running=False, sub_revision=OLD, status="submitted", clean=False):
    """What the iOS step started at the tag leaves when the publish never came (zh04n): an uploaded, unconfirmed build."""
    root = rt.statedir.root()
    phases = {"lock": "2026-12-15T10:00:00+00:00", "upload_end": "2026-12-15T10:02:00+00:00", "publish_wait": "2026-12-15T10:02:01+00:00",
              **({"published": "2026-12-15T10:09:00+00:00"} if published else {})}
    path = rt.ios.receipt_dir(root) / f"v{V}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": V, "clean": clean, "build": "40", "revision": revision, "uploaded": True, "running": running,
                                "reason": "the release v1.2.3 was not published by this release call", "phases": phases}))
    sub = rt.ios.submission_path(root, V)
    sub.parent.mkdir(parents=True, exist_ok=True)
    sub.write_text(json.dumps({"app": "a", "version": V, "revision": sub_revision, "build": "40", "status": status, "asc_id": "asc-40"}))
    return path, sub


def test_an_unconfirmed_ios_build_of_the_old_tag_is_superseded_not_a_refusal(rel, capsys):
    """Review B1 of PR 206: the step now starts at the tag, so every failed publication has an iOS receipt."""
    path, sub = at_tag_receipt()
    before = sub.read_text()
    assert replace(rel) == 0
    assert record(rel)["original"]["ios_unconfirmed"] == {"build": "40", "revision": OLD, "asc_id": "asc-40"}
    data = json.loads(path.read_text())
    assert data["clean"] is False and data["running"] is False and data["superseded"].startswith("superseded by --replace-tag of v1.2.3: build 40")
    assert "of an unpublished tag, internal group only" in data["reason"] and "(was: the release v1.2.3 was not published" in data["reason"]
    kept = rt.ios.receipt_dir(rt.statedir.root()) / "history" / f"v{V}-build40.json"
    assert json.loads(kept.read_text())["reason"] == "the release v1.2.3 was not published by this release call"  # evidence kept
    assert sub.read_text() == before  # the submission ledger is untouched
    assert "iOS receipt of the old tag marked NOT-CLEAN, superseded (build 40)" in capsys.readouterr().out
    rt.ios.mark_superseded(rt.statedir.root(), V, "again")  # a rerun marks nothing twice
    assert json.loads(path.read_text()) == data


@pytest.mark.parametrize("change", [
    {"published": True},  # its release was published once: a real surface
    {"running": True},  # the step still runs
    {"revision": OTHER},  # a build of another commit than the tag
    {"sub_revision": OTHER},
    {"status": "submitting"},  # an uncertain upload
    {"clean": True},  # a confirmed build
])
def test_any_other_ios_build_still_refuses_the_replacement(rel, capsys, change):
    path, _ = at_tag_receipt(**change)
    before = path.read_text()
    assert replace(rel) == 1 and "an iOS build" in capsys.readouterr().err and record(rel) is None and path.read_text() == before


@pytest.mark.parametrize("revision", [OLD, ""])  # "": the step stopped before it read the tag's commit
def test_a_tag_time_step_that_stopped_before_any_upload_is_no_ios_build(rel, capsys, revision):
    """Delta review D1 of PR 206: the archive of a broken tagged commit fails with its Mac publication; no build exists."""
    root = rt.statedir.root()
    path = rt.ios.receipt_dir(root) / f"v{V}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": V, "clean": False, "build": "", "revision": revision, "uploaded": False, "running": False,
                                "reason": "code error, fix forward", "phases": {"lock": "x", "checkout": "y", "archive_start": "z"}}))
    assert replace(rel) == 0
    assert record(rel)["original"]["ios_unconfirmed"] == {"build": "", "revision": OLD, "asc_id": ""}
    data = json.loads(path.read_text())
    assert data["superseded"].startswith("superseded by --replace-tag of v1.2.3: the step (it stopped before any upload; no build exists)")
    assert not rt.ios.submission_path(root, V).exists()


def test_a_step_that_stopped_after_its_submission_was_written_still_refuses(rel, capsys):
    root = rt.statedir.root()
    path = rt.ios.receipt_dir(root) / f"v{V}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": V, "clean": False, "build": "40", "revision": OLD, "uploaded": False, "running": False,
                                "reason": "testflight upload exited 70", "phases": {"lock": "x", "upload_start": "y"}}))
    sub = rt.ios.submission_path(root, V)
    sub.parent.mkdir(parents=True, exist_ok=True)
    sub.write_text(json.dumps({"version": V, "revision": OLD, "build": "40", "status": "submitting"}))
    assert replace(rel) == 1 and "an iOS build" in capsys.readouterr().err and record(rel) is None


# ----------------------------------------------------------------------------- the untagged merge (21 Dec 2026)
DAY21 = json.loads((__import__("pathlib").Path(__file__).parents[1] / "fixtures" / "release_runs_2026-12-21.json").read_text())
DAY21_RUN = next(row for row in DAY21["workflow_runs"] if row["id"] == 50840431791)


@pytest.fixture
def day21(monkeypatch):
    """0.9.99rc19: release PR #1430 merged as 26317ba1, its one Release tag run ended startup_failure, no tag exists.
    The module's identities are swapped for the real ones before `rel` builds its world and receipt."""
    module = __import__("sys").modules[__name__]
    for name, value in (("V", "0.9.99rc19"), ("TAG", "v0.9.99rc19"), ("BRANCH", "release/v0.9.99rc19"), ("ORIGINAL_PR", 1430),
                        ("OLD", DAY21_RUN["head_sha"]), ("FAILED", DAY21_RUN["id"])):
        monkeypatch.setattr(module, name, value)


@pytest.fixture
def untagged(day21, rel, monkeypatch):
    w = rel.world
    w.tag, w.tag_runs = ("", "", ""), [dict(DAY21_RUN)]
    w.message = f"{TAG}\n"  # Core's plain create (release_retag.py message()): the tag name only
    w.annotation = {}  # fields that override Core's annotated tag object after read_tag peeled it once; None: unreadable
    w.tag_reads = 0
    w.original = {"state": "MERGED", "headRefOid": ORIGINAL_HEAD, "mergeCommit": {"oid": OLD}}
    w.publisher["run_attempt"] = 1
    w.tag_job = {"name": "Tag the release", "status": "completed", "conclusion": "success"}  # None: the jobs are unreadable
    plain = w.ghj

    def ghj(*a, default=None):
        path = a[1] if len(a) > 1 else ""
        if a[:3] == ("pr", "view", str(ORIGINAL_PR)):
            w.calls.append(("ghj", *a))
            return dict(w.original)
        if a[0] == "api" and path.endswith(f"runs/{PUBLISHER}/attempts/1/jobs?per_page=100"):
            return None if w.tag_job is None else {"jobs": [{"name": "publish / Build", "status": "queued"}, dict(w.tag_job)]}
        if a[0] == "api" and "/git/tags/" in path:
            w.tag_reads += 1
            if w.tag_reads == 1:  # read_tag's peel; the annotation check reads it again
                return plain(*a, default=default) | {"tag": TAG}
            return None if w.annotation is None else plain(*a, default=default) | {"tag": TAG} | w.annotation
        return plain(*a, default=default)

    monkeypatch.setattr(rel.hzlib, "ghj", ghj)
    w.untagged_preflights = []

    def preflight(version, merge, failed):
        w.untagged_preflights.append((version, merge, failed, w.tag_now()[0]))
        if w.preflight_refusal:
            raise Refuse(w.preflight_refusal)

    monkeypatch.setattr(rt.recovery_preflight, "verify_untagged", preflight)
    monkeypatch.setattr(rt.recovery_preflight, "verify", lambda *a: pytest.fail("the tagged preflight on an untagged release"))
    return rel


def test_replay_of_21_december_the_untagged_merge_is_tagged_by_a_fresh_candidate(untagged, capsys):
    rel, w = untagged, untagged.world
    assert replace(rel) == 0
    data = rel.state()
    original = data[rt.FIELD]["original"]
    assert {k: original[k] for k in ("tag", "tag_object", "untagged", "commit", "merge", "failed_run", "conclusion", "pr", "failed_run_url")} == {
        "tag": "v0.9.99rc19", "tag_object": "", "untagged": True, "commit": "26317ba1130b4f6c7153057ef0b48c5b12e900c9",
        "merge": "26317ba1130b4f6c7153057ef0b48c5b12e900c9", "failed_run": 50840431791, "conclusion": "startup_failure", "pr": 1430,
        "failed_run_url": DAY21_RUN["html_url"]}
    assert data[rt.FIELD]["replaced"] | {"at": ""} == {"tag_object": NEW_OBJ, "commit": MERGE, "publisher_run": PUBLISHER, "at": ""}
    assert data["release_pr_opened"]["pr"] == PR and data["candidate_ci"] == w.evidence
    assert w.published == [("v0.9.99rc19", HEAD, BASE)]
    # compare and swap: every observation up to the last one before the merge saw no tag
    assert w.untagged_preflights and all(seen == ("0.9.99rc19", OLD, FAILED, "") for seen in w.untagged_preflights)
    assert w.trains[0]["immutable_recovery"] and not freeze(rel).exists()
    assert w.local_tag == (NEW_OBJ, MERGE) and rel.seen[-1] == ("tail", "0.9.99rc19", {"candidate_gate": True})
    assert not any(argv[0] == "gh" for argv in w.git), "a create has no release-retag record to read"
    out = capsys.readouterr().out
    assert "recorded the untagged release merge 26317ba1130b4f6c7153057ef0b48c5b12e900c9, Release tag run 50840431791 (startup_failure)" in out
    assert "v0.9.99rc19 created: tag object 333333333333 on the merge 444444444444" in out
    assert replace(rel) == 0 and len(w.published) == 1, "the same command again changes nothing"


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_a_failed_or_timed_out_tag_run_is_terminal_too(untagged, conclusion):
    untagged.world.tag_runs[0]["conclusion"] = conclusion
    assert replace(untagged) == 0 and record(untagged)["original"]["conclusion"] == conclusion


@pytest.mark.parametrize("change, said", [
    (lambda w: w.tag_runs.append(dict(DAY21_RUN, id=7)), "2 Release tag runs of the merge 26317ba1130b, not exactly one"),
    (lambda w: w.tag_runs.append(dict(DAY21_RUN, id=7, status="queued", conclusion=None)), "is still running"),
    (lambda w: w.tag_runs[0].update(status="in_progress", conclusion=None), "is still running"),
    (lambda w: setattr(w, "tag_runs", []), "0 Release tag runs"),
    (lambda w: w.tag_runs[0].update(conclusion="success"), "ended success, not"),
    (lambda w: w.tag_runs[0].update(conclusion="cancelled"), "ended cancelled, not"),
    (lambda w: w.original.update(state="OPEN", mergeCommit=None), "does not exist; an untagged candidate is recut"),
    (lambda w: w.original.update(state="CLOSED", mergeCommit=None), "is not merged"),
    (lambda w: w.original.update(headRefOid=OTHER), "merged another head than the recorded one"),
    (lambda w: w.releases.append({"tag_name": TAG, "draft": True}), "the GitHub release (draft)"),
    (lambda w: setattr(w, "preflight_refusal", "the Core tag exists; the merged release is no longer untagged"), "no longer untagged"),
])
def test_anything_but_one_ended_unsuccessful_run_of_the_merged_pr_refuses(untagged, capsys, change, said):
    change(untagged.world)
    assert replace(untagged) == 1
    assert said in capsys.readouterr().err
    assert record(untagged) is None and untagged.world.published == [] and not freeze(untagged).exists()


def test_without_a_recorded_release_pr_the_untagged_version_is_refused(untagged, capsys):
    untagged.write_state({"version": V})
    assert replace(untagged) == 1 and "does not exist; an untagged candidate is recut" in capsys.readouterr().err


def test_a_tag_that_appeared_before_the_merge_merges_nothing(untagged, capsys, monkeypatch):
    w = untagged.world

    def appeared(number, *a, **k):
        w.tag = (OTHER, "tag", OLD)
        return dict(w.evidence)

    monkeypatch.setattr(untagged.release_candidate_policy, "verify_pr", appeared)
    assert replace(untagged) == 1
    out = capsys.readouterr()
    assert "v0.9.99rc19 appeared (999999999999 on 26317ba1130b) since it was recorded absent; nothing is merged" in out.out
    assert "not merged" in out.err and w.pr["state"] == "OPEN" and record(untagged).get("merge") is None


def test_core_not_tagging_the_new_merge_stops_with_the_tag_absent(untagged, capsys):
    w = untagged.world
    w.replace_on_merge = None
    w.publisher |= {"conclusion": "startup_failure"}
    assert replace(untagged) == 1
    assert "is still absent: Core did not tag the merge" in capsys.readouterr().err and record(untagged).get("replaced") is None


@pytest.mark.parametrize("change, said", [
    (lambda w: setattr(w, "message", f"{TAG}\n\nReplaces tag object {OTHER} (commit {OLD}) after failed release run 1"),
     "is unreadable or not Core's plain create"),
    (lambda w: w.publisher.update(event="workflow_dispatch"), "is not the push run of protected main"),
    (lambda w: w.publisher.update(head_branch="release/v0.9.99rc19"), "is not the push run of protected main"),
    (lambda w: setattr(w, "replace_on_merge", (NEW_OBJ, "tag", OTHER)), "neither the recorded original nor the merge"),
    (lambda w: setattr(w, "replace_on_merge", (MERGE, "commit", MERGE)), "neither the recorded original nor the merge"),
])
def test_the_created_tag_must_be_annotated_on_the_merge_by_the_push_run_of_main(untagged, capsys, change, said):
    change(untagged.world)
    assert replace(untagged) == 1
    assert said in capsys.readouterr().err and record(untagged).get("replaced") is None


def test_a_failed_candidate_of_the_untagged_release_says_it_stays_untagged(untagged):
    w = untagged.world
    w.attempt = {"status": "completed", "conclusion": "failure"}
    assert replace(untagged) == 1
    comment = next(c for c in w.calls if c[:3] == ("gh", "pr", "comment"))
    assert "v0.9.99rc19 is still untagged" in comment[-1] and "tag object" not in comment[-1]


@pytest.mark.parametrize("change", [
    lambda w: setattr(w, "annotation", None),  # unreadable
    lambda w: setattr(w, "annotation", {"message": None}),
    lambda w: setattr(w, "message", f"{TAG}\n\nReplaces tag object {OTHER} (commit {OLD}) after failed release run 1"),
    lambda w: setattr(w, "message", f"{TAG}\n\nsomething else\n"),
    lambda w: setattr(w, "annotation", {"tag": "v0.9.99rc18"}),
    lambda w: setattr(w, "annotation", {"object": {"type": "commit", "sha": OTHER}}),
    lambda w: setattr(w, "annotation", {"object": {"type": "tree", "sha": MERGE}}),
], ids=["unreadable", "no-message", "replaces", "other-message", "other-name", "other-commit", "not-a-commit"])
def test_the_created_tag_needs_a_readable_annotation_of_cores_plain_create(untagged, capsys, change):
    change(untagged.world)
    assert replace(untagged) == 1
    assert "is unreadable or not Core's plain create on the merge 444444444444" in capsys.readouterr().err
    assert record(untagged).get("replaced") is None


def test_the_tag_job_of_the_publisher_run_must_have_passed(untagged, capsys):
    w = untagged.world
    w.tag_job |= {"conclusion": "failure"}
    assert replace(untagged) == 1
    assert "v0.9.99rc19 exists but the Tag job of the publisher run 5151 ended failure" in capsys.readouterr().err
    assert record(untagged).get("replaced") is None


@pytest.mark.parametrize("change", [
    lambda w: setattr(w, "tag_job", None),  # unreadable jobs: never proof
    lambda w: w.tag_job.update(status="in_progress", conclusion=None),
    lambda w: w.tag_job.update(name="Tag"),  # no job of that name
], ids=["unreadable", "running", "absent"])
def test_a_tag_without_a_passed_tag_job_is_waited_for_never_accepted(untagged, capsys, change):
    change(untagged.world)
    assert replace(untagged, "--timeout", "0") == 1
    assert "new tag v0.9.99rc19" in capsys.readouterr().err and record(untagged).get("replaced") is None


def test_a_publisher_run_that_is_not_its_first_attempt_stops(untagged, capsys):
    untagged.world.publisher["run_attempt"] = 2
    assert replace(untagged) == 1
    assert "is attempt 2, not its first attempt" in capsys.readouterr().err and record(untagged).get("replaced") is None


def test_a_tag_that_appeared_before_the_pr_opened_pushes_nothing(untagged, capsys, monkeypatch):
    w, calls = untagged.world, []

    def verify(version, merge, failed):
        calls.append(merge)
        if len(calls) > 1:  # recorded absent; the push guard of the PR sees it
            raise Refuse("the Core tag exists; the merged release is no longer untagged")

    monkeypatch.setattr(rt.recovery_preflight, "verify_untagged", verify)
    assert replace(untagged) == 1
    assert "no longer untagged" in capsys.readouterr().err
    assert w.open == [] and w.published == [] and w.trains == [] and record(untagged)["original"]["untagged"] is True


def test_after_a_failed_candidate_the_same_command_cuts_a_fresh_one_from_the_record(untagged, capsys):
    w = untagged.world
    w.attempt = {"status": "completed", "conclusion": "failure"}
    assert replace(untagged) == 1
    recorded = record(untagged)["original"]
    capsys.readouterr()
    w.attempt = {"status": "completed", "conclusion": "success"}
    w.pr = {"state": "OPEN", "headRefOid": HEAD, "mergeCommit": None}
    w.main, w.evidence, w.merge_parents = OTHER, w.evidence | {"base": OTHER}, [OTHER]  # the fix landed on main
    assert replace(untagged) == 0
    assert record(untagged)["original"] == recorded and record(untagged)["replaced"]["tag_object"] == NEW_OBJ
    assert w.published[-1] == ("v0.9.99rc19", HEAD, OTHER) and len(w.published) == 2


def test_a_failed_candidate_names_the_freeze_of_the_stopped_drive_that_still_holds(untagged, capsys):
    freeze(untagged).parent.mkdir(parents=True, exist_ok=True)
    freeze(untagged).touch()  # set by the stopped release drive, not by this command
    untagged.world.attempt = {"status": "completed", "conclusion": "failure"}
    assert replace(untagged) == 1
    assert "The merge freeze of the stopped release drive still holds main" in capsys.readouterr().err
    assert freeze(untagged).exists(), "a freeze this command did not set is never lifted by it"
