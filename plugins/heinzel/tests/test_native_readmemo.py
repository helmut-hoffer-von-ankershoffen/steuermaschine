"""The read memo of `sm why`: a repeated gh read is asked once, writes always pass, reads can be asked at once; and a
GitHub that cannot be read ends `sm why` with the signed-out refusal instead of a traceback."""

import threading
import time

import pytest
from test_native_status import runtime_for

from steuermaschine.engine import Refuse
from steuermaschine.github.testing import FakeGh
from steuermaschine.native import runtime, using
from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import gh_auth, readmemo, why_subject
from steuermaschine_heinzel.native.queue_lib import hzlib


def test_reads_and_writes_are_told_apart():
    read = readmemo.is_read
    assert read(["gh", "pr", "view", "1"]) and read(["/opt/homebrew/bin/gh", "run", "list"]) and read(["gh", "api", "repos/o/r/commits/main"])
    assert read(["gh", "api", "--hostname", "github.com", "--method", "GET", "x"]) and read(["gh", "api", "graphql", "-f", "query=query { a }"])
    assert not read(["gh", "api", "graphql", "-f", "query=mutation { a }"]) and not read(["gh", "api", "-X", "POST", "x"])
    assert not read(["gh", "api", "repos/o/r/issues", "-f", "title=t"]) and not read(["gh", "pr", "merge", "1"]) and not read(["git", "log"])
    assert readmemo.key_of(["/opt/homebrew/bin/gh", "api", "--hostname", "github.com", "--method", "GET", "x"]) == ("gh", "api", "x")


def test_a_repeated_read_is_asked_once_a_failure_and_a_write_every_time():
    fake = FakeGh().on("pr view 1", {"n": 1}).on("pr view 2", 502).on("pr merge 1", {})
    memo = readmemo.Memo(fake)
    assert memo.run(["gh", "pr", "view", "1"]).out == memo.run(["/usr/bin/gh", "pr", "view", "1"]).out == '{"n": 1}'
    memo.run(["gh", "pr", "view", "2"])
    memo.run(["gh", "pr", "view", "2"])
    memo.run(["gh", "pr", "merge", "1"])
    memo.run(["gh", "pr", "merge", "1"])
    assert fake.lines() == ["pr view 1", "pr view 2", "pr view 2", "pr merge 1", "pr merge 1"] and (memo.calls, memo.saved) == (3, 1)


def test_prefetch_asks_at_once_and_a_later_ask_waits_for_the_answer_in_flight():
    started, release = threading.Event(), threading.Event()

    class Slow:
        def __init__(self):
            self.asked = []

        def run(self, argv, cwd=None, timeout=None, env=None):
            self.asked.append(" ".join(argv[1:]))
            started.set()
            release.wait(5)
            return Result(0, argv[-1], "")

    slow = Slow()
    memo = readmemo.Memo(slow)
    memo.prefetch([["gh", "pr", "view", "a"], ["gh", "pr", "merge", "b"]], wait=False)
    assert started.wait(5)
    got = []
    asker = threading.Thread(target=lambda: got.append(memo.run(["gh", "pr", "view", "a"]).out))
    asker.start()
    time.sleep(0.05)
    assert not got  # waits for the read in flight
    release.set()
    asker.join(5)
    assert got == ["a"] and slow.asked == ["pr view a"]  # one call; the write was not prefetched


def test_memo_is_scoped_to_the_block_and_hzlib_prefetch_needs_it(tmp_path):
    fake = FakeGh().on("pr view 5", {})
    rt = runtime_for(tmp_path, fake)
    with using(rt):
        hzlib.prefetch(("pr", "view", "5"))
        assert fake.calls == []  # no memo: nothing read ahead (the queue loop)
        with readmemo.memo() as memo:
            assert runtime().providers.commands is memo
            hzlib.prefetch(("pr", "view", "5"), ("pr", "view", "6"))
            assert sorted(fake.lines()) == ["pr view 5", "pr view 6"]
            runtime().providers.commands.run(["gh", "pr", "view", "5"])
            assert len(fake.calls) == 2
        assert runtime().providers.commands is fake
        assert readmemo.parallel(lambda: runtime().providers.commands is fake, lambda: 1 / 0)[0] is True


class CandidateError(Exception):
    """Named as the moved code's error that means: a GitHub read answered nothing."""


def test_why_names_the_login_when_gh_is_signed_out(tmp_path, monkeypatch):
    def unreadable(subject, number):
        raise CandidateError("commits/main unreadable")

    monkeypatch.setattr(why_subject, "answer", unreadable)
    fake = FakeGh().on("auth status", Result(1, "", "You are not logged into any GitHub hosts. To log in, run: gh auth login"))
    out = invoke(runtime_for(tmp_path, fake), ["why", "main"])
    assert out.exit_code == 1 and "sm why main: GitHub cannot be read: gh is not signed in" in out.stderr and gh_auth.LOGIN in out.stderr
    signed_in = FakeGh().on("auth status", Result(0, "Logged in to github.com", ""))
    out = invoke(runtime_for(tmp_path, signed_in), ["why", "main"])
    assert out.exit_code == 1 and "GitHub did not answer a read (commits/main unreadable)" in out.stderr

    def broken(subject, number):
        raise KeyError("a bug stays a bug")

    monkeypatch.setattr(why_subject, "answer", broken)
    with pytest.raises(KeyError), using(runtime_for(tmp_path, signed_in)):
        why_subject.why("main", None)
    assert isinstance(gh_auth.refusal(CandidateError("x"), "sm why"), Refuse)


def test_memo_outside_a_command_is_nothing_and_nested_memos_are_one(tmp_path):
    with readmemo.memo() as outside:
        assert outside is None
    fake = FakeGh().on("pr view 1", {})
    with using(runtime_for(tmp_path, fake)), readmemo.memo() as outer, readmemo.memo() as inner:
        assert inner is outer
        outer.prefetch([["gh", "pr", "view", "1"], ["gh", "pr", "view", "1"]])  # waits; the second is the same read
        outer.prefetch([["gh", "pr", "view", "1"]])  # answered already: nothing to ask
        assert fake.lines() == ["pr view 1"] and outer.calls == 1 and outer.rules is fake.rules  # anything else is the runner's own


def test_now_reads_queue_and_release_at_once_and_keeps_a_refusal_as_unknown(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from steuermaschine_heinzel.native import queue, release_read

    monkeypatch.setattr(queue, "queue_why", lambda: (_ for _ in ()).throw(Refuse("the queue could not be diagnosed", "sm queue list")))
    monkeypatch.setattr(release_read, "release_status", lambda line=False: None)
    with using(runtime_for(tmp_path, FakeGh())):
        found = why_subject.now()
    assert found.unknown == ["queue: the queue could not be diagnosed"] and found.queue is None
    monkeypatch.setattr(release_read, "release_status", lambda line=False: 1 / 0)
    with pytest.raises(ZeroDivisionError), using(runtime_for(tmp_path, FakeGh())):
        why_subject.now()
    asked = []
    module = SimpleNamespace(hzlib=SimpleNamespace(CORE="o/core", prefetch=lambda *calls, wait=True: asked.append((calls, wait))))
    queue._prefetch(module, {"items": [{"status": "queued", "pr": "7", "repo": "o/plugins"}, {"status": "merged", "pr": "8"}, {"status": "queued", "pr": "x"}]})
    (calls, wait), = asked
    assert not wait and calls[:2] == (("api", "repos/o/core/rules/branches/main"), ("api", "repos/o/core/git/ref/heads/main"))
    assert len(calls) == 2 + len(queue.PR_READS) and calls[2] == ("pr", "view", "7", "-R", "o/plugins", "--json", "state,headRefOid,statusCheckRollup")
