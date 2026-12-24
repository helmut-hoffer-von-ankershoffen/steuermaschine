"""Where a validation run may start: never on the head's own commit.

Required checks attach to a commit, not to a branch. A validation run on a commit that is, or becomes, the head of a
pull request takes the place of that pull request's checks and leaves it blocked with every check green. `sha_uses`
names every other use of a commit; `throwaway_branch` names the branch for a child commit that carries the same tree
and that nothing else will ever use.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence


def sha_uses(sha: str, branch: str, open_prs: Iterable[tuple[int, str]], tip_branches: Iterable[str],
             throwaway_prefixes: Sequence[str] = ("validation/",)) -> list[str]:
    """Why a validation run must not start on `sha`: every other use of that commit, empty when there is none.

    open_prs: (number, head sha) of the open pull requests; tip_branches: remote branches whose tip is `sha` (the branch the run
    would start on always counts: a work branch can become a pull request head)."""
    reasons = [f"it is the head of open PR #{number}" for number, head in sorted(open_prs) if head == sha]
    reasons += [f"it is the tip of the non-validation branch {name}"
                for name in sorted({branch, *tip_branches}) if not name.startswith(tuple(throwaway_prefixes))]
    return reasons


def throwaway_branch(branch: str, sha: str, prefix: str = "validation/") -> str:
    """<prefix><name>-<sha8>: the source branch flattened, bound to the source commit it validates."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", branch.removeprefix(prefix)).strip("-.")[:80] or "branch"
    return f"{prefix}{name}-{sha[:8]}"
