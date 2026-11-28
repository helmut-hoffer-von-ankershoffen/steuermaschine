"""Agent tiers (ljnfi): `small`, `standard` and `strong`, each a command template and a model, so rules and routing
name a tier, never a model or a vendor's flags. A template element may be `{prompt}` (exactly one element, the whole
element: the prompt is passed as one argument and never expanded) and may contain `{model}`.

Today: the headless review runs on `strong` (auto_review.review_argv). Builders and refill move to `standard` in the
next release; `paid` is recorded but not yet enforced (the paid switch is `sm review paid`, bead 5urgh).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field, field_validator

TIERS = ("small", "standard", "strong")
PROMPT, MODEL = "{prompt}", "{model}"
# The review call of today: no tool, no MCP server, nothing the user allowed; the prompt after `--`.
REVIEW_FLAGS = ["--permission-mode", "dontAsk", "--strict-mcp-config", "--tools", "",
                "--disallowedTools=Edit,Write,MultiEdit,NotebookEdit,Bash,WebFetch,WebSearch,Task"]
DEFAULT_TIERS: dict[str, dict[str, Any]] = {
    "small": {"command": ["claude", "-p", "--model", MODEL, "--", PROMPT], "model": "haiku"},
    "standard": {"command": ["claude", "-p", "--model", MODEL, "--", PROMPT], "model": "sonnet"},
    "strong": {"command": ["claude", "-p", "--model", MODEL, *REVIEW_FLAGS, "--", PROMPT], "model": "opus"},
}


class TierError(ValueError):
    """A tier that is not configured."""


class AgentTier(BaseModel):
    command: list[str] = Field(..., description="The argv template; exactly one element is {prompt}; {model} is replaced by the model.")
    model: str = Field("", description="The model this tier runs, put where the template says {model}.")
    paid: bool = Field(False, description="Runs only while the paid switch is on (not enforced yet).")

    @field_validator("command")
    @classmethod
    def _one_prompt(cls, command: list[str]) -> list[str]:
        if not command or command.count(PROMPT) != 1 or command[0] == PROMPT:
            raise ValueError("an agent tier's command needs a program and exactly one {prompt} element")
        return command


class AgentTiersSettings(BaseModel):
    """Settings of the agent tiers (mixin of the plugin's settings table)."""

    agent_tiers: dict[str, AgentTier] = Field({k: AgentTier(**v) for k, v in DEFAULT_TIERS.items()},
                                              description="small | standard | strong -> {command, model, paid}: the call of an agent of that tier. "
                                                          "The review runs on strong.")

    @field_validator("agent_tiers")
    @classmethod
    def _known(cls, tiers: dict[str, AgentTier]) -> dict[str, AgentTier]:
        if unknown := sorted(set(tiers) - set(TIERS)):
            raise ValueError(f"agent tier {', '.join(unknown)}: a tier is small, standard or strong")
        return tiers


def agent_argv(tiers: Mapping[str, AgentTier], tier: str, prompt: str, model: str | None = None) -> list[str]:
    """The argv of one call of `tier` with `prompt`; `model` overrides the tier's model (the reviewer of another family)."""
    found = tiers.get(tier)
    if found is None:
        raise TierError(f"no agent tier '{tier}' is configured (setting agent_tiers: {', '.join(TIERS)})")
    chosen = model or found.model
    return [prompt if part == PROMPT else part.replace(MODEL, chosen) for part in found.command]
