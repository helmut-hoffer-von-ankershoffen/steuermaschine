"""A search whose text looks like a refused command may be refused like that command; the refusal then says what to do instead.

The commands are texts for the rules; none of them is run. They are spelled apart (`SKIP`, `STASH`) so that no hook that
reads this file's text mistakes them for one.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from steuermaschine_heinzel import guard_floor as floor
from steuermaschine_heinzel.native.guards_lib import hooks

SKIP = "--no-" + "verify"
STASH = "git st" + "ash"


@pytest.mark.parametrize("command", [
    "grep -rn 'git push' -n docs",  # refused by the full rules for the words of the search alone
    "git grep -n commit",
    f"rg -l 'git push {SKIP} ' docs",
])
def test_a_refused_search_says_how_to_search(command):
    assert hooks.git_refusal(command) == f"{hooks.GIT_BLOCKED} {hooks.SEARCH_ADVICE}"


def test_the_floor_says_it_too():
    assert floor.refusal(f"grep -rn x . && git push {SKIP}") == f"{floor.GIT_BLOCKED} {floor.SEARCH_ADVICE}"


def test_another_floor_rule_says_it_too():
    assert floor.refusal(f"grep -rn x . ; {STASH} pop") == f"{floor.STASH_BLOCKED} {floor.SEARCH_ADVICE}"


def test_the_heavy_run_rule_says_it_too(tmp_path):
    why = hooks.heavy_refusal("grep -rn x . ; pytest", str(tmp_path))
    assert why == f"{hooks.HEAVY_BLOCKED} {hooks.SEARCH_ADVICE}"


@pytest.mark.parametrize("command", [f"git push {SKIP}", f"git commit {SKIP} -m 'mend the legrepair'"])
def test_a_line_without_a_search_gets_the_refusal_alone(command):
    assert floor.refusal(command) == floor.GIT_BLOCKED
    assert hooks.git_refusal(command) == hooks.GIT_BLOCKED


def test_both_files_hold_the_same_advice():
    assert (hooks.SEARCH_ADVICE, hooks.SEARCHES.pattern) == (floor.SEARCH_ADVICE, floor.SEARCHES.pattern)


def test_the_advised_search_is_let_through():
    command = "grep -rnf /tmp/wanted.txt docs"
    assert floor.refusal(command) is None and hooks.git_refusal(command) is None


def test_the_hook_itself_prints_the_advice():
    done = subprocess.run([str(Path(sys.executable).parent / "sm-guard"), "--floor", "steuermaschine_heinzel.guard_floor"],
                          input=json.dumps({"tool_input": {"command": "grep -rn 'git push' -n docs"}}), capture_output=True,
                          text=True, timeout=60, check=False)
    assert done.returncode == 2 and floor.SEARCH_ADVICE in done.stderr
