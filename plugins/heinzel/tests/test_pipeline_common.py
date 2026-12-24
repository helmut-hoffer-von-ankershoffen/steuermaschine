"""How a pipeline runs a native command as a step (`pipelines/common.py`)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.engine import Refuse, Wait
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.testing import fake_providers
from steuermaschine_heinzel.native.ship import HeadResult
from steuermaschine_heinzel.pipelines import common
from steuermaschine_heinzel.plugin import plugin


@pytest.fixture(autouse=True)
def clean_overrides() -> Iterator[None]:
    common.OVERRIDE.clear()
    yield
    common.OVERRIDE.clear()


def native(tmp_path: Path) -> using:
    stack = stack_of(plugin)
    settings, _ = stack.validate({"heinzel": {"legacy_state_dir": str(tmp_path / "state"), "repo": "o/core"}}, tmp_path)
    project = Project(name="t", plugin="heinzel", root=tmp_path, plugins=["heinzel"], allow_unreviewed=True)
    rt = Runtime(project, stack, settings, _providers=fake_providers())
    return using(NativeRuntime(rt.providers, rt.settings, rt.project))


def test_a_step_that_is_not_a_command_of_this_build_is_refused():
    with pytest.raises(Refuse, match="`sm head teleport` is not a command of this build") as no:
        common.command("head teleport")
    assert no.value.next_cmd == "sm self tree"


def test_run_without_an_override_calls_the_registered_command(tmp_path):
    with native(tmp_path):
        assert common.run("alarm list").render() == ["OK"]


@pytest.mark.parametrize("exit_code, lines, kind, text, code", [
    (75, ["the run lock is held"], Wait, "sm check: the run lock is held", None),
    (75, [], Wait, "sm check: waiting", None),
    (2, ["  ", "no such ref"], Refuse, "sm check exit 2: no such ref", 2),
    (4, [], Refuse, "sm check exit 4: no detail", 4),
])
def test_ok_turns_an_exit_code_into_a_wait_or_a_refusal(tmp_path, exit_code, lines, kind, text, code):
    common.OVERRIDE["check"] = lambda **kw: HeadResult(action="check", target="x", verdict="failed", lines=lines, exit=exit_code)
    with native(tmp_path), pytest.raises(kind, match=text) as caught:
        common.ok("check", worktree=tmp_path)
    if code is not None:
        assert caught.value.code == code
