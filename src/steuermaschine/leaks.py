"""The last look for credentials before commits leave this machine.

The commit hook scans what is staged, and only where it is installed; the CI scans after the push, when a public repository
has shown it already. So `pushing.push` asks here first, for every push of every repository: gitleaks, with the repository's own
configuration, over exactly the commits the remote does not have. gitleaks reads `git log -p`, and that leaves things out:

- a merge commit shows nothing: what somebody wrote while resolving a conflict, or amended into a merge, is in no other commit.
  So merges are read as git's `remerge` view, and a merge of three branches or more, which has none, against its first parent;
- a symlink that becomes a file, and a text file that an attribute calls binary, in the repository or in this clone: git shows
  them only when it is told to;
- the messages, files with zero bytes (their printable strings) and text in UTF-16: these are read from the objects themselves.

gitleaks says "no leaks" and exits 0 when git could not show it the commits (an unknown option, a git before 2.35). So a word of
trouble on its error output and a report that does not fit its exit code are a scan that did not happen. git may also end early
without a word: so each scan has a commit of its own that git shows last, and gitleaks must have found it (`Scan.last`). And
before a gitleaks and a git are trusted for the first time, they have to find an invented credential in every kind of commit,
each once (`prove`; remembered per version of both).

A finding stops the push, and so does a scan that did not happen. The value is never shown: gitleaks redacts it, and only the
commit, the file, the line and the rule are said.

`refusal` starts this module as a program of its own, because it reads bytes: `python -P -m steuermaschine.leaks SHA REMOTE`
prints {"found": [...], "failed": ""}. The approach is the one of Core's scripts/secret_scan.py.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .config import child_environment, state_home

SECONDS = 600
FOUND = 9  # gitleaks' exit code when it found something: its own default, 1, is also what an error ends with
SHOWN = 5
OVERRIDES = ("GITLEAKS_CONFIG", "GITLEAKS_CONFIG_TOML")  # another configuration than the repository's
VIEWS = ("--full-history --text --diff-filter=d --diff-merges=remerge", "--min-parents=3 --text --diff-filter=d --diff-merges=first-parent")
# Looks like a key and is none. Joined when the module runs: with a plus, Python writes the whole word into the .pyc file,
# and the scan of the folder in CI finds that.
INVENTED = "".join(("AKIA", "Q3ZXK7PLMN4VTB2C"))
LAST = "sm-last-commit"
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
# What is no trouble: gitleaks' own report, and git without the time to tell moved files from new ones; it then shows them in full.
CALM = re.compile(r"\b(?:INF\b|WRN leaks found: \d+$|WRN warning: exhaustive rename detection was skipped due to too many files\.$"
                  r"|WRN warning: you may want to set your (?:diff|merge)\.renameLimit variable to at least \d+ and retry the command\.$)")
STRINGS = re.compile(rb"[\x20-\x7e]{8,}")
Row = dict[str, Any]


class Failed(Exception):
    """The scan did not happen, so nobody can say that there is no credential."""


def refusal(run: Callable[..., Any], where: Path | str, sha: str, remote: str, env: Mapping[str, str]) -> str:
    """Why SHA must not be pushed from WHERE to REMOTE; '' after a scan that found nothing."""
    kept = {key: value for key, value in env.items() if key not in OVERRIDES and not key.startswith("GIT_")}
    done = run([sys.executable, "-P", "-m", "steuermaschine.leaks", sha, remote], cwd=str(where), timeout=SECONDS, env=kept)
    try:
        said = json.loads(done.out) if done.rc == 0 else None
        found, failed = (said["found"], said["failed"]) if isinstance(said, dict) else ([], f"exit {done.rc}")
        lines = [f"{row['commit'][:10]} {row['place']} ({row['rule']})" for row in found]
    except (ValueError, KeyError, TypeError):
        lines, failed = [], "its answer cannot be read"
    if failed:  # what the tools said is not repeated: it may hold a line of the commits
        return (f"the commits could not be scanned for credentials ({failed}); nothing was pushed. What is wrong shows, in {where}: "
                f"gitleaks git --redact --log-opts='{VIEWS[0]} {sha[:12]} --not --remotes={remote}' .")
    if not lines:
        return ""
    more = f" and {len(lines) - SHOWN} more" if len(lines) > SHOWN else ""
    return (f"{len(lines)} credential(s) in the commits to push: {', '.join(lines[:SHOWN])}{more}; nothing was pushed. Take it out of the commits themselves "
            f"(a later commit that removes it still publishes it), and renew it when it is real. A false alarm: add its fingerprint to .gitleaksignore "
            f"(the first is {found[0]['fingerprint']}); or write gitleaks:allow on its line before the commit")


# ---- the program ------------------------------------------------------------------------------------------------------


class Scan:
    """gitleaks and git in one repository, through the process runner."""

    def __init__(self, commands: Any, where: Path, env: Mapping[str, str]) -> None:
        self.commands, self.where, self.env = commands, where, dict(env)

    def git(self, *words: str, fails: bool = False) -> str:
        done = self.commands.run(["git", *words], cwd=str(self.where), timeout=SECONDS, env=self.env)
        if done.rc and not fails:
            raise Failed(f"git {words[0]} failed")
        return str(done.out)

    def gitleaks(self, *words: str) -> list[Row]:
        done = self.commands.run(["gitleaks", words[0], "--redact", "--no-banner", "--no-color", "--exit-code", str(FOUND), "--report-format", "json",
                                  "--report-path", "-", *words[1:]], cwd=str(self.where), timeout=SECONDS, env=self.env)
        if done.rc == 127:
            raise Failed("gitleaks is not installed: brew install gitleaks")
        said = [line for line in COLOUR.sub("", done.err).splitlines() if line.strip()]
        try:
            rows = json.loads(done.out) if done.rc in (0, FOUND) else None
        except ValueError:
            rows = None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows) or (done.rc == FOUND) != bool(rows) or not all(map(CALM.search, said)):
            raise Failed(f"gitleaks, or git below it, ended with {done.rc} and an error; it needs git 2.35 or later")
        return rows

    def last(self, folder: Path) -> tuple[list[str], dict[str, str]]:
        """(two commits with the invented credential that git shows after every other one, the environment that knows them).

        They are from 1970, and `git log` shows the newest first: when gitleaks has found the one of a view, git had shown it
        everything before. The second has three parents, for the view of the big merges. They are written into FOLDER, not into
        the repository."""
        own = self.git("rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
        env = {**self.env, "GIT_OBJECT_DIRECTORY": str(folder), "GIT_ALTERNATE_OBJECT_DIRECTORIES": own}
        who = {**env, **{f"GIT_{role}_{what}": "sm@localhost" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")},
               "GIT_AUTHOR_DATE": "@1 +0000", "GIT_COMMITTER_DATE": "@1 +0000"}

        def made(*words: str, text: str = "") -> str:
            rc, raw = self.commands.run_bytes(["git", *words], str(self.where), SECONDS, who, input=text.encode())
            if rc or not re.fullmatch(rb"[0-9a-f]{40,64}\n", raw):
                raise Failed(f"git {words[0]} failed")
            return str(raw.decode().strip())

        blob = made("hash-object", "-w", "--stdin", text=f'key = "{INVENTED}"\n')
        empty, full = made("mktree"), made("mktree", text=f"100644 blob {blob}\t{LAST}\n")
        parents = [word for name in ("a", "b", "c") for word in ("-p", made("commit-tree", empty, "-m", name))]
        return [made("commit-tree", full, "-m", LAST), made("commit-tree", full, *parents, "-m", LAST)], env

    def commits(self, revisions: list[str]) -> Iterator[Row]:
        """The credentials in the files of the commits REVISIONS names, as the options of `git log`."""
        with TemporaryDirectory(prefix="sm-leaks-") as folder:
            last, env = self.last(Path(folder))
            told = Scan(self.commands, self.where, env)
            for view, end in zip(VIEWS, last, strict=False):
                rows = told.gitleaks("git", f"--log-opts={' '.join([view, *last, *revisions])}", ".")
                if end not in {row["Commit"] for row in rows}:
                    raise Failed("gitleaks did not get to the last commit")
                yield from (self.row(row) for row in rows if row["Commit"] not in last)

    def row(self, found: Row) -> Row:
        commit, file = str(found["Commit"]), str(found["File"])
        if file.startswith("b/") and not self.git("ls-tree", "--name-only", commit, "--", file):
            file = file[2:]  # below git's note about a conflict gitleaks takes the path with git's prefix
        return {"commit": commit, "place": f"{file}:{found['StartLine']}", "rule": str(found["RuleID"]), "fingerprint": str(found["Fingerprint"])}

    def objects(self, revisions: list[str]) -> Iterator[tuple[str, str, bytes]]:
        """(object, its path or 'message', its text) of each message and each file git calls binary."""
        listed = [line.partition(" ") for line in self.git("rev-list", "--objects", *revisions).splitlines()]
        rc, raw = self.commands.run_bytes(["git", "cat-file", "--batch"], str(self.where), SECONDS, self.env, input="".join(f"{oid}\n" for oid, _, _ in listed).encode())
        at = 0
        for oid, _, path in listed:
            head, _, _ = raw[at:at + 200].partition(b"\n")
            words = head.split()
            if rc or len(words) != 3 or words[0].decode() != oid:
                raise Failed("git cat-file did not give every object")
            start, size = at + len(head) + 1, int(words[2])
            data, at = raw[start:start + size], start + size + 1
            if words[1] == b"commit":
                yield oid, "message", data.partition(b"\n\n")[2]
            elif words[1] == b"blob" and b"\0" in data:
                yield oid, path, b"\n".join([*STRINGS.findall(data), *(STRINGS.findall(data.replace(b"\0", b"")) if wide(data) else [])])

    def texts(self, revisions: list[str]) -> Iterator[Row]:
        """The credentials in messages and binary files, which `git log -p` does not show."""
        with TemporaryDirectory(prefix="sm-leaks-") as folder:
            names: dict[str, tuple[str, str]] = {}
            for oid, path, text in self.objects(revisions):
                names[f"{len(names)}.txt"] = oid, path
                (Path(folder) / f"{len(names) - 1}.txt").write_bytes(text)
            if not names:
                return
            own = self.where / ".gitleaks.toml"
            rows = self.gitleaks("dir", *(["--config", str(own)] if own.is_file() else []), folder)
            for row in rows:
                oid, path = names[Path(str(row["File"])).name]
                commit = oid if path == "message" else self.git("log", "-s", "--format=%H", "--diff-merges=separate", f"--find-object={oid}", *revisions).split("\n")[-2]
                place = f"message:{row['StartLine']}" if path == "message" else f"{path} (binary)"
                yield {"commit": commit, "place": place, "rule": str(row["RuleID"]), "fingerprint": f"{commit}:{path}:{row['RuleID']}:{row['StartLine']}"}

    def ignored(self) -> set[str]:
        """What .gitleaksignore lists; gitleaks applies it to the commits itself, not to the texts read here."""
        path = self.where / ".gitleaksignore"
        return {line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()} if path.is_file() else set()

    def everything(self, revisions: list[str]) -> list[Row]:
        if not int(self.git("rev-list", "--count", *revisions) or 0):
            return []
        ignored, shown = self.ignored(), list(self.commits(revisions))
        seen = {(row["place"].rpartition(":")[0], row["rule"]) for row in shown}
        return [*shown, *(row for row in self.texts(revisions) if row["fingerprint"] not in ignored and (row["place"].removesuffix(" (binary)"), row["rule"]) not in seen)]


def wide(data: bytes) -> bool:
    """Whether DATA is text with two bytes for a letter: a byte order mark, or a zero in most of every other place."""
    head = data[:4000]
    return head[:2] in (b"\xff\xfe", b"\xfe\xff") or max(head[0::2].count(0), head[1::2].count(0)) * 10 > len(head[1::2]) * 7


def example(scan: Scan) -> list[str]:
    """Make a repository with the invented credential in every kind of commit; the places that hold it."""
    places: list[str] = []

    def write(name: str, text: str | bytes, *commit: str) -> None:
        (scan.where / name).write_bytes(text if isinstance(text, bytes) else text.encode())
        scan.git("add", "--all")
        scan.git("commit", "--quiet", *(commit or ("--message", name)))

    def hide(name: str, *commit: str) -> None:
        places.append(f"{name}:2")
        write(name, f'text\nkey = "{INVENTED}"\n', *commit)

    def branch(name: str, file: str) -> None:
        scan.git("checkout", "--quiet", "-b", name, "main")
        write(file, f"{name}\n")
        scan.git("checkout", "--quiet", "main")

    scan.git("init", "--quiet", "--initial-branch", "main")
    write("conflict", "base\n")
    hide("commit")
    branch("one", "conflict")
    write("conflict", "main\n")
    scan.git("merge", "--quiet", "one", fails=True)
    hide("conflict")
    branch("two", "two")
    write("main", "main\n")
    scan.git("merge", "--quiet", "--no-ff", "--no-commit", "two")
    hide("merge")
    scan.git("checkout", "--quiet", "-b", "three", "main")
    hide("branch")  # in the other branch: once, not again with its merge
    scan.git("checkout", "--quiet", "main")
    scan.git("merge", "--quiet", "--no-ff", "--message", "merge", "three")
    hide("amended", "--amend", "--no-edit")
    branch("four", "four")
    branch("five", "five")
    write("main", "again\n")
    scan.git("merge", "--quiet", "--no-commit", "four", "five")
    hide("octopus")
    write(".gitattributes", "attribute -diff\n")
    hide("attribute")
    (scan.where / ".git/info").mkdir(exist_ok=True)
    (scan.where / ".git/info/attributes").write_text("clone binary\n", encoding="utf-8")
    hide("clone")
    (scan.where / "link").symlink_to("nowhere")
    write("other", "text\n")
    (scan.where / "link").unlink()
    hide("link")
    write("said", "text\n", "--message", "said", "--message", f'key = "{INVENTED}"')
    write("bytes", b"\0\1" * 9 + f'key = "{INVENTED}"'.encode() + b"\0\1")
    write("picture.png", b"\0\2" * 9 + f'key = "{INVENTED}"'.encode() + b"\0\1")
    write("wide", f'text\nkey = "{INVENTED}"\n'.encode("utf-16"))
    return [*places, "message", "bytes:1", "picture.png (binary)", "wide (binary)"]


def prove(commands: Any, env: Mapping[str, str], proofs: Path) -> None:
    """Find the invented credential in every kind of commit with this git and this gitleaks; once per version of both.

    Raises:
        Failed: One is not found, or found twice.
    """
    here = Scan(commands, Path.cwd(), env)
    tools = commands.run(["gitleaks", "version"], timeout=60, env=dict(env))
    if tools.rc:
        raise Failed("gitleaks is not installed: brew install gitleaks")
    this = Path(__file__).read_bytes()
    key = f"{str(tools.out).strip()} {here.git('version').strip()} {hashlib.sha256(this).hexdigest()[:16]}"
    try:
        if key in json.loads(proofs.read_text(encoding="utf-8")):
            return
    except (OSError, ValueError, TypeError):
        pass
    alone = {**env, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
             **{f"GIT_{role}_{what}": "example@example.org" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
    with TemporaryDirectory(prefix="sm-leaks-") as folder:
        scan = Scan(commands, Path(folder), alone)
        hidden = sorted(example(scan))
        seen = sorted("message" if row["place"].startswith("message") else row["place"] for row in scan.everything(["--all"]))
    if seen != hidden:
        raise Failed(f"an invented credential in {', '.join(hidden)} was seen in {', '.join(seen) or 'none'}")
    proofs.parent.mkdir(parents=True, exist_ok=True)
    proofs.write_text(json.dumps([key]), encoding="utf-8")


def main(sha: str, remote: str) -> dict[str, Any]:
    from .defaults import Subprocess

    env = child_environment(drop=OVERRIDES, drop_prefixes=("GIT_",))
    commands = Subprocess()
    try:
        prove(commands, env, state_home() / "leaks-proof.json")
        return {"found": Scan(commands, Path.cwd(), env).everything([sha, "--not", f"--remotes={remote}"]), "failed": ""}
    except Failed as why:
        return {"found": [], "failed": str(why)}
    except Exception as error:  # only its kind is said: its text may hold a line of the commits
        return {"found": [], "failed": type(error).__name__}


if __name__ == "__main__":
    print(json.dumps(main(*sys.argv[1:3])))
