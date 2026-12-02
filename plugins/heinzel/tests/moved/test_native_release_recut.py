"""L7 (release 0.9.59): `sm release drive V --recut --reason R` drops an unpublished, untagged candidate whose first
attempt failed, after verifying the PR head and the remote and local release branches equal the recorded candidate
head, and cuts again from main's gated tip. Anything that differs, a tag, a GitHub release or PyPI refuses first."""

from types import SimpleNamespace

import pytest

HEAD = "c" * 40
OTHER = "d" * 40
BRANCH = "release/v1.2.4"
REASON = "candidate red: Browser journey, fixed by #1013"


class World:
    def __init__(self):
        self.pr = {"number": 1018, "state": "OPEN", "headRefOid": HEAD, "headRefName": BRANCH, "isCrossRepository": False,
                   "body": "Heinzel 1.2.4 brings things.\n\n### Features (3)\n"}
        self.remote, self.local, self.current, self.dirty = HEAD, HEAD, BRANCH, ""
        self.release, self.tag, self.pypi = None, False, False
        self.calls, self.git = [], []
        self.attempt = {"status": "completed", "conclusion": "failure"}

    def gh(self, *a):
        self.calls.append(a)
        return 0, ""

    def ghj(self, *a, default=None):
        if a[:2] == ("pr", "view"):
            return self.pr
        if a[0] == "api" and "/releases/tags/" in a[1]:
            return self.release
        return default

    def run(self, argv, **kwargs):
        self.git.append(argv)
        args = argv[3:]
        if args[0] == "ls-remote":
            return SimpleNamespace(returncode=0, stdout=f"{self.remote}\trefs/heads/{BRANCH}\n" if self.remote else "", stderr="")
        if args[:2] == ["rev-parse", "--verify"]:
            return SimpleNamespace(returncode=0 if self.local else 1, stdout=self.local + "\n", stderr="")
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return SimpleNamespace(returncode=0, stdout=self.current + "\n", stderr="")
        if args[0] == "status":
            return SimpleNamespace(returncode=0, stdout=self.dirty, stderr="")
        if args[0] == "switch":
            self.current = "main"
        if args[0] == "update-ref":
            assert args == ["update-ref", "-d", f"refs/heads/{BRANCH}", HEAD]
            self.local = ""
        return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def rel(tool, home, monkeypatch, tmp_path):
    r = tool("hz-release")
    w = World()
    r.world, r.done = w, []
    monkeypatch.setattr(r.hzlib, "gh", w.gh)
    monkeypatch.setattr(r.hzlib, "ghj", w.ghj)
    monkeypatch.setattr(r.edge, "run", w.run)
    monkeypatch.setattr(r.edge, "release_dir", lambda: str(tmp_path / "work"))
    monkeypatch.setattr(r, "has_tag", lambda repo, tag: w.tag)
    monkeypatch.setattr(r, "pypi_has", lambda name, version: w.pypi)
    monkeypatch.setattr(r, "rejection_guard", lambda version: None)
    monkeypatch.setattr(r, "refuse_tag_on_main", lambda version, action: None)
    monkeypatch.setattr(r, "candidate_first_attempt_failed", lambda head: 4242 if w.attempt["conclusion"] == "failure" else
                        (_ for _ in ()).throw(r.Stop("recut refused: not a failure")))
    monkeypatch.setattr(r, "drop_candidate", lambda version, reason, close_pr: r.done.append(("drop", version, reason, close_pr)) or 0)
    monkeypatch.setattr(r, "release_core", lambda version, intro, timeout, *a, **k: r.done.append(("cut", version, intro)) or 0)
    r.remember(version="1.2.4", release_pr_opened={"pr": 1018, "head": HEAD, "at": "2026-11-29T18:00:00Z"})
    return r


def recut(rel, *extra):
    return rel.main(["1.2.4", "--recut", "--reason", REASON, *extra])


def test_a_verified_failed_candidate_is_closed_dropped_deleted_and_cut_again(rel):
    assert recut(rel) == 0
    w = rel.world
    comment = next(call for call in w.calls if call[:2] == ("pr", "comment"))
    assert REASON in comment[-1] and "4242" in comment[-1] and HEAD in comment[-1]
    assert ("pr", "close", "1018", "-R", rel.CORE) in w.calls
    assert rel.done == [("drop", "1.2.4", f"recut: {REASON}", True), ("cut", "1.2.4", "Heinzel 1.2.4 brings things.")]
    assert w.current == "main" and w.local == "", "the local branch is deleted at its exact head"


def test_an_explicit_intro_wins_over_the_old_pr_body(rel):
    assert recut(rel, "--intro", "New words.") == 0
    assert rel.done[-1] == ("cut", "1.2.4", "New words.")


@pytest.mark.parametrize("change", [
    lambda w: setattr(w, "remote", OTHER), lambda w: setattr(w, "remote", ""), lambda w: setattr(w, "local", OTHER),
    lambda w: setattr(w, "local", ""), lambda w: w.pr.update(headRefOid=OTHER), lambda w: w.pr.update(state="CLOSED"),
    lambda w: setattr(w, "dirty", " M CHANGELOG.md\n"), lambda w: setattr(w, "tag", True),
    lambda w: setattr(w, "release", {"tag_name": "v1.2.4"}), lambda w: setattr(w, "pypi", True),
    lambda w: w.attempt.update(conclusion="success"),
])
def test_anything_that_differs_refuses_before_any_change(rel, change):
    change(rel.world)
    assert recut(rel) == 1
    assert rel.done == [] and not any(call[:2] in (("pr", "comment"), ("pr", "close")) for call in rel.world.calls)
    assert not any("update-ref" in argv for argv in rel.world.git)


def test_a_receipt_of_another_release_or_without_a_pinned_pr_refuses(rel):
    rel.write_state({"version": "1.2.4"})
    assert recut(rel) == 1 and rel.done == []
    rel.write_state({"version": "1.2.3", "release_pr_opened": {"pr": 1018, "head": HEAD, "at": "2026-11-29T18:00:00Z"}})
    assert recut(rel) == 1 and rel.done == []


def test_recut_needs_a_reason_and_no_other_action(rel):
    with pytest.raises(SystemExit):
        rel.main(["1.2.4", "--recut"])
    with pytest.raises(SystemExit):
        rel.main(["1.2.4", "--recut", "--reason", REASON, "--pause"])
    assert rel.main(["1.2.4", "--recut", "--reason", "short"]) == 1


def test_the_latest_attempt_must_have_failed(tool, home, monkeypatch):
    rel = tool("hz-release")
    answers = {"runs?head_sha": {"workflow_runs": [{"id": 77, "head_sha": HEAD}]},
               "actions/runs/77": {"status": "completed", "conclusion": "failure"}}

    def api(path):
        return next(value for key, value in answers.items() if key in path)
    monkeypatch.setattr(rel.release_candidate_policy, "_api", api)
    monkeypatch.setattr(rel.release_candidate_policy.core_policy, "at_commit_api",
                        lambda get, head: SimpleNamespace(workflow_runs="actions/workflows/ci.yml/runs"))
    assert rel.candidate_first_attempt_failed(HEAD) == 77
    answers["actions/runs/77"] = {"status": "completed", "conclusion": "success"}
    with pytest.raises(rel.Stop, match="not a failure"):
        rel.candidate_first_attempt_failed(HEAD)
    answers["runs?head_sha"] = {"workflow_runs": [{"id": 77, "head_sha": HEAD}, {"id": 78, "head_sha": HEAD}]}
    with pytest.raises(rel.Stop, match="2 candidate runs"):
        rel.candidate_first_attempt_failed(HEAD)
