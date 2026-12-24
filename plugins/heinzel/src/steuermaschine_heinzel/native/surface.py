"""The visible surface of this project: twelve verbs a cold agent can guess (the steuermaschine core mounts them, see
`steuermaschine.surface`). Everything else is hidden and keeps its path: the service jobs (`daemon queue`, `daemon
train`, `daemon loadguard`, `mini leakwatch sample`) and the hooks (`guard git`, `guard heavy`, `guard uv`) call it,
and so does the release train (`release resume`, `head ship`, `queue add`, `ci defer`, `mini update`).

An old visible name that has a new verb is a stub (`Renamed`): a read-only one runs the new command and says
`Renamed: ...` on stderr; a writing one says it and exits 2. A name some code or job still runs as a child process
keeps working unchanged (`stub=False`); only texts such as NEXT name the new verb (`steuermaschine.surface.translate`).
"""

from __future__ import annotations

from steuermaschine.helpdoc import H
from steuermaschine.native import Default, Group, Renamed, Surface, Verb

SURFACE = Surface(
    verbs=(
        ("", "the commands, grouped, and which Mac this is (THIS MAC)"),
        ("next", "where things stand, and the ONE next command (NEXT) with its flags"),
        ("check [WORKTREE]", "the cheap checks of a change, before it goes out: READY, or every failure with its fix"),
        ("ship WORKTREE|PR", "push the change, open its pull request and queue it for merge (--live); --wait to see the merge"),
        ("review next|verdict|sonar|approve-gate PR", "what waits for an independent review; record a verdict; close reviewed Sonar findings; approve a routine gate change"),
        ("release drive VERSION", "release a version and follow it until it is accepted; `release plugin NAME`"),
        ("why [SUBJECT]", "why something does not move: a PR number, a version, a run id, `main`, a branch, an issue"),
        ("status", "every open pull request with its action and owner; --write: the hourly update (--live: push it)"),
        ("flow", "where every change stands from the ask to the release, who works on it and where the time goes; read from this Mac only"),
        ("work add|list|show|note|done", "the issues (beads tracker); `work set|triage|confirm|verify|lint|stats|schema` keep them true; `work brief|refill|sweep` hand out work"),
        ("mini verify|update", "prove what runs on the Mini; repair it (it updates itself)"),
        ("alarm list|ack", "what needs someone now (--check: read GitHub now); acknowledge one"),
        ("note TEXT", "one dated line in the log of the tracking document"),
        ("self config|tree|stats|lint|tokens|doc|runners apply", "the tool itself: settings, all commands, use counts, help lint, a reference; roll the runner scripts to the hosts"),
    ),
    visible=(
        "next", "check", "ship", "why", "status", "flow", "note",
        "review", "review next", "review verdict", "review sonar", "review approve-gate",
        "release", "release plugin", "release drive", "release build",
        "work", "work add", "work list", "work show", "work note", "work done", "work done-batch", "work brief", "work refill", "work sweep",
        "work set", "work triage", "work confirm", "work verify", "work lint", "work schema", "work backfill", "work stats",
        "mini", "mini verify", "mini update",
        "alarm", "alarm list", "alarm ack",
        "self", "self config", "self tree", "self stats", "self lint", "self tokens", "self doc", "self runners", "self runners apply",
    ),
    helps=(("review", H(
        "review: independent reviews of exact digests.",
        "Use when a run stopped at a review.",
        "verdict writes one receipt on this machine; paid on/off --live sets a CI repository variable; next and paid status are read-only.",
        "sm review next", "the run's command with --approved SHA256")),
        ("review next", H(
        "Runs stopped at a review, and the review recorded for each digest.",
        "Use when you wait for a reviewer, or to find the brief again.",
        "nothing (read-only).", "sm review next --format json", "the run's command with --approved SHA256 once a review is recorded")),
        ("release", H(
        "release: one version from main to Stable; bare: where the recent releases stand.",
        "Use when a release is due, running or stopped: `sm release drive VERSION` cuts it, and goes on where it stopped.",
        "`release drive VERSION` cuts, merges, tags, publishes and accepts; `release VERSION --dry-run` checks the cut in Core's workflow; bare: nothing (read-only).",
        "sm release drive 0.9.55", "sm why 0.9.55 while it runs; the production host deploys an accepted release by itself",
        "VERSION is X.Y.Z: the release in flight, the latest release or the next patch or minor after it. `sm release VERSION`\n"
        "without --dry-run refuses and names `sm release drive VERSION`: Core's workflow refuses every real run.\n"
        "`sm release plugin NAME` releases one plugin whose version on main is not published yet.\n"
        "`sm release build [COMMIT]` requests a build X.Y.ZrcN on the PR-tested base (NOT-READY names what is missing).")),),
    rules=("  WORKTREE        a git worktree of one change on its own branch; PR a pull request number of the core repository.",),
)

MINI = Group("mini", H(
    "mini: what runs on the Mini, proved; and its repair.",
    "Use after a release went out, or when the Mini looks wrong.",
    "verify reads only; update installs a release on the Mini and proves it.",
    "sm mini verify", "sm mini update --minimum VERSION   (only when verify says it is behind)"))

NEXT = Verb("next", "go")  # the dashboard that bare `sm` used to print
WORK_ADD = Verb("work add", "beads tasks add")
WORK_LIST = Verb("work list", "beads tasks ls")
WORK_SHOW = Verb("work show", "beads tasks show")
WORK_NOTE = Verb("work note", "beads tasks note")
WORK_DONE = Verb("work done", "beads tasks done")
RELEASE_BUILD = Verb("release build", "release rc")  # every version cut from main is a build
REVIEW_NEXT = Verb("review next", "review list")
RUNNERS_APPLY = Verb("self runners apply", "runners apply")

RELEASE = Default("release", "run", empty="train status", metavar="[VERSION] | plugin NAME")  # `sm release 0.9.55 --dry-run` runs Core's CI release chain; bare: where the releases stand

# Old visible names with a new verb. A stub (the default) where the new verb runs the very same command: a read-only
# one runs it and says `Renamed:` on stderr, a writing one exits 2 and names it. Where the new verb reads more or
# drives a different pipeline (`why PR` beside `ci why PR`, `ship` beside `head pr`), or code and jobs still run the
# old name as a child process, the old name stays hidden and working (`stub=False`) and only texts such as NEXT and
# the resolver name the new verb; `sm self stats --calls` shows when nothing calls it any more (S9 deletes it then).
RENAMES = [
    Renamed("beads tasks add", "work add"), Renamed("beads tasks note", "work note"), Renamed("beads tasks done", "work done"),
    Renamed("beads tasks ls", "work list"), Renamed("beads tasks show", "work show"),
    Renamed("work tasks add", "work add"), Renamed("work tasks note", "work note"), Renamed("work tasks done", "work done"),
    Renamed("work tasks ls", "work list"), Renamed("work tasks show", "work show"),
    Renamed("beads brief", "work brief"), Renamed("beads refill", "work refill"), Renamed("beads sweep", "work sweep"),
    Renamed("review list", "review next"),
    Renamed("release rc", "release build", runs=True),  # answers for one version, then it goes
    Renamed("ci sonar-close", "review sonar"),
    Renamed("ci main", "why main"),
    Renamed("ci why", "why", stub=False), Renamed("pr why", "why", stub=False), Renamed("queue why", "why", stub=False),
    Renamed("head merge-ready", "why", stub=False), Renamed("head sonar", "why", stub=False), Renamed("pr sonar", "why", stub=False),
    Renamed("release status", "why", stub=False),
    Renamed("head pr", "ship", stub=False), Renamed("head admit", "ship", stub=False), Renamed("release cut", "release", stub=False),
    Renamed("doc hour", "status --write", stub=False), Renamed("doc handoff", "status --write --live", stub=False),
    Renamed("tick", "alarm list --check", stub=False), Renamed("alarm check", "alarm list --check", stub=False), Renamed("doc asks", "alarm list", stub=False),
    Renamed("go", "next", stub=False),
    Renamed("release resume", "release drive", stub=False),  # every option of resume; `sm release VERSION` is the CI chain's check
    Renamed("head ship", "ship --live", stub=False),
    Renamed("queue add", "ship", stub=False),
    Renamed("queue list", "why", stub=False),
    Renamed("ci faillog", "why", stub=False),
    Renamed("ci one status", "why", stub=False),
    Renamed("release drop", "why", stub=False),
    Renamed("release candidate", "why", stub=False),
    Renamed("head status", "status", stub=False),
]
