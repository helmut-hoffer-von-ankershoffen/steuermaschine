"""`fetching.fetch`: scripted runners, and a real git whose fake `ssh` hangs or drops the connection."""

import subprocess

import pytest

from steuermaschine import defaults, fetching
from steuermaschine.config import child_environment
from steuermaschine.protocols import Result

ARGV = ["git", "-C", "/w", "fetch", "--quiet", "origin", "main"]
HUNG = Result(124, "", "timed out after 40s: git")


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    pauses = []
    monkeypatch.setattr(fetching.time, "sleep", pauses.append)
    return pauses


def runner(*answers, limits=None):
    left = list(answers)

    def run(argv, timeout, **options):
        assert argv == ARGV
        (limits if limits is not None else []).append((timeout, options))
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    run.left = left
    return run


def test_a_fetch_that_hangs_is_asked_again_with_a_short_limit_and_at_last_with_the_callers(slept):
    limits = []
    done = fetching.fetch(ARGV, run=runner(HUNG, HUNG, Result(0, "x", "y"), limits=limits), timeout=300, env={"A": "b"})
    assert (done.rc, done.out, done.err, done.lost) == (0, "x", "y", "")
    assert limits == [(40, {"env": {"A": "b"}}), (40, {"env": {"A": "b"}}), (300, {"env": {"A": "b"}})]
    assert slept == [fetching.PAUSE] * 2


def test_no_try_gets_more_time_than_the_caller_gave():
    limits = []
    fetching.fetch(ARGV, run=runner(HUNG, Result(0), limits=limits), timeout=15)
    assert [limit for limit, _ in limits] == [15, 15]


def test_a_lasting_silence_is_said_in_plain_words(slept):
    run = runner(HUNG, HUNG, Result(128, "", "fatal: unable to access 'https://github.com/o/r/': Could not resolve host: github.com\n\n"), Result(0))
    done = fetching.fetch(ARGV, run=run)
    assert done.rc == 128 and len(run.left) == 1 and len(slept) == 2  # nothing waits after the last try
    assert done.lost == "GitHub did not answer, asked 3 times (fatal: unable to access 'https://github.com/o/r/': Could not resolve host: github.com)"


def test_a_runner_that_raises_at_its_limit_is_asked_again_too():
    late = subprocess.TimeoutExpired(ARGV, 40)
    assert fetching.fetch(ARGV, run=runner(late, Result(0))).rc == 0
    done = fetching.fetch(ARGV, run=runner(late, late, late), timeout=90)
    assert done.rc == 124 and "timed out after 90s: git" in done.lost


@pytest.mark.parametrize("said", [
    "ssh: connect to host github.com port 22: Operation timed out", "Connection closed by 192.0.2.1 port 22", "Connection to github.com closed by remote host.",
    "kex_exchange_identification: read: Connection reset by peer", "ssh: Could not resolve hostname github.com: nodename nor servname provided",
    "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502", "fatal: the remote end hung up unexpectedly",
    "fetch-pack: unexpected disconnect while reading sideband packet", "client_loop: send disconnect: Broken pipe"])
def test_words_of_a_broken_connection_ask_again(said):
    assert fetching.fetch(ARGV, run=runner(Result(128, "", f"{said}\nfatal: Could not read from remote repository.\n"), Result(0))).rc == 0


@pytest.mark.parametrize("said", [
    "fatal: couldn't find remote ref main", "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
    "fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 403", "ERROR: Repository not found.",
    "error: cannot lock ref 'refs/remotes/origin/main': is at a but expected b"])
def test_a_clear_no_is_the_answer(slept, said):
    done = fetching.fetch(ARGV, run=runner(Result(128, "", said)))
    assert (done.rc, done.err, done.lost) == (128, said, "") and not slept


def test_the_name_of_a_branch_is_no_answer_of_the_network():
    argv = ["git", "fetch", "origin", "fix/timeout"]
    done = fetching.fetch(argv, run=lambda argv, timeout: Result(128, "", "fatal: couldn't find remote ref refs/heads/fix/timeout"))
    assert done.rc == 128 and not done.lost


SSH = """#!/bin/bash
# `drops` holds one word per connection: hang (no answer), lost (closed at once), ok
here="$(cd "$(dirname "$0")" && pwd)"
while [ "$1" = -o ]; do shift 2; done
shift
mode="$(head -1 "$here/drops")"; tail -n +2 "$here/drops" > "$here/rest"; mv "$here/rest" "$here/drops"
echo "$mode" >> "$here/ssh.log"
case "$mode" in
hang) exec sleep 8 ;;
lost) echo "Connection closed by 192.0.2.1 port 22" >&2; exit 255 ;;
*) exec sh -c "$*" ;;
esac
"""


@pytest.mark.parametrize("trouble", ["hang", "lost"])
def test_a_real_git_gets_the_commit_at_the_second_try(tmp_path, monkeypatch, trouble):
    monkeypatch.setattr(fetching, "SHORT", 3)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    for name in ("GIT_SSH", "GIT_SSH_COMMAND"):
        monkeypatch.delenv(name, raising=False)

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    here, there = tmp_path / "work", tmp_path / "there"
    for folder in (here, there):
        git("init", "-q", "-b", "main", str(folder), cwd=tmp_path)
    git("-c", "user.name=Example", "-c", "user.email=example@example.org", "commit", "-q", "--allow-empty", "-m", "one", cwd=there)
    git("remote", "add", "origin", f"ssh://git@github.com{there}/.git", cwd=here)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/ssh").write_text(SSH)
    (tmp_path / "bin/ssh").chmod(0o755)
    (tmp_path / "bin/drops").write_text(f"{trouble}\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{child_environment()['PATH']}")
    done = fetching.fetch(["git", "-C", str(here), "fetch", "--quiet", "origin", "main"], run=defaults.Subprocess().run, timeout=60)
    assert done.rc == 0 and not done.lost, done
    assert git("rev-parse", "origin/main", cwd=here) == git("rev-parse", "main", cwd=there)
    assert (tmp_path / "bin/ssh.log").read_text().split()[0] == trouble
