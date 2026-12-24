"""Release candidates (RCs) of Core: their names, the plan of `sm release build`, and the RC view of `sm status --metrics`,
`sm status` and `sm why X.Y.ZrcN`.

An RC is `X.Y.ZrcN` (PEP 440): X.Y.Z is the next stable version, N counts up from the tags. Core cuts it on its
PR-tested base (the newest merged main commit with a tested tree; Core's cut job decides it) and publishes it as a
GitHub pre-release, never Latest. It counts as PUBLISHED, and the G1 clock stops, when all of these hold for its tag:
the release is public, its wheel is attested, the signed and notarized Mac app is on it, PyPI has the wheel and the
TestFlight build is available to the internal group. G1 needs a request on this Mac. Release creation alone cannot
establish how long the driver took.

Reads only (GitHub's REST API through `gh`, PyPI and the iOS receipt through the callers' functions), except
`dispatch`, the one write of `sm release build`. Nothing here sets a variable, a secret, a ruleset or an environment: the
readiness checks name the owner setting that is missing and leave it to the owner.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steuermaschine import statsreport, usagelog
from steuermaschine.models import Model

from .. import channels
from ..flow_lib import record
from ..measure_lib.model import BUILDS_PER_HOUR
from . import stage

RC = re.compile(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)rc([0-9]+)")
FINAL = re.compile(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)")
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?"
"""A stable version or an RC: for the readers that take either (`sm why`)."""

# The names the RC design chose for Core's side; the readiness checks read them on Core's main.
CUT_WORKFLOW = "candidate.yml"
CUT_FILES = (f".github/workflows/{CUT_WORKFLOW}", "scripts/release_cut.py")
CHANNELS = "RELEASE_CHANNELS"
DEPLOY_KEY, DEPLOY_ENVIRONMENT = "RELEASE_DEPLOY_KEY", "release"
# Only the Mac app is signed in Core's CI at the tag. A candidate's iOS build is the driver's `sm release ios` (its
# follower, release_ci.follow_rc), so neither the app-store-connect environment nor HEINZEL_IOS_TESTFLIGHT is a
# readiness check: that variable turns on Core's own final upload (release-tail.yml), a second uploader beside sm's.
SIGNING_ENVIRONMENTS = ("macos-developer-id",)
RELEASE_BRANCHES, RC_TAGS, TAGS = "refs/heads/release/v*rc*", "refs/tags/v*rc*", "refs/tags/v*"
RULESETS = (  # (the settings' names, the pattern, the rules it must have)
    ("B1, B2", RELEASE_BRANCHES, ("creation", "update", "deletion", "non_fast_forward")),
    ("B3', B4b", RC_TAGS, ("creation", "deletion")),
    ("B4a", TAGS, ("update",)),
)
"""The rulesets of research release-branch-settings, section 2. Exact patterns, never a wider one: `v*` on the signing
environment would let any hand-pushed tag reach it. Core's `release_cut.py ready` also reads their bypass actors."""
ALL_RULES, BUILD_TAGS = {"creation", "update", "deletion", "non_fast_forward"}, "refs/tags/v*.dev*"
PLAIN_BRANCHES = "refs/heads/release/v*"
PLAIN_RULESETS = (
    ("B1, B2", PLAIN_BRANCHES, ("creation", "update", "deletion", "non_fast_forward")),
    ("B3', B4a, B4b", TAGS, ("creation", "update", "deletion")),
)
"""The same rules when candidates carry plain numbers: on every `v*` tag and every `release/v*` branch."""
PACKAGE = "heinzel"
G1_TARGET, G1_STRETCH = 30.0, 20.0
REQUEST_KIND, REQUEST_KEY = "release.rc", "requests"
FOLLOW_KIND, FOLLOW_KEY = "release.follow", "core"  # the store record of what this Mac's follower proved live (`release_ci.follow`)
REQUESTS_KEPT = 20
REQUEST_WINDOW = 3 * 3600  # a request counts for an RC created at most this long after it

OK, MISSING, UNKNOWN = "ok", "missing", "unknown"


# ----------------------------------------------------------------------------- names
def key(version: str) -> tuple[int, int, int, float]:
    """Sort key of a stable version or an RC: an RC sorts below its final version."""
    if found := RC.fullmatch(version):
        return int(found[1]), int(found[2]), int(found[3]), float(found[4])
    if found := FINAL.fullmatch(version):
        return int(found[1]), int(found[2]), int(found[3]), float("inf")
    raise ValueError(f"not a version: {version}")


def is_rc(text: str) -> bool:
    return RC.fullmatch(text) is not None


def is_candidate(tag: str, plain: Collection[str]) -> bool:
    """A candidate by its number, or one of PLAIN: the tags X.Y.Z that were cut as candidates."""
    return is_rc(tag) or tag in plain


def next_rc(tags: list[str]) -> str:
    """The next RC from the tags: N+1 of the highest RC above the latest final version, else rc1 of the next patch."""
    finals = [key(t)[:3] for t in tags if FINAL.fullmatch(t)]
    latest = max(finals, default=(0, 0, 0))
    rcs = sorted((key(t) for t in tags if RC.fullmatch(t) and key(t)[:3] > latest), reverse=True)
    if rcs:
        x, y, z, n = rcs[0]
        return f"{x}.{y}.{z}rc{int(n) + 1}"
    return f"{latest[0]}.{latest[1]}.{latest[2] + 1}rc1"


def next_plain(tags: list[str], branches: Collection[str] = ()) -> str:
    """The next candidate with a plain number, as Core's `release_version.next_number` counts: the patch above every number a
    tag or a release branch used up, for a failed candidate burns its number. "" while the newest rc series has no final:
    Core refuses a cut until that one is released."""
    finals = [key(t)[:3] for t in tags if FINAL.fullmatch(t)]
    if max((key(t)[:3] for t in tags if RC.fullmatch(t)), default=(0, 0, 0)) > max(finals, default=(0, 0, 0)):
        return ""
    x, y, z = max(finals + [key(b)[:3] for b in branches if FINAL.fullmatch(b)], default=(0, 0, 0))
    return f"{x}.{y}.{z + 1}"


# ----------------------------------------------------------------------------- readiness (reads only)
class Check(Model):
    name: str
    state: str  # ok | missing | unknown
    detail: str = ""
    needs: str = ""  # what makes it ok: the Core pull request or the owner setting, in words

    def line(self) -> str:
        mark = {OK: "ok     ", MISSING: "MISSING", UNKNOWN: "UNKNOWN"}.get(self.state, self.state)
        return f"{mark}  {self.name}: {self.detail}" + (f" -> {self.needs}" if self.needs and self.state != OK else "")


def _api(gh: Any, path: str) -> tuple[Any, str, bool]:
    """(data, why, absent): absent when GitHub answered 404."""
    data, why = gh.try_json(["api", path])
    return data, why, "404" in why or "Not Found" in why


def _variable(gh: Any, repo: str, name: str) -> tuple[str | None, str]:
    """(value, why): value None with why "" when the variable is not set."""
    data, why, absent = _api(gh, f"repos/{repo}/actions/variables/{name}")
    if absent:
        return None, ""
    if not isinstance(data, dict):
        return None, why or "no answer"
    return str(data.get("value") or ""), ""


def _rulesets(gh: Any, repo: str) -> tuple[set[tuple[str, str]], str]:
    """(ref pattern, rule) of the active rulesets without an exclude, or (nothing, why). The rules `ALL_RULES` only."""
    listed, why = gh.try_json(["api", f"repos/{repo}/rulesets"])
    if not isinstance(listed, list):
        return set(), why or "no answer"
    found: set[tuple[str, str]] = set()
    for row in listed:
        if not isinstance(row, dict) or row.get("enforcement") != "active":
            continue
        one, why = gh.try_json(["api", f"repos/{repo}/rulesets/{row.get('id')}"])
        if not isinstance(one, dict):
            return set(), why or "no answer"
        refs = (one.get("conditions") or {}).get("ref_name") or {}
        # old Dev builds are deleted by Core, and nobody but the key makes one: only the deletion rule may leave them out
        kinds = {str(r.get("type")) for r in one.get("rules") or []} & ({"deletion"} if refs.get("exclude") == [BUILD_TAGS] else set() if refs.get("exclude") else ALL_RULES)
        found |= {(str(p), kind) for p in refs.get("include") or [] for kind in kinds}
    return found, ""


NOT_FROM_MAIN = ("Core's variable RELEASE_CHANNELS names beta: a new version is cut as a candidate with a plain number, and Core's promotion makes the same "
                 "files the release")


def plain_numbers(gh: Any, repo: str) -> tuple[bool, str]:
    """(whether Core cuts candidates as plain X.Y.Z now, why that cannot be read)."""
    value, why = _variable(gh, repo, CHANNELS)
    return channels.plain_numbers(value), why


def given(patterns: set[tuple[str, str]], pattern: str, rule: str) -> bool:
    """An active ruleset gives the refs of PATTERN this RULE: its own, or the one of every `v*` tag or release branch."""
    return any((have, rule) in patterns for have in (pattern, pattern.replace("v*rc*", "v*")))


def readiness(gh: Any, repo: str) -> tuple[list[Check], str]:
    """Is Core ready to cut an RC on request? The Core side first, then the owner's settings. Also returns the cut
    workflow's text ("" when it is not on main), for its dispatch inputs."""
    checks: list[Check] = []
    workflow = ""
    for path in CUT_FILES:
        data, why, absent = _api(gh, f"repos/{repo}/contents/{path}?ref=main")
        if absent:
            checks.append(Check(name=f"Core: {path} on main", state=MISSING, detail="not built yet",
                                needs="Core PRs C1 (build names in the release scripts) and C2 (the cut job)"))
        elif not isinstance(data, dict):
            checks.append(Check(name=f"Core: {path} on main", state=UNKNOWN, detail=why or "no answer"))
        else:
            checks.append(Check(name=f"Core: {path} on main", state=OK, detail="present"))
            if path.endswith(CUT_WORKFLOW):
                try:
                    workflow = base64.b64decode(str(data.get("content") or "")).decode("utf-8", "replace")
                except ValueError:
                    workflow = ""
    value, why = _variable(gh, repo, CHANNELS)
    plain = channels.plain_numbers(value)
    channel_needs = f"owner setting, last: repository variable {CHANNELS} names {channels.CANDIDATES}, or {channels.PLAIN_NUMBERS} for plain numbers (only after the cut job is on main)"
    if why:
        checks.append(Check(name=f"variable {CHANNELS}", state=UNKNOWN, detail=why, needs=channel_needs))
    elif value is None or not channels.cuts_candidates(value):
        checks.append(Check(name=f"variable {CHANNELS}", state=MISSING, detail="unset" if value is None else f"is {value!r}", needs=channel_needs))
    else:
        checks.append(Check(name=f"variable {CHANNELS}", state=OK, detail=value))
    data, why, absent = _api(gh, f"repos/{repo}/environments/{DEPLOY_ENVIRONMENT}/secrets")
    key_needs = f"owner setting O1: one write deploy key, its private half as secret {DEPLOY_KEY} in environment {DEPLOY_ENVIRONMENT} only"
    names = {str(s.get("name")) for s in (data or {}).get("secrets") or [] if isinstance(s, dict)} if isinstance(data, dict) else set()
    if isinstance(data, dict):
        checks.append(Check(name=f"secret {DEPLOY_KEY}", state=OK if DEPLOY_KEY in names else MISSING,
                            detail=f"in environment {DEPLOY_ENVIRONMENT}" if DEPLOY_KEY in names else f"not in environment {DEPLOY_ENVIRONMENT}", needs=key_needs))
    else:
        checks.append(Check(name=f"secret {DEPLOY_KEY}", state=MISSING if absent else UNKNOWN,
                            detail=f"no environment {DEPLOY_ENVIRONMENT}" if absent else f"not readable with this token ({why})", needs=key_needs))
    patterns, unread = _rulesets(gh, repo)
    for label, pattern, rules in PLAIN_RULESETS if plain else RULESETS:
        needs = f"owner settings {label}: the reviewed ruleset text for {pattern}"
        absent_rules = [r for r in rules if not given(patterns, pattern, r)]
        if unread:
            checks.append(Check(name=f"ruleset {pattern}", state=UNKNOWN, detail=unread, needs=needs))
        else:
            checks.append(Check(name=f"ruleset {pattern}", state=MISSING if absent_rules else OK,
                                detail=f"no active ruleset gives it: {', '.join(absent_rules)}" if absent_rules else "active", needs=needs))
    for env in SIGNING_ENVIRONMENTS:
        data, why, absent = _api(gh, f"repos/{repo}/environments/{env}/deployment-branch-policies")
        wanted = (TAGS if plain else RC_TAGS).removeprefix("refs/tags/")
        needs = f"owner setting B5': tag {wanted} on environment {env}"
        rows = (data or {}).get("branch_policies") if isinstance(data, dict) else None
        if isinstance(rows, list):
            admitted = sorted(str(r.get("name")) for r in rows if isinstance(r, dict) and r.get("type") == "tag")
            # a pattern may be wider than needed only when nobody but the key can make such a tag: else a hand-pushed one is signed
            open_to_all = [name for name in admitted if not unread and not given(patterns, f"refs/tags/{name}", "creation")]
            tagged = bool({wanted, "v*"} & set(admitted)) and not open_to_all
            said = f"admits {', '.join(admitted) or 'no tag'}" + (f"; anybody may make {', '.join(open_to_all)}" if open_to_all else "")
            checks.append(Check(name=f"environment {env} admits tag {wanted}", state=OK if tagged else MISSING, detail="yes" if tagged else said, needs=needs))
        else:
            checks.append(Check(name=f"environment {env} admits tag {wanted}", state=UNKNOWN, detail=why or "no answer", needs=needs))
    return checks, workflow


def blocking(checks: list[Check]) -> list[Check]:
    """Everything that is not ok blocks a dispatch: a setting that cannot be read is not in place (fail closed)."""
    return [c for c in checks if c.state != OK]


def summary(checks: list[Check]) -> str:
    """One sentence: what is missing first, Core before the owner, then what could not be read."""
    missing = [c for c in checks if c.state == MISSING]
    unread = [c for c in checks if c.state not in (OK, MISSING)]
    if not missing and not unread:
        return "nothing missing that sm can read"
    core = [c for c in missing if c.name.startswith("Core: ")]
    owner = [c for c in missing if not c.name.startswith("Core: ")]
    parts = []
    if core:
        parts.append("Core's cut job is not built (PRs C1, C2: " + ", ".join(c.name.removeprefix("Core: ").removesuffix(" on main") for c in core) + ")")
    if owner:
        parts.append("owner settings missing: " + ", ".join(c.name for c in owner))
    if unread:
        parts.append("cannot read the setting " + ", ".join(f"{c.name} ({c.detail})" for c in unread))
    return "; ".join(parts)


# ----------------------------------------------------------------------------- the requests of `sm release build`
CUTTING, TAGGED, PUBLISHED, FAILED, NOTHING = "cutting", "tagged", "published", "failed", "nothing"
"""The state of a request that `sm release rc-follow` carries; a request without one is older and only a time."""


def open_requests(data: Any) -> list[dict[str, Any]]:
    """The requests that are not published or failed yet, newest first."""
    rows = data.get("requests") if isinstance(data, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and r.get("state") in (CUTTING, TAGGED)]


def asked_again(data: Any) -> dict[str, Any]:
    """The newest request, when GitHub and not our code ended its cut and the timer asks for it once more ({} when not)."""
    rows = data.get("requests") if isinstance(data, dict) else None
    newest = next((r for r in rows or [] if isinstance(r, dict) and r.get("state")), {})
    return newest if newest.get("state") == FAILED and newest.get("again") else {}


def ended_by_github(data: Any, run: int) -> bool:
    """Whether a request's follower found that GitHub and not our code ended the cut RUN."""
    rows = data.get("requests") if isinstance(data, dict) else None
    return any(isinstance(r, dict) and r.get("github") == run for r in rows or [])


def brought_out(data: Any) -> set[str]:
    """The tags of the requests that were published, also when a person withdrew them later (GitHub shows such a release as a
    draft, like one that never came out), and of those still on their way."""
    rows = data.get("requests") if isinstance(data, dict) else None
    return {f"v{r.get('version')}" for r in rows or [] if isinstance(r, dict) and r.get("state") in (CUTTING, TAGGED, PUBLISHED)}


def out_now(gh: Any, repo: str, data: Any) -> tuple[set[str], str]:
    """(every version tag that is public on GitHub or that the requests DATA brought out or still bring out, why it cannot be read)."""
    rows, why = gh.try_json(["release", "list", "-R", repo, "-L", "60", "--json", "tagName,isDraft"])
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return set(), why or "no list"
    return {str(r.get("tagName")) for r in rows if r.get("isDraft") is False} | brought_out(data), ""


# ----------------------------------------------------------------------------- the plan of `sm release build`
class RcPlan(Model):
    commit: str = ""
    requested: str = ""  # the COMMIT argument as given; "" = main's head
    on_main: bool = False
    version: str = ""  # the next RC by the tags
    plain: bool = False  # Core cuts X.Y.Z: the same files become the release
    base_rule: str = ("Core's cut job takes the newest merged main commit at or before this commit whose tree passed CI "
                      "(the PR's tested-tree receipt chain, else main's push run); it refuses while main is red there")
    publishes: list[str] = ["GitHub pre-release (never Latest)", "wheel, attested", "Mac app, Developer ID signed and notarized",
                            "PyPI pre-release (wheel)", "TestFlight, internal testers"]
    checks: list[Check] = []
    ready: bool = False
    dispatched: bool = False
    run_url: str = ""
    exit: int = 0
    lines: list[str] = []

    def render(self) -> list[str]:
        out = ["BUILD PLAN",
               f"  commit     {self.commit or '?'}" + (" (main's head)" if not self.requested else f" (requested {self.requested})")
               + ("" if self.on_main else "  NOT ON MAIN"),
               f"  version    {self.version or '?'} (by the tags; Core's cut job numbers the build)"
               + ("; a candidate with a plain number: its promotion makes these files the release" if self.plain else ""),
               f"  base       {self.base_rule}",
               f"  publishes  {'; '.join(self.publishes)}",
               "READINESS (read only; no setting is changed here)",
               *[f"  {c.line()}" for c in self.checks]]
        return out + self.lines

    @property
    def exit_code(self) -> int:
        return self.exit


def resolve(gh: Any, repo: str, ref: str) -> tuple[str, bool, str]:
    """(sha, on main, why): the commit REF names and whether main contains it."""
    data, why = gh.try_json(["api", f"repos/{repo}/commits/{ref}"])
    if not isinstance(data, dict) or not data.get("sha"):
        return "", False, why or f"no commit {ref}"
    sha = str(data["sha"])
    compared, why = gh.try_json(["api", f"repos/{repo}/compare/{sha}...main"])
    if not isinstance(compared, dict):
        return sha, False, why or "compare gave no answer"
    return sha, compared.get("status") in ("ahead", "identical"), ""


def tags(gh: Any, repo: str) -> tuple[list[str], str]:
    """Every tag `v*` of the repository (all pages)."""
    return _refs(gh, repo, "tags/")


def branches(gh: Any, repo: str) -> tuple[list[str], str]:
    """The TAG of every release branch `release/TAG`: a cut that stopped after its branch used up that number too."""
    return _refs(gh, repo, "heads/release/")


def _refs(gh: Any, repo: str, under: str) -> tuple[list[str], str]:
    done = gh.run(["api", "--paginate", f"repos/{repo}/git/matching-refs/{under}v", "--jq", ".[].ref"])
    if done.rc:
        return [], gh.why(done)
    return [line.strip().removeprefix(f"refs/{under}") for line in done.out.splitlines() if line.strip()], ""


def next_version(gh: Any, repo: str, found: list[str], plain: bool) -> tuple[str, str]:
    """(the next candidate by the tags FOUND and, for a plain number, the release branches; why there is none)."""
    if not plain:
        return next_rc(found), ""
    names, why = branches(gh, repo)
    if why:
        return "", f"the release branches could not be read ({why})"
    version = next_plain(found, names)
    return version, "" if version else "the newest candidate rcN has no final release yet: that one is released before a plain number is cut"


def _children(lines: list[str], start: int, end: int) -> list[tuple[int, str]]:
    """(index, key) of the direct children of the block lines[start:end]: the lines at its smallest indent."""
    depth = min((_indent(lines[i]) for i in range(start, end)), default=0)
    return [(i, lines[i].strip().split(":", 1)[0].strip("'\" ")) for i in range(start, end) if _indent(lines[i]) == depth]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _block(lines: list[str], at: int) -> int:
    """The end (exclusive) of the block under lines[at]: the next line indented no deeper than it."""
    end = at + 1
    while end < len(lines) and _indent(lines[end]) > _indent(lines[at]):
        end += 1
    return end


def takes_commit(workflow: str) -> bool:
    """The cut workflow declares a dispatch input `commit` (`on.workflow_dispatch.inputs.commit`). One pass over the
    lines by indentation, linear in the size of the text; comments and blank lines are skipped."""
    lines = [line.rstrip() for line in workflow.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    start, end = 0, len(lines)
    for name in ("on", "workflow_dispatch", "inputs", "commit"):
        found = next((i for i, key in _children(lines, start, end) if key == name), None)
        if found is None:
            return False
        if name == "commit":
            return True
        start, end = found + 1, _block(lines, found)
        if start >= end:
            return False
    return False  # pragma: no cover - the loop returns at `commit`


# ----------------------------------------------------------------------------- the RC view
class Stage(Model):
    name: str
    done: bool | None = None  # None: could not be read
    at: str = ""  # UTC, when it happened
    detail: str = ""

    def line(self) -> str:
        mark = {True: "done   ", False: "not yet", None: "unknown"}[self.done]
        return f"{mark}  {self.name}" + (f"  {self.at[:16]}" if self.at else "") + (f"  ({self.detail})" if self.detail else "")


class Rc(Model):
    tag: str
    version: str
    url: str = ""
    created_at: str = ""
    published_at: str = ""
    promoted_at: str = ""  # a candidate with a plain number that became the release
    start: str = ""
    start_kind: str = ""  # request | created
    end: str = ""
    minutes: float | None = None  # G1: start to the last stage; None while a stage is missing
    published: bool = False  # every stage done
    accepted: bool | None = None  # None when the marker cannot be read
    rejected: bool = False  # distinguish a negative verdict from no marker yet
    upload_accepted: str = ""  # when TestFlight accepted the upload ("" unknown); the stage after it, the build in the internal group, ends G1
    met: bool | None = None
    stretch_met: bool | None = None
    stages: list[Stage] = []


class Mac(Model):
    host: str
    version: str = ""
    live: bool | None = None
    channel: str = "unknown"
    source: str = ""
    follower_version: str = ""
    follower_live: bool | None = None

    def line(self) -> str:
        host = "This Mac" if self.host == "this Mac" else f"Mac {self.host}"
        if self.follower_version:
            verdict = {True: "recorded live", False: "not verified live", None: "no live verdict"}[self.follower_live]
            return f"{host}: stable follower record {self.follower_version} ({verdict}); current version and channel unknown"
        return f"{host}: {self.version or '?'}{' live' if self.live else ''}, channel {self.channel} ({self.source})"


class RcView(Model):
    newest: Rc | None = None
    tried: str = ""  # the RC tag that was to be shown but could not be read ("" when none was)
    absent: bool = False  # `tried` does not exist (404)
    why: str = ""  # why `tried` could not be read
    published_1h: int | None = None  # only available from a release list
    published_7d: int | None = None  # distinct published GitHub RC tags; None without complete history
    history_error: str = ""
    named: bool = False  # an explicitly requested tag need not be the newest
    checks: list[Check] = []  # only when no RC is published yet, or for `sm release build`
    macs: list[Mac] = []
    about: str = ""  # `sm why X.Y.Z` of a candidate with a plain number: what the number is now
    target: float = G1_TARGET
    stretch: float = G1_STRETCH
    unknown: list[str] = []

    def headline(self) -> str:
        label = "" if self.named else ("observed " if self.history_error else "newest ")
        if self.newest is None and self.tried:
            return f"{self.tried}: no such release" if self.absent else f"{label}{self.tried} could not be read: {self.why}"
        if self.newest is None and self.history_error:
            return "Build history incomplete"
        if self.newest is None:
            return f"No builds published yet: {summary(self.checks) if self.checks else 'readiness not read'}"
        rc = self.newest
        took = "-" if rc.minutes is None else f"{rc.minutes:.1f} min"
        state = "published" if rc.published else "not published yet: " + ", ".join(s.name for s in rc.stages if not s.done)
        mark = "" if rc.met is None else ("  G1 MET" if rc.met else "  G1 NOT MET")
        accepted = {True: "accepted", False: "not yet judged", None: "acceptance unread"}[rc.accepted]
        if rc.promoted_at:
            accepted = f"promoted to Stable {rc.promoted_at[:16]}"
        if rc.rejected:
            accepted = "NOT ACCEPTED"
        return f"{label}{rc.tag}: {state}; G1 {took} (from the {rc.start_kind or 'start'}){mark}; {accepted}"

    def render(self) -> list[str]:
        out = [self.about, f"PROOFS  {self.headline()}"] if self.about else [f"BUILDS  {self.headline()}"]
        if self.newest is not None:
            out += [f"     {s.line()}" for s in self.newest.stages]
            if self.newest.upload_accepted:
                up = minutes_between(self.newest.start, self.newest.upload_accepted)
                out.append(f"     TestFlight accepted the upload  {self.newest.upload_accepted[:16]}" + ("" if up is None else f"  ({up:.1f} min after the start)"))
            out.append(f"     G1 clock: {self.newest.start[:16] or '-'} -> {self.newest.end[:16] or '-'}  target <= {self.target:g}, stretch <= {self.stretch:g}")
        if self.newest is not None or self.published_7d is not None or self.history_error:
            count = str(self.published_7d) if self.published_7d is not None else f"unknown ({self.history_error or 'release history not read'})"
            out.append(f"     GitHub builds published in the last 7 days: {count}")
        if self.published_1h is not None:
            out.append(f"     GitHub builds published in the last hour: {self.published_1h} (target {BUILDS_PER_HOUR:g})")
        out += [f"     {c.line()}" for c in self.checks]
        out += [f"     {m.line()}" for m in self.macs]
        return out + [f"UNKNOWN  {u}" for u in self.unknown]


def this_mac(store: Any, host: str) -> list[Mac]:
    """This Mac's Core version as its follower recorded it (read only); hz does not report its update channel to sm yet."""
    state = store.load(FOLLOW_KIND, FOLLOW_KEY) or {}
    if not state.get("version"):
        return []
    return [Mac(host=host or "this Mac", follower_version=str(state["version"]), follower_live=state.get("live") if isinstance(state.get("live"), bool) else None,
                source="stable release follower record stored on this Mac; current installation and update channel not read")]


def _asset(assets: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return next((a for a in assets if a.get("name") == name), None)


def stages(gh: Any, repo: str, release: dict[str, Any], version: str, pypi: Callable[[str, str], str], testflight: Callable[[str], str],
           ios_build: Callable[[str], str] | None = None) -> list[Stage]:
    """The conditions of PUBLISHED for one candidate's release (the REST release object). IOS_BUILD: what TestFlight calls
    the candidate's build (`0.9.99rc1 = TestFlight 0.9.99 (61)`), shown with the stage."""
    assets = [a for a in release.get("assets") or [] if isinstance(a, dict)]
    public = bool(release.get("published_at")) and not release.get("draft")
    pre = bool(release.get("prerelease"))
    promoted = stage.promoted_at(assets) if stage.plain(version) and not pre else ""  # the same files, on Stable now
    out = [Stage(name="GitHub pre-release public", done=public and (pre or bool(promoted)), at=str(release.get("published_at") or "") if public else "",
                 detail="" if pre or not public else f"promoted to Stable {promoted[:16]}" if promoted else "published, but not marked a pre-release")]
    wheel = _asset(assets, f"{PACKAGE}-{version}-py3-none-any.whl")
    digest = str((wheel or {}).get("digest") or "")
    if wheel is None or not digest.startswith("sha256:"):
        out.append(Stage(name="wheel attested", done=False, detail="no wheel with a digest on the release"))
    else:
        found, why, absent = _api(gh, f"repos/{repo}/attestations/{digest}")
        attested = bool(found.get("attestations")) if isinstance(found, dict) else False if absent else None
        out.append(Stage(name="wheel attested", done=attested, at=str(wheel.get("updated_at") or "") if attested else "",
                         detail="" if attested else "no attestation" if attested is False else why))
    app = _asset(assets, f"{PACKAGE}-desktop-swift-{version}-darwin-arm64.tar.gz")
    out.append(Stage(name="Mac app signed and notarized", done=app is not None, at=str((app or {}).get("updated_at") or ""),
                     detail="Publish uploads only the signed, notarized build" if app else "no desktop app on the release"))
    if is_rc(version):  # a candidate with a plain number reaches PyPI only with its promotion: PyPI would take it for a release
        at = pypi(PACKAGE, version)
        out.append(Stage(name="PyPI", done=bool(at), at=at, detail="" if at else "not on PyPI"))
    at = testflight(version)
    name = ios_build(version) if ios_build else ""
    out.append(Stage(name="TestFlight build in internal group", done=bool(at), at=at,
                     detail=name if at else f"{name}, not yet in the internal group" if name else "no iOS receipt says TestFlight has it"))
    return out


def request_history(w: Any, store: Any, tags: list[str], unknown: list[str]) -> list[dict[str, Any]]:
    """An unreadable request log affects G1 only. Preserve the release list and unrelated metrics."""
    try:
        data = store.load(REQUEST_KIND, REQUEST_KEY) or {}
        requests = [r for r in data.get("requests") or [] if r.get("version")]
        pending = data.get("pending")
        if pending and pending.get("version") in {tag.removeprefix("v") for tag in tags}:
            # The RC view only computes G1 after reading the published tag.
            requests.append(pending)
        return requests + driver_requests(w, tags)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        unknown.append(f"builds: request history unreadable ({type(error).__name__})")
        return []


def first_driver_event(journals: Any, version: str) -> dict[str, Any]:
    """Only the opening event establishes the clock. A later resume cannot turn an old estimate into a measured request."""
    events = journals.events("version", version)
    return next((e for e in events if e.get("event") in ("requested", "receipt") and e.get("data") == {"version": version}), {})


def driver_requests(w: Any, tags: list[str]) -> list[dict[str, Any]]:
    """One start per version, before guard reads and CI. A resume must never move that start.

    Old drivers only journaled the initial empty version receipt. Recover the invocation enclosing that
    receipt when unambiguous. After log rotation the receipt is the earliest remaining driver evidence.
    """
    journals = getattr(w, "journals", None)
    if journals is None:
        return []
    calls = None
    rows = []
    for tag in tags:
        if not is_rc(tag):
            continue
        version = tag.removeprefix("v")
        first = first_driver_event(journals, version)
        if not first or not isinstance(first.get("at"), (float, int)):
            continue
        start = first["at"]
        estimated = first["event"] == "receipt"
        if estimated:
            if calls is None:
                calls = statsreport.read_lines(Path(w.state_dir) / usagelog.FILE)
            matches = [at for row in calls if row.get("command") == "release drive"
                       and (at := epoch(row.get("started_at"))) is not None
                       and isinstance(row.get("duration_ms"), (float, int)) and at <= start <= at + row["duration_ms"] / 1000 + 1]
            if len(matches) == 1:
                start = matches[0]
                estimated = False
        rows.append({"version": version, "estimated": estimated, "at": datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
    return rows


def publication_requests(requests: list[dict[str, Any]], tag: str, published: str, sample: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """A republished tag starts a new interval. Keep the lower bound even when the journal is unavailable."""
    version = tag.removeprefix("v")
    previous = str(sample.get("published") or "")
    after = str(sample.get("request_after") or "")
    if previous != published and (old := epoch(previous)) is not None and (not after or old > (epoch(after) or 0)):
        after = previous
    rows = [r for r in requests if not r.get("version") or r["version"] == version]
    # Only request_start is a verified driver time. Older start fields included guesses from release or PR creation.
    if published and previous == published and sample.get("request_start"):
        rows.append({"version": version, "at": sample["request_start"]})
    if (cutoff := epoch(after)) is not None:
        rows = [r for r in rows if (at := epoch(r.get("at"))) is not None and at > cutoff]
    return rows, after


def requested_at(requests: list[dict[str, Any]], created: float | None, tag: str = "") -> str:
    """Version-bound driver requests take precedence. Only legacy unversioned cut requests use the time window."""
    if created is None:
        return ""
    bound = [(at, str(r["at"])) for r in requests if r.get("version") == tag.removeprefix("v")
             and (at := epoch(r.get("at"))) is not None and at <= created]
    if bound:
        return min(bound)[1]
    times = [(at, str(r["at"])) for r in requests if not r.get("version") and (at := epoch(r.get("at"))) is not None
             and created - REQUEST_WINDOW <= at <= created]
    return max(times)[1] if times else ""


def epoch(text: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp() if text else None
    except ValueError:
        return None


def _verdict(gh: Any, repo: str, tag: str, timeout: float | None = None) -> bool | None:
    """A rejected release carries the same asset name as an accepted one."""
    done = gh.run(["release", "download", tag, "-R", repo, "-p", "acceptance.json", "-O", "-"], timeout=timeout, retry=False)
    if done.rc:
        return None
    try:
        marker = json.loads(done.out)
    except ValueError:
        return None
    if not isinstance(marker, dict) or marker.get("project") != "heinzel" or marker.get("version") != tag.removeprefix("v"):
        return None
    value = marker.get("accepted")
    if not isinstance(value, bool):
        return None
    if isinstance(at := marker.get("at"), str):
        record.note_verdict(tag, value, at)
    return value


def minutes_between(start: str, end: str) -> float | None:
    a, b = epoch(start), epoch(end)
    return None if a is None or b is None or b < a else round((b - a) / 60, 1)


def one(gh: Any, repo: str, tag: str, pypi: Callable[[str, str], str], testflight: Callable[[str], str], requests: list[dict[str, Any]],
        ios_build: Callable[[str], str] | None = None, upload: Callable[[str], str] | None = None,
        sample: dict[str, Any] | None = None) -> tuple[Rc | None, str]:
    """The RC of TAG with its stages and G1, or (None, why); why says `not found` when GitHub answered 404."""
    release, why, absent = _api(gh, f"repos/{repo}/releases/tags/{tag}")
    if not isinstance(release, dict):
        return None, "not found" if absent else (why or "no answer")
    version = tag.removeprefix("v")
    found = stages(gh, repo, release, version, pypi, testflight, ios_build)
    created = str(release.get("created_at") or "")
    # The release list may lag the live tag, and sm why reads the saved samples directly.
    published = str(release.get("published_at") or "")
    current, _ = publication_requests(requests, tag, published, sample or {})
    asked = requested_at(current, epoch(published or created), tag)
    start = asked or created
    done = all(s.done for s in found)
    end = max((s.at for s in found if s.at), key=lambda t: epoch(t) or 0.0, default="")
    a, b = epoch(start), epoch(end)
    minutes = (b - a) / 60 if asked and done and a is not None and b is not None and b >= a else None
    marked = any(isinstance(x, dict) and x.get("name") == "acceptance.json" for x in release.get("assets") or [])
    accepted = _verdict(gh, repo, tag) if marked else False
    return Rc(tag=tag, version=version, url=str(release.get("html_url") or ""), created_at=created, published_at=published,
              promoted_at=stage.promoted_at(release.get("assets") or []) if stage.plain(version) and release.get("prerelease") is False else "",
              upload_accepted=upload(version) if upload else "",
              start=start, start_kind="request" if asked else "release's creation (no request recorded here)", end=end, minutes=minutes, published=done,
              accepted=accepted, rejected=marked and accepted is False, met=None if minutes is None else minutes <= G1_TARGET, stretch_met=None if minutes is None else minutes <= G1_STRETCH,
              stages=found), ""


def publication_counts(tags: list[tuple[str, str]], now: float, plain: Collection[str] = ()) -> tuple[int, int]:
    """Distinct public GitHub candidates in the trailing hour and week, using publication time. PLAIN: see `is_candidate`."""
    stamped = [(tag, at) for tag, published in tags if is_candidate(tag, plain) and (at := epoch(published)) is not None and at <= now]
    return len({tag for tag, at in stamped if at > now - 3600}), len({tag for tag, at in stamped if at > now - 7 * 86400})


def view(gh: Any, repo: str, release_tags: list[tuple[str, str]], now: float, pypi: Callable[[str, str], str], testflight: Callable[[str], str],
         requests: list[dict[str, Any]], macs: list[Mac], ios_build: Callable[[str], str] | None = None,
         upload: Callable[[str], str] | None = None, history_error: str = "", plain: Collection[str] = ()) -> RcView:
    """The RC view over RELEASE_TAGS ((tag, published_at) of Core's published releases, any order). PLAIN: see `is_candidate`."""
    rcs = sorted(((t, p) for t, p in release_tags if is_candidate(t, plain)), key=lambda tp: epoch(tp[1]) or 0.0, reverse=True)
    hour, week = (None, None) if history_error else publication_counts(rcs, now, plain)
    if not rcs:
        checks, _ = readiness(gh, repo) if not history_error else ([], "")
        return RcView(checks=checks, macs=macs, published_1h=hour, published_7d=week, history_error=history_error)
    newest, why = one(gh, repo, rcs[0][0], pypi, testflight, requests, ios_build, upload, sample={"published": rcs[0][1]})
    if newest is None:  # it is in the release list, so it is published: never "none published yet"
        return RcView(tried=rcs[0][0], why=why, published_7d=week, published_1h=hour, history_error=history_error, macs=macs,
                      unknown=[f"builds: cannot read releases ({rcs[0][0]}: {why})"])
    return RcView(newest=newest, published_7d=week, published_1h=hour, history_error=history_error, macs=macs)
