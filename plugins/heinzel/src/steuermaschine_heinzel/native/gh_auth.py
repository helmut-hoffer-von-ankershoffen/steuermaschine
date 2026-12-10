"""When GitHub cannot be read: say whether gh is signed out, instead of a traceback (exit 70).

The moved queue code raises its own error (`CandidateError: commits/main unreadable`) when a read of a fact it needs
returns nothing. Each fresh load of a moved module has its own copy of that class, so it is known here by name.
"""

from __future__ import annotations

from steuermaschine import REFUSED
from steuermaschine.engine import Refuse
from steuermaschine.native import runtime

UNREADABLE = ("CandidateError",)
"""The moved code's errors that mean: a GitHub read it needs answered nothing."""
LOGIN = "gh auth login   (then the same command again)"


def signed_in() -> tuple[bool, str]:
    """(whether gh has a usable login, the last line gh said about it)."""
    done = runtime().providers.commands.run(["gh", "auth", "status"], timeout=20)
    said = [line.strip() for line in f"{done.out}\n{done.err}".splitlines() if line.strip()]
    return done.rc == 0, (said[-1] if said else f"exit {done.rc}")


def refusal(error: BaseException, what: str) -> Refuse:
    """The refusal for ERROR, an unreadable GitHub read while WHAT ran: signed out, or GitHub did not answer."""
    try:
        ok, said = signed_in()
    except Exception as failed:  # gh itself may be missing
        ok, said = False, f"{type(failed).__name__}: {failed}"
    if not ok:
        return Refuse(f"{what}: GitHub cannot be read: gh is not signed in ({said}); nothing was decided", LOGIN, code=REFUSED)
    return Refuse(f"{what}: GitHub did not answer a read ({error}); gh is signed in, so try again in a minute", "gh api rate_limit   (the remaining quota)",
                  code=REFUSED)


def is_unreadable(error: BaseException) -> bool:
    return type(error).__name__ in UNREADABLE
