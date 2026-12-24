"""`fetching.fetch`: scripted runners, and a real git whose fake `ssh` hangs or drops the connection."""

import os
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from steuermaschine import defaults, fetching
from steuermaschine.config import child_environment
from steuermaschine.protocols import Result

ARGV = ["git", "-C", "/w", "fetch", "--quiet", "origin", "main"]
HUNG = Result(124, "", "timed out after 40s: git")


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    pauses = []
    # a time of its own: the shared `time.sleep` is also what `subprocess` waits with
    monkeypatch.setattr(fetching, "time", SimpleNamespace(**vars(time) | {"sleep": pauses.append}))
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


def test_only_the_pauses_between_two_tries_are_counted(slept, monkeypatch):
    """Python's `subprocess` can wait in tiny sleeps for a process that ends a moment after its output closes. It does so
    where the system's own wait gives no answer, which is rare: once in a run on a busy Mac."""
    for wait in ("_wait_pidfd", "_wait_kqueue"):
        monkeypatch.setattr(subprocess.Popen, wait, lambda self, timeout: False)
    assert defaults.Subprocess().run(["/bin/sh", "-c", "exec >&- 2>&-; exec sleep 0.2"], timeout=5).rc == 0 and slept == []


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
    "fetch-pack: unexpected disconnect while reading sideband packet", "client_loop: send disconnect: Broken pipe",
    "ssh: connect to host github.com port 22: Network is unreachable", "ssh: connect to host github.com port 22: No route to host",
    "fatal: unable to access 'https://github.com/o/r/': Failed to connect to github.com port 443 after 75 ms: Couldn't connect to server",
    "fatal: unable to access 'https://github.com/o/r/': Failed to connect to github.com port 443 after 75 ms: Could not connect to server",
    "fatal: unable to access 'https://github.com/o/r/': Empty reply from server", "fatal: early EOF",
    "fatal: unable to access 'https://github.com/o/r/': LibreSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com:443",
    "error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly: CANCEL (err 8)"])
def test_words_of_a_broken_connection_ask_again(said):
    assert fetching.fetch(ARGV, run=runner(Result(128, "", f"{said}\nfatal: Could not read from remote repository.\n"), Result(0))).rc == 0


@pytest.mark.parametrize("said", [
    "fatal: couldn't find remote ref main", "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
    "fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 403", "ERROR: Repository not found.",
    "error: cannot lock ref 'refs/remotes/origin/main': is at a but expected b", "remote: Repository not found.\nfatal: repository 'https://github.com/o/r/' not found",
    "Host key verification failed.\nfatal: Could not read from remote repository.", "remote: Invalid username or token.\nfatal: Authentication failed for 'https://github.com/o/r/'",
    "ERROR: The 'o' organization has enabled or enforced SAML SSO.\nfatal: Could not read from remote repository.",
    "fatal: unable to access 'https://github.com/o/r/': SSL certificate problem: unable to get local issuer certificate",
    "fatal: could not read Username for 'https://github.com': terminal prompts disabled"])
def test_a_clear_no_is_the_answer(slept, said):
    done = fetching.fetch(ARGV, run=runner(Result(128, "", said)))
    assert (done.rc, done.err, done.lost) == (128, said, "") and not slept


@pytest.mark.parametrize("branch", ["fix/timeout", "fix-timeout", "early EOF"])
def test_the_name_of_a_branch_is_no_answer_of_the_network(branch):
    argv = ["git", "fetch", "origin", branch]
    done = fetching.fetch(argv, run=lambda argv, timeout: Result(128, "", f"fatal: couldn't find remote ref refs/heads/{branch}"))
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


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def clone(tmp_path, monkeypatch):
    """(the clone, its origin with one commit that the clone does not have)"""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    for name in ("GIT_SSH", "GIT_SSH_COMMAND"):
        monkeypatch.delenv(name, raising=False)
    here, there = tmp_path / "work", tmp_path / "there"
    for folder in (here, there):
        git("init", "-q", "-b", "main", str(folder), cwd=tmp_path)
    git("-c", "user.name=Example", "-c", "user.email=example@example.org", "commit", "-q", "--allow-empty", "-m", "one", cwd=there)
    git("remote", "add", "origin", str(there), cwd=here)
    return here, there


@pytest.mark.parametrize("trouble", ["hang", "lost"])
def test_a_real_git_gets_the_commit_at_the_second_try(tmp_path, monkeypatch, clone, trouble):
    monkeypatch.setattr(fetching, "SHORT", 3)
    here, there = clone
    git("remote", "set-url", "origin", f"ssh://git@github.com{there}/.git", cwd=here)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/ssh").write_text(SSH)
    (tmp_path / "bin/ssh").chmod(0o755)
    (tmp_path / "bin/drops").write_text(f"{trouble}\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{child_environment()['PATH']}")
    done = fetching.fetch(["git", "-C", str(here), "fetch", "--quiet", "origin", "main"], run=defaults.Subprocess().run, timeout=60)
    assert done.rc == 0 and not done.lost, done
    assert git("rev-parse", "origin/main", cwd=here) == git("rev-parse", "main", cwd=there)
    assert (tmp_path / "bin/ssh.log").read_text().split()[0] == trouble


HOOK = """#!/bin/sh
# the first fetch stands still while git holds the lock of origin/main
cd "$(dirname "$0")/.."
[ "$1" = prepared ] && [ ! -e held ] && ls refs/remotes/origin > held && sleep 30
exit 0
"""


def test_a_real_git_that_is_stopped_removes_its_lock_and_the_second_try_brings_the_commit(monkeypatch, clone):
    """Review S1: killed at once, git left refs/remotes/origin/main.lock, and every later fetch in the clone was refused."""
    monkeypatch.setattr(fetching, "SHORT", 3)
    here, there = clone
    hook = here / ".git/hooks/reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(HOOK)
    hook.chmod(0o755)
    done = fetching.fetch(["git", "-C", str(here), "fetch", "--quiet", "origin", "main"], run=defaults.Subprocess().run, timeout=60)
    assert "main.lock" in (here / ".git/held").read_text()  # the first try was stopped with the lock in its hand
    assert done.rc == 0 and git("rev-parse", "origin/main", cwd=here) == git("rev-parse", "main", cwd=there), done
    assert not list((here / ".git").rglob("*.lock"))


@pytest.mark.parametrize(("age", "said"), [(720, "12 min old"), (30, "3")])
def test_a_lock_that_stays_is_named_with_its_age_and_not_removed(slept, clone, age, said):
    here, _ = clone
    lock = here / ".git/refs/remotes/origin/main.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    os.utime(lock, (time.time() - age,) * 2)
    done = fetching.fetch(["git", "-C", str(here), "fetch", "--quiet", "origin", "main"], run=defaults.Subprocess().run)
    assert done.rc and not done.lost and len(slept) == 2 and lock.exists()  # it may have been a git at work: asked again first
    assert done.err == done.locked and f"main.lock is {said}" in done.err and "if no git works in that clone, remove it" in done.err


def test_a_lock_of_a_git_at_work_is_waited_for(tmp_path):
    said = f"error: cannot lock ref 'refs/remotes/origin/main': Unable to create '{tmp_path}/main.lock': File exists.\n"
    assert fetching.fetch(ARGV, run=runner(Result(1, "", said), Result(0))).rc == 0
    done = fetching.fetch(ARGV, run=runner(*[Result(1, "", said)] * 3))  # gone when it is looked at: git's own words
    assert (done.rc, done.err, done.locked, done.lost) == (1, said, "", "")


@pytest.mark.parametrize(("argv", "found"), [
    (["git", "fetch"], True), (["/usr/bin/git", "-C", "/w", "-c", "gc.auto=0", "--no-optional-locks", "ls-remote", "origin"], True),
    (["git", "-C", "fetch", "push", "origin", "fetch"], False), (["git", "-C", "/w", "commit", "-m", "fetch"], False), (["git"], False), (["uv", "fetch"], False)])
def test_what_only_reads_from_the_remote(argv, found):
    assert fetching.reads(argv) is found


STUBBORN = """#!/bin/bash
# does not end when it is asked, and neither does what it started
trap '' TERM
sleep 30 &
echo $! > "$(dirname "$0")/child"
echo half an answer; echo half a reason >&2
wait
"""


def fake_git(folder, text):
    (folder / "git").write_text(text)
    (folder / "git").chmod(0o755)
    return [str(folder / "git"), "fetch"]


def gone(pid):
    """Whether process PID ends within five seconds; signal 0 only asks."""
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        threading.Event().wait(0.05)
    return False


def test_a_git_that_does_not_end_when_asked_is_killed_with_all_it_started(tmp_path, monkeypatch):
    monkeypatch.setattr(defaults, "GRACE", 0.3)
    done = defaults.Subprocess().run(fake_git(tmp_path, STUBBORN), timeout=2)
    assert (done.rc, done.out, done.err) == (124, "half an answer\n", f"half a reason\ntimed out after 2s: {tmp_path}/git")
    assert gone(int((tmp_path / "child").read_text()))


def test_a_git_ends_with_sm_at_the_keyboard(tmp_path, monkeypatch):
    """It has a group of its own, so the terminal tells only sm."""
    monkeypatch.setattr(defaults, "GRACE", 0.3)
    asked = []

    class Popen(subprocess.Popen):
        def communicate(self, *args, **options):
            asked.append(options)
            if len(asked) == 1:
                while not (tmp_path / "child").exists() or not (tmp_path / "child").read_text():
                    threading.Event().wait(0.05)
                raise KeyboardInterrupt
            return super().communicate(*args, **options)

    monkeypatch.setattr(defaults.subprocess, "Popen", Popen)
    with pytest.raises(KeyboardInterrupt):
        defaults.Subprocess().run(fake_git(tmp_path, STUBBORN), timeout=60)
    assert gone(int((tmp_path / "child").read_text()))


SM = """
import sys, types
from steuermaschine import app, defaults
defaults.GRACE = 0.5
app.dispatch.run = lambda *_: defaults.Subprocess().run(sys.argv[1:], timeout=60).rc
app.usagelog.record = lambda *_: None
sys.exit(app.run_logged(types.SimpleNamespace(project=None), None, []))
"""


@pytest.mark.parametrize("signs", [[signal.SIGTERM], [signal.SIGHUP], [signal.SIGHUP, signal.SIGHUP]])
def test_a_git_ends_with_an_sm_that_is_ended(tmp_path, signs):
    """Review S6: what ends the group of sm does not reach it. A terminal that closes tells sm twice, by itself and by its shell."""
    sm = subprocess.Popen([sys.executable, "-c", SM, *fake_git(tmp_path, STUBBORN)])
    while not (tmp_path / "child").exists() or not (tmp_path / "child").read_text():
        threading.Event().wait(0.05)
    for sign in signs:
        sm.send_signal(sign)
        threading.Event().wait(0.1)
    assert sm.wait(timeout=15) == 143 and gone(int((tmp_path / "child").read_text()))


def test_a_process_that_has_ended_gets_no_signal(tmp_path, monkeypatch):
    """Its number may belong to somebody else by then."""
    monkeypatch.setattr(defaults.os, "killpg", lambda *_: pytest.fail("a signal"))
    with pytest.raises(UnicodeDecodeError):
        defaults.Subprocess().run(fake_git(tmp_path, "#!/bin/bash\nprintf '\\xff'\n"), timeout=20)


def test_words_that_are_no_text_do_not_hide_that_it_was_stopped(tmp_path):
    done = defaults.Subprocess().run(fake_git(tmp_path, "#!/bin/bash\nprintf 'half \\xff'\nexec sleep 30\n"), timeout=1)
    assert done.rc == 124 and done.out.startswith("half ") and "timed out after 1s" in done.err


def test_every_other_command_runs_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(defaults, "_run_read", lambda *_: pytest.fail("not a read of the remote"))
    assert defaults.Subprocess().run(["git", "--version"], timeout=20).rc == 0
    assert defaults.Subprocess().run([str(tmp_path / "git"), "status"]).rc == 127
