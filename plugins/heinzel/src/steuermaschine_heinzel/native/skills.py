"""`sm doc skills check`: the role skills against the command tree. The logic is the core's
`steuermaschine.skillgen`; this module names the skills directory and the old tool names."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import typer
from pydantic import BaseModel, Field

from steuermaschine import PROG, USAGE, helpdoc, skillgen
from steuermaschine.engine import Refuse
from steuermaschine.helpdoc import H
from steuermaschine.models import Model
from steuermaschine.native import Group, native, runtime

from .coord_lib.base import tracker_dir



class SkillsSettings(BaseModel):
    """Settings of the role skills (mixin of the plugin's settings table)."""

    skills_dir: Path | None = Field(None, description="The directory with one directory per role skill; none: skills/ in the tracker's repository.")
    # old name kept: agent types of the skills on disk
    skills_allow_words: list[str] = Field(["hz-builder", "hz-chore"], description="Words that look like old tool names and are not (agent types, flags).")
    skills_unlisted_ok: list[str] = Field(["self", "tools", "review", "focus", "work"], description="Command paths (and everything below them) that no skill has to name.")


SKILLS = Group("doc skills", H(
    "doc skills: keep the role skills and the command tree from drifting apart.",
    "Use after a command was added, renamed or removed, and after a skill was edited.",
    "nothing (read-only).",
    "sm doc skills check",
    "sm self doc"))


class SkillCheck(Model):
    """Where the skills and the command tree disagree."""

    skills_dir: str
    problems: list[str] = []

    @property
    def exit_code(self) -> int:
        return 1 if self.problems else 0

    def render(self) -> list[str]:
        return [*self.problems, "OK" if not self.problems else f"{len(self.problems)} problem(s)"]


def _where(ctx: typer.Context) -> tuple[Any, Path, list[dict[str, Any]]]:
    rt: Any = runtime()
    s = rt.settings or {}
    skills = Path(os.path.expanduser(str(s["skills_dir"]))) if s.get("skills_dir") else tracker_dir(s) / "skills"
    if not skills.is_dir():
        raise Refuse(f"the skills directory {skills} does not exist", "sm self config   (settings skills_dir, coord_tracker_dir)", code=USAGE)
    return s, skills, helpdoc.tree(ctx.find_root().command, PROG)


def _old_names() -> dict[str, str]:
    from ..toolmap import ROWS

    return {row.tool: (f"{PROG} {row.path}" if row.path else "") for row in ROWS}


@native("doc skills check", writes=False, replaces=("hz-skills",), help=H(
    "Find drift between the role skills and the command tree; exit 1 when there is any.",
    "Use before committing a skill or a command change, and in the quality gate.",
    "nothing (read-only).",
    "sm doc skills check",
    "fix what it lists; `sm self doc` prints every command with its help.",
    "Problems: bad front matter, name unlike the directory, a description that does not say when to use the skill,\n"
    "SKILL.md over 150 lines, a named command that does not exist, an old tool name (with the command it became),\n"
    "a command no skill names."))
def doc_skills_check(ctx: typer.Context) -> SkillCheck:
    s, skills, tree = _where(ctx)
    problems = skillgen.check(skills, tree, PROG, _old_names(),
                              list(s.get("skills_allow_words") or []), list(s.get("skills_unlisted_ok") or []))
    return SkillCheck(skills_dir=str(skills), problems=problems)
