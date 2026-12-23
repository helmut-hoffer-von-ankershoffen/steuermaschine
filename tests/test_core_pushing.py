"""`pushing.push` against a real git, a local bare repository and a fake `ssh` that drops the connection on demand."""

import subprocess

import pytest

from steuermaschine import defaults, fetching
from steuermaschine.config import child_environment
from steuermaschine.protocols import Result
from steuermaschine.pushing import KEEP_ALIVE, push, ssh_command

REF = "refs/heads/fix/x"
SSH = """#!/bin/bash
# `drops` holds one word per receive-pack call: early (closed while the hook runs), late (closed after the push arrived), ok
here="$(cd "$(dirname "$0")" && pwd)"
echo "$*" >> "$here/ssh.log"
while [ "$1" = -o ]; do shift 2; done
shift
case "$*" in git-receive-pack*) ;; *) exec sh -c "$*" ;; esac
mode="$(head -1 "$here/drops")"; tail -n +2 "$here/drops" > "$here/rest"; mv "$here/rest" "$here/drops"
case "$mode" in
early) sh -c "$*" < /dev/null 2> /dev/null ;;
late) sh -c "$*" ;;
*) exec sh -c "$*" ;;
esac
echo "Connection to github.com closed by remote host." >&2
touch "$here/closed"
exit 255
"""
# The hook outlives the connection: it waits until the fake ssh has closed it.
HOOK = """#!/bin/bash
echo ran >> "{here}/hook.log"
echo "$SM_PUSH_OF" > "{here}/push-of"
echo "confidential terms....Passed" >&2
if [ -e "{here}/wait" ]; then
  for _ in $(seq 200); do [ -e "{here}/closed" ] && break; sleep 0.05; done; sleep 0.2
fi
[ -e "{here}/move" ] && git commit -q --allow-empty -m moved
[ ! -e "{here}/refuse" ] || {{ echo "unit tests....Failed" >&2; exit 1; }}
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    for name in ("GIT_SSH", "GIT_SSH_COMMAND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("SM_TEST_ALLOW_LOCAL_PUSH", "git push")  # the push goes to a bare repository in tmp_path
    work = tmp_path / "work"

    def git(*args, cwd=work):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q", "--bare", str(tmp_path / "remote.git"), cwd=tmp_path)
    git("init", "-q", str(work), cwd=tmp_path)
    git("config", "user.name", "Example")
    git("config", "user.email", "example@example.org")
    git("commit", "-q", "--allow-empty", "-m", "one")
    git("remote", "add", "origin", f"ssh://git@github.com{tmp_path}/remote.git")
    (tmp_path / "bin").mkdir()
    for path, text in ((tmp_path / "bin" / "ssh", SSH), (work / ".git/hooks/pre-push", HOOK.format(here=tmp_path / "bin"))):
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{child_environment()['PATH']}")

    class World:
        here = tmp_path / "bin"
        sha = git("rev-parse", "HEAD")

        @staticmethod
        def push(*drops, before="", **files):
            (World.here / "drops").write_text("".join(f"{d}\n" for d in drops))
            for name in files:
                (World.here / name).touch()
            return push(["git", "push", "origin", f"{World.sha}:{REF}"], run=defaults.Subprocess().run, where=work, sha=World.sha, ref=REF, before=before, timeout=60)

        @staticmethod
        def hooks():
            return len((World.here / "hook.log").read_text().splitlines())

        @staticmethod
        def remote():
            return subprocess.run(["git", "rev-parse", "--verify", "-q", REF], cwd=tmp_path / "remote.git", capture_output=True, text=True, check=False).stdout.strip()

    World.git = staticmethod(git)
    return World


def test_a_push_keeps_its_connection_alive_and_changes_no_configuration(world):
    config = world.git("config", "--local", "--list")
    done = world.push("ok")
    assert done.rc == 0 and not done.notes and world.remote() == world.sha
    assert (world.here / "ssh.log").read_text().startswith(KEEP_ALIVE)
    assert world.git("config", "--local", "--list") == config
    assert (world.here / "push-of").read_text().strip() == world.sha  # the hook can tell sm's push of this commit from one by hand


def test_a_lost_connection_is_pushed_once_more_with_its_hooks(world):
    done = world.push("early", "ok", wait=True)
    assert done.rc == 0 and not done.lost, done
    assert world.remote() == world.sha and world.hooks() == 2 and "pushing once more" in done.notes[0]


def test_a_second_loss_is_refused_in_plain_words(world):
    done = world.push("early", "early", "ok", wait=True)
    assert done.rc and done.lost.startswith("connection to GitHub lost during the push (exit ") and "second try" in done.lost
    assert world.hooks() == 2 and world.remote() == ""


def test_a_push_that_arrived_before_the_drop_is_done_and_not_repeated(world):
    done = world.push("late", "ok")
    assert done.rc == 0 and "did arrive" in done.notes[0] and world.hooks() == 1 and world.remote() == world.sha


@pytest.mark.parametrize("mode", ["ok", "early"])
def test_a_failed_hook_is_never_repeated_also_when_the_connection_dropped_too(world, mode):
    done = world.push(mode, "ok", refuse=True, **({"wait": True} if mode == "early" else {}))
    assert done.rc and not done.lost and not done.notes and world.hooks() == 1 and world.remote() == ""
    assert "unit tests....Failed" in done.err


def test_a_head_that_moved_meanwhile_is_not_pushed_again(world):
    done = world.push("early", "ok", wait=True, move=True)
    assert "no longer at the checked commit" in done.lost and world.hooks() == 1 and world.remote() == ""


def scripted(remote):
    calls = []

    def run(argv, **_):
        calls.append(argv)
        if "push" in argv:
            return Result(243, "", "Connection to github.com closed by remote host.\n")
        return remote if "ls-remote" in argv else Result(1)

    return calls, run


@pytest.mark.parametrize(("remote", "why"), [
    (Result(128, "", "no route"), "could not be read"),
    (Result(0, "garbage\n"), "could not be read"),
    (Result(0, f"{'c' * 40}\t{REF}\n"), "moved to cccccccc"),
    (Result(0, ""), "moved to nothing"),
])
def test_an_unknown_or_moved_remote_head_is_never_pushed_over(remote, why):
    calls, run = scripted(remote)
    done = push(["git", "push", "origin", "HEAD:refs/heads/x"], run=run, where="/w", sha="a" * 40, ref=REF, before="b" * 40, env={})
    assert done.rc == 243 and why in done.lost and calls.count(["git", "push", "origin", "HEAD:refs/heads/x"]) == 1


@pytest.mark.parametrize(("heads", "pushes", "said"), [
    (["", ""], 2, "nothing arrived, also not on the second try"), ([f"{'a' * 40}\t{REF}\n"], 1, ""), ([Result(124), Result(124), Result(124)], 1, "could not be read")])
def test_only_the_read_of_the_remote_head_is_asked_again_never_the_push(monkeypatch, heads, pushes, said):
    """A read that hangs proves nothing: it is asked again, and what it answers decides about the push."""
    monkeypatch.setattr(fetching, "PAUSE", 0)
    calls, left = [], []
    for head in heads:
        left += [head] if isinstance(head, Result) else [Result(124, "", "timed out after 40s: git"), Result(0, head)]

    def run(argv, **_):
        calls.append(argv)
        if "push" in argv:
            return Result(243, "", "Connection to github.com closed by remote host.\n")
        return left.pop(0) if "ls-remote" in argv else Result(0, "a" * 40) if "rev-parse" in argv else Result(1)

    done = push(["git", "push", "origin", "HEAD:refs/heads/x"], run=run, where="/w", sha="a" * 40, ref=REF, before="", env={})
    assert len([c for c in calls if "push" in c]) == pushes and not left
    assert said in done.lost and (done.rc == 0) is (not said)


def test_a_push_that_its_limit_stopped_is_not_repeated():
    calls = []
    done = push(["git", "push", "origin", "HEAD:refs/heads/x"], run=lambda argv, **_: calls.append(argv) or Result(124 if "push" in argv else 1), where="/w",
                sha="a" * 40, ref=REF, before="", env={})
    assert done.rc == 124 and len([c for c in calls if "push" in c]) == 1


@pytest.mark.parametrize(("env", "configured", "want"), [
    ({}, "", f"ssh {KEEP_ALIVE}"),
    ({}, "ssh -i ~/.ssh/key", f"ssh -i ~/.ssh/key {KEEP_ALIVE}"),
    ({"GIT_SSH_COMMAND": "/usr/bin/ssh -4"}, "other", f"/usr/bin/ssh -4 {KEEP_ALIVE}"),
    ({}, "ssh -o ServerAliveInterval=5", ""),
    ({}, "my-wrapper --fast", ""),
    ({}, "ssh 'unclosed", ""),
    ({"GIT_SSH_COMMAND": " "}, "", ""),
    ({"GIT_SSH": "/opt/plink"}, "", ""),
])
def test_the_users_own_ssh_command_is_respected(env, configured, want):
    assert ssh_command(lambda *_, **__: Result(0, configured + "\n") if configured else Result(1), "/w", env) == want


def test_the_default_vcs_pushes_through_it_and_says_what_was_lost():
    answers = {"ls-remote": Result(0, ""), "rev-parse": Result(0, "a" * 40), "config": Result(1)}

    class Commands:
        pushed = Result(0)

        def run(self, argv, **_):
            return self.pushed if "push" in argv else answers[argv[3]]

    commands = Commands()
    vcs = defaults.GitVcs(commands)
    vcs.push("/w", "fix/x")
    commands.pushed = Result(128, "", "Connection reset by 192.0.2.1 port 22\n")
    with pytest.raises(RuntimeError, match="connection to GitHub lost"):
        vcs.push("/w", "fix/x")
