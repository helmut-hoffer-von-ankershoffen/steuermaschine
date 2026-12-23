"""Main's state from main's current tip (owner 2026-12-13, bead ilql7).

Core's queue sat stuck 1h20: a failure pinned three weeks earlier on an older commit kept main "red", and main's newest
completed CI run (a docs-only push run that skipped every product cell) was "not a full pass", so the descendant waiver
did not apply either, although main's tip had full green evidence one docs-only commit below.

The rule here: main is green only when EVERY required cell of Core's release policy (Linux and macOS, and the
aggregate) has a completed, successful run on main's CURRENT tip, or on the commit below a chain of docs-only commits
that ends at the tip. The newest completed run on the judged commit that ran the cells decides:

    every required cell and the aggregate green     -> green, if the macOS side is proved too (below)
    a required cell or the aggregate failed, or the
    run failed without being a pass                  -> red (the failing run is the pin)
    the run ran no cell (a delegated or docs-only
    run, every cell skipped)                         -> the next older run on the commit; a docs-only commit whose
                                                        own run is green this way hands over to its one parent (DOCS_HOPS)
    the newest run was cancelled                     -> red when a required cell timed out, else no evidence: an older
                                                        run on the commit is not read
    nothing on the tip ran the cells                 -> green when the tip is a release merge whose tested head has the
                                                        same tree and a green candidate (candidate_main), no run on the
                                                        tip ended without success and a pinned failure is older than
                                                        what tested the tree (weigh_pin; its record stays); else NONE:
                                                        the caller reads it as red (fail closed)
    the tip, a run's jobs or the policy unreadable   -> UNKNOWN

A split push run proves the Linux side only. The macOS side is proved by the newest completed (not cancelled) run of the
macOS lane on a commit from the judged one up to the tip (its latest attempt): failed is red, green with every macOS
cell (named by the policy, or a macOS job the lane run ran: at least one) is the proof, none completed yet (pending,
cancelled, absent) is NONE. A failed lane run there is red for any run kind. Core ends the lane of a tested pure release
bump at once, green and without a macOS job: then the macOS side is the lane of the bump's parent, which must have run
every macOS cell green itself; bump on bump goes on to the next parent (BUMP_HOPS), and anything not proven is NONE. A pinned
macOS-lane failure is cleared only by a lane proof newer than it, or, when the pin is such a bump's own lane, by a green
later attempt of that same run beside the parent's proof. A lane without macOS jobs above attempt 1 counts only when no
earlier attempt has a macOS job that did not pass (earlier_macos). Owner rule 12-02 (a rerun counts): a push run is judged
by its latest attempt, so a push run green on attempt 2 is green; the failed jobs of its earlier attempts are named in the
verdict as evidence (EVIDENCE: which job failed on which attempt of which run, so the flake gets a bead), never as a
block. A dispatched full run's later attempt counts only on the merge tier (Core ADR 0149), a scheduled run's never: off
it, such a rerun pass is red (RERUN_WAY_OUT). The macOS-lane run never stands in for the Linux push run. A failed run on
an older commit never decides. Nothing here is overridden.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from . import bump_gain, candidate_main, main_lanes
from . import release_candidate as rc
from .release_candidate import CandidateError

GREEN, RED, NONE, UNKNOWN = "green", "red", "none", "unknown"
DOCS_HOPS = 3  # docs-only commits on top of the last commit whose run ran the cells
BUMP_HOPS = 3  # pure bumps in a row whose lane ran no macOS job, down to the commit whose lane ran them
RERUN_WAY_OUT = ("only a push run's latest attempt counts without the merge tier: a green push run on main's tip clears it "
                 "(the next merge starts one); meanwhile a PR that fixes main, or `--override main-red` for a PR off the "
                 "publication path (`sm queue why` advises)")
HARD = ("failure", "timed_out", "startup_failure")
OK = ("success", "skipped", "neutral")


@dataclass(frozen=True)
class TipVerdict:
    """What main's tip proves. STATE is GREEN, RED, NONE (no evidence: red for the caller) or UNKNOWN."""

    state: str
    reason: str
    tip: str = ""
    run: dict[str, Any] | None = None  # the deciding run (the failure, for RED; None keeps the pin as it is)
    pending: dict[str, Any] | None = None  # a run on the tip, or a lane below documents-only commits, that has not completed (NONE: what arming waits for)
    evidence: str = ""  # GREEN on a later attempt of a push run: the failed jobs of its earlier attempts (rule 12-02)

    over: dict[str, Any] | None = None  # GREEN by a candidate: the older pinned failure it was weighed against
    timeout: str = ""  # Proven history detail. It grants no waiver of the missing tip proof.
    linux: dict[str, Any] | None = None  # NONE: the tip's own push run, when it is green and only the macOS side is open

    def line(self) -> str:
        if self.timeout:
            return f"main's tip {self.tip[:8]}: red: {self.timeout}"
        return f"main's tip {self.tip[:8] or '?'}: {self.state if self.state != NONE else 'red (no evidence)'}: {self.reason}"


def _conclusions(jobs: list[dict[str, Any]]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for j in jobs:
        found.setdefault(str(j.get("name")), []).append(str(j.get("conclusion") or ""))
    return found


def classify(jobs: list[dict[str, Any]], test_jobs: frozenset[str] | set[str], aggregate: str) -> str:
    """One run's jobs: "pass" (every required cell and the aggregate green), "fail" (a required cell or the aggregate
    failed, under any of its jobs of that name), "skip" (the aggregate green and no required cell ran: a delegated or
    docs-only run) or "none"."""
    required = main_lanes.required_names(jobs, set(test_jobs))
    by_name = _conclusions(jobs)
    if any(c in HARD for name in (*required, aggregate) for c in by_name.get(name, [])):
        return "fail"
    if not required:
        return "none"  # a policy that names no cell proves nothing
    green = {name for name, found in by_name.items() if found and all(c == "success" for c in found)}
    every = [c for found in by_name.values() for c in found]
    if aggregate in green and required <= green and all(c in OK for c in every):
        return "pass"
    ran = [name for name in required if any(c != "skipped" for c in by_name.get(name, []))]
    if aggregate in green and not ran:
        return "skip"
    return "none"


def rerun_counts(row: dict[str, Any], rerun_ok: Callable[[], bool]) -> bool:
    """A pass on attempt 1 counts; a push run's latest attempt always (owner rule 12-02); a dispatched run's later attempt
    only on the merge tier; a scheduled run's never."""
    attempt = row.get("attempt")
    if type(attempt) is int and attempt <= 1:
        return True
    if type(attempt) is int and row.get("event") == "push":
        return True
    return row.get("event") != "schedule" and rerun_ok()


def _rerun_evidence(row: dict[str, Any], earlier: Callable[[dict[str, Any]], str]) -> tuple[str, str]:
    """(evidence, reason suffix) of a green run: empty on attempt 1; on a later attempt the failed jobs of the earlier
    attempts, named with the run, so the flake stays visible (rule 12-02: evidence, not a block)."""
    attempt = row.get("attempt")
    if type(attempt) is not int or attempt <= 1:
        return "", ""
    seen = earlier(row)
    return seen, (f" on attempt {attempt} (rule 12-02: the latest attempt counts; evidence, not a block: run {row['databaseId']} "
                  f"{seen or 'earlier attempts: no failed job could be read'}; a flake gets a flaky bead)")


def lane_kind(jobs: list[dict[str, Any]], policy: Any) -> str:
    """One successful macOS-lane run's jobs: "full" (every macOS cell green), "short" (green, no macOS cell ran), "fail" or "none".

    The macOS cells are what Core's release policy names, and the macOS jobs the lane run itself ran (Core's policy
    names only the Linux cells, 2026-12-13; a macOS job the workflow skips for this event, like "macOS smoke", is not
    one). Every one of them must be green, there must be one, and the lane's aggregate must be green (lane_pass)."""
    found = _conclusions(jobs)
    ran = {n for n, cs in found.items() if main_lanes.is_macos_cell(n) and any(c != "skipped" for c in cs)}
    cells = {n for n in policy.test_jobs if main_lanes.is_macos_cell(n)} | ran
    if any(c in HARD for name in (*cells, policy.aggregate) for c in found.get(name, [])):
        return "fail"
    if not main_lanes.lane_pass(jobs, policy.aggregate):
        return "none"
    if not ran:
        return "short"
    green = {n for n, cs in found.items() if cs and all(c == "success" for c in cs)}
    return "full" if cells <= green else "none"


def earlier_macos(row: dict[str, Any], jobs_of: Callable[[dict[str, Any]], list[dict[str, Any]] | None]) -> str:
    """Why the short lane ROW may hide a macOS failure, or ''. A rerun of the whole run can end short although an earlier
    attempt ran the suites: every macOS job that ran there must have passed, and every earlier attempt must be readable."""
    attempt = row.get("attempt")
    if type(attempt) is not int or attempt < 1:
        return "its attempt cannot be read"
    for number in range(1, attempt):
        jobs = jobs_of({**row, "attempt": number})
        if not jobs:
            return f"the jobs of its attempt {number} cannot be read"
        bad = sorted({str(j.get("name")) for j in jobs if main_lanes.is_macos_cell(str(j.get("name"))) and j.get("conclusion") not in ("success", "skipped")})
        if bad:
            return f"attempt {number} did not pass {', '.join(bad)}, and the rerun did not repeat it"
    return ""


def parent_lane(sha: str, lane_runs: list[dict[str, Any]], jobs_of: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
                policy_of: Callable[[str], Any], bump_parent: Callable[[str], str]) -> tuple[dict[str, Any] | None, str]:
    """(run, reason) of the full, green macOS lane that stands for SHA, a commit whose own lane ran no macOS job: SHA and
    every commit down to it are pure bumps. (None, why) when one is not, or anything cannot be read."""
    below = sha
    for _ in range(BUMP_HOPS):
        try:
            below = bump_parent(below)
        except CandidateError as error:
            return None, str(error)
        here = sorted((r for r in lane_runs if r.get("headSha") == below), key=lambda r: int(r.get("databaseId") or 0), reverse=True)
        if not here or here[0].get("status") != "completed" or here[0].get("conclusion") != "success":
            return None, f"its parent {below[:8]} has no green macOS-lane run"
        jobs, policy = jobs_of(here[0]), policy_of(below)
        if not jobs or policy is None:
            return None, f"the jobs or the policy of the macOS-lane run {here[0]['databaseId']} at {below[:8]} cannot be read"
        kind = lane_kind(jobs, policy)
        if kind == "full":
            return here[0], f"macOS-lane run {here[0]['databaseId']} at {below[:8]} (only a pure release bump since)"
        if kind != "short":
            return None, f"the macOS-lane run {here[0]['databaseId']} at its parent {below[:8]} did not run every macOS cell green"
        if hidden := earlier_macos(here[0], jobs_of):
            return None, f"the macOS-lane run {here[0]['databaseId']} at its parent {below[:8]}: {hidden}"
    return None, f"no macOS-lane run with macOS jobs within {BUMP_HOPS} bumps"


def no_bump(sha: str) -> str:
    raise CandidateError(f"{sha[:8]} cannot be read as a release bump")


def rerun_of(pinned: dict[str, Any], run: dict[str, Any]) -> bool:
    """RUN is a later attempt of the pinned run itself, on the same commit (a rerun keeps the run number)."""
    now, then, number = run.get("attempt"), pinned.get("attempt"), run.get("databaseId")
    return (type(number) is int and number == pinned.get("databaseId") and bool(run.get("headSha")) and run.get("headSha") == pinned.get("headSha")
            and type(now) is int and type(then) is int and now > then)


def macos_side(commits: list[str], lane_runs: list[dict[str, Any]], jobs_of: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
               policy: Any, pinned: dict[str, Any], needed: bool, policy_of: Callable[[str], Any],
               bump_parent: Callable[[str], str]) -> tuple[str, dict[str, Any] | None, str]:
    """(state, run, reason) of the macOS lane over COMMITS (the judged commit up to the tip). NEEDED: the deciding run
    left its macOS cells to the lane (a split push run); otherwise only a failed lane run there matters."""
    here = [r for r in lane_runs if r.get("headSha") in commits]
    done = sorted((r for r in here if r.get("status") == "completed" and r.get("conclusion") != "cancelled"),
                  key=lambda r: int(r.get("databaseId") or 0), reverse=True)
    newest = done[0] if done else None
    if newest is not None and newest.get("conclusion") in HARD:
        return RED, newest, f"the macOS-lane run {newest['databaseId']} at {newest['headSha'][:8]} failed"
    if not needed:
        return GREEN, None, ""
    if newest is None or newest.get("conclusion") != "success":
        running = [r for r in here if r.get("status") != "completed"]
        what = f"run {running[0]['databaseId']} is not completed" if running else "none completed"
        return NONE, None, f"no macOS-lane proof on {commits[-1][:8]}..{commits[0][:8]}: {what}"
    jobs = jobs_of(newest)
    if not jobs:
        return UNKNOWN, None, f"the jobs of the macOS-lane run {newest['databaseId']} cannot be read"
    kind, proof, repaired = lane_kind(jobs, policy), f"macOS-lane run {newest['databaseId']}", False
    if kind == "fail":
        return RED, newest, f"the {proof} failed a required cell"
    if kind == "short" and newest["headSha"] == commits[-1]:  # the judged commit's own lane: its push run proved Linux
        if hidden := earlier_macos(newest, jobs_of):
            return NONE, None, f"the {proof} ran no macOS job: {hidden}"
        found, why = parent_lane(newest["headSha"], lane_runs, jobs_of, policy_of, bump_parent)
        if found is None:
            return NONE, None, f"the {proof} ran no macOS job: {why}"
        repaired = rerun_of(pinned, newest)  # the short lane's own failure: its green rerun and the parent's lane clear it
        newest, proof = found, why
    elif kind != "full":
        return NONE, None, f"the {proof} did not run every macOS cell green"
    # the lane's latest attempt counts (a green rerun of the lane is green): the rerun rule is for push runs only
    if main_lanes.is_macos_lane(pinned) and not repaired and int(pinned.get("databaseId") or 0) > int(newest["databaseId"]):
        return NONE, None, f"the pinned macOS-lane failure {pinned.get('databaseId')} is newer than the lane proof"
    return GREEN, newest, proof


def judge(tip: str, runs: list[dict[str, Any]], lane_runs: list[dict[str, Any]],
          jobs_of: Callable[[dict[str, Any]], list[dict[str, Any]] | None],
          policy_of: Callable[[str], Any], docs_parent: Callable[[str], str],
          pinned: dict[str, Any] | None = None, rerun_ok: Callable[[], bool] = lambda: False,
          earlier: Callable[[dict[str, Any]], str] = lambda row: "", bump_parent: Callable[[str], str] = no_bump) -> TipVerdict:
    """The verdict for TIP from main's runs (resolved, valid; RUNS without, LANE_RUNS only the macOS lane). JOBS_OF reads
    a run's jobs (None: unreadable), POLICY_OF Core's release policy at a commit (None: unreadable), DOCS_PARENT the one
    parent of a docs-only commit ('' when it is not one or cannot be read), PINNED the recorded failure, RERUN_OK whether
    a later attempt of a dispatched run may count (the merge tier), EARLIER the failed jobs of a run's earlier attempts
    (evidence for a push run green on a later attempt; it never changes the state), BUMP_PARENT the one parent of a pure
    release bump (CandidateError when it is none or cannot be read)."""
    if not isinstance(tip, str) or len(tip) != 40:
        return TipVerdict(UNKNOWN, "main's tip cannot be read")
    pinned = pinned or {}
    pending = next((r for r in [*runs, *lane_runs] if r.get("headSha") == tip and r.get("status") != "completed"), None)

    def none(reason: str) -> TipVerdict:
        return TipVerdict(NONE, reason, tip, None, pending)

    sha, hops = tip, list[str]()
    for _ in range(DOCS_HOPS + 1):
        commits = list(dict.fromkeys([tip, *hops, sha]))
        policy = policy_of(sha)
        if policy is None:
            return TipVerdict(UNKNOWN, f"Core's release policy at {sha[:8]} cannot be read", tip)
        lane, lane_run, lane_why = macos_side(commits, lane_runs, jobs_of, policy, pinned, False, policy_of, bump_parent)
        if lane == RED:
            return TipVerdict(RED, lane_why, tip, lane_run)
        skipped = False
        here = sorted((r for r in runs if r.get("headSha") == sha and r.get("status") == "completed"),
                      key=lambda r: int(r.get("databaseId") or 0), reverse=True)
        via = f" (below the docs-only {', '.join(h[:8] for h in hops)})" if hops else ""
        for row in here:
            jobs = jobs_of(row)
            if not jobs:
                return TipVerdict(UNKNOWN, f"run {row.get('databaseId')} at {sha[:8]}: its jobs cannot be read", tip)
            if row.get("conclusion") == "cancelled":
                cells = main_lanes.required_names(jobs, set(policy.test_jobs))
                if any(c == "timed_out" for name in cells for c in _conclusions(jobs).get(name, [])):
                    return TipVerdict(RED, f"run {row['databaseId']} at {sha[:8]}{via} was cancelled after a required cell timed out", tip)
                return none(f"the newest run {row['databaseId']} at {sha[:8]}{via} was cancelled: no evidence")
            kind = classify(jobs, policy.test_jobs, policy.aggregate)
            if kind == "fail" or (kind != "pass" and row.get("conclusion") in HARD):
                return TipVerdict(RED, f"run {row['databaseId']} at {sha[:8]}{via} failed", tip, row)
            if kind == "skip":
                skipped = True
                continue
            if kind == "none":
                return none(f"run {row['databaseId']} at {sha[:8]}{via} did not run every required cell")
            if not rerun_counts(row, rerun_ok):
                return TipVerdict(RED, f"run {row['databaseId']} at {sha[:8]}{via} passed only on a rerun (attempt {row.get('attempt')}): "
                                       f"{RERUN_WAY_OUT}", tip)
            lane, lane_run, lane_why = macos_side(commits, lane_runs, jobs_of, policy, pinned, main_lanes.is_split_push(jobs),
                                                  policy_of, bump_parent)
            if lane == GREEN:
                proof = f" and {lane_why}" if lane_why else ""
                seen, on = _rerun_evidence(row, earlier)
                return TipVerdict(GREEN, f"run {row['databaseId']} at {sha[:8]}{via} ran every required cell green{on}{proof}", tip, row,
                                  evidence=seen)
            if lane == NONE:
                open_lane = next((r for r in lane_runs if r.get("headSha") in commits and r.get("status") != "completed"), None)
                return replace(none(f"run {row['databaseId']} at {sha[:8]}{via} proves Linux only: {lane_why}"), pending=pending or open_lane,
                               linux=row if sha == tip and row.get("event") == "push" else None)
            return TipVerdict(lane, lane_why, tip, lane_run)
        if not skipped:
            break
        parent = docs_parent(sha)
        if not parent:
            break
        hops.append(sha)
        sha = parent
    return none("no completed main CI run on main's tip ran the required cells")


LAST: list[TipVerdict] = []
"""The verdict of the last `read`, for `sm queue why` and the waivers of a red main (main_hold)."""


@dataclass
class Reading:
    """What the last `read` had before it, for questions about the tip that its verdict does not answer (beside_lane)."""

    tip: str
    at_tip: list[dict[str, Any]]  # every run on the tip, also a cancelled lane
    judge_at: Callable[[str], TipVerdict]
    commit_at: Callable[[str], Any]
    open_lanes: list[dict[str, Any]] = field(default_factory=list)  # every macOS lane of main that has not completed, on any commit
    judged: dict[str, TipVerdict] = field(default_factory=dict)
    commits: dict[str, Any] = field(default_factory=dict)

    def judge(self, sha: str) -> TipVerdict:
        """What main proves for SHA, by the rule of the tip; read once."""
        if sha not in self.judged:
            self.judged[sha] = self.judge_at(sha)
        return self.judged[sha]

    def commit(self, sha: str) -> dict[str, Any]:
        if sha not in self.commits:
            self.commits[sha] = self.commit_at(sha)
        found = self.commits[sha]
        return found if isinstance(found, dict) and found.get("sha") == sha else {}

    def below(self, sha: str) -> str:
        """The one parent of SHA; '' when it has another number of them or cannot be read."""
        parents = self.commit(sha).get("parents")
        one = parents[0].get("sha") if isinstance(parents, list) and len(parents) == 1 and isinstance(parents[0], dict) else ""
        return one if isinstance(one, str) and main_lanes.SHA.fullmatch(one) else ""


READ: list[Reading] = []
BLAME: dict[tuple[int, int], str] = {}  # (run, attempt) of a red macOS lane -> the commits it can come from
MOST_BLAMED = 4


def blame(reading: Reading, run: dict[str, Any]) -> str:
    """The commits the red macOS lane RUN can come from: its own and those below it down to a fully proven one."""
    key = (int(run["databaseId"]), int(run.get("attempt") or 1))
    if key not in BLAME:
        sha, names = str(run["headSha"]), list[str]()
        while sha and len(names) < MOST_BLAMED:
            title = str((reading.commit(sha).get("commit") or {}).get("message") or "").split("\n")[0]
            number = re.search(r"\(#(\d+)\)$", title)
            names.append(f"{sha[:8]}{f' (#{number[1]})' if number else ''}")
            sha = reading.below(sha)
            if sha and reading.judge(sha).state == GREEN:
                BLAME[key] = f"it comes from {' or '.join(names)}; {sha[:8]} below is fully proven"
                return BLAME[key]
        return ""  # no proven commit found: nobody can say
    return BLAME[key]


def describe_timeout(red: dict[str, Any]) -> None:
    """Surface exact-tip timeout evidence without changing eligibility for a red-main waiver."""
    proof = red.get("timeout")
    if proof and LAST and LAST[-1].state == NONE and LAST[-1].tip == red["sha"]:
        text = f"run {red['run']}, {red['jobs'][0]} exceeded its {proof['limit_minutes']}-minute job timeout"
        LAST[-1] = replace(LAST[-1], timeout=text)


def unproven() -> bool:
    """The last read found no evidence on main's tip (or could not read it): no waiver of a pinned failure applies."""
    return bool(LAST) and LAST[-1].state in (NONE, UNKNOWN)


def read(q: Any) -> TipVerdict:
    """The verdict from GitHub, through the queue module Q (its run list, jobs, policy and commit readers)."""
    from . import docs_recovery, hzlib

    READ.clear()
    verdict = _read(q, hzlib, docs_recovery)
    if verdict.state == RED and READ and verdict.run and main_lanes.is_macos_lane(verdict.run) and (names := blame(READ[-1], verdict.run)):
        verdict = replace(verdict, reason=f"{verdict.reason}; {names}")
    LAST[:] = [verdict]
    return verdict


def _read(q: Any, hzlib: Any, docs_recovery: Any) -> TipVerdict:
    ref = hzlib.ghj("api", f"repos/{hzlib.CORE}/git/ref/heads/main", default=None)
    obj = ref.get("object") if isinstance(ref, dict) else None
    tip = obj.get("sha") if isinstance(obj, dict) else None
    if not isinstance(tip, str) or len(tip) != 40:
        return TipVerdict(UNKNOWN, "main's tip cannot be read")
    rows = hzlib.ghj("run", "list", "-R", hzlib.CORE, "--workflow", q.ci_workflow(), "--branch", "main", "-L", "20",
                     "--json", "status,conclusion,databaseId,headSha,displayTitle,attempt,event,createdAt")
    rows = hzlib.resolve_main_runs(rows)
    if not isinstance(rows, list):
        return TipVerdict(UNKNOWN, "main's CI runs cannot be read", tip)
    runs, lane_runs = main_lanes.split_runs(rows)
    at_tip = [r for r in [*runs, *lane_runs] if r.get("headSha") == tip]  # older rows are only read when a docs hop needs them
    if any(r.get("batch_unknown") or not q.valid_main_run(r) for r in at_tip):
        return TipVerdict(UNKNOWN, "a CI run on main's tip is malformed or its batch is unknown", tip)

    def jobs_of(row: dict[str, Any]) -> list[dict[str, Any]] | None:
        attempt = row.get("attempt")
        jobs: list[dict[str, Any]] | None = q.attempt_jobs(row["databaseId"], attempt if type(attempt) is int and attempt > 0 else 1)
        return jobs

    def policy_of(sha: str) -> Any:
        return q.core_facts.safe(sha)

    def commit_at(sha: str) -> Any:
        return hzlib.ghj("api", f"repos/{hzlib.CORE}/commits/{sha}?per_page=100", default=None)

    def docs_parent(sha: str) -> str:
        commit = commit_at(sha)
        parents = commit.get("parents") if isinstance(commit, dict) else None
        parent = parents[0].get("sha") if isinstance(parents, list) and len(parents) == 1 and isinstance(parents[0], dict) else ""
        return parent if isinstance(parent, str) and len(parent) == 40 and docs_recovery.docs_child(commit, parent, sha) else ""

    def earlier(row: dict[str, Any]) -> str:
        """The failed jobs of each earlier attempt of ROW, as "attempt 1 failed A, B"; '' when none could be read."""
        found, aggregate = [], getattr(q.core_facts.safe(row["headSha"]), "aggregate", "")
        for number in range(1, int(row["attempt"])):
            jobs = q.attempt_jobs(row["databaseId"], number)
            if jobs is None:
                found.append(f"attempt {number}: its jobs cannot be read")
            elif failed := [str(j.get("name")) for j in jobs if j.get("conclusion") in (*HARD, "cancelled") and j.get("name") != aggregate]:
                found.append(f"attempt {number} failed {', '.join(failed)}")
        return "; ".join(found)

    def bump_parent(sha: str) -> str:
        try:
            return bump_gain.parent_of(api, sha, q.core_facts.safe(sha))
        except CandidateError:
            raise
        except Exception as error:
            raise CandidateError(f"{sha[:8]} is unreadable: {error!r}") from error

    valid = [r for r in runs if q.valid_main_run(r) and not r.get("batch_unknown")]
    lanes = [r for r in lane_runs if q.valid_main_run(r)]
    tier = q.MergeTier()
    data = q.load()
    pin = data.get("main_failure") or None  # taken before the reads below: `judged` compares it with the record after them

    def judge_at(sha: str, pinned: dict[str, Any] | None = None) -> TipVerdict:
        """What main proves for SHA. The recorded failure counts for the tip alone: that the tip's lane failed says nothing
        about a commit below it, whose own lane is older."""
        return judge(sha, valid, lanes, jobs_of, policy_of, docs_parent, pinned or {}, tier, earlier, bump_parent)

    READ[:] = [Reading(tip, [r for r in rows if r.get("headSha") == tip], judge_at, commit_at,
                       [r for r in rows if main_lanes.is_macos_lane(r) and r.get("status") != "completed"])]
    verdict = judge_at(tip, pin)
    if verdict.state != NONE or data.get("red_batch"):
        return verdict
    return by_candidate(verdict, [r for r in rows if r.get("headSha") == tip], api, q.core_facts.at, pin)


def api(path: str) -> Any:
    """One REST read of the Core repository; None when it fails."""
    from . import hzlib

    return hzlib.ghj("api", f"repos/{hzlib.CORE}/{path}", default=None)


TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")  # GitHub's UTC times: they compare as text


def weigh_pin(pin: dict[str, Any], tip: str, found: candidate_main.Evidence, get: Callable[[str], Any]) -> None:
    """Raise unless the recorded failure PIN is older than what tested TIP's tree. An unreadable pin or time holds.

    Always: the pin is on another commit of main (so below TIP), its run number is below the candidate's, and it is no
    cancelled schedule's (that one takes no waiver). A full candidate ran every job itself. A focused one leaves jobs to
    its base's push run and macOS lane, so the pinned run must also have ended before both of those were created: run
    numbers follow the start, and a daily run can fail long after a newer run passed."""
    run, sha = pin.get("databaseId"), pin.get("headSha")
    if (type(run) is not int or not isinstance(sha, str) or len(sha) != 40 or sha == tip or run >= found.run
            or pin.get("cancelled_schedule")):
        raise CandidateError(f"the pinned failure run {run} is not older than candidate run {found.run}, or takes no waiver")
    if not found.focused:
        return
    read = get(f"actions/runs/{run}")
    ended = read.get("updated_at") if isinstance(read, dict) and read.get("id") == run and read.get("status") == "completed" else None
    try:
        begun = [(row.get("databaseId"), row.get("createdAt")) for row in rc.base_runs(get, found.base)]
    except Exception as error:
        raise CandidateError(f"the pinned failure run {run} cannot be weighed: {error}") from error
    for number, created in begun:
        if not (isinstance(ended, str) and TIME.fullmatch(ended) and isinstance(created, str) and TIME.fullmatch(created)
                and type(number) is int and run < number and ended < created):
            raise CandidateError(f"the pinned failure run {run} is not proven older than run {number} on the focused candidate's base "
                                 f"(ended {ended or 'unreadable'}, created {created or 'unreadable'})")


def hidden_macos(at_tip: list[dict[str, Any]], get: Callable[[str], Any]) -> None:
    """Raise when a rerun macOS lane in AT_TIP ended green without a macOS job and an earlier attempt of it may hide a
    macOS failure (earlier_macos): a focused candidate did not run every macOS job either."""
    def jobs_of(row: dict[str, Any]) -> list[dict[str, Any]] | None:
        try:
            return rc.job_inventory(get, row["databaseId"], row["attempt"])
        except Exception:  # noqa: BLE001 - unreadable: the caller holds
            return None

    for row in at_tip:
        if not main_lanes.is_macos_lane(row) or row.get("status") != "completed" or row.get("attempt") == 1:
            continue
        jobs = jobs_of(row)
        ran = any(main_lanes.is_macos_cell(str(j.get("name"))) and j.get("conclusion") != "skipped" for j in jobs or [])
        why = "" if ran else earlier_macos(row, jobs_of) if jobs else "its jobs cannot be read"
        if why:
            raise CandidateError(f"the macOS-lane run {row.get('databaseId')} on the tip ran no macOS job: {why}")


def by_candidate(verdict: TipVerdict, at_tip: list[dict[str, Any]], get: Callable[[str], Any], policy_at: Callable[[str], Any],
                 pin: dict[str, Any] | None = None) -> TipVerdict:
    """VERDICT (NONE) turned GREEN by the release candidate of the same tree, unless a run in AT_TIP ended in anything but
    success or is being rerun (its earlier attempt ended red or cancelled) or hides a macOS failure (hidden_macos), or the recorded failure PIN is not older
    (weigh_pin). Refused evidence is named in the reason. The queue's arming and the release driver both ask here; the
    driver passes no pin, and its release PR still merges on the base's own lanes only."""
    bad = next((r for r in at_tip if (r.get("conclusion") != "success" if r.get("status") == "completed" else r.get("attempt") != 1)), None)
    try:
        if bad is not None:
            raise CandidateError(f"run {bad.get('databaseId')} on the tip did not end green")
        found = candidate_main.evidence(verdict.tip, get, policy_at)
        hidden_macos(at_tip, get)
        if pin:
            weigh_pin(pin, verdict.tip, found, get)
    except candidate_main.NotARelease:
        return verdict
    except CandidateError as error:
        return replace(verdict, reason=f"{verdict.reason}; no candidate evidence: {error}")
    after = f", newer than the pinned failure run {pin['databaseId']}" if pin else ""
    return TipVerdict(GREEN, found.line() + after, verdict.tip, None, verdict.pending, over=pin)


MEMO: list[str] = []
"""The state of the running tick (`begin`..`end` in auto_arm.tick): one verdict per tick, not one per queued PR."""
ACTIVE: list[bool] = []


def begin() -> None:
    MEMO.clear()
    ACTIVE[:] = [True]


def end() -> None:
    MEMO.clear()
    ACTIVE.clear()


def state(q: Any) -> str:
    """The tick's one verdict (MEMO), else `judged`."""
    if ACTIVE and MEMO:
        return MEMO[0]
    found = judged(q)
    if ACTIVE:
        MEMO[:] = [found]
    return found


NAMED: list[str] = []
"""The tip whose candidate evidence the log already names."""


def judged(q: Any) -> str:
    """`queue_daemon.main_state`: "green", "red" or "unknown" from main's tip (module doc), through the queue module Q.
    Green on the tip clears an older pinned failure; a failure on the tip becomes the pin. Without evidence on the tip
    Q's run history (`history_state`) is read, and it can only hold: never green (fail closed)."""
    tip = read(q)
    if tip.state == UNKNOWN:
        return "unknown"
    data = q.load()
    if tip.state == GREEN and tip.run is None and ((data.get("main_failure") or None) != tip.over or data.get("red_batch")):
        # a failure recorded while the candidate was read was not weighed: its proof does not count here
        LAST[:] = [TipVerdict(NONE, "a failure was recorded while its candidate was read", tip.tip, None, tip.pending)]
        return "red"
    if tip.state == GREEN:
        if tip.run is not None and (data.get("main_failure") or data.get("red_batch")):  # a candidate never clears a record
            q.update(main_failure={}, red_batch={})  # the tip's own full pass: an older failure no longer holds
        run = tip.run or {}
        if tip.run is None and tip.tip not in NAMED:
            NAMED[:] = [tip.tip]
            q.log(tip.line())  # candidate evidence: said once per tip
        if type(run.get("attempt")) is int and run["attempt"] > 1 and (data.get("main_rerun_green") or {}).get("run") != run.get("databaseId"):
            # rule 12-02: green on a later attempt; the earlier failure is recorded once, as evidence for a flaky bead
            q.update(main_rerun_green={"run": run.get("databaseId"), "sha": run.get("headSha"), "attempt": run["attempt"],
                                       "evidence": tip.evidence})
            q.log(f"main green on attempt {run['attempt']} of run {run.get('databaseId')} at {str(run.get('headSha'))[:8]} "
                  f"(rule 12-02); evidence: {tip.evidence or 'earlier attempts: no failed job could be read'}")
        return "green"
    if tip.state == RED and tip.run is not None:
        pinned = data.get("main_failure") or {}
        if (pinned.get("databaseId"), pinned.get("headSha")) != (tip.run.get("databaseId"), tip.run.get("headSha")):
            q.update(main_failure={k: tip.run[k] for k in PIN_KEYS if k in tip.run})
        return "red"
    found = q.history_state()
    return "red" if found == "green" else found  # no evidence on the tip: red at best


PIN_KEYS = ("status", "conclusion", "databaseId", "headSha", "attempt", "event", "displayTitle")
