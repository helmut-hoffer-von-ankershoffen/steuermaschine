"""No commit that GitHub makes for sm shows a private address (steuermaschine.github.author).

GitHub writes the account's main address into a merge whose call names no other. So this goes over every call in the
repository: `gh pr merge` in code, in scripts and workflows, and in a command that is printed for a person to run, and
the API calls that merge or commit. A new one without an author address is red here.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

from steuermaschine.github import GitHub, ProviderError
from steuermaschine.github.author import checked
from steuermaschine.github.testing import FakeGh
from steuermaschine.protocols import Result

ROOT = Path(__file__).resolve().parents[1]
NOREPLY = "123+someone@users.noreply.github.com"
PRIVATE = "someone@example.com"

NAMED = ("--author-email", "--disable-auto")
TYPED = re.compile(r"\bpr merge\b[^`\n]*\s(?:--(?:squash|merge|rebase|auto|match-head-commit)|-[smr])\b")
# In GraphQL: the calls that take an address, and those that commit and take none.
TAKES = re.compile(r"\b(?:mergePullRequest|mergeBranch|enablePullRequestAutoMerge)\s*\(")
TAKES_NONE = re.compile(r"\b(?:updatePullRequestBranch|enqueuePullRequest|createCommitOnBranch|revertPullRequest)\s*\(")
# In REST: no address can be given. `git/commits` and `contents` take one as a field.
REST = re.compile(r"/(?:merge|merges|merge-upstream|update-branch)$")
FIELD = re.compile(r"(?:^|/)(?:git/commits$|contents/)")
WRITES = {"POST", "PUT", "PATCH", "DELETE"}


def said(node: ast.AST) -> str | None:
    """A string as the code writes it, with `{}` for what it fills in; None for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(part.value) if isinstance(part, ast.Constant) else "{}" for part in node.values)
    return None


def words_of(node: ast.Call | ast.List | ast.Tuple) -> list[str]:
    """The strings of a call or a list in their order, with those of its own arguments (`*("-f", ...)`, `fields={...}`)."""
    return [text for child in ast.walk(node) if (text := said(child)) is not None]


def faults(source: str) -> list[tuple[int, str]]:
    """(line, what) of every call in SOURCE that lets GitHub choose the author of a commit."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call | ast.List | ast.Tuple):
            own = [said(item) for item in (node.args if isinstance(node, ast.Call) else node.elts)]
            words = words_of(node)
            at = next((n for n in range(len(own) - 1) if own[n : n + 2] == ["pr", "merge"]), None)
            if at is not None and len(own) > at + 2 and not set(NAMED) & set(words):
                found.append((node.lineno, "pr merge without --author-email"))
            if ["pr", "update-branch"] in [own[n : n + 2] for n in range(len(own) - 2)]:
                found.append((node.lineno, "update-branch takes no author address"))
            if WRITES & {word.upper() for word in words} and (route := next((word for word in own if word), "")) != "":
                routes = [word for word in own if word and "/" in word] or [route]
                if any(REST.search(word) for word in routes):
                    found.append((node.lineno, "this REST call takes no author address"))
                if any(FIELD.search(word) for word in routes) and not any("author" in word for word in words):
                    found.append((node.lineno, "a commit without author[email]"))
        text = said(node) or ""
        if TYPED.search(text) and not any(name in text for name in NAMED):
            found.append((node.lineno, "a `pr merge` command without --author-email"))
        if TAKES.search(text) and "authorEmail" not in text:
            found.append((node.lineno, "a GraphQL merge without authorEmail"))
        if TAKES_NONE.search(text):
            found.append((node.lineno, "this GraphQL call takes no author address"))
    return sorted(set(found))


def typed_faults(text: str) -> list[tuple[int, str]]:
    """The same for a script, a workflow or a document, line by line; a command may go on after a backslash."""
    lines = re.sub(r"\\\n\s*", " ", text).splitlines()
    return [(n, "a `pr merge` command without --author-email") for n, line in enumerate(lines, 1)
            if TYPED.search(line) and not any(name in line for name in NAMED)]


def test_every_merge_and_commit_on_github_names_its_author():
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60).stdout.split("\0")
    files = [name for name in listed if name and "/tests/" not in f"/{name}" and name != "CHANGELOG.md" and (ROOT / name).is_file()]
    found, merges = [], 0
    for name in files:
        try:
            text = (ROOT / name).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        merges += text.count("--author-email") + text.count("authorEmail")
        found += [f"{name}:{line}: {what}" for line, what in (faults(text) if name.endswith(".py") else typed_faults(text))]
    assert found == []
    assert merges >= 8, "the calls this test is about were not read"


@pytest.mark.parametrize("call", [
    'run(["gh", "pr", "merge", str(n), "-R", repo, "--squash"])',
    'gh("pr", "merge", n, "--auto", *more)',
    'gh("pr", "update-branch", n)',
    'gh("api", "--method", "PUT", f"repos/{r}/pulls/{n}/merge", "-f", "merge_method=squash")',
    'gh("api", "-X", "POST", f"repos/{r}/merges", "-f", "base=x")',
    'api("git/commits", method="POST", fields={"message": m, "tree": t})',
    'gh("api", "-X", "PUT", f"repos/{r}/contents/{path}", "-f", "message=m")',
    'print(f"gh pr merge {n} -R {repo} --merge --match-head-commit {head}")',
    'Q = "mutation { mergePullRequest(input: {pullRequestId: $pr}) { clientMutationId } }"',
    'Q = "mutation { mergeBranch(input: {base: $base}) { clientMutationId } }"',
    'Q = "mutation { updatePullRequestBranch(input: {pullRequestId: $pr}) { clientMutationId } }"',
])
def test_a_new_call_that_forgets_the_author_is_red(call):
    assert faults(call)


@pytest.mark.parametrize("call", [
    'run(["gh", "pr", "merge", str(n), "--squash", "--author-email", author])',
    'gh("pr", "merge", n, "-R", repo, "--disable-auto")',
    'WRITES = {("pr", "merge"), ("pr", "update-branch")}',
    'args[:2] == ("pr", "merge")',
    'api("git/commits", method="POST", fields={"message": m, "author[email]": e})',
    'gh("api", f"repos/{r}/contents/{path}?ref=main")',
    'gh("api", f"repos/{r}/git/commits/{sha}")',
    'print("a failed `gh pr merge` is read back")',
])
def test_what_names_an_author_or_merges_nothing_is_not(call):
    assert faults(call) == []


def test_a_script_is_read_too():
    assert typed_faults('gh pr merge "$url" --squash \\\n  --auto\n') and typed_faults("run: gh pr merge 1 --merge")
    assert not typed_faults(f'gh pr merge "$url" --squash \\\n  --author-email {NOREPLY}\n') and not typed_faults("gh pr merge N --disable-auto")


@pytest.mark.parametrize("address", [NOREPLY, "someone@users.noreply.github.com", "1+some-bot[bot]@users.noreply.github.com", f"{NOREPLY}\n"])
def test_a_noreply_address_is_taken(address):
    assert checked(address, "x") == (address.strip(), "")


@pytest.mark.parametrize("address", ["", " \n", PRIVATE, f"{NOREPLY}.example.com", f"{PRIVATE} {NOREPLY}", "@users.noreply.github.com", "noreply@github.com"])
def test_any_other_is_refused_and_not_repeated(address):
    author, why = checked(address, "`git config user.email`")
    assert author == "" and why.startswith("`git config user.email` is n")
    assert PRIVATE not in why and "ID+LOGIN@users.noreply.github.com" in why


@pytest.mark.parametrize("answer", [Result(1, "", ""), Result(0, "", ""), Result(0, f"{PRIVATE}\n", "")])
def test_the_forge_merges_nothing_without_one(answer):
    fake = FakeGh().on("config user.email", answer).on("pr merge", "")
    with pytest.raises(ProviderError, match=r"PR 12 was not merged: `git config user.email` is n") as refused:
        GitHub(fake, "o/r").merge(12, "a" * 40)
    assert not fake.writes() and PRIVATE not in str(refused.value)
