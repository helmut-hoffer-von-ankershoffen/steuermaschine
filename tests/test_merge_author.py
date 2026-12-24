"""No commit that GitHub makes for sm shows a private address (steuermaschine.github.author).

GitHub writes the account's main address into a merge whose call names no other. So this goes over every call in the
repository: `gh pr merge` in code, in scripts and workflows, and in a command that is printed for a person to run, and
the API calls that merge or commit. A new one without an author address is red here.
"""

from __future__ import annotations

import ast
import re
import subprocess
import time
from pathlib import Path

import pytest

from steuermaschine.github import GitHub, ProviderError
from steuermaschine.github.author import SETTING, checked, explained, masked
from steuermaschine.github.testing import FakeGh
from steuermaschine.protocols import Result

ROOT = Path(__file__).resolve().parents[1]
NOREPLY = "123+someone@users.noreply.github.com"
PRIVATE = "someone@example.com"

NAMED = ("--author-email", "--disable-auto")
TYPED = re.compile(r"\bpr merge\b[^`\n]*\s(?:--(?:squash|merge|rebase|auto|match-head-commit)|-[smr])\b")
TYPED_UPDATE = re.compile(r"\bgh pr update-branch\s+[^\s`,;.)]")
# In GraphQL: the calls that take an address, and those that commit and take none.
TAKES = re.compile(r"\b(?:mergePullRequest|mergeBranch|enablePullRequestAutoMerge)\s*\(")
TAKES_NONE = re.compile(r"\b(?:updatePullRequestBranch|enqueuePullRequest|createCommitOnBranch|revertPullRequest)\s*\(")
# In REST: no address can be given. `git/commits` and `contents` take one as a field.
REST = re.compile(r"/(?:merge|merges|merge-upstream|update-branch)$")
FIELD = re.compile(r"(?:^|/)(?:git/commits$|contents/)")
# What makes an API call a write: its method, in any spelling, or a field without a method (`gh` then sends POST itself).
METHOD = re.compile(r"(?:-X|--method)[= ]?(\w*)")
FIELDS = re.compile(r"(?:-f|-F|--field|--raw-field|--input)(?:$|=)")
WRITES = {"POST", "PUT", "PATCH", "DELETE"}
# The same in a script or a workflow: one `gh api` or `curl` command and the route in it.
API = re.compile(r"\b(?:gh api|curl)\b.*")
ROUTE = re.compile(r"[^\s\"'`]*/[^\s\"'`]*")
SHELL_WRITE = re.compile(r"(?:-X|--method|--request)[= ]?[\"']?(?:POST|PUT|PATCH|DELETE)\b|\s(?:-f|-F|-d|--field|--raw-field|--input|--data(?:-\w+)?|--json)[ =]")
SHELL_READ = re.compile(r"(?:-X|--method|--request)[= ]?[\"']?GET\b")

UNNAMED, NO_UPDATE = "a `pr merge` without --author-email", "update-branch takes no author address"
NO_REST, NO_FIELD = "this REST call takes no author address", "a commit without author[email]"
NO_EMAIL, NO_GRAPHQL = "a GraphQL merge without authorEmail", "this GraphQL call takes no author address"


def said(node: ast.AST, names: dict[str, str] | None = None) -> str | None:
    """A string as the code writes it, with `{}` for what it fills in; of a name the string it was given; else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(part.value) if isinstance(part, ast.Constant) else "{}" for part in node.values)
    return (names or {}).get(node.id) if isinstance(node, ast.Name) else None


def named_strings(tree: ast.AST) -> dict[str, str]:
    """NAME = "a string", anywhere in the file; of several the one that merges."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) or node.value is None or (text := said(node.value)) is None:
            continue
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Name) and not REST.search(found.get(target.id, "")):
                found[target.id] = text
    return found


def items(node: ast.AST) -> list[ast.AST]:
    """The arguments of a call or the members of a list, also of one put together with `+`."""
    if isinstance(node, ast.BinOp):
        return items(node.left) + items(node.right) if isinstance(node.op, ast.Add) else []
    return list(node.args if isinstance(node, ast.Call) else node.elts) if isinstance(node, ast.Call | ast.List | ast.Tuple) else []


def writes(words: list[str]) -> bool:
    """Whether an API call with these WORDS changes something."""
    methods = [found.group(1) or after for word, after in zip(words, [*words[1:], ""], strict=False) if (found := METHOD.fullmatch(word))]
    methods += [word for word in words if word.upper() in WRITES]
    return any(m.upper() in WRITES for m in methods) if methods else any(FIELDS.match(word) for word in words)


def faults(source: str) -> list[tuple[int, str]]:
    """(line, what) of every call in SOURCE that lets GitHub choose the author of a commit."""
    tree = ast.parse(source)
    names = named_strings(tree)
    joined = {id(side) for node in ast.walk(tree) if isinstance(node, ast.BinOp) for side in (node.left, node.right)}
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        text = said(node) or ""
        found += [(node.lineno, what) for _, what in graphql(text) + commands(text)] if text else []
        parts = items(node) if id(node) not in joined else []
        if not parts:
            continue
        own = [said(part, names) for part in parts]
        words = [text for child in ast.walk(node) if (text := said(child, names)) is not None]
        pairs = [own[n : n + 2] for n in range(len(own) - 1)]
        command = isinstance(node, ast.BinOp) or own[0] == "gh"  # `("pr", "merge")` alone only compares
        for pair, fault in ((["pr", "merge"], UNNAMED), (["pr", "update-branch"], NO_UPDATE)):
            if pair in pairs and (command or len(own) > pairs.index(pair) + 2) and not (fault == UNNAMED and set(NAMED) & set(words)):
                found.append((node.lineno, fault))
        if writes(words):
            routes = [word for word in own if word and "/" in word]
            if any(REST.search(word) for word in routes):
                found.append((node.lineno, NO_REST))
            if any(FIELD.search(word) for word in routes) and not any("author" in word for word in words):
                found.append((node.lineno, NO_FIELD))
    return sorted(set(found))


def graphql(text: str) -> list[tuple[int, str]]:
    """The GraphQL calls in TEXT that name no author, by the character where each begins."""
    begins = [call.start() for call in TAKES.finditer(text)]
    found = [(at, NO_EMAIL) for n, at in enumerate(begins) if "authorEmail" not in text[at : (*begins, len(text))[n + 1]]]
    return found + [(call.start(), NO_GRAPHQL) for call in TAKES_NONE.finditer(text)]


def commands(text: str) -> list[tuple[int, str]]:
    """The commands in TEXT, by line, that merge without an address or by a call that takes none."""
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        if TYPED.search(line) and not any(name in line for name in NAMED):
            found.append((n, UNNAMED))
        if TYPED_UPDATE.search(line):
            found.append((n, NO_UPDATE))
        for call in API.findall(line):
            if SHELL_WRITE.search(call) and not SHELL_READ.search(call):
                routes = [route.rstrip("/") for route in ROUTE.findall(call)]
                found += [(n, NO_REST)] if any(REST.search(route) for route in routes) else []
                found += [(n, NO_FIELD)] if any(FIELD.search(route) for route in routes) and "author" not in call else []
    return found


def typed_faults(text: str) -> list[tuple[int, str]]:
    """The same for a script, a workflow or a document; a command may go on after a backslash."""
    whole = re.sub(r"\\\n\s*", " ", text)
    return sorted({*commands(whole), *((whole.count("\n", 0, at) + 1, what) for at, what in graphql(whole))})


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
    'gh("api", f"repos/{r}/merges", "-f", "base=x", "-f", "head=y")',
    'gh("api", f"repos/{r}/git/commits", "-f", "message=m", "-f", "tree=t")',
    'gh("api", f"repos/{r}/merges", "--input", "-")',
    'gh("api", "--method=PUT", f"repos/{r}/pulls/{n}/merge")',
    'gh("api", "-XPUT", f"repos/{r}/pulls/{n}/update-branch")',
    'def f():\n    route = f"repos/{r}/pulls/{n}/merge"\n    gh("api", "-X", "PUT", route)',
    'run(["gh", "pr", "merge"] + rest)',
    'run(["gh", "pr", "merge", str(n)] + ["--squash"] + more)',
    'run(["gh", "pr", "merge", *rest])',
    'print(f"gh pr update-branch {n} -R {repo}")',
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
    'gh("api", f"repos/{r}/pulls/{n}/merge")',
    'gh("api", "-X", "GET", f"repos/{r}/contents/{path}", "-f", "ref=main")',
    'gh("api", "--method=GET", f"repos/{r}/contents/{path}", "-f", "ref=main")',
    'run(["gh", "pr", "merge"] + rest + ["--author-email", author])',
    'print("instead of `gh pr update-branch`.")',
    'print("a failed `gh pr merge` is read back")',
])
def test_what_names_an_author_or_merges_nothing_is_not(call):
    assert faults(call) == []


@pytest.mark.parametrize("text", [
    'gh pr merge "$url" --squash \\\n  --auto\n',
    "run: gh pr merge 1 --merge",
    "run: gh pr update-branch 7",
    "gh api -X PUT repos/$REPO/pulls/$PR/merge -f merge_method=squash",
    'gh api "repos/$REPO/merges" \\\n  -f base=main -f head=x',
    "gh api --method=PUT repos/o/r/pulls/7/update-branch",
    "gh api repos/o/r/git/commits -f message=m -f tree=t",
    'curl -sf -X PUT "https://api.github.com/repos/o/r/pulls/7/merge"',
    'curl -d @body.json "https://api.github.com/repos/o/r/merges"',
    "gh api graphql -f query='\nmutation($pr: ID!) {\n  mergePullRequest(input: {pullRequestId: $pr}) { clientMutationId }\n}'",
    "gh api graphql -f query='mutation { updatePullRequestBranch(input: {pullRequestId: $pr}) { clientMutationId } }'",
])
def test_a_script_or_a_workflow_that_forgets_it_is_red(text):
    assert typed_faults(text)


@pytest.mark.parametrize("text", [
    f'gh pr merge "$url" --squash \\\n  --author-email {NOREPLY}\n',
    "gh pr merge N --disable-auto",
    "gh api repos/o/r/pulls/7/merge",
    "gh api -X GET repos/o/r/contents/x -f ref=main",
    "gh api repos/o/r/git/commits -f message=m -f 'author[email]=x'",
    "gh api graphql -f query='mutation {\n  mergeBranch(input: {base: $base,\n    authorEmail: $email}) { clientMutationId } }'",
    "curl -sf https://api.github.com/repos/o/r/merges",
])
def test_a_script_that_names_it_or_only_reads_is_not(text):
    assert typed_faults(text) == []


def test_the_line_of_a_fault_is_named():
    assert typed_faults("one\ntwo\ngh pr update-branch 7\n") == [(3, NO_UPDATE)]
    assert faults('x = 1\n\ngh("pr", "update-branch", n)\n') == [(3, NO_UPDATE)]


@pytest.mark.parametrize("words", ["GraphQL: Invalid email address (mergePullRequest)", "invalid email address"])
def test_a_refused_address_names_the_setting(words):
    assert explained(words) == f"{words}: the account takes it once {SETTING} is on" == explained(explained(words))
    assert "Keep my email addresses private" in SETTING


def test_other_words_stay_and_no_private_address_is_repeated():
    assert explained("Base branch was modified") == "Base branch was modified"
    assert explained(f"no user {PRIVATE}, but {NOREPLY}") == "no user [address], but [address]"


@pytest.mark.parametrize("address", ["someone%40example.com", "someone@localhost", r"someone\u0040mail.example.com"])
def test_an_address_in_another_form_is_not_repeated_either(address):
    """Review S12: as a link writes it, without a domain, and as it stands in an answer that is no readable JSON."""
    assert explained(f"no user {address}.") == "no user [address]."


@pytest.mark.parametrize("words", ["heinzel@localhosts", "o/r#7@main", "100%4", "@someone may not merge this"])
def test_what_is_no_address_stays(words):
    assert masked(words) == words


@pytest.mark.parametrize("words", [f"{PRIVATE}+{NOREPLY}", f"{PRIVATE}{NOREPLY}", f"someone@localhost-{PRIVATE}"])
def test_no_address_stays_behind_another_one_in_the_same_word(words):
    assert masked(f"no user {words}, sorry") == "no user [address], sorry"


@pytest.mark.parametrize("word", ["a", "a.", "a@", "a@b.c", "a@b.c+", "a%40", "x.y-z@"])
def test_a_long_word_is_read_once(word):
    """Review S13: one word of 40,000 characters took 5.3 s, 64 times as long as one of an eighth. Eight times is what it may take."""
    def cost(length: int) -> float:
        words, spent = (word * length)[:length], []
        for _ in range(7):
            begun = time.perf_counter()
            masked(words)
            spent.append(time.perf_counter() - begun)
        return min(spent)

    assert cost(40_000) < 24 * cost(5_000)


def test_the_forge_shows_no_half_address():
    """Review S11: the reason is cut at 240 characters, here at each character of the address."""
    for before in range(235 - len(PRIVATE), 241):
        fake = FakeGh().on("config user.email", f"{NOREPLY}\n").on("pr merge", Result(1, "", f"{'0' * before} {PRIVATE} may not merge"))
        with pytest.raises(ProviderError) as refused:
            GitHub(fake, "o/r").merge(12, "a" * 40)
        assert not any(part in str(refused.value) for part in ("@", "some", "example")), before


def test_the_forge_says_what_to_switch_on_when_github_refuses_the_address():
    fake = FakeGh().on("config user.email", f"{NOREPLY}\n").on("pr merge", Result(1, "", "GraphQL: Invalid email address (mergePullRequest)"))
    with pytest.raises(ProviderError, match=r"PR 12 was not merged: .*Invalid email address.*Keep my email addresses private"):
        GitHub(fake, "o/r").merge(12, "a" * 40)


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
