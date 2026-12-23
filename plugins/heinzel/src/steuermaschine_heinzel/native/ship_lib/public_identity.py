"""Refuse private terms in what a push publishes before a push or PR mutation: committed identities, messages, the names of the
files and their contents, binary ones too. The commit hook looks at the same, but only where it is installed (23 Dec 2026: two
coverage files with a person's name in their names were committed in a clone without hooks)."""

import re
from pathlib import Path

from steuermaschine.config import child_environment
from steuermaschine.engine import Refuse
from steuermaschine.github import Gh
from steuermaschine.native import NativeRuntime
from steuermaschine.protocols import BinaryCommands

from ...confidentiality import load_terms, patterns
from ..queue_lib import hzlib
from ..raw_transfer import OID, GitObjects, commit_findings, file_findings


def _reader(rt: NativeRuntime, worktree: Path) -> tuple[GitObjects, list[re.Pattern[str]]]:
    env = child_environment()
    if configured := rt.settings.get("preflight_terms_file"):
        env["CONFIDENTIAL_TERMS_FILE"] = str(configured)
    try:
        terms = load_terms(env)
        compiled = patterns(terms)
    except (OSError, UnicodeError, IndexError):
        raise Refuse("The configured confidentiality policy could not be read.") from None
    if not terms:
        raise Refuse("No confidential terms are configured; set preflight_terms_file.")
    commands = rt.providers.commands
    if not isinstance(commands, BinaryCommands):
        raise Refuse("The process provider cannot read literal Git bytes.")
    git = GitObjects(commands, worktree)
    if git.read("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise Refuse("A full local repository is required for push metadata checks.")

    return git, compiled


def public(rt: NativeRuntime, git: GitObjects) -> bool:
    """Whether the files may be seen by anybody: always, unless GitHub says that the repository is not public."""
    try:
        url = git.read("remote", "get-url", "origin").decode().strip()
    except Refuse:
        return True
    slug = re.sub(r"^.*github\.com[:/]", "", url).removesuffix(".git")
    info, _ = Gh(rt.providers.commands).try_json(["api", "--hostname", "github.com", f"repos/{slug}"]) if re.fullmatch(r"[\w.-]+/[\w.-]+", slug) else (None, "")
    return not (isinstance(info, dict) and info.get("visibility") in ("private", "internal"))


def files(rt: NativeRuntime, git: GitObjects, head: str, base: str, terms: list[re.Pattern[str]]) -> list[str]:
    return [f"confidential: {where}; correct the commit itself before pushing" for where in (file_findings(git, head, base, terms) if public(rt, git) else [])]


def check_update(rt: NativeRuntime, worktree: Path, head: str, published: str, main: str) -> None:
    """Check every commit the update introduces beyond the already published PR and fetched main."""
    if not all(OID.fullmatch(sha.encode()) for sha in (head, published, main)):
        raise Refuse("The PR update range could not be verified.")
    git, terms = _reader(rt, worktree)
    commits = git.ids(head, f"^{published}", f"^{main}", "--")
    ident = f"{hzlib.OWNER} <{hzlib.OWNER_EMAIL}>".encode()
    for sha in commits:
        identities = git.read("show", "-s", "--format=%an <%ae>%x00%cn <%ce>", sha).removesuffix(b"\n")
        if identities.split(b"\x00") != [ident, ident]:
            raise Refuse("An outgoing PR update commit lacks the project's public author or committer; nothing was pushed.")
    if commit_findings(git, commits, terms):
        raise Refuse("An outgoing PR update commit contains restricted metadata or message text; nothing was pushed.")
    if found := files(rt, git, head, main, terms):
        raise Refuse(f"{'; '.join(found[:5])}; nothing was pushed.")


def check(rt: NativeRuntime, worktree: Path, ref: str) -> tuple[list[str], int]:
    """Inspect the local proposed branch, not the already published PR commit list.

    Public main ancestry is excluded; every other commit, including merge sides and
    commits whose changes were reverted, is scanned. No CI-only identity exception.
    """
    git, compiled = _reader(rt, worktree)

    def resolve(name: str) -> str:
        raw = git.read("rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}").strip()
        if not OID.fullmatch(raw):
            raise Refuse("The proposed push range could not be resolved.")
        return raw.decode("ascii")

    if not OID.fullmatch(ref.encode()) and not ref.startswith("refs/heads/"):
        ref = f"refs/heads/{ref}"
    head, base = resolve(ref), resolve("refs/remotes/origin/main")
    commits = git.ids(head, f"^{base}", "--")
    findings = commit_findings(git, commits, compiled)
    in_files = files(rt, git, head, base, compiled)
    if (resolve(ref), resolve("refs/remotes/origin/main")) != (head, base):
        raise Refuse("The proposed push range changed during metadata checks; retry.")
    return ([f"confidential: commit {f.index} {f.kind}, line {f.line}, rule {f.rule}; correct before pushing"
             for f in findings] + in_files, len(commits))
