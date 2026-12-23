"""`sm release resume X.Y.ZrcN --republish --reason R`: publish a tagged release candidate again whose Publish failed.

The tag stays as it is. The failed jobs of the ORIGINAL Release tag run are rerun: that run made the tag, and its finished
jobs keep their artifacts (the candidate's promoted apps, a signed and notarized archive). No new tag, commit or candidate.
Every step is checked first, so the same command continues where it stopped:

1. observe   no surface has the version (GitHub release or draft, PyPI, the Standard app, an acceptance marker, a release
             tail); the annotated tag still names the recorded object and commit; its one Release tag run on protected main
             ended with a failed Publish job; no other producer runs. An unreadable GitHub or PyPI answer refuses.
2. rerun     the intent (run, attempt, tag object, commit, reason) goes to the receipt under `republish` before the one
             request, so a stop in between never asks twice for the same attempt. Core signs at most 3 attempts of a run.
3. verify    the run succeeded, the tag is unchanged, and the published manifest names this commit and the run and attempt
             that made it, which passed.
4. tail      the normal tail continues: PyPI, compose, acceptance. Core's own gates (hold, source, signing) ran as always.

Partly published is never published again here: a public release goes on with its tail, a draft is deleted by hand first, and
a version on PyPI without a GitHub release needs a person. Each refusal names that step.
"""

from __future__ import annotations

from typing import Any

from steuermaschine.engine import Refuse

from . import one_release, recovery_preflight, rejection, versions
from .replace_tag import ACTIVE, SHA, TAG_WORKFLOW, read_tag

FIELD = "republish"
STARTS = 20  # polls until a requested rerun shows up as a running or newer attempt


def run(r: Any, version: str, reason: str, timeout: float, candidate_gate: bool, snapshot_acceptance: bool) -> int:
    """The whole route; `r` is the release runner module (its receipt, lock and step helpers)."""
    reason = (reason or "").strip()
    if not r.EXACT_VERSION.fullmatch(version or "") or not versions.is_rc(version) or len(reason) < 10:
        raise r.Stop("republish refused: it needs a release candidate X.Y.ZrcN and --reason with at least 10 characters "
                     "(a final whose Publish failed: --replace-tag)")
    data = r.state()
    if data.get("version") != version or data.get("finished"):
        raise r.Stop(f"republish refused: the release receipt is for {data.get('version') or 'no release'}"
                     f"{' (finished)' if data.get('finished') else ''}, not the unfinished {version}; and no build {version} was cut on a release branch by this "
                     "Mac's sm release build or its timer. The same content under the next number: sm release build")
    record = data.get(FIELD)
    tag_object, commit = tagged(r, version, record)
    if record is None or not record.get("done"):
        record = resume_run(r, version, reason, record, tag_object, commit)
        follow(r, version, record, timeout)
    return int(r.release_core(version, "", timeout, snapshot_acceptance, candidate_gate=candidate_gate))


def give_up(version: str) -> str:
    return (f"keep the tag, record it with sm release resume {version} --absorb --reason \"review: WHY\", then cut the next "
            "release candidate")


def rerun(r: Any, version: str, run_id: Any) -> str:
    """GitHub's own rerun of the failed jobs: it takes every ended run of the tag that has an attempt left."""
    return f"fix the cause, then gh run rerun {run_id} --failed -R {r.CORE}, and once it runs: sm release resume {version}"


def hidden(tag: str) -> str:
    return f"{tag} was public and is hidden now (a draft with a date of publication or an accepted verdict): people have its files, so delete nothing of it"


def next_step(r: Any, version: str, failed: list[dict[str, Any]]) -> str:
    """The next step after a Publish that ended without a release, by what each route accepts; `failed`: the ended runs of the
    tag's commit, oldest first. --republish and --replace-tag are named only when their own first checks would pass."""
    run, tag = failed[-1], f"v{version}"
    attempt = run.get("run_attempt")
    try:
        row = one_release.named(lambda args: r.hzlib.ghj("api", *args, default=None), r.CORE, tag)
    except one_release.Unread:
        row = None
    if row is not None and row.get("draft") is True and one_release.was_public(row):
        return f"{hidden(tag)}; read what happened to it first: sm why {version}"
    first = f"delete the draft the failed Publish left (never the tag): gh api -X DELETE repos/{r.CORE}/releases/{row.get('id')}; " if row is not None and row.get("draft") is True else ""
    if type(attempt) is int and attempt >= recovery_preflight.MAX_ATTEMPTS:
        if versions.is_rc(version):
            return f"its {attempt} attempts are used up: {give_up(version)}"
        return (f"its {attempt} attempts are used up: keep the tag, record it with sm release resume {version} --absorb --reason \"review: WHY\", "
                "then ship the fix as a new version (sm release resume patch)")
    listed = r.hzlib.ghj("api", f"repos/{r.CORE}/actions/runs/{run.get('id')}/attempts/1/jobs?per_page=100", default=None)
    jobs = [job for job in listed.get("jobs") or [] if isinstance(job, dict)] if isinstance(listed, dict) else []
    made = any(job.get("name") == "Tag the release" and job.get("conclusion") == "success" for job in jobs)
    if len(failed) == 1 and made and versions.is_rc(version):
        return f"{first}sm release resume {version} --republish --reason REASON"
    publish_failed = any(str(job.get("name")).startswith("publish / ") and job.get("conclusion") == "failure" for job in jobs)
    if len(failed) == 1 and made and publish_failed and attempt == 1 and run.get("conclusion") == "failure":
        return (f"{first}when main needs a fix first: sm release resume {version} --replace-tag --reason REASON; when only the infrastructure "
                f"failed: {rerun(r, version, run.get('id'))}")
    return first + rerun(r, version, run.get("id"))


def tagged(r: Any, version: str, record: Any) -> tuple[str, str]:
    """The annotated tag's object and commit; with a record, still the recorded ones."""
    tag = f"v{version}"
    if record is not None and (not isinstance(record, dict) or not all(SHA.fullmatch(str(record.get(k))) for k in ("tag_object", "commit"))
                               or type(record.get("run")) is not int or type(record.get("attempt")) is not int):
        raise r.Stop("republish: the receipt's republish record is malformed; preserving it for review")
    obj, kind, commit = read_tag(r, tag, "republish")
    if not obj:
        raise r.Stop(f"republish refused: {tag} does not exist; a merged release without its tag: "
                     f"sm release resume {version} --replace-tag --reason REASON")
    if kind != "tag":
        raise r.Stop(f"republish refused: {tag} is a lightweight tag; only an annotated release tag is published")
    if record is not None and (obj, commit) != (record["tag_object"], record["commit"]):
        raise r.Stop(f"republish refused: {tag} is no longer the recorded tag object {record['tag_object'][:12]} on {record['commit'][:12]}")
    return obj, commit


def refuse_published(r: Any, version: str) -> None:
    """Every surface that already has the version, with its true next step; fails closed on an unreadable one."""
    tag = f"v{version}"
    try:
        mine = one_release.named(lambda args: r.hzlib.ghj("api", *args, default=None), r.CORE, tag)
    except one_release.Unread:
        raise r.Stop("republish: cannot read the Core releases") from None
    if mine is not None and mine.get("draft") is True and one_release.was_public(mine):
        raise r.Stop(f"republish refused: {hidden(tag)}; nothing is published twice")
    if mine is not None and mine.get("draft") is not True:
        raise r.Stop(f"republish refused: {tag} is a public GitHub release already; nothing is published twice. Continue its tail with "
                     f"sm release resume {version}; when no release tail ever started: {r.tail_again(version)}")
    try:
        r.verify_drop_unpublished_on_pypi(version)
    except r.Stop as exc:
        if "is on PyPI" not in str(exc):
            raise r.Stop(f"republish: cannot prove heinzel {version} is absent from PyPI") from None
        raise r.Stop(f"republish refused: heinzel {version} is on PyPI without a public GitHub release; files there can never "
                     "be replaced, so a person compares them with the tag first (an owner decision)") from None
    if mine is not None:
        raise r.Stop(f"republish refused: the failed Publish left a draft GitHub release of {tag} (id {mine.get('id')}); a second one would be ambiguous. "
                     f"Delete only the draft, never the tag: gh api -X DELETE repos/{r.CORE}/releases/{mine.get('id')}, then run the same command again")
    tails = r.hzlib.ghj("run", "list", "-R", r.CORE, "--workflow", r.HOSTED_TAIL, "-L", r.TAIL_RUN_WINDOW, "--json", "databaseId,displayTitle", default=None)
    if not isinstance(tails, list) or not all(isinstance(row, dict) for row in tails):
        raise r.Stop("republish: cannot read the release tail runs")
    if any(row.get("displayTitle") == f"Release tail {tag}" for row in tails):
        raise r.Stop(f"republish refused: {tag} has a release tail run but no public release; read it first: sm why {version}")


def producer(r: Any, version: str, commit: str) -> dict[str, Any]:
    """The Release tag run that made the tag: the running one, else the one that ended without success."""
    try:
        rows = rejection.paginated(f"repos/{r.CORE}/actions/workflows/{TAG_WORKFLOW}/runs?head_sha={commit}", "workflow_runs")
    except (KeyError, TypeError, ValueError) as exc:
        raise r.Stop("republish: the Release tag runs of the tagged commit are unreadable; run the same command again") from exc
    active = [row for row in rows if row.get("status") in ACTIVE]
    found = active or [row for row in rows if row.get("conclusion") in recovery_preflight.RERUNNABLE]
    if len(found) > 1 and not active:
        newest = max(found, key=lambda row: int(row["id"]))
        raise r.Stop(f"republish refused: {len(found)} Release tag runs of {commit[:12]} failed, so the run to resume is ambiguous here. By hand: "
                     + (rerun(r, version, newest["id"]) if (newest.get("run_attempt") or 0) < recovery_preflight.MAX_ATTEMPTS else give_up(version)))
    if len(found) != 1 or type(found[0].get("run_attempt")) is not int:
        raise r.Stop(f"republish refused: {len(found)} running or failed Release tag runs of {commit[:12]}, not exactly one. A candidate cut on its "
                     f"release branch is published by the Publish run of its own tag, which sm does not resume: sm why {version}")
    return dict(found[0])


def resume_run(r: Any, version: str, reason: str, record: dict[str, Any] | None, tag_object: str, commit: str) -> dict[str, Any]:
    """The record of the attempt to follow: one that runs or passed already, else the rerun requested now."""
    if record is not None:
        now = read_run(r, record)
        if now is None:
            raise r.Stop(f"republish: the recorded Release tag run {record['run']} is unreadable; run the same command again")
        if now["run_attempt"] > record["attempt"] and (now["status"] != "completed" or now["conclusion"] == "success"):
            r.hzlib.say(f"ok   Release tag run {record['run']} resumed (already, attempt {now['run_attempt']})")
            return record
    refuse_published(r, version)
    run = producer(r, version, commit)
    run_id, attempt = int(run["id"]), int(run["run_attempt"])
    if record is not None and run_id != record["run"]:
        raise r.Stop(f"republish refused: Release tag run {run_id} is not the recorded run {record['run']}")
    earlier = [*(record or {}).get("earlier", []), *([{k: v for k, v in record.items() if k != "earlier"}] if record else [])]
    if run["status"] in ACTIVE:  # someone resumed it already (Core's Release control): followed, never requested again
        fresh = {"run": run_id, "attempt": attempt - 1, "requested": False}
    else:
        if attempt >= recovery_preflight.MAX_ATTEMPTS:
            raise r.Stop(f"republish refused: Release tag run {run_id} used its {recovery_preflight.MAX_ATTEMPTS} attempts, and Core signs no "
                         f"further one: {give_up(version)}")
        try:
            recovery_preflight.verify_republish(version, tag_object, commit, run_id, attempt)
        except Refuse as exc:
            raise r.Stop(f"republish refused: {exc.message}") from None
        fresh = {"run": run_id, "attempt": attempt, "requested": True}
    if record is not None and record["attempt"] == attempt:
        earlier = record.get("earlier", [])  # the same request, never confirmed: not a second one
    record = fresh | {"tag_object": tag_object, "commit": commit, "reason": reason, "at": r.now_iso(), "earlier": earlier}
    r.remember(**{FIELD: record})  # the intent first
    if record["requested"]:
        request(r, version, record)
    else:
        r.hzlib.say(f"ok   Release tag run {run_id} is running (attempt {attempt}); following it")
    return record


def request(r: Any, version: str, record: dict[str, Any]) -> None:
    run_id, attempt = record["run"], record["attempt"]
    code, out = r.hzlib.gh("api", "--method", "POST", f"repos/{r.CORE}/actions/runs/{run_id}/rerun-failed-jobs")
    for _ in range(STARTS):  # also after an error: the request may have been taken, and a rerun never keeps its attempt
        now = read_run(r, record)
        if now is not None and (now["run_attempt"] > attempt or now["status"] != "completed"):
            r.hzlib.say(f"ok   v{version}: the failed jobs of Release tag run {run_id} run again (attempt {attempt + 1} of "
                        f"{recovery_preflight.MAX_ATTEMPTS}); the tag {record['tag_object'][:12]} is untouched")
            return
        if code and now is not None:
            raise r.Stop(f"republish: GitHub refused to rerun the failed jobs of run {run_id} ({' '.join(out.split())[:200]}); nothing was started. "
                         f"A run older than 30 days or without its artifacts cannot run again: then {give_up(version)}")
        r.hzlib.sleep(r.POLL)
    raise r.Stop(f"republish: the rerun of run {run_id} was requested but is not visible yet; run the same command again")


def read_run(r: Any, record: dict[str, Any]) -> dict[str, Any] | None:
    """The recorded run now; None when unreadable or not that run."""
    now = r.hzlib.ghj("api", f"repos/{r.CORE}/actions/runs/{record['run']}", default=None)
    if not isinstance(now, dict) or now.get("id") != record["run"] or type(now.get("run_attempt")) is not int or not now.get("status"):
        return None
    if now.get("head_sha") != record.get("commit") or now["run_attempt"] < record["attempt"]:
        return None
    return {"run_attempt": now["run_attempt"], "status": now["status"], "conclusion": now.get("conclusion")}


def follow(r: Any, version: str, record: dict[str, Any], timeout: float) -> None:
    """Wait for the resumed attempt; then the release must be the tag's own, made by that attempt."""
    tag, seen = f"v{version}", dict[str, Any]()

    def ended() -> bool:
        seen["run"] = read_run(r, record)
        return bool(seen["run"]) and seen["run"]["run_attempt"] > record["attempt"] and seen["run"]["status"] == "completed"

    r.wait(f"Release tag run {record['run']} of {tag}", ended, timeout, lambda: r.approve_signing(tag))
    now = seen["run"]
    if now["conclusion"] != "success":
        if r.release_published(tag):
            raise r.Stop(f"{tag} is published, but Release tag run {record['run']} attempt {now['run_attempt']} ended {now['conclusion']} after that; "
                         f"start its tail: {r.tail_again(version)}")
        left = recovery_preflight.MAX_ATTEMPTS - now["run_attempt"]
        raise r.Stop(f"Release tag run {record['run']} attempt {now['run_attempt']} ended {now['conclusion']}; {tag} is not published (sm why "
                     f"{record['run']}). " + (f"Fix the cause, then run the same command again ({left} attempt left)" if left > 0
                                              else f"No attempt is left: {give_up(version)}"))
    tagged(r, version, record)
    if not r.release_published(tag) or not r.release_producer_ready(tag):
        raise r.Stop(f"republish: Release tag run {record['run']} passed, but {tag} is not published with its producer manifest; read that run")
    r.remember(**{FIELD: record | {"done": r.now_iso(), "published_by": now["run_attempt"]}})
    r.hzlib.say(f"ok   {tag} published by attempt {now['run_attempt']} of its own Release tag run {record['run']}; the tag is unchanged")
