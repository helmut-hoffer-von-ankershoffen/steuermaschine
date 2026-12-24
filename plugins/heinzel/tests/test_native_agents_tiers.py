"""ljnfi: agent tiers small/standard/strong, one argv builder; the review runs on the strong tier."""

import pytest
from test_native_auto_review import DIFF, gated, view  # noqa: F401  (gated is a fixture)
from test_native_merge_ready import runtime_for

from steuermaschine.github.testing import FakeGh
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import agent_tiers as agents
from steuermaschine_heinzel.native import auto_review as area


def test_argv_of_a_claude_tier_and_a_codex_tier_from_the_placeholders():
    tiers = {"strong": agents.AgentTier(command=["claude", "-p", "--model", "{model}", "--", "{prompt}"], model="opus"),
             "standard": agents.AgentTier(command=["codex", "exec", "--model={model}", "{prompt}"], model="gpt-5")}
    assert agents.agent_argv(tiers, "strong", "do it") == ["claude", "-p", "--model", "opus", "--", "do it"]
    assert agents.agent_argv(tiers, "strong", "do it", model="sonnet")[3] == "sonnet"
    assert agents.agent_argv(tiers, "standard", "x {model} y") == ["codex", "exec", "--model=gpt-5", "x {model} y"]  # the prompt is never expanded


def test_a_missing_tier_or_a_template_without_one_prompt_is_a_clear_error():
    with pytest.raises(agents.TierError, match="no agent tier 'small'"):
        agents.agent_argv({}, "small", "x")
    with pytest.raises(ValueError, match="exactly one"):
        agents.AgentTier(command=["claude", "-p"], model="opus")
    with pytest.raises(ValueError, match="small, standard or strong"):
        agents.AgentTiersSettings(agent_tiers={"huge": {"command": ["x", "{prompt}"]}})


def test_the_default_strong_tier_is_todays_review_call():
    settings = area.AutoReviewSettings()
    argv = area.review_argv(settings, "opus", "PROMPT")
    assert argv == ["claude", "-p", "--model", "opus", "--permission-mode", area.PERMISSION_MODE, area.NO_MCP, "--tools", area.NO_TOOLS,
                    f"--disallowedTools={area.DENIED_TOOLS}", "--", "PROMPT"]


def test_an_old_review_agent_command_still_counts_for_one_release():
    legacy = area.AutoReviewSettings(review_agent_command=["/opt/claude", "-p"])
    assert area.review_argv(legacy, "opus", "P")[:2] == ["/opt/claude", "-p"]
    tiered = area.AutoReviewSettings(agent_tiers={**agents.DEFAULT_TIERS, "strong": {"command": ["codex", "exec", "-m", "{model}", "{prompt}"], "model": "gpt"}})
    assert area.review_argv(tiered, "gpt-5", "P") == ["codex", "exec", "-m", "gpt-5", "P"]


def test_live_review_runs_on_the_configured_strong_tier(gated, tmp_path):  # noqa: F811
    gh = FakeGh().on("pr view", view()).on("pr diff", DIFF).on("exec -m opus", "VERDICT: APPROVE fine").on("pr comment", "")
    rt = runtime_for(tmp_path, gh, agent_tiers={**agents.DEFAULT_TIERS, "strong": {"command": ["codex", "exec", "-m", "{model}", "{prompt}"], "model": "gpt"}})
    out = invoke(rt, ["review", "dispatch", "5", "--live"])
    assert out.exit_code == 0, out.stdout + out.stderr
    run = next(c for c in gh.calls if c[0] == "codex")
    assert run[:4] == ["codex", "exec", "-m", "opus"] and run[-1].startswith("Independent review of PR #5")


def test_a_paid_tier_runs_only_while_the_paid_switch_is_on():
    tiers = {"strong": agents.AgentTier(command=["claude", "-p", "--", "{prompt}"], model="opus", paid=True)}
    with pytest.raises(agents.TierError, match=r"paid.*agent_paid_allowed"):
        agents.agent_argv(tiers, "strong", "x")
    assert agents.agent_argv(tiers, "strong", "x", paid_allowed=True)[-1] == "x"
    assert agents.AgentTiersSettings().agent_paid_allowed is False


def test_the_review_refuses_a_paid_strong_tier_while_the_switch_is_off():
    settings = area.AutoReviewSettings(agent_tiers={"strong": {"command": ["claude", "-p", "--", "{prompt}"], "model": "opus", "paid": True}})
    with pytest.raises(agents.TierError):
        area.review_argv(settings, "opus", "p")
    on = settings.model_copy(update={"agent_paid_allowed": True})
    assert area.review_argv(on, "opus", "p")[-1] == "p"
