"""Open one unpublished release's notes-only replacement, leaving its original receipt intact."""
import re
import tomllib

from steuermaschine.engine import Refuse

from .. import queue_hold
from ..queue_lib import edge, hzlib
from . import recovery_preflight, rejection, runner

QUERY = """query($owner:String!,$repo:String!,$branch:String!,$ref:String!,$pr:Int!){
 repository(owner:$owner,name:$repo){nameWithOwner main:ref(qualifiedName:"refs/heads/main"){target{oid}}
 branch:ref(qualifiedName:$ref){target{oid}} pullRequests(first:1,headRefName:$branch,baseRefName:"main",states:OPEN){totalCount}
 old:pullRequest(number:$pr){number merged mergeCommit{oid} title headRefName baseRefName isCrossRepository}}}"""


def local(work: str, version: str, old: str, base: str, head: str) -> None:
    def git(*args: str) -> str:
        result = edge.run(["git", "-C", work, *args], capture_output=True, text=True, check=False)
        if result.returncode:
            raise Refuse("cannot verify prepared release checkout")
        return str(result.stdout).strip()

    repo = hzlib.CORE
    origins = {f"https://github.com/{repo}", f"git@github.com:{repo}", f"ssh://git@github.com/{repo}"}
    for args in (["--all"], ["--push", "--all"]):
        if git("remote", "get-url", *args, "origin").removesuffix(".git") not in origins:
            raise Refuse("the release checkout must fetch and push only to official Core")
    runner._verify_checked_release_head(work, f"release/v{version}", head)
    if base == old or git("rev-list", "--parents", "-n", "1", head).split() != [head, base]:
        raise Refuse("release head must have exactly the corrected main as its sole parent")
    git("merge-base", "--is-ancestor", old, base)
    changes = git("diff", "--raw", "--no-renames", "--no-abbrev", base, head, "--")
    if not re.fullmatch(r":100644 100644 [a-f0-9]{40} [a-f0-9]{40} M\tCHANGELOG\.md", changes):
        raise Refuse("the replacement must change only the regular CHANGELOG.md")
    if tomllib.loads(git("show", f"{head}:pyproject.toml"))["project"]["version"] != version:
        raise Refuse("prepared project version differs from the recovery version")


def remote(version: str, old: str, original_pr: int, base: str, head: str, pushed: bool) -> None:
    branch = f"release/v{version}"
    owner, repo = hzlib.CORE.split("/")
    code, raw = hzlib.gh("api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}", "-f", f"repo={repo}",
                         "-f", f"branch={branch}", "-f", f"ref=refs/heads/{branch}", "-F", f"pr={original_pr}")
    if code:
        raise Refuse("cannot verify original release PR, current main and canonical branch")
    result = rejection.decode(raw)
    row = result["data"]["repository"]
    prior = row["old"]
    if (result.get("errors") or row["nameWithOwner"] != hzlib.CORE or row["main"]["target"]["oid"] != base
            or row["pullRequests"]["totalCount"] != 0 or row["branch"] != ({"target": {"oid": head}} if pushed else None)
            or (prior["number"], prior["merged"], prior["mergeCommit"]["oid"], prior["title"], prior["headRefName"], prior["baseRefName"], prior["isCrossRepository"])
            != (original_pr, True, old, f"chore(release): v{version}", branch, "main", False)):
        raise Refuse("release PR history, open candidates, protected base or prepared branch differs from recovery")


def open_candidate(work: str, version: str, tag_object: str, old: str, failed_run: int, original_pr: int, base: str, head: str,
                   apply: bool) -> int | None:
    if original_pr < 1 or any(not re.fullmatch(r"[0-9a-f]{40}", value) for value in (base, head)):
        raise Refuse("expected original PR, full corrected main and full release head")

    def guard(pushed: bool) -> None:
        local(work, version, old, base, head)
        recovery_preflight.verify(version, tag_object, old, failed_run)
        remote(version, old, original_pr, base, head, pushed)
        hold = queue_hold.current()
        if not hold or hold.excepted:
            raise Refuse("the replacement candidate needs an active queue hold with no PR exceptions")

    try:
        guard(False)
        if apply:
            return runner.publish_release_pr(work, f"v{version}", head, recovery_guard=guard, recovery_base=base)
        return None
    except (runner.Stop, KeyError, TypeError, ValueError) as exc:
        raise Refuse(f"recovery PR refused: {exc}" if isinstance(exc, runner.Stop) else "recovery PR evidence unavailable") from exc
