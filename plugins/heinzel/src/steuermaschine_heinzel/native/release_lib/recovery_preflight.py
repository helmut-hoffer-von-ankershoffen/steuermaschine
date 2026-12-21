"""Read-only observation of an unpublished tagged release, of a merged release that never got its tag (`verify_untagged`),
or of a tagged release candidate whose own Publish may run again (`verify_republish`).
No observation authorizes a later write."""
import re
from typing import Any

from steuermaschine.engine import Refuse

from ..queue_lib import hzlib
from . import rejection, runner

WORKFLOW = ".github/workflows/release-tag.yml"
ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")
TERMINAL_UNSUCCESSFUL = ("startup_failure", "failure", "timed_out")  # a Release tag run that ended and will not tag
MAX_ATTEMPTS = 3  # Core signs at most the first attempt and two reruns (scripts/release_signing_policy.py)
RERUNNABLE = ("failure", "cancelled", "timed_out")  # as Core's own Release control retry
UNTAGGED_VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}(?:rc[1-9][0-9]*)?"
SURFACES = """query($owner:String!,$core:String!,$plugins:String!,$tag:String!,$app:String!,$ref:String!,$appref:String!){
 core:repository(owner:$owner,name:$core){nameWithOwner viewerPermission release(tagName:$tag){id}
 ref(qualifiedName:$ref){target{__typename oid ... on Tag{name target{__typename oid}}}}}
 plugins:repository(owner:$owner,name:$plugins){nameWithOwner viewerPermission release(tagName:$app){id} ref(qualifiedName:$appref){id}}}"""


def surfaces(tag: str, tag_object: str, commit: str) -> None:
    owner, core = hzlib.CORE.split("/")
    args = {"owner": owner, "core": core, "plugins": hzlib.PLUGINS.split("/")[1], "tag": tag, "app": f"app-{tag}",
            "ref": f"refs/tags/{tag}", "appref": f"refs/tags/app-{tag}"}
    code, raw = hzlib.gh("api", "graphql", "-f", f"query={SURFACES}", *(arg for k, v in args.items() for arg in ("-f", f"{k}={v}")))
    if code:
        raise Refuse("GitHub release and tag inventory unavailable")
    result = rejection.decode(raw)
    if result.get("errors"):
        raise Refuse("GitHub returned incomplete release evidence")
    repositories = result["data"]
    for key, repo in (("core", hzlib.CORE), ("plugins", hzlib.PLUGINS)):
        row = repositories[key]
        if row["nameWithOwner"] != repo or row["viewerPermission"] not in {"ADMIN", "MAINTAIN", "WRITE"}:
            raise Refuse("cannot verify draft and published releases for the official repositories")
        if row["release"] is not None:
            raise Refuse(f"{repo} already has a release for this version")
    if repositories["plugins"]["ref"] is not None:
        raise Refuse("the Standard distribution tag exists")
    if not tag_object:  # the untagged case: the Core tag must still be absent
        if repositories["core"]["ref"] is not None:
            raise Refuse("the Core tag exists; the merged release is no longer untagged")
        return
    target = repositories["core"]["ref"]["target"]
    if (target["__typename"], target["name"], target["oid"], target["target"]["__typename"], target["target"]["oid"]) != (
            "Tag", tag, tag_object, "Commit", commit):
        raise Refuse("annotated Core tag or peeled commit differs from the requested identity")


def failed_producer(commit: str, failed_run: int) -> None:
    run = sole_producer(commit, failed_run)
    if (run["id"], run["run_attempt"], run["path"], run["head_branch"], run["head_sha"], run["repository"]["full_name"],
            run["head_repository"]["full_name"], run["status"], run["conclusion"]) != (
            failed_run, 1, WORKFLOW, "main", commit, hzlib.CORE, hzlib.CORE, "completed", "failure") or run["event"] not in {"push", "workflow_dispatch"}:
        raise Refuse("failed run does not match the canonical first protected-main release-tag invocation")
    jobs = rejection.paginated(f"repos/{hzlib.CORE}/actions/runs/{failed_run}/attempts/1/jobs", "jobs")
    if (sum(job["name"] == "Tag the release" and job["conclusion"] == "success" for job in jobs) != 1
            or not any(job["name"].startswith("publish / ") and job["conclusion"] == "failure" for job in jobs)):
        raise Refuse("the tag job did not complete before a failed canonical Publish job")
    on_protected_main(commit)


def republishable(commit: str, failed_run: int, attempt: int) -> None:
    """The run that tagged `commit` ended at exactly `attempt` with a failed Publish job, and Core still signs another attempt."""
    run = sole_producer(commit, failed_run)
    if (run["id"], run["run_attempt"], run["path"], run["head_branch"], run["head_sha"], run["repository"]["full_name"],
            run["head_repository"]["full_name"], run["status"]) != (
            failed_run, attempt, WORKFLOW, "main", commit, hzlib.CORE, hzlib.CORE, "completed") or run["conclusion"] not in RERUNNABLE \
            or run["event"] not in {"push", "workflow_dispatch"}:
        raise Refuse("the failed run is not the ended protected-main Release tag run of the tagged commit at the observed attempt")
    attempts = [rejection.paginated(f"repos/{hzlib.CORE}/actions/runs/{failed_run}/attempts/{n}/jobs", "jobs") for n in range(1, attempt + 1)]
    if not any(job["name"] == "Tag the release" and job["conclusion"] == "success" for jobs in attempts for job in jobs):
        raise Refuse("the Release tag run did not make the tag")
    if not any(job["name"].startswith("publish / ") and job["conclusion"] in RERUNNABLE for job in attempts[-1]):
        raise Refuse("no Publish job of the Release tag run failed")
    on_protected_main(commit)


def sole_producer(commit: str, failed_run: int) -> Any:
    """The row of `failed_run`, the only Release tag run of the commit that did anything."""
    path = f"repos/{hzlib.CORE}/actions/workflows/release-tag.yml/runs?head_sha={commit}"
    rows = rejection.paginated(path, "workflow_runs")
    # A protected-main push of the release commit always starts one release-tag run, and an operator dispatch on an
    # existing tag answers "Already tagged" without publishing. Those no-op runs are allowed beside the one producer:
    # each must be completed, never failed, and must not have run any Publish job.
    producers: list[Any] = []
    others: list[Any] = []
    for row in rows:
        (producers if row["id"] == failed_run else others).append(row)
    if len(producers) != 1:
        raise Refuse("the tagged commit does not have a unique original release-tag run")
    for row in others:
        if row["status"] != "completed" or row["conclusion"] not in {"success", "skipped"}:
            raise Refuse("another release-tag run of the tagged commit is active or failed")
        other_jobs = rejection.paginated(f"repos/{hzlib.CORE}/actions/runs/{row['id']}/attempts/1/jobs", "jobs")
        if any(job["name"].startswith("publish / ") and job["conclusion"] not in {"skipped", None} for job in other_jobs):
            raise Refuse("another release-tag run of the tagged commit ran Publish")
    return producers[0]


def on_protected_main(commit: str) -> None:
    branch = rejection.api(f"repos/{hzlib.CORE}/branches/main")
    if branch["name"] != "main" or branch["protected"] is not True:
        raise Refuse("cannot verify protected Core main")
    ancestry = rejection.api(f"repos/{hzlib.CORE}/compare/{commit}...{branch['commit']['sha']}")
    if ancestry["status"] not in {"ahead", "identical"} or ancestry["merge_base_commit"]["sha"] != commit:
        raise Refuse("tagged release commit is outside protected main")


def untagged_producer(merge: str, failed_run: int) -> None:
    """The merge's one Release tag run ended without success before any tag: no Tag job passed, no Publish job ran."""
    rows = rejection.paginated(f"repos/{hzlib.CORE}/actions/workflows/release-tag.yml/runs?head_sha={merge}", "workflow_runs")
    if len(rows) != 1 or rows[0]["id"] != failed_run:
        raise Refuse("the release merge does not have exactly one Release tag run, the recorded one")
    run = rows[0]
    if (run["id"], run["run_attempt"], run["path"], run["head_branch"], run["head_sha"], run["repository"]["full_name"],
            run["head_repository"]["full_name"], run["status"], run["event"]) != (
            failed_run, 1, WORKFLOW, "main", merge, hzlib.CORE, hzlib.CORE, "completed", "push") or run["conclusion"] not in TERMINAL_UNSUCCESSFUL:
        raise Refuse("the Release tag run is not the ended, unsuccessful first push run of the release merge on protected main")
    jobs = rejection.paginated(f"repos/{hzlib.CORE}/actions/runs/{failed_run}/attempts/1/jobs", "jobs")
    if any(job["name"] == "Tag the release" and job["conclusion"] == "success" for job in jobs):
        raise Refuse("the Release tag run of the merge tagged it")
    if any(job["name"].startswith("publish / ") and job["conclusion"] not in {"skipped", None} for job in jobs):
        raise Refuse("the Release tag run of the merge ran Publish")
    on_protected_main(merge)


def quiet(version: str) -> None:
    for repo, producers in ((hzlib.CORE, {"release-tag.yml", "publish.yml", "release-chain.yml", "release-tail.yml", "pypi.yml", "acceptance.yml"}),
                            (hzlib.PLUGINS, {"compose.yml"})):
        for status in ACTIVE:
            rows = rejection.paginated(f"repos/{repo}/actions/runs?status={status}", "workflow_runs")
            for row in rows:
                workflow = row["path"].removeprefix(".github/workflows/")
                if workflow in producers:
                    branch = row["head_branch"]
                    if (workflow in {"pypi.yml", "publish.yml", "acceptance.yml"}
                            and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", branch) and branch != f"v{version}"):
                        continue
                    if workflow == "acceptance.yml" and row.get("event") == "pull_request":
                        continue  # a pull request's own check: it publishes nothing and is no release acceptance
                    if workflow == "acceptance.yml":
                        title = row["display_title"].split()
                        if len(title) >= 2 and title[0] == "Acceptance" and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", title[1]) and title[1] != version:
                            continue
                    if workflow == "release-tail.yml" and re.fullmatch(r"Release tail v[0-9]+\.[0-9]+\.[0-9]+", row["display_title"]) and row["display_title"] != f"Release tail v{version}":
                        continue
                    # A scheduled compose or manual release can select its version after the run starts.
                    raise Refuse(f"active {repo} producer {row['id']} prevents an unambiguous recovery observation")
    runs = rejection.paginated(f"repos/{hzlib.CORE}/actions/workflows/acceptance.yml/runs", "workflow_runs")
    for run in runs:
        title = run["display_title"].split()
        if run["head_branch"] == f"v{version}" or title[:2] == ["Acceptance", version]:
            raise Refuse("a Core acceptance run already exists for this version")


def verify(version: str, tag_object: str, commit: str, failed_run: int) -> None:
    if (not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version)
            or any(not re.fullmatch(r"[0-9a-f]{40}", pin) for pin in (tag_object, commit)) or failed_run < 1):
        raise Refuse("expected an exact version, annotated tag object, peeled commit and positive failed run")
    try:
        surfaces(f"v{version}", tag_object, commit)
        failed_producer(commit, failed_run)
        runner.verify_drop_unpublished_on_pypi(version)
        quiet(version)
        surfaces(f"v{version}", tag_object, commit)
    except runner.Stop as exc:
        raise Refuse("PyPI did not verify absence of the exact version") from exc
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise Refuse("unpublished recovery evidence incomplete or unavailable") from exc


def verify_republish(version: str, tag_object: str, commit: str, failed_run: int, attempt: int) -> None:
    """A tagged release candidate that no surface has, whose own Release tag run ended with a failed Publish at `attempt`:
    the tag is the same object on the same commit before and after every other probe, and nothing else produces it."""
    if (not re.fullmatch(UNTAGGED_VERSION, version) or any(not re.fullmatch(r"[0-9a-f]{40}", pin) for pin in (tag_object, commit))
            or failed_run < 1 or not 1 <= attempt < MAX_ATTEMPTS):
        raise Refuse("expected an exact version, annotated tag object, peeled commit, positive failed run and an attempt Core may repeat")
    try:
        surfaces(f"v{version}", tag_object, commit)
        republishable(commit, failed_run, attempt)
        runner.verify_drop_unpublished_on_pypi(version)
        quiet(version)
        surfaces(f"v{version}", tag_object, commit)
    except runner.Stop as exc:
        raise Refuse("PyPI did not verify absence of the exact version") from exc
    except (KeyError, TypeError, AttributeError, ValueError, IndexError) as exc:
        raise Refuse("republish evidence incomplete or unavailable") from exc


def verify_untagged(version: str, merge: str, failed_run: int) -> None:
    """A merged release PR whose Release tag run ended without success before any tag existed: nothing is published,
    the tag is absent (before and after every other probe), and nothing else produces this version."""
    if not re.fullmatch(UNTAGGED_VERSION, version) or not re.fullmatch(r"[0-9a-f]{40}", merge) or failed_run < 1:
        raise Refuse("expected an exact version, a full release merge and a positive failed run")
    try:
        surfaces(f"v{version}", "", merge)
        untagged_producer(merge, failed_run)
        runner.verify_drop_unpublished_on_pypi(version)
        quiet(version)
        surfaces(f"v{version}", "", merge)
    except runner.Stop as exc:
        raise Refuse("PyPI did not verify absence of the exact version") from exc
    except (KeyError, TypeError, AttributeError, ValueError, IndexError) as exc:
        raise Refuse("untagged recovery evidence incomplete or unavailable") from exc
