"""No push of sm carries a credential: the commits are scanned first, and what cannot be scanned is not pushed."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from steuermaschine import defaults, leaks
from steuermaschine.protocols import Result
from steuermaschine.pushing import push

SHA = "a" * 40
ROW = {"Commit": "b" * 40, "File": "src/a.py", "StartLine": 7, "RuleID": "aws-access-token", "Secret": "THE-VALUE", "Match": "key = THE-VALUE"}


def ask(answer, seen=None):
    def run(argv, cwd=None, timeout=None, env=None):
        if seen is not None:
            seen.append((argv, cwd, env))
        if isinstance(answer, Exception):
            raise answer
        return answer

    return leaks.refusal(run, "/w", SHA, "origin", {"PATH": "/bin", "GITLEAKS_CONFIG": "/elsewhere"})


def test_exactly_the_commits_the_remote_does_not_have_are_scanned_with_the_repositorys_own_configuration():
    seen = []
    assert ask(Result(0, "[]", ""), seen) == ""
    ((argv, cwd, env),) = seen
    assert argv[:3] == ["gitleaks", "git", "--redact"] and f"--log-opts=--diff-merges=remerge {SHA} --not --remotes=origin" in argv and argv[-1] == "." and cwd == "/w"
    assert env == {"PATH": "/bin"}


def test_a_finding_is_named_by_commit_file_line_and_rule_and_never_by_its_value():
    said = ask(Result(9, json.dumps([ROW, {**ROW, "File": "b/x.env"}]), "THE-VALUE"))
    assert said.startswith(f"2 credential(s) in the commits to push: {'b' * 10} src/a.py:7 (aws-access-token), {'b' * 10} x.env:7") and "THE-VALUE" not in said
    assert "nothing was pushed" in said and "and 2 more" in ask(Result(9, json.dumps([ROW] * 7), ""))


@pytest.mark.parametrize("answer", [
    Result(1, "", "THE-VALUE"), Result(0, "", ""), Result(0, "{}", ""), Result(0, json.dumps([ROW]), ""), Result(9, "[]", ""), Result(124, "[]", ""),
    Result(127, "", ""), FileNotFoundError("gitleaks")])
def test_a_scan_that_did_not_happen_is_a_refusal_and_repeats_nothing_of_what_was_said(answer):
    said = ask(answer)
    assert "nothing was pushed" in said and "THE-VALUE" not in said
    assert ("is not installed" in said) == (isinstance(answer, Exception) or answer.rc == 127)


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks is not installed here")
def test_with_the_real_tools_a_credential_never_reaches_the_remote_not_even_from_the_resolution_of_a_conflict(tmp_path, monkeypatch):
    """gitleaks as the CI runs it does not see what is added in a merge commit."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("SM_TEST_ALLOW_LOCAL_PUSH", "git push")
    work, key = tmp_path / "work", "AKIA" + "Q3ZXK7PLMN4VTB2C"

    def git(*args, cwd=work, check=True):
        return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()

    def commit(text, name="a"):
        (work / name).write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", "x")
        return git("rev-parse", "HEAD")

    def send(ref):
        sha = git("rev-parse", "HEAD")
        return push(["git", "push", "-q", "origin", f"HEAD:refs/heads/{ref}"], run=defaults.Subprocess().run, where=work, sha=sha, ref=f"refs/heads/{ref}", before="", timeout=60)

    git("init", "-q", "--bare", str(tmp_path / "remote.git"), cwd=tmp_path)
    git("init", "-q", "-b", "main", str(work), cwd=tmp_path)
    for name, value in (("user.name", "Example"), ("user.email", "example@example.org")):
        git("config", name, value)
    git("remote", "add", "origin", str(tmp_path / "remote.git"))
    commit("one\n")
    assert send("main").rc == 0
    git("fetch", "-q")
    git("checkout", "-q", "-b", "topic")
    commit("topic\n")
    git("checkout", "-q", "main")
    commit("main\n")
    git("checkout", "-q", "topic")
    git("merge", "-q", "main", check=False)
    merged = commit(f'key = "{key}"\n')
    done = send("topic")
    assert done.refused and merged[:10] in done.refused and "a:1 (aws-access-token)" in done.refused and key not in done.refused + done.err + done.out
    assert "topic" not in git("ls-remote", "origin")
    (work / ".gitleaks.toml").write_text('[extend]\nuseDefault = true\n[[allowlists]]\ndescription = "x"\nregexes = ["Q3ZXK7PLMN4VTB2C"]\n')
    commit("clean\n")  # the repository's own configuration counts, and a later commit does not take a credential out of an earlier one
    assert send("topic").rc == 0 and Path(work / ".gitleaks.toml").is_file()
