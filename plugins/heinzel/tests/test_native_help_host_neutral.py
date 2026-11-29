"""Help text is host-neutral (bead vete1): the skills' generated tools.md come from it, and Codex or Claude may run them."""

import re

import pytest
from coord_kit import app_runtime

from steuermaschine.testing import invoke

MODEL_OR_HOST = re.compile(r"Claude Code|PreToolUse|\b(?:Haiku|Sonnet|Opus|Fable)\b")


@pytest.mark.parametrize("path", [["guard", "git"], ["guard", "heavy"], ["work", "refill"]])
def test_help_names_no_agent_host_or_model(tmp_path, path):
    out = invoke(app_runtime(tmp_path), [*path, "-h"])
    assert out.exit_code == 0, out
    assert not MODEL_OR_HOST.search(out.stdout), MODEL_OR_HOST.findall(out.stdout)


def test_the_reworded_help_keeps_the_help_contract(tmp_path):
    out = invoke(app_runtime(tmp_path), ["self", "lint"]).stdout
    assert not [line for line in out.splitlines() if line.startswith(("sm guard git:", "sm guard heavy:", "sm work refill:"))], out
