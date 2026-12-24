"""How `go` spells every command it names. All of them are sm commands. The decision (decide.py) contains no
command text of its own, so the parity tests can swap in the spelling of the old tool and compare byte for byte."""

from __future__ import annotations

import shlex

TRAPS = {
    "sha": "Validation SHA trap: never dispatch a validation run on the exact SHA that is or will be a PR head; "
           "merge-gate and coverage-floor attach to the oldest suite of that SHA and the PR sits BLOCKED with every check green.",
    "batch": "One at a time: each merge moves main, and the queue brings every other PR up to date before it merges it; push nothing for that.",
    "first_attempt": "First-attempt rule: a failed candidate job is never rerun; read ALL failures first "
                     "(e2e lanes stop at the first one and hide the rest), fix forward, drop the candidate, cut again.",
    "consumer": "Consumer pin: a Core change to pyproject dependencies or extras breaks the ten plugin Consumer jobs "
                "in the candidate until the plugins are relocked and the Core pin PR is in; check before the cut.",
    "stall": "Stall trap: `sm queue why` can say 'no block recorded; the next tick should merge' for hours; "
             "a green queued PR unmerged after 15 minutes is an incident, not a wait.",
    "live": "Merged != published != live: a pinned uv receipt lets the updater exit 0 without installing; "
            "only sm mini verify proves the Mini runs the version.",
    "held": "Held is not broken: the updater installs a release only once its acceptance.json marker says accepted; the release tail "
            "uploads it at the verdict and only then marks it Latest. Never install by hand to make it live.",
    "red": "Red main: read the failing job first, a rerun is never the fix; nothing merges and nothing is cut onto a red main.",
    "cycle": "Every correction costs a full cycle (new head, local check, 25 min CI): "
             "read every failing check before changing the head, and change it once.",
    "review": "A verdict counts for exactly the bytes it names: whatever changes them needs a new verdict.",
    "focus": "A declared focus head blocks the next release until it is merged (or `sm focus done`); "
             "validate it on a validation/* commit of its own, never on the SHA that becomes the PR head.",
    "sonar": "sm review sonar handles bugs and vulnerabilities only; code smells need a new head.",
    "plan_stale": "A run binds one head and one main: the same command starts again on the new main; the old verdicts do not carry over.",
    "new_head": "A new head is a new run and a whole new cycle: run the command on the worktree, it supersedes this run; never reuse "
                "a verdict of the old head.",
    "interrupted": "The process of that step is gone: the same command continues from the saved state and adopts what the step already did; "
                   "do not redo the step by hand.",
}


def q(value: object) -> str:
    return shlex.quote(str(value))


class Words:
    def trap(self, key: str | None) -> str:
        return TRAPS.get(key or "", "")

    def drop(self, version: str) -> str:
        return f"sm release drop {version}"

    def ci_why(self, run: object) -> str:
        return f"sm ci why {run}"

    def release_status(self) -> str:
        return "sm release status"

    def release_why(self, version: str) -> str:
        return f"sm why {q(version)}"

    def main_evidence(self) -> str:
        return "sm why main"

    def verify_mini(self, version: str) -> str:
        return f"sm mini verify --minimum {version}"

    def go(self) -> str:
        return "sm go"

    def queue_why_pr(self, number: object) -> str:
        return f"sm queue why {number}"

    def queue_tick(self) -> str:
        return "the queue tick (launchd, every 5 min)"

    def sonar(self, number: object) -> str:
        return f"sm head sonar {number}"

    def faillog(self, target: object) -> str:
        return f"sm ci faillog {target}"

    def ship(self, number: object) -> str:
        return f"sm head ship {number}"  # go writes it as `sm ship N --live` (surface.RENAMES)

    def ship_worktree(self, worktree: str) -> str:
        """The plan for a head that is only local; it names the call that goes on."""
        return f"sm ship {q(worktree)}"

    def focus(self, verb: str, worktree: object = None, entry: dict | None = None) -> str:
        """`sm focus list|done`. An entry that only the old focus file holds cannot be taken off with `done`: the
        first `sm focus add` makes the focus list of sm the only source, and the old file is not read any more."""
        if verb == "list":  # a NEXT: the declared focus is hidden plumbing now; the work list is the visible view
            return "sm work list"
        if verb == "done" and entry is not None and entry.get("source") == "old-file":
            return f"sm focus add {q(worktree)} --for {entry.get('for')} && sm focus done {q(worktree)}"
        return f"sm focus {verb}" + (f" {q(worktree)}" if worktree is not None else "")

    def cut(self, version: str = "") -> str:
        """The next release, by its exact version."""
        return f"sm release drive {version or 'VERSION'}"

    def pipeline(self, subject: str, verb: str, arg: str) -> str:
        return f"sm {subject} {verb} {q(arg)}"

    def alarm_ack(self, key: str) -> str:
        return f"sm alarm ack {q(key)}"

    def alarm_text(self, text: str) -> str:
        """A sentence a loop stored: the caller sets `rename` to the tool-map sweep."""
        return self.rename(text)

    def rename(self, text: str) -> str:
        return text

    def undecided(self) -> str:
        return "sm queue why"
