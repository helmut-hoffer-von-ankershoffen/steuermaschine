"""`sm review paid`: the one switch of the paid model review (the Claude gate review on GitHub Actions).

The Gate review workflows read one repository variable (default CLAUDE_REVIEW): exactly "true" runs the paid model
review, exactly "false" skips it cleanly (Core: `Gate review` passes as "skipped by operator"; steuermaschine: the
Gate review job is skipped, never red, and a release still needs a hand-recorded verdict). Anything else (unset,
a typo) is not a switch state: the workflows refuse with "needs a human or agent review".

The repositories come from [github] paid_review_repos (empty: the [github] repo). Writes are dry unless --live.
"""

from __future__ import annotations

from typing import Any

from ..models import Model
from .forge import GitHub
from .models import is_unknown

MODES = ("status", "on", "off")
VALUES = {"on": "true", "off": "false"}
STATES = {"true": "on", "false": "off"}


def unit_anchor() -> None:
    """Anchor of the unit of `review paid` (a repository variable write): this module and every core file it imports."""


class PaidReviewRepo(Model):
    repo: str
    state: str  # on | off | unset | not a switch value | unknown: <why>
    value: str | None = None
    write: str = ""  # dry_run | written | unchanged | refused: <why> | unknown: <why>; empty for status
    would_run: str = ""


class PaidReview(Model):
    mode: str  # status | on | off
    variable: str
    live: bool = False
    repos: list[PaidReviewRepo] = []

    @property
    def exit_code(self) -> int:
        return 1 if not self.repos or any(is_unknown(r.state) or is_unknown(r.write) or r.write.startswith("refused") for r in self.repos) else 0

    def render(self) -> list[str]:
        if not self.repos:
            return ["no repository: set [github] paid_review_repos (or [github] repo) in the settings file"]
        out = [f"paid model review ({self.variable}):"]
        for r in self.repos:
            line = f"  {r.repo}: {r.state}" + (f" ({self.variable}={r.value})" if r.value is not None and r.state not in ("on", "off") else "")
            if r.write:
                line += f" -> {'would set ' + VALUES[self.mode] if r.write == 'dry_run' else r.write}"
            out.append(line)
        if self.mode != "status" and not self.live:
            shown = [r.would_run for r in self.repos if r.would_run]
            out.append(f"dry run, nothing was written; with --live this runs: {shown[0]}" + (" (and the same for each listed repository)" if len(shown) > 1 else "")
                       if shown else "nothing to write: every repository already has this state")
        return out


def repos_of(settings: dict[str, Any]) -> list[str]:
    listed = [str(r).strip() for r in settings.get("paid_review_repos") or [] if str(r).strip()]
    return listed or ([settings["repo"]] if settings.get("repo") else [])


def state_of(value: str | None, found: str) -> str:
    if is_unknown(found):
        return found
    if found == "missing" or value is None:
        return "unset"
    return STATES.get(value, "not a switch value")


def switch(commands: Any, settings: dict[str, Any], mode: str, live: bool = False, clock: Any = None) -> PaidReview:
    """Read (status) or set (on, off) the paid-review variable of every configured repository."""
    variable = str(settings.get("paid_review_variable") or "CLAUDE_REVIEW")
    out = PaidReview(mode=mode, variable=variable, live=live and mode != "status")
    for repo in repos_of(settings):
        gh = GitHub(commands, repo, settings.get("timeout_seconds", 30.0), settings.get("max_pages", 3), clock, variable_writes=True)
        var = gh.variable(variable)
        row = PaidReviewRepo(repo=repo, state=state_of(var.value, var.state), value=var.value)
        if mode in VALUES and not is_unknown(row.state):
            if var.value == VALUES[mode]:
                row.write = "unchanged"
            else:
                done = gh.write_variable(variable, VALUES[mode], live=live)
                row.write, row.would_run = done.state, done.would_run
                if done.state == "written":
                    row.state, row.value = mode, VALUES[mode]
        out.repos.append(row)
    return out
