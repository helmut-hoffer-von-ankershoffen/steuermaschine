"""The queue checks the main plan of the head it pins (reviewed or guarded), and every tick call to gh is bounded:
`gh api` with a field or a body is a POST (write timeout), the freeze wait gives up, the ruleset PUT, the flake reads
and the in-flight run count carry a timeout. GitHub is monkeypatched at hzlib and the wiring; the state lives in tmp_path."""

import subprocess
import time
from types import SimpleNamespace

import pytest

from steuermaschine_heinzel.native.queue_lib import flakes_read, hzlib, main_plan, merge_gate, merge_train
from steuermaschine_heinzel.native.queue_lib import queue_daemon as qd
from steuermaschine_heinzel.native.ship_lib import ship as ship_mod

PIN = "a" * 40
LIVE = "b" * 40


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HZ_QUEUE_STATE", str(tmp_path / "queue.json"))
    monkeypatch.setenv("HZ_ALARM_STATE", str(tmp_path / "alarm.json"))
    monkeypatch.setenv("HZ_ALARM_NOTIFY", "off")
    (tmp_path / ".cache").mkdir()
    monkeypatch.setattr(hzlib, "note", lambda text: None)


@pytest.mark.parametrize(("row", "pinned"), [({"reviewed_head": PIN}, PIN), ({"guarded_head": PIN}, PIN),
                                             ({"reviewed_head": "", "guarded_head": PIN}, PIN), ({}, "")])
def test_plan_guard_checks_the_pinned_head(monkeypatch, row, pinned):
    seen = []
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="": seen.append((pr, head)) or "")
    refusal: list[str] = []
    assert qd.plan_guard({"pr": "7", **row}, None, refusal)() is True
    assert seen == [("7", pinned)] and refusal == []


def test_plan_guard_passes_only_revalidated_authorization_for_the_pinned_head(monkeypatch):
    seen = []
    base = "b" * 40
    row = {"pr": "7", "guarded_head": PIN, "guard_authorization": {"head": PIN, "base": base}}
    monkeypatch.setattr(main_plan, "gap", lambda pr, head, **options: seen.append((pr, head, options)) or "")
    assert qd.plan_guard(row, lambda: True, [])()
    assert qd.plan_guard(row, None, [])()
    assert not qd.plan_guard(row, lambda: False, [])()
    assert qd.plan_guard({**row, "guarded_head": "c" * 40}, lambda: True, [])()
    assert seen == [("7", PIN, {"authorized_base": base}), ("7", PIN, {}), ("7", "c" * 40, {})]


def test_queue_add_pins_the_guarded_head_and_does_not_evaluate_the_merge_rule(monkeypatch):
    seen = []
    heads = iter([PIN, PIN])
    monkeypatch.setattr(qd, "pr_head", lambda repo, number: next(heads))
    monkeypatch.setattr(qd, "guard_findings", lambda repo, number: ([], "PASS"))
    monkeypatch.setattr(hzlib, "ghj", lambda *a, default=None: {"title": "fix(x): y", "body": ""})
    monkeypatch.setattr(main_plan, "gap", lambda pr, head="", gate_in_ruleset=False: seen.append((pr, head)) or "")
    args = SimpleNamespace(pr=[["7"]], after=[])
    assert qd.add(args) == 0
    assert seen == []  # the merge-time guard decides, not `queue add`
    row = qd.load()["items"][0]
    assert row["guarded_head"] == PIN


@pytest.mark.parametrize(("args", "bound"), [
    (("api", "repos/o/r/issues/1/comments", "-f", "body=x"), hzlib.GH_WRITE_TIMEOUT),
    (("api", "repos/o/r/statuses/x", "-F", "state=success"), hzlib.GH_WRITE_TIMEOUT),
    (("api", "repos/o/r/labels", "--field", "name=x"), hzlib.GH_WRITE_TIMEOUT),
    (("api", "repos/o/r/labels", "--raw-field=name=x"), hzlib.GH_WRITE_TIMEOUT),
    (("api", "repos/o/r/rulesets/1", "--input", "-"), hzlib.GH_WRITE_TIMEOUT),
    (("api", "graphql", "-f", "query=x", "-X", "GET"), hzlib.GH_READ_TIMEOUT),
    (("api", "repos/o/r/pulls", "--method=GET", "-F", "per_page=5"), hzlib.GH_READ_TIMEOUT),
    (("api", "repos/o/r/git/refs/x", "-XDELETE"), hzlib.GH_WRITE_TIMEOUT),
    (("api", "repos/o/r/pulls"), hzlib.GH_READ_TIMEOUT),
    (("pr", "view", "7", "--json", "headRefOid"), hzlib.GH_READ_TIMEOUT),
    (("pr", "merge", "7"), hzlib.GH_WRITE_TIMEOUT),
])
def test_gh_api_with_a_field_and_no_method_is_a_post(args, bound):
    assert hzlib.gh_timeout(args) == bound


def test_freeze_wait_is_bounded(monkeypatch, capsys):
    head = "c" * 40
    info = {"state": "OPEN", "isDraft": False, "headRefOid": head, "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "CI OK", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
    monkeypatch.setattr(merge_train, "view", lambda repo, pr, fields: info)
    monkeypatch.setattr(hzlib, "advisory_checks", lambda repo: set())
    monkeypatch.setattr(hzlib, "tool_required_checks", lambda repo: set())
    monkeypatch.setattr(hzlib, "merge_frozen", lambda *a: True)
    monkeypatch.setattr(merge_train, "release_acceptance_waiver", lambda *a: set())
    sleeps = []
    monkeypatch.setattr(merge_train, "time", SimpleNamespace(**vars(time) | {"sleep": sleeps.append}))
    merges = []
    monkeypatch.setattr(merge_train, "gh", lambda *a: merges.append(a) or (0, ""))
    merged, detail = merge_train.train(merge_train.CORE, "7", queue_core=True, expected_head=head)
    assert merged is False and detail.startswith("merge freeze still on after 60 min")
    assert len(sleeps) == merge_train.FREEZE_POLLS and not [m for m in merges if m[:2] == ("pr", "merge")]


def test_ruleset_put_is_bounded(monkeypatch, capsys):
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(merge_gate.wire, "run", run)
    rules = {"id": 1, "name": "n", "rules": [{"type": "required_status_checks",
                                              "parameters": {"required_status_checks": [{"context": "CI OK"}]}}]}
    assert merge_gate.write_ruleset("r", rules, {"CI OK"}) is False
    assert seen["timeout"] == hzlib.GH_WRITE_TIMEOUT
    assert "timed out" in capsys.readouterr().err


def test_flakes_read_gh_is_bounded(monkeypatch, capsys):
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(flakes_read.wire, "run", run)
    assert flakes_read.gh("run", "view", "1", "--log-failed") == ""
    assert seen["timeout"] == hzlib.GH_READ_TIMEOUT
    assert "timed out" in capsys.readouterr().err


def test_ship_in_flight_count_is_bounded(monkeypatch):
    seen = {}

    def run(argv, **kwargs):
        assert argv[:3] == ["gh", "run", "list"]
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    class Module:
        StateUnreadable = RuntimeError

        @staticmethod
        def load():
            return {"items": []}

    area = SimpleNamespace(_queue=lambda: Module, _run=lambda *args: pytest.fail("unreadable diff must not enter the queue"))
    monkeypatch.setattr(ship_mod, "_queue", lambda: (area, None))
    monkeypatch.setattr(hzlib, "_gh_process", lambda *args, timeout=None: run(["gh", *args], timeout=timeout))
    guard = SimpleNamespace(main=None)
    monkeypatch.setattr(hzlib, "load", lambda name: guard)
    monkeypatch.setattr(ship_mod.deps, "captured", lambda main, argv: SimpleNamespace(stdout="UNREADABLE 7\n", stderr=""))
    done = ship_mod.ship("7")
    assert seen["timeout"] == hzlib.GH_READ_TIMEOUT
    assert done.returncode == 2 and "UNREADABLE 7" in done.stdout
    assert "NOTE: PR CI runs in flight unknown (gh run list exit 124)" in done.stdout  # bead p1mu: a timeout is unknown, never 0


@pytest.mark.parametrize(("head", "bases", "observed", "current"), [
    (PIN, [LIVE, LIVE], [("ci.yml", 4, "coe", "continue-on-error: true")], True),
    (LIVE, [LIVE], [], False),
    (PIN, [PIN], [], False),
    (PIN, [LIVE, PIN], [("ci.yml", 4, "coe", "continue-on-error: true")], False),
    (PIN, [LIVE], [("ci.yml", 5, "coe", "continue-on-error: true")], False),
    (PIN, [LIVE], None, False),
])
def test_pre_merge_authorization_requires_exact_head_base_and_findings(monkeypatch, head, bases, observed, current):
    reads = iter(bases)
    auth = {"head": PIN, "base": LIVE, "digest": qd.findings_digest([("ci.yml", 4, "coe", "continue-on-error: true")])}
    monkeypatch.setattr(qd, "pr_head", lambda *args: head)
    monkeypatch.setattr(qd, "guard_base", lambda *args: next(reads))
    monkeypatch.setattr(qd, "guard_findings", lambda *args: (observed, ""))
    assert qd.authorization_current({"repo": hzlib.CORE, "pr": "7", "guard_authorization": auth}) is current


def test_ship_hands_a_two_word_pr_key_to_the_guard_as_two_words(monkeypatch):
    """`sm ship` of a plugins PR printed `usage: sm head guard <pr> | plugins <pr>` after NEEDS_REVIEW: the ship step passed
    `plugins 38` to the diff guard as one word, so the guard never ran."""
    from steuermaschine_heinzel.native.queue_lib import diff_guard

    class Module:
        StateUnreadable = RuntimeError

        @staticmethod
        def load():
            return {"items": []}

        @staticmethod
        def pr_head(repo, number):
            return PIN

    checked = []
    area = SimpleNamespace(_queue=lambda: Module, _run=lambda *args: pytest.fail("an unreadable diff must not enter the queue"))
    monkeypatch.setattr(ship_mod, "_queue", lambda: (area, None))
    monkeypatch.setattr(hzlib, "gh", lambda *args: (0, "0"))
    monkeypatch.setattr(hzlib, "load", lambda name: diff_guard)
    monkeypatch.setattr(diff_guard, "check", lambda repo, number: checked.append((repo, number)))  # None: unreadable
    done = ship_mod.ship("plugins 38")
    assert checked == [(hzlib.PLUGINS, "38")]
    assert "usage:" not in done.stdout + done.stderr
    assert done.returncode == 2 and "NEEDS_REVIEW plugins 38" in done.stdout and "UNREADABLE plugins #38" in done.stdout
