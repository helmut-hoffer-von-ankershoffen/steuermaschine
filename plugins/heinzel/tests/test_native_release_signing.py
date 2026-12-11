"""sm approves the macOS signing deployment only inside the owner's conditions."""

import pytest
from steuermaschine_heinzel.native.release_lib import signing

REPO = "o/core"
TAG = "v1.2.3"
MERGE, HEAD, TREE = "a" * 40, "b" * 40, "c" * 40


def facts():
    return {
        "run": {"id": 7, "path": signing.WORKFLOW, "head_sha": MERGE, "head_branch": "main",
                "head_repository": {"full_name": REPO}},
        "pending": [{"environment": {"id": 5, "name": signing.ENVIRONMENT}, "current_user_can_approve": True}],
        "pr": {"state": "MERGED", "baseRefName": "main", "headRefName": f"release/{TAG}", "headRefOid": HEAD,
               "mergeCommit": {"oid": MERGE}},
        "tagged": MERGE,
        "trees": (TREE, TREE),
        "candidate": {"id": 9, "run_number": 3, "head_sha": HEAD, "head_branch": f"release/{TAG}", "status": "completed",
                      "conclusion": "success", "head_repository": {"full_name": REPO}},
    }


def why(change):
    value = facts()
    change(value)
    return signing.mismatch(TAG, value["run"], value["pending"], value["pr"], value["tagged"], value["trees"],
                            value["candidate"], REPO)


def test_matching_facts_are_inside_the_authorization():
    assert why(lambda v: None) is None


@pytest.mark.parametrize("change", [
    lambda v: v["pr"].update(state="OPEN"),
    lambda v: v["pr"].update(headRefName="release/v9.9.9"),
    lambda v: v.update(tagged="d" * 40),
    lambda v: v["run"].update(head_sha="d" * 40),
    lambda v: v["run"].update(path=".github/workflows/other.yml"),
    lambda v: v["run"].update(head_repository={"full_name": "fork/core"}),
    lambda v: v.update(trees=(TREE, "d" * 40)),
    lambda v: v.update(trees=("", "")),
    lambda v: v.update(candidate=None),
    lambda v: v["candidate"].update(conclusion="failure"),
    lambda v: v["candidate"].update(status="in_progress"),
    lambda v: v["candidate"].update(head_sha="d" * 40),
    lambda v: v["pending"].append({"environment": {"id": 6, "name": "pypi"}, "current_user_can_approve": True}),
    lambda v: v["pending"][0].update(current_user_can_approve=False),
])
def test_anything_else_waits_for_a_person(change):
    assert why(change)


def drive(change=lambda v: None):
    value = facts()
    change(value)
    posts, said, told = [], [], set()

    def ghj(*args, default=None):
        if args[0] == "pr":
            return [value["pr"]]
        if "status=waiting" in args[1]:
            return {"workflow_runs": [value["run"]]}
        if args[1].endswith("pending_deployments"):
            return value["pending"]
        return {"workflow_runs": [value["candidate"]]}

    def gh(*args):
        if "-X" in args:
            posts.append(args)
            return 0, ""
        if args[1].endswith(f"commits/{TAG}"):
            return 0, value["tagged"] + "\n"
        return 0, value["trees"][0 if args[1].endswith(MERGE) else 1] + "\n"

    for _ in range(2):
        signing.approve_waiting(TAG, REPO, gh, ghj, said.append, told, lambda: "candidate.yml")
        if posts:
            break
    return posts, said


def test_the_matching_run_is_approved_for_the_signing_environment_only():
    posts, said = drive()
    assert len(posts) == 1
    assert f"repos/{REPO}/actions/runs/7/pending_deployments" in posts[0]
    assert "environment_ids[]=5" in posts[0] and "state=approved" in posts[0]
    assert "signing approved for run 7" in said[0]


def test_a_mismatch_posts_nothing_and_says_why_once():
    posts, said = drive(lambda v: v.update(tagged="d" * 40))
    assert posts == []
    assert said == ["signing run 7 waits for a person: the tag, the release merge and the run head differ"]


def test_a_replaced_tag_binds_the_merged_release_pr_it_is_on():
    """After `--replace-tag` two merged PRs share release/vX: the one whose merge carries the tag is the release."""
    old = {"state": "MERGED", "baseRefName": "main", "headRefName": f"release/{TAG}", "headRefOid": "e" * 40,
           "mergeCommit": {"oid": "f" * 40}}
    value = facts()
    posts, told, said = [], set(), []

    def ghj(*args, default=None):
        if args[0] == "pr":
            return [old, value["pr"]]  # the original first: GitHub's order is no binding
        if "status=waiting" in args[1]:
            return {"workflow_runs": [value["run"]]}
        if args[1].endswith("pending_deployments"):
            return value["pending"]
        return {"workflow_runs": [value["candidate"]]}

    def gh(*args):
        if "-X" in args:
            posts.append(args)
            return 0, ""
        if args[1].endswith(f"commits/{TAG}"):
            return 0, MERGE + "\n"
        return 0, TREE + "\n"

    signing.approve_waiting(TAG, REPO, gh, ghj, said.append, told, lambda: "candidate.yml")
    assert len(posts) == 1 and "signing approved for run 7" in said[0]
