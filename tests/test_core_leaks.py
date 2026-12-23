"""No push of sm carries a credential: the commits are scanned first, and what cannot be scanned is not pushed."""

import json
import marshal
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from steuermaschine import defaults, leaks
from steuermaschine.config import child_environment
from steuermaschine.protocols import Result
from steuermaschine.pushing import push

SHA, KEY = "a" * 40, leaks.INVENTED
ROW = {"commit": "b" * 40, "place": "src/a.py:7", "rule": "aws-access-token", "fingerprint": "PRINT"}
# On CI a missing gitleaks is a failure of these tests, never a reason to skip the proof of the scan (#306)
real = pytest.mark.skipif(shutil.which("gitleaks") is None and not os.environ.get("CI"), reason="gitleaks is not installed here")


def test_the_invented_key_is_whole_in_no_file_not_even_in_the_compiled_one():
    """CI scans the folder with the .pyc files in it: two parts added with a plus are one word there (#306's first run)."""
    source = Path(leaks.__file__).read_text()
    assert KEY not in source
    assert KEY.encode() not in marshal.dumps(compile(source, "leaks.py", "exec"))
    assert KEY.encode() in marshal.dumps(compile(f"KEY = {KEY[:4]!r} + {KEY[4:]!r}", "plus.py", "exec")), "the plus is what joins them"


# ---- what a push hears ------------------------------------------------------------------------------------------------

def ask(answer, seen=None):
    def run(argv, cwd=None, timeout=None, env=None):
        if seen is not None:
            seen.append((argv, cwd, env))
        return answer

    return leaks.refusal(run, "/w", SHA, "origin", {"PATH": "/bin", "GITLEAKS_CONFIG": "/elsewhere", "GIT_DIR": "/other"})


def said(found=(), failed=""):
    return Result(0, json.dumps({"found": list(found), "failed": failed}), "")


def test_the_scan_is_a_program_of_its_own_and_loads_nothing_from_the_repository():
    seen = []
    assert ask(said(), seen) == ""
    ((argv, cwd, env),) = seen
    assert argv[1:] == ["-P", "-m", "steuermaschine.leaks", SHA, "origin"] and cwd == "/w" and env == {"PATH": "/bin"}


def test_a_finding_is_named_by_commit_place_and_rule_with_the_way_out_of_a_false_alarm_first():
    text = ask(said([ROW, {**ROW, "place": "message:3"}]))
    assert text.startswith(f"2 credential(s) in the commits to push: {'b' * 10} src/a.py:7 (aws-access-token), {'b' * 10} message:3")
    assert "nothing was pushed" in text and text.index(".gitleaksignore (the first is PRINT)") < text.index("gitleaks:allow") and "and 2 more" in ask(said([ROW] * 7))


@pytest.mark.parametrize("answer", [
    said(failed="git log failed"), Result(1, "", "THE-VALUE"), Result(0, "", "THE-VALUE"), Result(0, "[]", ""), Result(0, "{}", ""), Result(0, '{"found": [1], "failed": ""}', ""),
    Result(124, "", "timed out")])
def test_a_scan_that_did_not_happen_is_a_refusal_and_repeats_nothing_of_what_was_said(answer):
    text = ask(answer)
    assert text.startswith("the commits could not be scanned for credentials (") and "; nothing was pushed. " in text and "THE-VALUE" not in text
    assert text.endswith(f"in /w: gitleaks git --redact --log-opts='{leaks.VIEWS[0]} {SHA[:12]} --not --remotes=origin' .")  # how to see what is wrong


# ---- what gitleaks says -----------------------------------------------------------------------------------------------

class Tools:
    """Git says how many lines the commits add; gitleaks answers as told."""

    def __init__(self, *answers, count="1\t0\ta.py\n"):
        self.answers, self.count = list(answers), count

    def run(self, argv, cwd=None, timeout=None, env=None):
        return self.answers.pop(0) if argv[0] == "gitleaks" else Result(0, self.count, "")


CLEAN = "\x1b[90m3:22AM\x1b[0m \x1b[32mINF\x1b[0m \x1b[1m{} commits scanned.\x1b[0m\n3:22AM INF scanned ~70 bytes (70 bytes) in 41.1ms\n3:22AM INF no leaks found"


@pytest.mark.parametrize(("code", "out", "err"), [
    (0, "[]", CLEAN.format(0)),  # git showed nothing, and gitleaks calls it clean
    (0, "[]", "3:22AM ERR [git] fatal: unrecognized argument: --diff-merges=remerge\n" + CLEAN.format(1)), (0, "[]", "fatal: bad revision\n" + CLEAN.format(1)),
    (0, "", CLEAN.format(1)), (0, "{}", CLEAN.format(1)), (0, "[1]", CLEAN.format(1)), (0, '[{"Commit": "a"}]', CLEAN.format(1)), (9, "[]", CLEAN.format(1)), (1, "[]", ""), (124, "[]", ""),
    (127, "", "")])
def test_an_error_below_gitleaks_or_a_report_that_does_not_fit_is_a_scan_that_did_not_happen(code, out, err):
    with pytest.raises(leaks.Failed) as why:
        list(leaks.Scan(Tools(Result(code, out, err), Result(0, "[]", CLEAN.format(0))), Path("/w"), {}).commits([SHA]))
    assert ("brew install gitleaks" in str(why.value)) == (code == 127) and "fatal" not in str(why.value)


def test_git_that_could_not_tell_moved_files_from_new_ones_showed_them_all_the_same(numbers="1\t0\ta.py\n"):
    """A commit that moved and changed 1,300 files was refused: two warnings of git were taken for a scan that broke."""
    words = ("4:18AM WRN warning: exhaustive rename detection was skipped due to too many files.\n"
             "4:18AM WRN warning: you may want to set your diff.renameLimit variable to at least 1300 and retry the command.\n")
    assert list(leaks.Scan(Tools(*[Result(0, "[]", words + CLEAN.format(2))] * 2, count=numbers), Path("/w"), {}).commits([SHA])) == []
    with pytest.raises(leaks.Failed):
        list(leaks.Scan(Tools(*[Result(0, "[]", words.replace("too many files.", "too many files; and more") + CLEAN.format(2))] * 2, count=numbers), Path("/w"), {}).commits([SHA]))


@pytest.mark.parametrize("numbers", ["", "-\t-\ta.png\n", "0\t3\ta.py\n"])  # an empty commit, a binary file, only lines taken out
def test_a_push_that_adds_no_text_reads_no_commit_and_is_clean(numbers):
    clean = Result(0, "[]", CLEAN.format(0))
    assert list(leaks.Scan(Tools(clean, clean, count=numbers), Path("/w"), {}).commits([SHA])) == []


@pytest.mark.parametrize(("data", "is_wide"), [
    ("plain words\n".encode("utf-16"), True), ("plain words\n".encode("utf-16-le"), True), ("plain words\n".encode("utf-16-be"), True), (b"\0\1\2\3 plain words and more", False),
    (b"\0" * 60 + bytes(range(1, 200)) * 9, False), (b"", False), (b"a\0", True)])
def test_text_with_two_bytes_for_a_letter_is_told_from_binary_data(data, is_wide):
    assert leaks.wide(data) is is_wide


# ---- with the real tools ----------------------------------------------------------------------------------------------

@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("SM_TEST_ALLOW_LOCAL_PUSH", "git push")
    return child_environment(drop_prefixes=("GIT_",), GIT_CONFIG_GLOBAL="/dev/null")


@real
def test_the_tools_prove_themselves_once_per_version_in_every_kind_of_commit(tmp_path, quiet, monkeypatch):
    proofs, ran = tmp_path / "state/proof.json", []

    class Watched(defaults.Subprocess):
        def run(self, argv, *args, **more):
            ran.append(argv[:2])
            return super().run(argv, *args, **more)

    leaks.prove(Watched(), quiet, proofs)
    assert ["gitleaks", "git"] in ran and ["gitleaks", "dir"] in ran and len(json.loads(proofs.read_text())) == 1
    ran.clear()
    leaks.prove(Watched(), quiet, proofs)
    assert ran == [["gitleaks", "version"], ["git", "version"]]
    proofs.write_text('["8.0.0 git version 2.30"]')  # another gitleaks, or another git
    leaks.prove(Watched(), quiet, proofs)
    assert ["gitleaks", "git"] in ran


@real
def test_the_program_says_what_it_found_or_why_it_could_not_look(tmp_path, quiet, monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "r"
    folder.mkdir()
    monkeypatch.chdir(folder)
    people = {f"GIT_{role}_{what}": "e@example.org" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    places = leaks.example(leaks.Scan(defaults.Subprocess(), folder, {**quiet, **people}))
    said = leaks.main("HEAD", "origin")
    assert said["failed"] == "" and len(said["found"]) == len(places) and KEY not in json.dumps(said)
    assert (tmp_path / "state/leaks-proof.json").is_file()
    (folder / ".gitleaksignore").write_text("".join(f"{row['fingerprint']}\n" for row in said["found"]) + "# all of them\n")
    assert leaks.main("HEAD", "origin") == {"found": [], "failed": ""}
    assert leaks.main("no-such-commit", "origin") == {"found": [], "failed": "git rev-list failed"}
    monkeypatch.setattr(leaks.Scan, "everything", lambda self, revisions: 1 / 0)
    assert leaks.main("HEAD", "origin") == {"found": [], "failed": "ZeroDivisionError"}  # its kind alone: a text may hold a line of the commits


def test_without_gitleaks_nothing_is_ever_called_clean(tmp_path):
    class Bare(defaults.Subprocess):
        def run(self, argv, *args, **more):
            return Result(127, "", "") if argv[0] == "gitleaks" else super().run(argv, *args, **more)

    with pytest.raises(leaks.Failed, match="brew install gitleaks"):
        leaks.prove(Bare(), child_environment(), tmp_path / "proof.json")


@real
@pytest.mark.parametrize(("views", "unseen"), [
    (("--full-history --diff-filter=tuxdb",), ["amended:2", "attribute:2", "clone:2", "conflict:2", "link:2", "merge:2", "octopus:2"]),  # as gitleaks asks git by itself
    (("--full-history --diff-filter=tuxdb --diff-merges=remerge", leaks.VIEWS[1]), ["attribute:2", "clone:2", "link:2"]),
    (leaks.VIEWS[:1], ["octopus:2"]), ((leaks.VIEWS[0], leaks.VIEWS[0]), None), (("--diff-merges=unheard-of",), None)])
def test_a_scan_that_misses_a_kind_or_sees_one_twice_is_never_trusted(tmp_path, quiet, monkeypatch, views, unseen):
    monkeypatch.setattr(leaks, "VIEWS", views)
    with pytest.raises(leaks.Failed) as why:
        leaks.prove(defaults.Subprocess(), quiet, tmp_path / "proof.json")
    assert not (tmp_path / "proof.json").exists() and KEY not in str(why.value)
    if unseen is not None:
        hidden, _, seen = str(why.value).partition(" was seen in ")
        assert [place for place in unseen if place not in hidden] == [] and [place for place in unseen if f"{place}," in f"{seen},"] == []


@real
def test_with_the_real_tools_no_credential_reaches_the_remote(tmp_path, quiet, monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / "state"))
    work = tmp_path / "work"

    def git(*args, cwd=work, check=True):
        return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()

    def commit(text, name="a", message="x"):
        (work / name).write_bytes(text.encode())
        git("add", "-A")
        git("commit", "-q", "-m", message)
        return git("rev-parse", "HEAD")

    def send():
        sha = git("rev-parse", "HEAD")
        return push(["git", "push", "-q", "origin", "HEAD:refs/heads/topic"], run=defaults.Subprocess().run, where=work, sha=sha, ref="refs/heads/topic", before="", timeout=60)

    git("init", "-q", "--bare", str(tmp_path / "remote.git"), cwd=tmp_path)
    git("init", "-q", "-b", "main", str(work), cwd=tmp_path)
    for name, value in (("user.name", "Example"), ("user.email", "example@example.org"), ("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")):
        git("config", name, value)
    git("config", "remote.origin.url", str(tmp_path / "remote.git"))
    commit("one\n")
    (work / "json.py").write_text("raise SystemExit('a module of the repository was loaded')\n")
    commit("two\n")
    git("push", "-q", "origin", "main")
    git("checkout", "-q", "-b", "topic")
    for place, text, name, message in (("a:1", f'key = "{KEY}"\n', "a", "x"), ("message:3", "three\n", "a", f'x\n\nkey = "{KEY}"'), ("b.bin (binary)", f'\0\1key = "{KEY}"\0', "b.bin", "x")):
        sha = commit(text, name, message)
        done = send()
        assert done.refused.startswith("1 credential(s)") and f"{sha[:10]} {place} (aws-access-token)" in done.refused and KEY not in done.refused + done.err + done.out, done
        assert "topic" not in git("ls-remote", "origin")
        (work / ".gitleaksignore").write_text(done.refused.partition("(the first is ")[2].partition(");")[0] + "\n")  # the way out that is named first works
        assert send().rc == 0
        git("push", "-q", "origin", "--delete", "topic")
        git("reset", "-q", "--hard", "main")
        (work / ".gitleaksignore").unlink()
