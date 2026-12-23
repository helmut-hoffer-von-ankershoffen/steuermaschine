"""One release candidate on its own release branch (Core ADR 0114): what sm checks before it approves the macOS signing
of the candidate's tag run. Reads only; `release_lib/signing.py` sends the approval.

Core's cut workflow stamps the version onto a main commit, pushes `release/vX.Y.ZrcN` and the tag with the deploy key,
and the tag starts Publish. The workflow file of that run and every check in it come from the tagged commit, so for
whoever holds the key they are his own: a green job there proves nothing. This approval is the last gate, and it trusts
only GitHub's records and Core main's scripts, run from a checkout of main on a checkout of the tag (review of the
release-branch settings, 22 Dec 2026, section 2):

1. the run is Core's Publish on the push of exactly this candidate tag, at most its third attempt; a candidate with a plain
   number X.Y.Z is not public yet, for its files are signed once and may become the release;
2. only the signing environment waits, and this account may approve it;
3. exactly one deploy key exists, and `RELEASE_HOLD` is empty;
4. the tag is annotated, and the tag, the head of `release/TAG` and the run head are one commit;
5. main's release source rule accepts that commit (`release_cut.py verify`: one parent on main, only the stamp's bytes; a
   plain number only while RELEASE_CHANNELS names beta);
6. main's base rule accepts the parent (`release_signing_policy.tested_base`: tested tree, main not known red at it). While
   a flaky run on main has its retry, the rule waits as long as Core's own BASE_WAIT; the wait is said, and only a refusal
   or the end of the wait refuses;
7. main's `release_cut.py ready` finds every ruleset, bypass and environment rule in place;
8. a green cut run of main made this very tag object (its artifact `candidate-stamp`): else the key was used elsewhere.

Anything unreadable refuses with its reason. Conditions 3 to 8 are the tag's origin (`proof`): the TestFlight step asks for them
before it checks out or builds anything of a tag that is not on main.
"""

from __future__ import annotations

import ast
import json
import re
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from steuermaschine import fetching
from steuermaschine.engine import Wait
from steuermaschine.github import Gh

from . import one_release, rc, stage

PUBLISH = ".github/workflows/publish.yml"
CUT = f".github/workflows/{rc.CUT_WORKFLOW}"
STAMP_ARTIFACT, STAMP_FILE = "candidate-stamp", "stamp.bundle"
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:rc[1-9][0-9]*)?")
"""A candidate's tag. A plain vX.Y.Z may also be a release's: everything below proves that this one was cut as a candidate."""
SHA = re.compile(r"[0-9a-f]{40}")
MAX_ATTEMPTS = 3
PYTHON = ["uv", "run", "--no-project", "--no-config", "--no-build", "--python", "3.15", "python", "-I"]
SCRIPT_SECONDS, UNDECIDED = 300, 75
BASE_WAIT_CAP = 2400
"""The longest wait sm grants the base rule, whatever Core's file says: the follower has two hours for everything."""
BASE_RULE = """import importlib.util, sys
spec = importlib.util.spec_from_file_location('policy', sys.argv[1])
policy = importlib.util.module_from_spec(spec)
sys.modules['policy'] = policy
spec.loader.exec_module(policy)
ask = sys.argv[3:] == ['ask']
if ask:
    policy.BASE_WAIT = 0
try:
    policy.tested_base(sys.argv[2])
except Exception as error:
    waits = next((e for e in (error, error.__cause__) if type(e).__name__ in ('Wait', 'MainMoved')), None)
    if waits is None or not ask:
        raise
    print(waits, file=sys.stderr)
    sys.exit(75)
"""
"""Core has no command for the base rule of one given commit; this calls the function Publish itself uses. With `ask` it does
not wait: exit 75 (UNDECIDED) and the reason when the rule would."""
Read = Callable[[str], Any]
"""One REST path of the Core repository as JSON; None when it cannot be read."""
Say = Callable[[str], None]
"""Writes one line to the log at once: a wait is said while it lasts."""
Pause = Callable[[], AbstractContextManager[None]]
"""What a long wait that writes nothing runs in."""


class Refused(Exception):
    """The run is outside the authorization; the message says why."""


class NotYet(Refused):
    """The evidence is still being made (the cut run that pushed the tag is ending): ask again, nobody is told."""


def core_repository(settings: Any) -> Path | None:
    """The local Core repository main's scripts are checked out from: `ios_core_repo`, else `queue_core_repo`."""
    configured = settings.get("ios_core_repo") or settings.get("queue_core_repo")
    return Path(str(configured)).expanduser() if configured else None


def unsaid(line: str) -> None:
    """The `Say` of a caller without a log."""


def assigned(body: list[ast.stmt], name: str) -> Any:
    """The constant a module gives NAME at its top level, alone or in a tuple (`NAME, OTHER = 1200, 60`); None without one."""
    pairs = [(target, node.value) for node in body if isinstance(node, ast.Assign) for target in node.targets]
    for target, value in pairs[:]:
        if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
            pairs += zip(target.elts, value.elts, strict=False)
    return next((value.value for target, value in pairs if isinstance(target, ast.Name) and target.id == name and isinstance(value, ast.Constant)), None)


def base_wait(policy: Path) -> int:
    """Seconds Core's base rule may wait: BASE_WAIT of main's signing policy, at most BASE_WAIT_CAP; 0 when it names none."""
    try:
        found = assigned(ast.parse(policy.read_text(encoding="utf-8")).body, "BASE_WAIT")
    except (OSError, ValueError, SyntaxError):
        return 0
    return max(0, min(found, BASE_WAIT_CAP)) if type(found) is int else 0


def require(condition: object, why: str) -> None:
    if not condition:
        raise Refused(why)


def check_run(tag: str, run: dict[str, Any], pending: list[dict[str, Any]], repo: str, environment: str, get: Read) -> None:
    """Conditions 1 and 2: GitHub's own records of the waiting run."""
    attempt = run.get("run_attempt")
    require(TAG.fullmatch(tag), "the tag is no build")
    require(run.get("path") == PUBLISH and run.get("event") == "push" and run.get("head_branch") == tag
            and (run.get("head_repository") or {}).get("full_name") == repo, "the waiting run is not the Publish run of the candidate's tag")
    require(type(attempt) is int and 1 <= attempt <= MAX_ATTEMPTS, f"run attempt {attempt} is past the limit")
    require([(p.get("environment") or {}).get("name") for p in pending] == [environment], "other environments than the signing one are waiting")
    require(pending[0].get("current_user_can_approve"), "this account may not approve the signing environment")


def check_unpublished(tag: str, repo: str, commands: Any) -> None:
    """A candidate with a plain number is signed before it is public, never after: its files may be the release. One that was
    public and is hidden now counts as public: people have its files."""
    if not stage.plain(tag):
        return
    try:
        row = one_release.named(lambda args: Gh(commands, repo).try_json(["api", *args])[0], repo, tag)
    except one_release.Unread as error:
        raise Refused(f"whether {tag} is public already cannot be read: {error}") from None
    hidden = " and hidden now" if row is not None and row.get("draft") is True else ""
    require(row is None or not one_release.was_public(row), f"{tag} {'was' if hidden else 'is'} public already{hidden}: its files are signed once")


def check_settings(get: Read) -> str:
    """Condition 3; the value of RELEASE_CHANNELS, which main's `ready` judges."""
    keys = get("keys?per_page=100")
    require(isinstance(keys, list) and len(keys) == 1, "the repository has not exactly one deploy key")
    variables = get("actions/variables?per_page=100")
    rows = variables.get("variables") if isinstance(variables, dict) else None
    require(isinstance(rows, list) and variables.get("total_count") == len(rows), "the repository variables cannot be read")
    require(not any(v.get("name") == "RELEASE_HOLD" and str(v.get("value") or "").strip() for v in rows or []), "RELEASE_HOLD is set")
    return next((str(v.get("value")) for v in rows or [] if v.get("name") == rc.CHANNELS), "")


def last_line(done: Any) -> str:
    said = (done.err.strip() or done.out.strip()).splitlines()
    return said[-1][:200] if said else f"exit {done.rc}"


class Checkouts:
    """Core's main and the tagged commit side by side, from the local Core repository, for main's scripts to judge."""

    def __init__(self, commands: Any, core: Path, tag: str, folder: Path, say: Say = unsaid, pause: Pause = nullcontext) -> None:
        self.commands, self.core, self.tag, self.say, self.pause = commands, core, tag, say, pause
        self.main, self.stamp, self.folder = folder / "main", folder / "stamp", folder

    def run(self, argv: list[str], what: str, cwd: Path | None = None, timeout: int = SCRIPT_SECONDS) -> str:
        done = self.commands.run(argv, cwd=str(cwd or self.core), timeout=timeout)
        require(not done.rc, f"{what}: {last_line(done)}")
        return str(done.out).strip()

    def git(self, *args: str) -> str:
        return self.run(["git", "-C", str(self.core), *args], f"git {args[0]}")

    def __enter__(self) -> Checkouts:
        branch = f"release/{self.tag}"
        done = fetching.fetch(["git", "-C", str(self.core), "fetch", "--quiet", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main",
                               f"+refs/heads/{branch}:refs/remotes/origin/{branch}", f"+refs/tags/{self.tag}:refs/tags/{self.tag}"],
                              run=self.commands.run, cwd=str(self.core), timeout=SCRIPT_SECONDS)
        require(not done.rc, f"git fetch: {done.lost or last_line(done)}")
        try:
            self.git("worktree", "add", "--quiet", "--detach", str(self.main), "refs/remotes/origin/main")
            self.git("worktree", "add", "--quiet", "--detach", str(self.stamp), f"refs/tags/{self.tag}^{{commit}}")
        except Refused:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        for path in (self.main, self.stamp):
            self.commands.run(["git", "-C", str(self.core), "worktree", "remove", "--force", str(path)], timeout=120)

    def core_script(self, what: str, *args: str, timeout: int = SCRIPT_SECONDS) -> str:
        return self.run([*PYTHON, *args], what, cwd=self.main, timeout=timeout)  # never in the tagged tree: its files are not judged yet

    def base_rule(self, base: str) -> None:
        """Condition 6: asked once without a wait; when the rule would wait, that is said, and it gets as long as Core allows."""
        policy, what = self.main / "scripts" / "release_signing_policy.py", f"main's base rule refuses {base[:9]}"
        asked = self.commands.run([*PYTHON, "-c", BASE_RULE, str(policy), base, "ask"], cwd=str(self.main), timeout=SCRIPT_SECONDS)
        if asked.rc != UNDECIDED:
            require(not asked.rc, f"{what}: {last_line(asked)}")
            return
        waited = base_wait(policy)
        require(waited, f"{what}: not decided yet, and Core names no BASE_WAIT: {last_line(asked)}")
        self.say(f"wait main's base rule on {base[:9]}, at most {waited // 60} min: {last_line(asked)}")
        with self.pause():  # Core's script only reads, for up to 20 minutes
            self.core_script(what, "-c", BASE_RULE, str(policy), base, timeout=waited + SCRIPT_SECONDS)


def check_stamp(tree: Checkouts, head: str, channels: str) -> None:
    """Conditions 5 to 7 with main's scripts, for the tagged commit HEAD."""
    base, cut = tree.git("rev-parse", f"{head}^1"), str(tree.main / "scripts" / "release_cut.py")
    named = ["--root", str(tree.stamp)]
    numbers = ["--channels", channels] if stage.plain(tree.tag) else []  # an older Core knows no plain candidates and no such option
    require(tree.core_script("main's release source rule refuses the tag", cut, *named, "verify", "--tag", tree.tag, "--base", base, *numbers) == head,
            "main's release source rule names another commit")
    tree.base_rule(base)
    # `ready` loads the stamp's signing policy: only now, when the rules above proved it byte-equal to reviewed main
    ready = json.loads(tree.core_script("the release settings cannot be read", cut, *named, "ready", "--tag", tree.tag, "--channels", channels))
    require(ready.get("push") is True and ready.get("missing") == [], f"release settings are missing: {'; '.join(map(str, ready.get('missing') or ['unknown']))}")


def check_tag(tree: Checkouts) -> str:
    """Condition 4; the tagged commit."""
    tag, branch = f"refs/tags/{tree.tag}", f"refs/remotes/origin/release/{tree.tag}"
    require(tree.git("cat-file", "-t", tag) == "tag", "the tag is not annotated")
    head = tree.git("rev-parse", f"{tag}^{{commit}}")
    require(SHA.fullmatch(head) and tree.git("rev-parse", branch) == head, "the tag and its release branch differ")
    return head


def check_cut(tree: Checkouts, repo: str, get: Read) -> None:
    """Condition 8: one green cut run of main kept this tag object in its artifact.

    Raises:
        NotYet: A cut run of main is still ending; it uploaded its artifact before it pushed the tag.
    """
    tag_object, ending = tree.git("rev-parse", f"refs/tags/{tree.tag}"), False
    listed = get(f"actions/artifacts?name={STAMP_ARTIFACT}&per_page=30")
    for artifact in (listed.get("artifacts") if isinstance(listed, dict) else None) or []:
        run = get(f"actions/runs/{(artifact.get('workflow_run') or {}).get('id')}")
        if (artifact.get("expired") or not isinstance(run, dict) or run.get("path") != CUT or run.get("event") != "workflow_dispatch"
                or run.get("head_branch") != "main" or (run.get("head_repository") or {}).get("full_name") != repo):
            continue
        ending = ending or run.get("status") != "completed"
        if run.get("conclusion") != "success":
            continue
        folder = tree.folder / f"cut-{run['id']}"
        tree.run(["gh", "run", "download", str(run["id"]), "-R", repo, "-n", STAMP_ARTIFACT, "-D", str(folder)], f"the stamp of cut run {run['id']} cannot be read")
        if f"{tag_object} refs/tags/{tree.tag}" in tree.git("bundle", "list-heads", str(folder / STAMP_FILE)).splitlines():
            return
    if ending:
        raise NotYet("the cut run that made the tag is still ending")
    raise Refused("no green cut run of main made this tag: the deploy key may have been used elsewhere")


def proof(tag: str, repo: str, get: Read, commands: Any, core: Path | None, say: Say = unsaid, pause: Pause = nullcontext) -> str:
    """Conditions 3 to 8: the origin of TAG, without its waiting run; the tagged commit. Nothing of the tag is run or
    built here, except its signing policy once main's rules proved its bytes. Seconds, most of them GitHub reads; while
    main's base rule waits for a retry up to `base_wait` more, which SAY hears; that wait runs inside PAUSE, for a caller
    that may give the writers' lock back then (no thread of it writes).

    Raises:
        Refused: A condition does not hold or cannot be read (NotYet: ask again soon).
    """
    require(TAG.fullmatch(tag), "the tag is no build")
    require(core is not None, "main's scripts need the Core repository: set queue_core_repo in [heinzel]")
    try:
        channels = check_settings(get)
        with tempfile.TemporaryDirectory(prefix="sm-rc-signing-") as folder, Checkouts(commands, Path(str(core)), tag, Path(folder).resolve(), say, pause) as tree:
            head = check_tag(tree)
            check_cut(tree, repo, get)
            check_stamp(tree, head, channels)
            require(check_settings(get) == channels, "RELEASE_CHANNELS changed while the tag was proven")  # the base rule may have waited long
            return head
    except (Refused, Wait):  # Wait: PAUSE ended with another sm live
        raise
    except Exception as error:  # anything unreadable, of any shape, refuses
        raise Refused(f"unreadable evidence ({type(error).__name__}: {error})") from error


def tag_commit(tag: str, get: Read) -> str:
    """The commit the tag TAG names, by its exact ref ('' when it cannot be read). `commits/TAG` answers with a branch of
    the same name when there is one, and anyone who may push can make that."""
    ref = get(f"git/ref/tags/{tag}")
    named = (ref.get("object") or {}) if isinstance(ref, dict) and ref.get("ref") == f"refs/tags/{tag}" else {}
    if named.get("type") == "tag":  # an annotated tag: the commit is behind the tag object
        behind = get(f"git/tags/{named.get('sha')}")
        named = (behind.get("object") or {}) if isinstance(behind, dict) else {}
    commit = str(named.get("sha") or "")
    return commit if named.get("type") == "commit" and SHA.fullmatch(commit) else ""


def on_main(commit: str, get: Read) -> bool | None:
    """Whether main's tip contains COMMIT; None when it cannot be read. Main's tip by its exact ref, as `tag_commit`."""
    ref = get("git/ref/heads/main") if commit else None
    tip = str((ref.get("object") or {}).get("sha") or "") if isinstance(ref, dict) else ""
    compared = get(f"compare/{commit}...{tip}") if SHA.fullmatch(tip) else None
    status = compared.get("status") if isinstance(compared, dict) else None
    return status in ("ahead", "identical") if status else None


def proven_commit(tag: str, repo: str, get: Read, commands: Any, core: Path | None, say: Say = unsaid) -> str:
    """The commit of TAG that a step may check out and run (TestFlight): on main it is reviewed code (the older path), off
    main it needs `proof`. The step builds exactly this commit, whatever the tag names later.

    Raises:
        Refused: The tag is off main and not proven, or cannot be read.
    """
    commit = tag_commit(tag, get)
    reviewed = on_main(commit, get)
    require(reviewed is not None, f"{tag} cannot be read")
    if not reviewed:
        require(proof(tag, repo, get, commands, core, say) == commit, "the tag moved while it was proven")
    return commit


def mismatch(tag: str, run: dict[str, Any], pending: list[dict[str, Any]], repo: str, environment: str, get: Read, commands: Any,
             core: Path | None, say: Say = unsaid) -> Refused | None:
    """Why this waiting run is outside the authorization; None when every condition holds."""
    try:
        check_run(tag, run, pending, repo, environment, get)
        check_unpublished(tag, repo, commands)
        require(proof(tag, repo, get, commands, core, say) == run.get("head_sha"), "the run is not at the tagged commit")
    except Refused as refusal:
        return refusal
    return None
