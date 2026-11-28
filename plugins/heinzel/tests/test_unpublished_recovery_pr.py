"""The only new write is a create-only release branch followed by an ordinary unarmed PR."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from steuermaschine.engine import Refuse
from steuermaschine_heinzel.native.release_lib import recovery_pr as recovery
from steuermaschine_heinzel.native.release_lib import runner

V, OBJ, OLD, BASE, HEAD = "0.9.58", "1" * 40, "2" * 40, "3" * 40, "4" * 40


def test_local_validates_real_one_commit_notes_only_tree(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Example")
    git("config", "user.email", "example@example.org")
    git("remote", "add", "origin", f"https://github.com/{recovery.hzlib.CORE}.git")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.9.58"\n')
    (tmp_path / "CHANGELOG.md").write_text("initial\n")
    git("add", ".")
    git("commit", "-qm", "release")
    old = git("rev-parse", "HEAD")
    (tmp_path / "fix").write_text("correct")
    git("add", ".")
    git("commit", "-qm", "protected fix")
    base = git("rev-parse", "HEAD")
    git("switch", "-qc", f"release/v{V}")
    (tmp_path / "CHANGELOG.md").write_text("updated\n")
    git("commit", "-qam", "notes")
    head = git("rev-parse", "HEAD")
    recovery.local(str(tmp_path), V, old, base, head)
    with pytest.raises(Refuse):
        recovery.local(str(tmp_path), V, old, old, head)
    (tmp_path / "fix").write_text("unauthorized")
    git("commit", "-qam", "other change", "--amend")
    with pytest.raises(Refuse, match="only the regular"):
        recovery.local(str(tmp_path), V, old, base, git("rev-parse", "HEAD"))


@pytest.fixture
def inventory(monkeypatch):
    prior = {"number": 998, "merged": True, "mergeCommit": {"oid": OLD}, "title": f"chore(release): v{V}",
             "baseRefName": "main", "headRefName": f"release/v{V}", "isCrossRepository": False}
    repo = {"nameWithOwner": recovery.hzlib.CORE, "main": {"target": {"oid": BASE}}, "branch": None,
            "pullRequests": {"totalCount": 0}, "old": prior}
    monkeypatch.setattr(recovery.hzlib, "gh", lambda *args: (0, json.dumps({"data": {"repository": repo}})))
    return repo


@pytest.mark.parametrize("change", ["none", "moved_base", "wrong_old", "open", "already_pushed", "missing_after_push"])
def test_canonical_remote_facts(inventory, change):
    if change == "moved_base":
        inventory["main"]["target"]["oid"] = OLD
    if change == "wrong_old":
        inventory["old"]["mergeCommit"]["oid"] = BASE
    if change == "open":
        inventory["pullRequests"]["totalCount"] = 1
    if change == "already_pushed":
        inventory["branch"] = {"target": {"oid": HEAD}}
    if change == "none":
        recovery.remote(V, OLD, 998, BASE, HEAD, False)
        inventory["branch"] = {"target": {"oid": HEAD}}
        recovery.remote(V, OLD, 998, BASE, HEAD, True)
    else:
        with pytest.raises(Refuse):
            recovery.remote(V, OLD, 998, BASE, HEAD, change == "missing_after_push")


@pytest.mark.parametrize("mode", ["dry", "missing_hold", "live", "published_before_push"])
def test_writer_checks_fresh_preflight_before_mutation(monkeypatch, mode):
    sequence = []
    monkeypatch.setattr(recovery, "local", lambda *args: None)
    monkeypatch.setattr(recovery, "remote", lambda *args: sequence.append(("remote", args[-1])))
    def preflight(*args):
        if mode == "published_before_push" and sequence:
            raise Refuse("published")
        sequence.append("preflight")
    monkeypatch.setattr(recovery.recovery_preflight, "verify", preflight)
    hold = None if mode == "missing_hold" else SimpleNamespace(excepted=[])
    monkeypatch.setattr(recovery.queue_hold, "current", lambda: hold)
    def publisher(work, tag, head, *, recovery_guard, recovery_base):
        assert (tag, head, recovery_base) == (f"v{V}", HEAD, BASE)
        recovery_guard(False)
        sequence.append("push")
        recovery_guard(True)
        sequence.append("create")
        return 1000
    monkeypatch.setattr(runner, "publish_release_pr", publisher)
    args = ("checkout", V, OBJ, OLD, 77, 998, BASE, HEAD, mode != "dry")
    if mode in {"missing_hold", "published_before_push"}:
        with pytest.raises(Refuse):
            recovery.open_candidate(*args)
        assert "push" not in sequence
    elif mode == "dry":
        assert recovery.open_candidate(*args) is None
        assert sequence == ["preflight", ("remote", False)]
    else:
        assert recovery.open_candidate(*args) == 1000
        assert sequence == ["preflight", ("remote", False), "preflight", ("remote", False), "push", "preflight", ("remote", True), "create"]


def test_stock_recovery_publisher_uses_create_only_push_and_preserves_original_receipt(tmp_path, monkeypatch):
    calls = []
    branch = f"release/v{V}"
    dest = f"refs/heads/{branch}"
    github_pr = {"number": 1000, "state": "OPEN", "title": f"chore(release): v{V}", "baseRefName": "main",
                 "baseRefOid": BASE, "isDraft": False, "headRefName": branch, "headRefOid": HEAD, "body": "Notes",
                 "isCrossRepository": False, "autoMergeRequest": None}
    def run(argv, **kw):
        calls.append(argv)
        out = ""
        if argv[0] == "uv":
            out = "The release notes"
        elif "ls-remote" in argv and any("push" in call for call in calls):
            out = f"{HEAD}\t{dest}"
        elif argv[:3] == ["gh", "pr", "create"]:
            out = f"https://github.com/{recovery.hzlib.CORE}/pull/1000"
        return SimpleNamespace(returncode=0, stdout=out, stderr="")
    monkeypatch.setattr(runner.edge, "run", run)
    monkeypatch.setattr(runner.edge, "gate", lambda: ["sm", "gate", "run", "--"])
    monkeypatch.setattr(runner, "_verify_checked_release_head", lambda *args: None)
    monkeypatch.setattr(runner, "record_opened_release_pr", lambda *args: pytest.fail("original receipt writer called"))
    monkeypatch.setattr(runner.hzlib, "ghj", lambda *args, **kw: github_pr)
    guards = []
    assert runner.publish_release_pr(str(tmp_path), f"v{V}", HEAD, recovery_guard=guards.append, recovery_base=BASE) == 1000
    assert guards == [False, True]
    assert ["sm", "gate", "run", "--", "git", "push", "--quiet", f"--force-with-lease={dest}:", "origin", f"{HEAD}:{dest}"] in calls
    assert not any("--auto" in call or "--no-verify" in call for call in calls)
    github_pr["autoMergeRequest"] = {"enabled": True}
    with pytest.raises(runner.Stop, match="not the checked one"):
        runner.verify_opened_release_pr(f"v{V}", HEAD, 1000, expected_base=BASE)


def test_local_refuses_an_unreadable_checkout_a_foreign_remote_and_another_version(tmp_path, monkeypatch):
    def fake(answers):
        def run(argv, **kwargs):
            key = argv[3]
            out = answers.get(key, answers.get(" ".join(argv[3:5]), ""))
            return SimpleNamespace(returncode=1 if out is None else 0, stdout=out or "")
        return run

    monkeypatch.setattr(recovery.runner, "_verify_checked_release_head", lambda *args: None)
    monkeypatch.setattr(recovery.edge, "run", fake({"remote": None}))
    with pytest.raises(Refuse, match="cannot verify prepared release checkout"):
        recovery.local(str(tmp_path), V, OLD, BASE, HEAD)
    monkeypatch.setattr(recovery.edge, "run", fake({"remote": "https://example.invalid/other"}))
    with pytest.raises(Refuse, match="only to official Core"):
        recovery.local(str(tmp_path), V, OLD, BASE, HEAD)
    official = f"https://github.com/{recovery.hzlib.CORE}"
    monkeypatch.setattr(recovery.edge, "run", fake({"remote": official, "rev-list": f"{HEAD} {BASE}", "merge-base": "",
                                                     "diff": f":100644 100644 {'5' * 40} {'6' * 40} M\tCHANGELOG.md",
                                                     "show": '[project]\nversion = "0.9.57"\n'}))
    with pytest.raises(Refuse, match="prepared project version differs"):
        recovery.local(str(tmp_path), V, OLD, BASE, HEAD)


def test_remote_refuses_when_github_cannot_be_read(monkeypatch):
    monkeypatch.setattr(recovery.hzlib, "gh", lambda *args: (1, ""))
    with pytest.raises(Refuse, match="cannot verify original release PR"):
        recovery.remote(V, OLD, 998, BASE, HEAD, False)


def test_unreadable_evidence_is_a_refusal_not_a_tool_error(monkeypatch):
    monkeypatch.setattr(recovery, "local", lambda *args: (_ for _ in ()).throw(KeyError("tag")))
    with pytest.raises(Refuse, match="recovery PR evidence unavailable"):
        recovery.open_candidate("/w", V, OBJ, OLD, 7, 998, BASE, HEAD, False)
    with pytest.raises(Refuse, match="expected original PR"):
        recovery.open_candidate("/w", V, OBJ, OLD, 7, 0, BASE, HEAD, False)
