"""`texts_check`: the title and body of a pull request, checked before they are published. The head's term checker
is a fake that answers in the checker's own words (`where:LINE: confidential term #N` on stderr, exit 1); the term
of these tests is an invented word. No process, no network."""

from __future__ import annotations

from pathlib import Path

import pytest

from steuermaschine.engine import Refuse
from steuermaschine.native import NativeRuntime
from steuermaschine.protocols import Result
from steuermaschine.testing import fake_providers
from steuermaschine_heinzel.native.preflight import texts_check
from steuermaschine_heinzel.native.preflight_lib import texts

TERM = "zorblat"  # invented


class Checker:
    """The head's checker: reads the file it is given, as the real one does, and names line and term number only."""

    def __init__(self, terms: bool = True, crash: bool = False):
        self.terms, self.crash, self.calls = terms, crash, []

    def run(self, argv, cwd=None, timeout=None, env=None):
        self.calls.append((list(argv), cwd, env))
        if self.crash:
            return Result(2, "", f"Traceback ... {TERM}")
        if not self.terms:
            return Result(1, "", "No confidential terms configured; set CONFIDENTIAL_TERMS.") if "--require" in argv else Result(
                0, "Confidentiality check skipped: no terms configured (see scripts/check_confidentiality.py).")
        text = Path(argv[-1]).read_text()
        found = [f"commit message:{n}: confidential term #1" for n, line in enumerate(text.splitlines(), 1) if TERM in line]
        return Result(1, "", "\n".join([*found, f"{len(found)} confidential term(s) found; remove them before committing."])) if found else Result(0)


@pytest.fixture
def tree(tmp_path) -> Path:
    wt = tmp_path / "wt"
    (wt / "scripts").mkdir(parents=True)
    (wt / "scripts" / "check_confidentiality.py").write_text("")
    (tmp_path / "terms").write_text(f"{TERM}\n")
    return wt


def runtime_of(commands, terms: Path | None) -> NativeRuntime:
    return NativeRuntime(fake_providers(commands=commands), {"preflight_terms_file": str(terms)} if terms else {}, None)


def test_a_clean_title_and_body_have_no_problem_and_the_texts_never_reach_an_argument(tree, tmp_path):
    checker = Checker()
    assert texts_check(runtime_of(checker, tmp_path / "terms"), tree, title="fix(web): short", body="Why.\n\nWhat.") == []
    assert len(checker.calls) == 2 and all(argv[:4] == ["uv", "run", "--quiet", "--script"] and "--require" in argv and argv[-2] == "--commit-msg" for argv, _, _ in checker.calls)
    assert all(env["CONFIDENTIAL_TERMS_FILE"] == str(tmp_path / "terms") and cwd == str(tree) for _, cwd, env in checker.calls)
    assert not any("short" in word or "Why" in word for argv, _, _ in checker.calls for word in argv)


def test_the_title_rule_is_the_commit_subject_rule_and_does_not_repeat_the_title(tree, tmp_path):
    rt, long = runtime_of(Checker(), tmp_path / "terms"), "feat(cli): " + "x" * 70
    assert texts_check(rt, tree, title=long, body="") == ["PR title: 81 chars > 72 -> shorten the summary to <= 65 chars (a squash adds ' (#N)')"]
    problems = texts_check(rt, tree, title="Update stuff", body="")
    assert len(problems) == 1 and problems[0].startswith("PR title: not conventional -> 'type(scope): summary'") and "Update stuff" not in problems[0]


def test_a_term_is_named_by_its_line_only_never_by_itself(tree, tmp_path):
    problems = texts_check(runtime_of(Checker(), tmp_path / "terms"), tree, title=f"fix(web): about {TERM}", body=f"fine\nmore\nabout {TERM} here\n{TERM} again")
    assert problems == ["PR title: contains a confidential term (line 1) -> reword that line", "PR body: contains a confidential term (line 3) -> reword that line",
                        "PR body: contains a confidential term (line 4) -> reword that line"]
    assert TERM not in "\n".join(problems)


def test_a_configured_terms_file_that_cannot_be_read_refuses(tree, tmp_path):
    checker = Checker()
    with pytest.raises(Refuse) as missing:
        texts_check(runtime_of(checker, tmp_path / "gone"), tree, title="fix(web): short", body="x")
    assert "cannot be read" in missing.value.message and "nothing may be published" in missing.value.message and not checker.calls
    locked = tmp_path / "terms"
    locked.chmod(0)
    try:
        with pytest.raises(Refuse):
            texts_check(runtime_of(checker, locked), tree, title="fix(web): short", body="x")
    finally:
        locked.chmod(0o600)
    assert not checker.calls


def test_no_terms_no_checker_and_a_checker_without_a_verdict_refuse_and_say_nothing_of_the_output(tree, tmp_path):
    with pytest.raises(Refuse) as unset:  # no terms file configured and the checker's own sources are empty
        texts_check(runtime_of(Checker(terms=False), None), tree, title="fix(web): short", body="")
    assert "set preflight_terms_file" in unset.value.message
    with pytest.raises(Refuse) as empty:  # a configured file without a term
        texts_check(runtime_of(Checker(terms=False), tmp_path / "terms"), tree, title="fix(web): short", body="")
    assert "has no term" in empty.value.message
    with pytest.raises(Refuse) as crashed:
        texts_check(runtime_of(Checker(crash=True), tmp_path / "terms"), tree, title="fix(web): short", body="")
    assert "exit 2 and no verdict" in crashed.value.message and TERM not in crashed.value.message
    with pytest.raises(Refuse) as bare:
        texts_check(runtime_of(Checker(), tmp_path / "terms"), tmp_path, title="fix(web): short", body="")
    assert "has no scripts/check_confidentiality.py" in bare.value.message


def test_without_a_configured_file_the_checker_runs_with_its_own_sources(tree):
    checker = Checker()
    assert texts.check(checker, tree, "fix(web): short", f"about {TERM}") == ["PR body: contains a confidential term (line 1) -> reword that line"]
    assert all(env is None and "--require" not in argv for argv, _, env in checker.calls)


# ----------------------------------------------------------------------------- cqzla: a trusted checker for a private repo
def _git(*args, cwd):
    import os
    import subprocess

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


SCRIPT = "# the reviewed checker\nprint('ok')\n"


@pytest.fixture
def management(tmp_path):
    """A Core repository (its checker and lock on main), a clone of it with origin/main, and a management worktree
    without a checker whose origin names the private repository."""
    upstream = tmp_path / "core-upstream"
    (upstream / "scripts").mkdir(parents=True)
    (upstream / "scripts" / "check_confidentiality.py").write_text(SCRIPT)
    (upstream / "scripts" / "check_confidentiality.py.lock").write_text("lock\n")
    _git("init", "-q", "-b", "main", cwd=upstream)
    _git("add", "-A", cwd=upstream)
    _git("commit", "-qm", "core", cwd=upstream)
    clone = tmp_path / "core"
    _git("clone", "-q", str(upstream), str(clone), cwd=tmp_path)
    (clone / "scripts" / "check_confidentiality.py").write_text("# tampered working tree\n")  # only origin/main counts
    wt = tmp_path / "mgmt"
    wt.mkdir()
    _git("init", "-q", cwd=wt)
    _git("remote", "add", "origin", "git@github.com:someone/heinzel-management.git", cwd=wt)
    (tmp_path / "terms").write_text(f"{TERM}\n")
    return wt, clone


def trusted_runtime(commands, tmp_path, clone, terms="terms", repos=("heinzel-management",)):
    settings = {"preflight_terms_file": str(tmp_path / terms), "preflight_trusted_checker_repos": list(repos), "core_repo_dir": str(clone)}
    return NativeRuntime(fake_providers(commands=commands), settings, None)


class Seen(Checker):
    """Also keeps the bytes of the script the checker would run, read at the time of the call."""

    def run(self, argv, cwd=None, timeout=None, env=None):
        script = Path(argv[4])
        self.script = (script.read_text(), (script.parent / (script.name + ".lock")).read_text())
        return super().run(argv, cwd=cwd, timeout=timeout, env=env)


def test_a_registered_private_repo_uses_cores_checker_from_origin_main(management, tmp_path):
    wt, clone = management
    checker = Seen()
    assert texts_check(trusted_runtime(checker, tmp_path, clone), wt, title="docs: short", body="clean") == []
    assert checker.script == (SCRIPT, "lock\n") and all("--require" in argv for argv, _, _ in checker.calls)
    problems = texts_check(trusted_runtime(Seen(), tmp_path, clone), wt, title="docs: short", body=f"about {TERM}")
    assert problems == ["PR body: contains a confidential term (line 1) -> reword that line"]


def test_the_trusted_checker_refuses_without_a_core_clone_or_terms_and_an_unknown_repo_still_refuses(management, tmp_path):
    wt, clone = management
    for rt, said in ((trusted_runtime(Seen(), tmp_path, tmp_path / "nothing"), "Core clone"),
                     (trusted_runtime(Seen(), tmp_path, clone, terms="gone"), "cannot be read"),
                     (trusted_runtime(Seen(), tmp_path, clone, repos=("other",)), "has no scripts/check_confidentiality.py")):
        with pytest.raises(Refuse) as no:
            texts_check(rt, wt, title="docs: short", body="x")
        assert said in no.value.message and "nothing may be published" in no.value.message
    no_terms = NativeRuntime(fake_providers(commands=Seen()), {"preflight_trusted_checker_repos": ["heinzel-management"], "core_repo_dir": str(clone)}, None)
    with pytest.raises(Refuse) as missing:
        texts_check(no_terms, wt, title="docs: short", body="x")
    assert "preflight_terms_file" in missing.value.message


def test_a_core_blob_that_does_not_match_its_id_refuses(management, tmp_path, monkeypatch):
    wt, clone = management
    real = texts._git_bytes

    def corrupted(repo, *args):
        out = real(repo, *args)
        return out + b"#" if args[0] == "cat-file" else out

    monkeypatch.setattr(texts, "_git_bytes", corrupted)
    with pytest.raises(Refuse) as no:
        texts_check(trusted_runtime(Seen(), tmp_path, clone), wt, title="docs: short", body="x")
    assert "does not match its blob id" in no.value.message


@pytest.mark.parametrize(("answer", "why"), [((124, b""), "timed out"), ((127, b""), "no git or no such directory"), ((1, b""), "failed in the Core clone"),
                                             (OSError("denied"), "could not run in the Core clone")])
def test_git_reads_through_the_runner_refuse_every_failure(tmp_path, monkeypatch, answer, why):
    from steuermaschine.defaults import Subprocess

    def run_bytes(self, argv, cwd, timeout, env):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(Subprocess, "run_bytes", run_bytes)
    with pytest.raises(texts.Unchecked, match=why):
        texts._git_bytes(tmp_path, "rev-parse", "HEAD")
    assert texts.repo_name(tmp_path) == ""


def test_a_core_path_without_a_blob_id_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(texts, "_git_bytes", lambda repo, *args: b"not-a-blob\n")
    with pytest.raises(texts.Unchecked, match="has no blob id at origin/main"):
        texts._verified_blob(tmp_path, "scripts/check_confidentiality.py")
