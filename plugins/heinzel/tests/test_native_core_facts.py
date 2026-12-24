"""core_facts: Core's release policy at a commit or at main's tip, read once per commit, one clear line when main has none."""

from __future__ import annotations

import time
from pathlib import Path

import policy_kit as kit
import pytest

from steuermaschine_heinzel.native.queue_lib import core_facts, gh_budget
from steuermaschine_heinzel.native.queue_lib.release_candidate import CandidateError

REAL_AT, REAL_MAIN_SHA, REAL_GH_JSON = core_facts.at, core_facts.main_sha, core_facts._gh_json  # before the suite's fixture replaces them
MAIN = "d" * 40


@pytest.fixture
def github(monkeypatch):
    calls = []
    answers = {"commits/main": {"sha": MAIN}, **kit.contents_routes(MAIN, kit.files("new"))}

    def gh_json(path):
        calls.append(path)
        return answers.get(path)

    monkeypatch.setattr(core_facts, "_gh_json", gh_json)
    monkeypatch.setattr(core_facts, "at", REAL_AT)
    monkeypatch.setattr(core_facts, "main_sha", REAL_MAIN_SHA)
    core_facts.forget()
    return answers, calls


def test_the_policy_at_main_is_read_once_per_commit(github):
    _answers, calls = github
    policy = core_facts.at_main()
    assert policy.commit == MAIN and core_facts.aggregate() == "CI OK" and core_facts.ci_file() == kit.WORKFLOW.rsplit("/", 1)[-1]
    assert core_facts.judge_path() == kit.JUDGE and core_facts.judge_file() == kit.JUDGE.rsplit("/", 1)[-1]
    assert core_facts.ci_path() == kit.WORKFLOW and set(core_facts.api_checks()) | {"CI OK"} == set(core_facts.contexts())
    assert calls.count(f"contents/{kit.PATH}?ref={MAIN}") == 1 and calls.count("commits/main") == 1  # cached
    assert core_facts.safe() is policy and core_facts.safe(MAIN) is policy


def test_main_without_the_manifest_is_one_clear_line(github):
    answers, _calls = github
    del answers[f"contents/{kit.PATH}?ref={MAIN}"]
    with pytest.raises(CandidateError) as no:
        core_facts.at_main()
    assert str(no.value) == core_facts.NO_POLICY and "\n" not in str(no.value)
    assert core_facts.safe() is None
    answers["commits/main"] = {"sha": "short"}
    core_facts.forget()
    with pytest.raises(CandidateError, match="no exact commit"):
        core_facts.at_main()


def test_a_garbled_manifest_at_main_names_its_fault(github):
    answers, _calls = github
    answers[f"contents/{kit.PATH}?ref={MAIN}"] = kit.contents(b"{nope\n")
    with pytest.raises(CandidateError, match="not valid JSON"):
        core_facts.at_main()


def test_names_are_read_on_use_never_at_import(github):
    names = core_facts.Names(lambda: ("a", "b"))
    assert list(names) == ["a", "b"] and "a" in names and len(names) == 2 and names[1] == "b"
    assert names + ("c",) == ("a", "b", "c") and ("z",) + names == ("z", "a", "b") and names == ("a", "b")  # noqa: RUF005
    assert (names == 3) is False and "Names" in repr(names)
    assert "merge-gate" in core_facts.API_CHECKS and "CI OK" in core_facts.CONTEXTS


def test_the_github_read_fails_closed_with_its_cause(monkeypatch):
    import subprocess

    monkeypatch.setattr(core_facts.time, "sleep", lambda _s: None)
    monkeypatch.setattr(core_facts.shutil, "which", lambda name, **k: None)
    with pytest.raises(core_facts.CoreUnreadable, match="gh is not installed"):
        core_facts._gh_json("commits/main")
    monkeypatch.setattr(core_facts.shutil, "which", lambda name, **k: "/bin/gh")
    monkeypatch.setattr(core_facts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, '{"sha": "x"}', ""))
    assert core_facts._gh_json("commits/main") == {"sha": "x"}
    monkeypatch.setattr(core_facts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "not json", ""))
    with pytest.raises(core_facts.CoreUnreadable, match="not JSON"):
        core_facts._gh_json("commits/main")
    monkeypatch.setattr(core_facts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "HTTP 404"))
    assert core_facts._gh_json("commits/main") is None

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("gh", 60)

    monkeypatch.setattr(core_facts.subprocess, "run", boom)
    with pytest.raises(core_facts.CoreUnreadable, match="TimeoutExpired"):
        core_facts._gh_json("commits/main")


def test_an_unreadable_core_is_its_cause_not_a_missing_policy(github, monkeypatch):
    """A GitHub rate limit (or any failed read) must never be reported as 'Core main has no release policy'."""
    def limited(path):
        raise core_facts.CoreUnreadable("Core cannot be read now (gh: API rate limit exceeded); try again later")

    monkeypatch.setattr(core_facts, "_gh_json", limited)
    core_facts.forget()
    try:
        with pytest.raises(core_facts.CoreUnreadable, match="rate limit") as err:
            core_facts.at_main()
    finally:
        core_facts.forget()
    assert str(err.value) != core_facts.NO_POLICY and core_facts.safe() is None


class _Done:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _fake_gh(monkeypatch, answers):
    calls = []
    monkeypatch.setattr(core_facts.shutil, "which", lambda *_a, **_k: "/bin/gh")
    monkeypatch.setattr(core_facts.time, "sleep", lambda _s: None)

    def run(*_a, **_k):
        calls.append(1)
        return answers[min(len(calls), len(answers)) - 1]

    monkeypatch.setattr(core_facts.subprocess, "run", run)
    return calls


RATE = _Done(1, '{"message":"rate"}', "gh: API rate limit exceeded for user ID 1")


class Clock:
    """08:00:00Z until a test moves it: the seconds in a text are then exact, however slow the machine is."""

    strftime, gmtime = staticmethod(time.strftime), staticmethod(time.gmtime)
    now = 1_800_000_000.0
    sleep = None  # `_fake_gh` gives one

    def time(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(core_facts, "time", clock)
    monkeypatch.setattr(gh_budget, "time", clock)
    return clock


def test_gh_json_retries_a_transient_failure_then_reads(monkeypatch):
    calls = _fake_gh(monkeypatch, [_Done(1, "", "gh: HTTP 502"), _Done(1, "", "gh: HTTP 502"), _Done(0, '{"a": 1}')])
    assert REAL_GH_JSON("commits/main") == {"a": 1} and len(calls) == 3


def test_a_rate_limit_keeps_the_reset_time_and_holds_every_read(monkeypatch, clock):
    core_facts.forget()
    reset = int(clock.now) + 300
    answer = _Done(1, f"HTTP/2.0 403 Forbidden\r\nX-Ratelimit-Remaining: 0\r\nX-Ratelimit-Reset: {reset}\r\n\r\n{{}}",
                   "gh: API rate limit exceeded (HTTP 403)")
    calls = _fake_gh(monkeypatch, [answer])
    with pytest.raises(core_facts.CoreUnreadable, match=r"rate limit.*retry after 300 s, at 08:05:00Z") as err:
        REAL_GH_JSON("contents/x")
    assert len(calls) == 1 and "no release policy" not in str(err.value)
    clock.now += 1
    with pytest.raises(core_facts.CoreUnreadable, match=r"retry after 299 s, at 08:05:00Z"):  # another read: not even tried
        REAL_GH_JSON("commits/main")
    assert len(calls) == 1 and gh_budget.LIMIT_FILE.exists()  # the file is what other processes honour


def test_a_rate_limit_without_headers_asks_the_free_rate_limit_endpoint_else_waits_the_floor(monkeypatch, clock):
    _fake_gh(monkeypatch, [RATE])
    monkeypatch.setattr(gh_budget, "_reset_from_api", lambda _r: int(clock.now) + 120)
    with pytest.raises(core_facts.CoreUnreadable, match=r"retry after 120 s, at 08:02:00Z"):
        REAL_GH_JSON("contents/x")
    gh_budget.LIMIT_FILE.unlink()
    monkeypatch.setattr(gh_budget, "_reset_from_api", lambda _r: None)
    with pytest.raises(core_facts.CoreUnreadable, match=f"retry after {gh_budget.FLOOR} s"):
        REAL_GH_JSON("contents/x")


def test_gh_json_a_404_is_absent_and_not_retried(monkeypatch):
    calls = _fake_gh(monkeypatch, [_Done(1, "{}", "gh: Not Found (HTTP 404)")])
    assert REAL_GH_JSON("contents/x") is None and len(calls) == 1
    calls = _fake_gh(monkeypatch, [_Done(1, "HTTP/2.0 404 Not Found\r\n\r\n{}", "")])
    assert REAL_GH_JSON("contents/x") is None and len(calls) == 1


def test_a_real_successful_gh_api_i_answer_is_parsed_with_either_line_ending(monkeypatch):
    """The fixture is a real `gh api -i rate_limit` answer; subprocess text mode makes its blank line \\n\\n, a raw pipe \\r\\n\\r\\n."""
    real = (Path(__file__).parent / "fixtures" / "gh_api_i_success.txt").read_text()
    assert real.startswith("HTTP/2.0 200") and "\n\n{" in real
    for text in (real, real.replace("\n", "\r\n")):
        calls = _fake_gh(monkeypatch, [_Done(0, text)])
        got = REAL_GH_JSON("rate_limit")
        assert isinstance(got, dict) and "resources" in got and len(calls) == 1  # one call, not three
    calls = _fake_gh(monkeypatch, [_Done(0, 'HTTP/2.0 200 OK\nEtag: x\n\n{"sha": "y"}')])
    assert REAL_GH_JSON("commits/main") == {"sha": "y"} and len(calls) == 1


def test_the_real_chain_rate_limited_is_unreadable_and_404_is_no_policy(monkeypatch):
    core_facts.forget()
    monkeypatch.setattr(core_facts, "_gh_json", REAL_GH_JSON)
    monkeypatch.setattr(core_facts, "at", REAL_AT)
    monkeypatch.setattr(core_facts, "main_sha", REAL_MAIN_SHA)
    sha = {"sha": MAIN}
    import json as _json
    _fake_gh(monkeypatch, [_Done(0, _json.dumps(sha)), RATE])
    with pytest.raises(core_facts.CoreUnreadable, match="rate limit"):
        core_facts.at_main()
    core_facts.forget()
    gh_budget.LIMIT_FILE.unlink()  # the wait is over
    _fake_gh(monkeypatch, [_Done(0, _json.dumps(sha)), _Done(1, "", "gh: Not Found (HTTP 404)")])
    with pytest.raises(CandidateError) as no:
        core_facts.at_main()
    assert str(no.value) == core_facts.NO_POLICY
    core_facts.forget()


def test_queue_main_waits_with_75_on_an_unreadable_core_and_refuses_on_no_policy(monkeypatch, capsys):
    from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd

    def unreadable(_argv):
        raise core_facts.CoreUnreadable("Core cannot be read now (rate limit); try again later")

    monkeypatch.setattr(qd, "_main", unreadable)
    assert qd.main(["add", "sm", "1"]) == 75
    assert "WAIT: Core cannot be read now" in capsys.readouterr().err

    def absent(_argv):
        raise CandidateError(core_facts.NO_POLICY)

    monkeypatch.setattr(qd, "_main", absent)
    assert qd.main(["add", "sm", "1"]) == 1 and "REFUSED: Core main has no" in capsys.readouterr().err
