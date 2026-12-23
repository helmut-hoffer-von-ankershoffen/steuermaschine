"""Clean file trees do not make committed identities or message bodies public."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine.config import Project, child_environment
from steuermaschine.defaults import Subprocess
from steuermaschine.engine import Refuse
from steuermaschine.native import NativeRuntime, using
from steuermaschine.testing import fake_providers
from steuermaschine_heinzel import confidentiality
from steuermaschine_heinzel.native import preflight
from steuermaschine_heinzel.native.ship_lib import deps, public_identity, push_gate, ship
from steuermaschine_heinzel.native.ship_lib.public_identity import check

TERM = "fictionalmarker"


def git(repo, *args, env=None):
    result = Subprocess().run(["git", *args], cwd=str(repo), env=env, timeout=10)
    assert result.rc == 0, "fixture Git command failed"
    return result.out.strip()


def commit(repo, message="fix: clean content", **identity):
    git(repo, "commit", "--allow-empty", "-qm", message, env=child_environment(**identity))
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for name in ("CONFIDENTIAL_TERMS", "CONFIDENTIAL_TERMS_FILE", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-qb", "main")
    git(repo, "config", "user.name", "Public Author")
    git(repo, "config", "user.email", "123+public@users.noreply.github.com")
    git(repo, "config", "commit.gpgsign", "false")
    base = commit(repo, f"fix: inherited {TERM}")
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    git(repo, "switch", "-qc", "fix/proposed")
    terms = tmp_path / "terms"
    terms.write_text(TERM)
    rt = NativeRuntime(fake_providers(commands=Subprocess()), {"preflight_terms_file": str(terms)}, Project(name="test", plugin="heinzel", root=repo))
    return repo, rt


@pytest.mark.parametrize("field", ["GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "message"])
def test_push_refuses_private_metadata_before_ci_or_network_mutation(prepared, monkeypatch, field):
    repo, rt = prepared
    kwargs = {} if field == "message" else {field: f"{TERM}@example.invalid" if field.endswith("EMAIL") else TERM}
    commit(repo, f"fix: clean subject\n\nPrivate body {TERM}" if field == "message" else "fix: clean subject", **kwargs)
    assert git(repo, "diff", "origin/main", "HEAD") == ""  # the failed-public-PR case: identical clean tree
    monkeypatch.setattr(preflight, "meta_of", lambda *a, **k: SimpleNamespace(problems=[], commits=0, branch="fix/proposed"))
    monkeypatch.setattr(push_gate, "check", lambda *a: pytest.fail("CI gate must not be reached"))
    with using(rt):
        result = ship.push("24", str(repo))
    assert result.returncode == 1
    assert "commit 1" in result.stdout and ("message" if field == "message" else "metadata") in result.stdout
    assert TERM not in result.stdout + result.stderr


@pytest.mark.parametrize(("name", "content", "said"), [
    (f".coverage.{TERM}s-Mac.pid7", b"clean", "commit 2, the name of a file, rule 1"), ("a.bin", b"\0\1SQLite\0/Users/" + TERM.encode() + b"/x\0", "a.bin (binary), rule 1"),
    ("wide.txt", f"one\ntwo {TERM}\n".encode("utf-16"), "wide.txt (binary), rule 1"), ("bare.txt", f"one\ntwo {TERM}\n".encode("utf-16-le"), "bare.txt (binary), rule 1"),
    ("src/a.txt", f"one\ntwo {TERM}\n".encode(), "src/a.txt:2, rule 1"), (f"{TERM}.txt", TERM.encode(), "a file whose name holds one too:1, rule 1")])
def test_push_refuses_a_term_in_the_name_or_the_content_of_a_file_even_when_a_later_commit_removes_it(prepared, monkeypatch, name, content, said):
    """23 Dec 2026: the owner's name stood in the names of two binary files, and only messages were read."""
    repo, rt = prepared
    commit(repo)
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_bytes(content)
    git(repo, "add", "-A")
    commit(repo)
    git(repo, "rm", "-q", name)
    commit(repo)
    with using(rt):
        problems, count = check(rt, repo, "fix/proposed")
    assert count == 3 and any(said.replace("commit 2", "commit") in problem.replace("commit 2", "commit") for problem in problems), problems
    assert TERM not in "".join(problems) and all(problem.startswith("confidential: ") for problem in problems)


@pytest.mark.parametrize(("text", "found"), [
    ("Fictional\u200bMarker", 1), ("ﬁctionalmarker", 1), ("f\u0131ctionalmarker", 1), ("F\u0130CTIONALMARKER", 1), ("grün fictional marker", 0), ("the first line\nfictionalmarker, ü", 1),
    ("fictional", 0), ("", 0)])
def test_a_term_is_found_behind_invisible_and_other_letters(text, found):
    """The look for the longest word first must not lose what the pattern itself takes for the same letter."""
    hits = list(confidentiality.scan("x", text, confidentiality.patterns([TERM])))
    assert len(hits) == found and (not found or hits[0].line == text.count("\n") + 1)


@pytest.mark.parametrize("data", [
    "ein fictionalmarker, ü".encode("utf-16"), "a fictionalmarker".encode("utf-16-le"), "a fictionalmarker".encode("utf-16-be"), "a fictionalmarker".encode("utf-32"),
    b"\xff\xfe\0\1\2fictionalmarker\0", b"\xfe\xfffictionalmarker", b"\0\1fictionalmarker\0"])  # the last three are binary: they only begin like UTF-16, or not even that
def test_a_term_is_found_in_wide_text_and_in_what_only_begins_like_it(data):
    assert [finding.term for finding in confidentiality.scan("x", confidentiality.text_bytes(data), confidentiality.patterns([TERM]))][:1] == [1]


def test_other_binary_data_is_its_printable_strings():
    assert confidentiality.text_bytes(b"\0\1\2abcdef\0") == "abcdef" and confidentiality.text_bytes(b"caf\xe9 words") == " words"


def test_what_the_public_main_holds_already_and_a_private_repository_are_no_finding(prepared, monkeypatch):
    repo, rt = prepared
    git(repo, "switch", "-q", "main")
    (repo / "a.txt").write_text(f"{TERM}\n")
    git(repo, "add", "-A")
    git(repo, "update-ref", "refs/remotes/origin/main", commit(repo))
    git(repo, "switch", "-qc", "fix/next")
    (repo / "a.txt").write_text(f"{TERM}\nmore\n")
    git(repo, "add", "-A")
    commit(repo)
    with using(rt):
        assert check(rt, repo, "fix/next") == ([], 1)
        (repo / "a.txt").write_text(f"{TERM}\n{TERM}\n")
        git(repo, "add", "-A")
        commit(repo)
        assert len(check(rt, repo, "fix/next")[0]) == 1
        git(repo, "remote", "add", "origin", "https://github.com/example/private.git")
        for visibility, found in (("public", 1), ("private", 0), (None, 1)):
            monkeypatch.setattr(public_identity.Gh, "try_json", lambda self, argv, visibility=visibility: ({"visibility": visibility} if visibility else None, ""))
            assert len(check(rt, repo, "fix/next")[0]) == found


def test_local_proposed_range_includes_merge_sides_and_ignores_replacements(prepared, monkeypatch):
    repo, rt = prepared
    bad = commit(repo, f"fix: clean subject\n\nTrailer: {TERM}")
    git(repo, "switch", "-qc", "side")
    commit(repo, GIT_COMMITTER_EMAIL="public@host.local")
    git(repo, "switch", "-q", "fix/proposed")
    commit(repo)
    git(repo, "merge", "--no-ff", "--no-edit", "side")
    git(repo, "replace", bad, git(repo, "rev-parse", "origin/main"))
    git(repo, "switch", "-q", "main")  # HEAD is clean, but this is not the proposed branch
    monkeypatch.setattr(preflight, "meta_of", lambda *a, **k: SimpleNamespace(problems=[], commits=0, branch="fix/proposed"))
    with using(rt):
        findings, count = deps.commit_meta(repo, "24")
    assert count == 4
    assert any("message" in f for f in findings) and any("machine-email" in f for f in findings)
    assert TERM not in str(findings)


def test_clean_metadata_reaches_existing_push_gate(prepared, monkeypatch):
    repo, rt = prepared
    commit(repo)
    monkeypatch.setattr(preflight, "meta_of", lambda *a, **k: SimpleNamespace(problems=[], commits=1, branch="fix/proposed"))
    monkeypatch.setattr(push_gate, "check", lambda pr: (75, ["WAIT: existing gate"]))
    with using(rt):
        result = ship.push("fix/proposed", str(repo))
    assert result.returncode == 75 and "WAIT: existing gate" in result.stdout
    assert check(rt, repo, "fix/proposed") == ([], 1)


@pytest.mark.parametrize("failure", ["terms", "missing-ref", "missing-base", "shallow", "moved"])
def test_unknown_range_or_policy_refuses(prepared, monkeypatch, failure):
    repo, rt = prepared
    head = commit(repo)
    ref = "fix/proposed"
    if failure == "terms":
        Path(rt.settings["preflight_terms_file"]).write_text("")
    elif failure == "missing-ref":
        ref = "fix/missing"
    elif failure == "missing-base":
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    elif failure == "shallow":
        (repo / ".git" / "shallow").write_text(head + "\n")
    else:
        from steuermaschine_heinzel.native.ship_lib import public_identity
        original = public_identity.commit_findings

        def move(*args):
            commit(repo)
            return original(*args)

        monkeypatch.setattr(public_identity, "commit_findings", move)
    with pytest.raises(Refuse) as error:
        check(rt, repo, ref)
    assert TERM not in str(error.value) and str(repo) not in str(error.value)


@pytest.mark.parametrize("override", [False, True])
def test_pr_update_sets_public_identity_and_checks_each_resumed_merge(prepared, tmp_path, monkeypatch, override):
    from steuermaschine_heinzel.native import pr_update
    from steuermaschine_heinzel.native.queue_lib import hzlib

    repo, rt = prepared
    remote = tmp_path / "origin.git"
    git(repo, "init", "--bare", str(remote))
    git(repo, "remote", "add", "origin", f"https://github.com/{hzlib.CORE}.git")
    published = commit(repo, f"build: published dependency update {TERM}", GIT_AUTHOR_NAME="dependabot[bot]")
    git(repo, "switch", "main")
    main = commit(repo)
    git(repo, "push", str(remote), "main", "fix/proposed")
    git(repo, "switch", "fix/proposed")
    git(repo, "config", "user.name", TERM)
    git(repo, "config", "user.email", "fixture@workstation.local")
    if override:
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_NAME", "Other Identity")
            monkeypatch.setenv(f"GIT_{role}_EMAIL", "other@example.invalid")
    info = {"state": "OPEN", "headRefName": "fix/proposed", "headRefOid": published, "isCrossRepository": False}
    monkeypatch.setattr(hzlib, "ghj", lambda *args, **_: {"object": {"sha": main}} if args[0] == "api" else info)
    monkeypatch.setattr(deps, "gate", lambda: [])
    run = rt.providers.commands.run

    def local_transport(argv, **kwargs):
        if "push" in argv or "fetch" in argv:
            assert argv[:3] == ["git", "-C", str(repo)]
            argv = [str(remote) if arg == "origin" else arg for arg in argv]
        return run(argv, **kwargs)

    monkeypatch.setattr(rt.providers.commands, "run", local_transport)

    def update(push):
        return pr_update.update(rt, hzlib.CORE, "core", 24, str(repo), push, requeue_after=False)

    fresh = update(False)
    expected = f"{hzlib.OWNER} <{hzlib.OWNER_EMAIL}>"
    assert git(repo, "show", "-s", "--format=%an <%ae>%n%cn <%ce>", fresh.after).splitlines() == [expected] * 2

    # An interrupted or superseded local merge has the right subject and parents. Inspect its actual metadata.
    public = child_environment(GIT_AUTHOR_NAME=hzlib.OWNER, GIT_AUTHOR_EMAIL=hzlib.OWNER_EMAIL,
                               GIT_COMMITTER_NAME=hzlib.OWNER, GIT_COMMITTER_EMAIL=hzlib.OWNER_EMAIL)
    for reason in ("author", "committer", "message"):
        env = dict(public)
        if reason != "message":
            env[f"GIT_{reason.upper()}_EMAIL"] = f"{TERM}@example.invalid"
        message = pr_update.SUBJECT + (f"\n\n{TERM}" if reason == "message" else "")
        git(repo, "commit", "--amend", "--reset-author", "-qm", message, env=env)
        with pytest.raises(Refuse, match="nothing was pushed") as refused:
            update(True)
        assert TERM not in str(refused.value)
        assert git(remote, "rev-parse", "fix/proposed") == published
    git(repo, "reset", "--hard", fresh.after)
    git(repo, "tag", "-am", "local annotation", "local-only", fresh.after, env=public)
    git(repo, "config", "push.followTags", "true")
    assert update(True).pushed
    assert not git(remote, "tag", "--list")
    assert git(remote, "rev-parse", "fix/proposed") == fresh.after
