"""The release-window lock `release admit prepare|apply` takes: kept after a prepare, kept after a failed apply, given back by its
own apply or by a drop of the version a prepare admitted, ended by its minutes, and the minutes come from the setting."""

import json
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.native import release, release_admit, release_window
from steuermaschine_heinzel.native.release_admit_lib import release_ops
from steuermaschine_heinzel.plugin import plugin


@pytest.fixture
def rt(tmp_path):
    def build():
        stack = stack_of(plugin)
        settings, _ = stack.validate({"heinzel": {"repo": "o/core", "core_repo_dir": str(tmp_path / "clone"), "lock_directory": str(tmp_path / "locks"),
                                                  "lock_history": str(tmp_path / "history.jsonl")}}, tmp_path)
        (tmp_path / "locks").mkdir(exist_ok=True)
        providers = stack.providers(settings, fake_providers())
        return Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings, _providers=providers)

    return build


def test_the_hold_ends_by_itself_after_its_minutes(rt):
    runtime = rt()
    hold = release_window.take(runtime, "apply", "p")
    assert hold.until - hold.since == 60 * 60 and release_window.holder(runtime) == hold
    runtime.providers.clock.sleep(60 * 60)
    assert release_window.holder(runtime) is None
    assert release_window.holder(rt()) is None  # nothing recorded


def test_prepare_keeps_the_hold_and_a_successful_apply_gives_it_back(rt, monkeypatch, tmp_path):
    runtime = rt()
    runtime.providers.store.put_receipt("verdicts", "a" * 64, {"verdict": "approve", "reviewer": "reviewer-1"})  # apply needs a recorded verdict

    def prepared(*args, **kwargs):
        assert release_window.holder(runtime).step == "prepare"
        raise release_ops.ERRORS[0]("uncovered active run 7")

    monkeypatch.setattr(release_ops, "prepare", prepared)
    refused = invoke(runtime, ["release", "admit", "prepare", str(tmp_path / "p.json"), "--core-repo", ".", "--review-root", "."])
    assert refused.exit_code == 1 and release_window.holder(runtime).step == "prepare"  # a refused prepare keeps the hold: runs drain

    def applied(packet, approved):
        assert release_window.holder(runtime).step == "apply"
        return release_admit.admission.ApplyResult(receipt_path="r.json", sha256=approved, head="h")

    monkeypatch.setattr(release_ops, "apply", applied)
    done = invoke(runtime, ["--format", "json", "release", "admit", "apply", str(tmp_path / "p.json"), "--approved", "a" * 64])
    assert done.exit_code == 0 and json.loads(done.stdout)["receipt_path"] == "r.json" and release_window.holder(runtime) is None


def test_a_failed_apply_keeps_the_hold(rt, monkeypatch):
    runtime = rt()
    runtime.providers.store.put_receipt("verdicts", "a" * 64, {"verdict": "approve", "reviewer": "reviewer-1"})  # apply needs a recorded verdict

    def failed(packet, approved):
        raise release_ops.ERRORS[0]("prepared transaction changed")

    monkeypatch.setattr(release_ops, "apply", failed)
    assert invoke(runtime, ["release", "admit", "apply", "p.json", "--approved", "a" * 64]).exit_code == 1
    assert release_window.holder(runtime).step == "apply"


def test_the_minutes_come_from_the_setting(rt):
    runtime = rt()
    runtime.settings["release_window_minutes"] = 5
    hold = release_window.take(runtime, "prepare", "p")
    assert hold.until - hold.since == 300 and "until" in hold.describe()


def test_apply_gives_back_only_its_own_hold(rt, monkeypatch, tmp_path):
    """S13: the apply of packet A neither clears a later prepare's hold of packet B nor one written while it ran."""
    runtime = rt()
    runtime.providers.store.put_receipt("verdicts", "a" * 64, {"verdict": "approve", "reviewer": "reviewer-1"})  # apply needs a recorded verdict
    b = str(tmp_path / "b.json")
    release_window.take(runtime, "prepare", b)  # B's prepare holds the window for its review
    monkeypatch.setattr(release_ops, "apply", lambda packet, approved: release_admit.admission.ApplyResult(receipt_path="r.json", sha256=approved, head="h"))
    assert invoke(runtime, ["release", "admit", "apply", str(tmp_path / "a.json"), "--approved", "a" * 64]).exit_code == 0
    after = release_window.holder(runtime)
    assert after is not None and after.step == "prepare" and after.packet == b  # B's hold is back, not cleared

    def overtaken(packet, approved):  # another release step takes the window while this apply runs
        release_window.take(runtime, "prepare", str(tmp_path / "c.json"))
        return release_admit.admission.ApplyResult(receipt_path="r.json", sha256=approved, head="h")

    monkeypatch.setattr(release_ops, "apply", overtaken)
    assert invoke(runtime, ["release", "admit", "apply", b, "--approved", "a" * 64]).exit_code == 0
    assert release_window.holder(runtime).packet == str(tmp_path / "c.json")
    mine = release_window.take(runtime, "apply", "c")
    release_window.give_back(runtime, mine, release_window.ReleaseWindowHold(step="prepare", packet="c", pid=1, host="h", since=0, until=1))
    assert release_window.holder(runtime) is None  # the same packet's own earlier hold: given back with it


@pytest.mark.parametrize(("step", "admitted", "dropped", "given_back"), [
    ("prepare", "0.9.40", True, True),
    ("prepare", "0.9.41", True, False),  # another version's hold stays
    ("prepare", "0.9.40", False, False),  # a refused drop changes nothing
])
def test_a_drop_gives_back_the_window_its_versions_prepare_left(rt, monkeypatch, tmp_path, step, admitted, dropped, given_back):
    """heinzel-management-5tuk: only apply gave the window back, so head validation waited up to an hour after a drop."""
    runtime = rt()
    (tmp_path / "packet.json").write_text(json.dumps({"release": {"version": admitted}}))
    monkeypatch.chdir(tmp_path)

    def refused(*args, **kwargs):
        raise release_ops.ERRORS[0]("uncovered active run 7")

    monkeypatch.setattr(release_ops, "prepare", refused)
    assert invoke(runtime, ["release", "admit", "prepare", "packet.json", "--core-repo", ".", "--review-root", "."]).exit_code == 1
    assert release_window.holder(runtime).step == step
    monkeypatch.chdir(tmp_path.parent)  # the drop runs elsewhere: the hold names the packet by its full path
    said = ["DROPPED 0.9.40: unpublished"] if dropped else []
    monkeypatch.setattr(release, "runner", lambda: None)
    monkeypatch.setattr(release, "run", lambda module, argv: (0 if dropped else 1, said, [] if dropped else ["STOPPED: a tag exists"]))
    out = invoke(runtime, ["release", "drop", "0.9.40", "--reason", "candidate red"])
    assert out.exit_code == (0 if dropped else 1)
    assert (release_window.holder(runtime) is None) is given_back
    assert ("release window" in out.stdout) is given_back


def test_a_drop_leaves_an_apply_hold_and_an_unreadable_packet(rt, tmp_path):
    runtime = rt()
    packet = tmp_path / "packet.json"
    packet.write_text(json.dumps({"release": {"version": "0.9.40"}}))
    release_window.take(runtime, "apply", str(packet))
    assert not release_window.give_back_dropped(runtime, "0.9.40") and release_window.holder(runtime) is not None
    release_window.take(runtime, "prepare", str(tmp_path / "gone.json"))
    assert not release_window.give_back_dropped(runtime, "0.9.40") and release_window.holder(runtime) is not None
