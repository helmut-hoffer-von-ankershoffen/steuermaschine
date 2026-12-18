"""The floor of the Bash hook: the refusals that hold even when sm or this plugin cannot load.

Standard library only, and nothing from this package: `sm-guard --floor steuermaschine_heinzel.guard_floor` loads this
file by its path (the package's `__init__` is not run), on every Bash call of an agent. Keep it small and fast.

The floor is:
- every refusal of the former git hook, unchanged (`git_refusal`): a git push or commit with --no-verify, --force,
  --force-with-lease, -f or -n (-f on a commit is allowed);
- never run a script of the retired tools directory by hand (`old_tool_refusal`);
- never `make pr` (`make_pr_refusal`), gated or not;
- never `git stash` except its reads `list` and `show` (`stash_refusal`): the stash stack is shared by every worktree
  of a repository, and two builders swapped their uncommitted work through it (bead cwjn);
- never dispatch a workflow on a PR head SHA where the command line shows it (`dispatch_refusal`): `gh workflow run
  --ref/-r` or a `ref=` / `sha=` field of `gh workflow run` or of `gh api .../dispatches`, whose value is a hex SHA, a
  pull ref, or names a PR head (`headRefOid`, `$HEAD_SHA`, ...);
- never create a bead with raw bd (`bead_refusal`): `bd create|new|q|create-form` and `bd todo add` bypass the bead
  schema; `sm work add` files it complete. Nor remove a bead's size, severity or phase label without
  adding another of the same group in the same command line (`bd update --remove-label`, `bd label remove`). Reads
  and every other bd write stay allowed;
- never let GitHub update a PR branch (`update_branch_refusal`): `gh pr update-branch` and `gh api .../update-branch`
  write a merge commit with GitHub's own subject, which the private-term deny-list refused (sm #109, #110);
  `sm pr update N` merges origin/main locally with a clean subject and pushes through the hooks;
- no new admission or release write step (`sm head prepare|apply|admit|validate`, `sm release admit|resume`) while
  bin/promote is switching the live sm (`switch_refusal`): promote writes PENDING with its pid before it waits for the
  running steps to end, and removes it after the switch. A file whose pid is gone, or was reused by a process that
  started after the file was written, is stale and ignored.

`FULL` names the full rule set that `sm-guard` tries as well; when it cannot load, the floor alone decides.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

FULL = "steuermaschine_heinzel.native.guards_lib.hooks:git_refusal"

GIT_BLOCKED = "Blocked: no --no-verify or force push. If pre-push fails, wait for lower load or report it."
OLD_TOOL_BLOCKED = ("Blocked: the scripts of the retired tools directory are not run by hand; run the sm command that replaced it "
                    "(`sm tools map` lists them).")
MAKE_PR_BLOCKED = ("Blocked: never `make pr` on this machine; run focused tests with `sm gate run -- pytest PATH` and let hosted CI "
                   "run the full gate.")
DISPATCH_BLOCKED = "Blocked: never dispatch a workflow on a PR head SHA; dispatch on a branch, or use the sm command that validates a head."
STASH_BLOCKED = ("Blocked: no git stash; its stack is shared by every worktree of the repository, so another agent can pop your work. "
                 "Commit the work in progress on your own branch instead, with a conventional subject, and continue from that commit.")
BEAD_BLOCKED = ("Blocked: no raw `bd {verb}`; it bypasses the bead schema. File the bead with `sm work add TITLE ...` (every field; "
                "`sm work add -h` shows them and lists every missing one at once).")
BEAD_LABEL_BLOCKED = ("Blocked: removing {label} leaves the bead without its {group} label (the bead schema requires one). Change it with "
                      "`sm work set ID {example}`, which swaps the label in one step.")
UPDATE_BRANCH_BLOCKED = ("Blocked: never let GitHub update a PR branch (its merge commit subject is not ours); run "
                         "`sm pr update N [--repo OWNER/NAME]`, which merges origin/main locally as `chore: merge origin/main` "
                         "and pushes through the hooks.")
SWITCH_BLOCKED = ("Blocked: bin/promote is switching the live sm (pid {pid}); no new admission or release step starts until it is done. "
                  "Wait a few minutes and run the same command again.")

PENDING = (".cache", "sm-promote-switch-pending")  # under the home directory; bin/promote writes its pid there
SM_PROGRAMS = {"sm", "steuermaschine", "sm-dev"}
EXACT_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
ONE_WORD_STEPS = {"ship"}  # top-level verbs that are a write step by themselves: `sm ship WORKTREE` (not `group verb`)
WRITE_STEPS = {("head", "prepare"), ("head", "apply"), ("head", "admit"), ("head", "validate"), ("release", "admit"), ("release", "resume"),
               ("release", "cut"), ("release", "drive"), ("release", "run"),
               ("ship",)}  # the same steps as busy_steps in bin/promote_lib.sh (a test holds them equal)

# The former git hook, verbatim.
GIT = re.compile(r"\bgit\b[^;&|\n]*?\b(push|commit)\b[^;&|\n]*")
SKIPPING = re.compile(r"(^|\s)(--no-verify|--force|--force-with-lease|-f|-n)(\s|$|=)")
COMMIT_F = re.compile(r"\s-f\b")

# A word that is a script of the retired tools directory: a file directly in it (the management checkout's tools/), a
# path to an old tool anywhere (`hz-` + name, as linked into ~/.local/bin, or hz_*.py), or the bare name of one.
# (The directory is spelled with `/+` so that no line of this file is mistaken for a call of it.)
OLD_DIR = re.compile(r"heinzel-management/+tools/+[^/\s]+$")
OLD_PREFIX = re.compile(r"(^|/)(hz-[a-z][a-z0-9-]*|hz_[a-z0-9_]+\.py)$")  # the broad shape: only the fail-closed fallback below
TOOL_ROW = re.compile(r'\btool="(hz-[^"]+)"')  # a row of the tool table (toolmap.py), the one `sm tools map` prints


_NAMES: list[frozenset[str] | None] = []  # the table is read once


def retired_names() -> frozenset[str] | None:
    """The names of the retired tools, read from the table `sm tools map` prints (toolmap.py next to this file), so that
    the list cannot drift from it. The package is not imported (the floor loads without it); the file is read as text.
    None when the table cannot be read: the callers then fall back to the broad prefix shape (fail closed)."""
    if not _NAMES:
        try:
            names = frozenset(TOOL_ROW.findall(Path(__file__).with_name("toolmap.py").read_text()))
        except OSError:
            names = frozenset()
        _NAMES.append(names or None)
    return _NAMES[0]


def is_old_path(word: str) -> bool:
    """A path word that names a retired tool: its file (`name`) or its module (`name` with _ and .py), by the last part."""
    names = retired_names()
    last = base(word)
    if names is None:
        return bool(OLD_PREFIX.search(word))
    return last in names or any(last == n.replace("-", "_") + ".py" for n in names)


def is_old_name(word: str) -> bool:
    names = retired_names()
    return word in names if names is not None else bool(OLD_PREFIX.fullmatch(word))
READERS = {"cat", "less", "more", "head", "tail", "sed", "awk", "grep", "egrep", "rg", "wc", "diff", "cmp", "git", "ls", "file", "stat",
           "bat", "vim", "vi", "nano", "code", "open", "echo", "printf", "cd", "pushd", "readlink", "realpath", "which", "type", "find",
           "cp", "mv", "rm", "ln", "chmod", "touch", "mkdir", "rmdir", "shasum", "sha256sum", "md5", "jq", "sort", "uniq", "tee", "test", "["}
WRAPPERS = {"env", "exec", "nohup", "time", "nice", "command", "builtin", "sudo", "xargs", "caffeinate", "timeout", "gtimeout"}
SHELLS = {"sh", "bash", "zsh", "dash", "eval"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)\\?([A-Za-z0-9_.-]+)\2")
OPERATORS = "&&", "||", ";", "|", "&", "(", ")", "`"

GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}  # git options with a separate value
STASH_READS = {"list", "show"}

BD_CREATES = {"create", "new", "q", "create-form"}
BD_VALUE_OPTIONS = {"--actor", "--database", "--db", "-C", "--directory", "--dolt-auto-commit", "--mem-profile"}
REQUIRED_GROUPS = {"size:": ("size", "+size:s"), "sev:": ("severity", "+sev:minor"), "phase:": ("phase", "phase=clarified")}

SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")
PR_HEAD = re.compile(r"refs/pull/|(^|/)pull/\d+/(head|merge)|headRefOid|head_?sha|head\.sha|\bheadsha\b|\$\{?[A-Za-z_]*sha[A-Za-z_]*\}?", re.I)
REF_FIELD = re.compile(r"^(ref|sha|head_sha|head)=(.*)$")


def base(word: str) -> str:
    return word.rstrip("/").rsplit("/", 1)[-1]


def words_of(segment: str) -> list[str]:
    try:
        words = shlex.split(segment, comments=False)
    except ValueError:
        words = segment.split()
    while words and ASSIGNMENT.match(words[0]):
        words.pop(0)
    return words


def _closing(text: str, start: int, quote: str) -> int:
    """The index of the quote that closes the one opened before `start`; -1 when it never closes."""
    i = start
    while i < len(text):
        if text[i] == "\\" and quote == '"':
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return -1


def _substitutions(text: str) -> list[str]:
    """The texts of the `$(...)` substitutions in `text` (these run even inside double quotes and unquoted heredocs)."""
    found, i = [], 0
    while (i := text.find("$(", i)) >= 0:
        depth, j = 1, i + 2
        while j < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        found.append(text[i + 2:j - 1 if depth == 0 else j])
        i = j
    return found


class _Unbalanced(Exception):
    pass


def _split(command: str) -> list[str]:
    """The simple commands of a command line as text. Operators split only outside quotes; a quoted string stays inside
    its command (what runs in it is only a `$(...)` in double quotes, a shell's -c string or eval, read again by `segments`);
    a heredoc body is not a command unless a shell reads it. Raises _Unbalanced for an unclosed quote."""
    out: list[str] = []
    cur: list[str] = []
    pending: list[tuple[str, bool, bool, bool]] = []  # heredocs opened on this line: (delimiter, strip tabs, shell reads it, quoted)
    i, n = 0, len(command)

    def flush() -> None:
        text = "".join(cur)
        cur.clear()
        if text.strip():
            out.append(text)

    while i < n:
        c = command[i]
        if c == "\\":
            cur.append(command[i:i + 2])
            i += 2
        elif c in "'\"":
            end = _closing(command, i + 1, c)
            if end < 0:
                raise _Unbalanced
            span = command[i:end + 1]
            if c == '"':
                for inner in _substitutions(span):
                    out.extend(_split(inner))
            cur.append(span)
            i = end + 1
        elif command.startswith("<<", i) and not command.startswith("<<<", i) and (m := HEREDOC.match(command, i)):
            words = words_of("".join(cur))
            pending.append((m.group(3), m.group(1) == "-", bool(words) and base(words[0]) in SHELLS, bool(m.group(2))))
            cur.append(m.group(0))
            i = m.end()
        elif c == "\n":
            flush()
            i += 1
            for delimiter, strip, shell, quoted in pending:
                body = []
                while i < n:
                    end = command.find("\n", i)
                    line = command[i:n if end < 0 else end]
                    i = n if end < 0 else end + 1
                    if (line.lstrip("\t") if strip else line) == delimiter:
                        break
                    body.append(line)
                text = "\n".join(body)
                if shell:
                    out.extend(_split(text))
                elif not quoted:
                    out.extend(x for sub in _substitutions(text) for x in _split(sub))
            pending.clear()
        elif command.startswith("$(", i):
            flush()
            i += 2
        else:
            op = next((o for o in OPERATORS if command.startswith(o, i)), None)
            if op:
                flush()
                i += len(op)
            else:
                cur.append(c)
                i += 1
    flush()
    return out


def parts_of(command: str) -> list[str]:
    try:
        return _split(command)
    except _Unbalanced:  # cannot tell what is quoted: split everywhere, as the guard always did (fail closed)
        return re.split(r"&&|\|\||[;|&\n()`]|\$\(", command)


def segments(command: str) -> list[list[str]]:
    """The simple commands of a command line, each as words (leading VAR=value dropped); a shell's -c string and eval's
    arguments are split again. Quoted strings and heredoc bodies are not split into commands (bead n73mp)."""
    out: list[list[str]] = []
    for part in parts_of(command):
        words = words_of(part)
        if not words:
            continue
        out.append(words)
        if base(words[0]) in SHELLS:
            inner = words[words.index("-c") + 1] if "-c" in words[:-1] else " ".join(words[1:]) if base(words[0]) == "eval" else ""
            if inner:
                out.extend(segments(inner))
    return out


def programs(words: list[str]) -> list[int]:
    """Indexes of the words that are run as programs: the first, the one after a wrapper (env, exec, nohup, ...) and its
    options, and the one after every `--` (sm gate run -- X, sm lim -- X)."""
    found, i = [], 0
    while i < len(words):
        found.append(i)
        if base(words[i]) not in WRAPPERS:
            break
        i += 1
        while i < len(words) and (words[i].startswith("-") or ASSIGNMENT.match(words[i]) or words[i].replace(".", "").isdigit()):
            i += 1
    found += [j + 1 for j, word in enumerate(words) if word == "--" and j + 1 < len(words)]
    return found


def git_refusal(command: str) -> str | None:
    for match in GIT.finditer(command):
        if SKIPPING.search(match.group(0)) and not (match.group(1) == "commit" and COMMIT_F.search(match.group(0))):
            return GIT_BLOCKED
    return None


def old_tool_refusal(command: str) -> str | None:
    for words in segments(command):
        if base(words[0]) in READERS:
            continue
        if any(OLD_DIR.search(w) or ("/" in w and is_old_path(w)) for w in words):
            return OLD_TOOL_BLOCKED
        if any(is_old_name(words[i]) for i in programs(words)):
            return OLD_TOOL_BLOCKED
    return None


def make_pr_refusal(command: str) -> str | None:
    for words in segments(command):
        for i in programs(words):
            if base(words[i]) in ("make", "gmake") and "pr" in words[i + 1:]:
                return MAKE_PR_BLOCKED
    return None


def stash_refusal(command: str) -> str | None:
    for words in segments(command):
        for i in programs(words):
            if base(words[i]) != "git":
                continue
            j = i + 1
            while j < len(words) and words[j].startswith("-"):
                j += 2 if words[j] in GIT_VALUE_OPTIONS else 1
            if j < len(words) and words[j] == "stash" and (words[j + 1] if j + 1 < len(words) else "") not in STASH_READS:
                return STASH_BLOCKED
    return None


def bd_verbs(words: list[str], i: int) -> list[str]:
    """The subcommand words of a bd call whose program is words[i], global options (and their values) skipped."""
    j = i + 1
    while j < len(words) and words[j].startswith("-"):
        j += 2 if words[j] in BD_VALUE_OPTIONS else 1
    return words[j:]


def bead_refusal(command: str) -> str | None:
    calls = [rest for words in segments(command) for i in programs(words) if base(words[i]) == "bd"
             for rest in [bd_verbs(words, i)] if rest and not {"-h", "--help", "--dry-run"} & set(rest)]
    for rest in calls:
        if rest[0] in BD_CREATES:
            return BEAD_BLOCKED.format(verb=rest[0])
        if rest[:2] == ["todo", "add"]:
            return BEAD_BLOCKED.format(verb="todo add")
    removed, added = [], set()
    for rest in calls:
        if rest[:2] == ["label", "remove"]:
            removed += rest[3:4]
        elif rest[:2] == ["label", "add"]:
            added.update(rest[3:4])
        elif rest[0] == "update":
            for k, word in enumerate(rest[:-1]):
                if word == "--remove-label":
                    removed += rest[k + 1].split(",")
                elif word in ("--add-label", "--set-labels"):
                    added.update(rest[k + 1].split(","))
    for label in removed:
        for prefix, (group, example) in REQUIRED_GROUPS.items():
            if label.startswith(prefix) and not any(x.startswith(prefix) for x in added):
                return BEAD_LABEL_BLOCKED.format(label=label, group=group, example=example)
    return None


def head_like(value: str) -> bool:
    value = value.strip("'\"")
    return bool(SHA.match(value) or PR_HEAD.search(value))


def dispatch_refusal(command: str) -> str | None:
    # Read on the raw text, so that a ref given as $(gh pr view ... headRefOid) is still seen.
    for match in re.finditer(r"\bgh\s+(workflow\s+run|api)\b([^;\n]*?)(?=&&|\|\||;|\n|$)", command):
        kind, rest = match.group(1), match.group(2)
        if kind == "api" and "/dispatches" not in rest:
            continue
        try:
            words = shlex.split(rest)
        except ValueError:
            words = rest.split()
        for i, word in enumerate(words):
            value = None
            if word in ("--ref", "-r") and kind != "api" and i + 1 < len(words):
                value = " ".join(words[i + 1:]) if words[i + 1].startswith(("$(", "`")) else words[i + 1]  # a substitution: all of it
            elif word.startswith("--ref="):
                value = word.split("=", 1)[1]
            elif word in ("-f", "-F", "--field", "--raw-field") and i + 1 < len(words) and REF_FIELD.match(words[i + 1]):
                value = REF_FIELD.match(words[i + 1]).group(2)  # type: ignore[union-attr]
            if value is not None and head_like(value):
                return DISPATCH_BLOCKED
    return None


def update_branch_refusal(command: str) -> str | None:
    for words in segments(command):
        for i in programs(words):
            if base(words[i]) != "gh":
                continue
            rest = words[i + 1:]
            if rest[:2] == ["pr", "update-branch"]:
                return UPDATE_BRANCH_BLOCKED
            if rest[:1] == ["api"] and any(re.search(r"/pulls/[^/\s]+/update-branch\b", w) for w in rest[1:]):
                return UPDATE_BRANCH_BLOCKED
    return None


SWITCH_START_SLACK_SECONDS = 2.0  # etime and the file's time have whole seconds; the promote starts before it writes


def switch_pending(now: float | None = None) -> int | None:
    """The pid of a running bin/promote that is switching the live sm, else None (no file, unreadable, or its pid gone).
    The same start-time check as the core gate (steuermaschine.native.switch_pending): a file whose pid was reused (the
    process with that pid started after the file's "PID UTC-TIME" was written) is stale. When the start cannot be read
    the file holds (fail closed)."""
    import subprocess
    import time
    from datetime import UTC, datetime

    try:
        text = Path.home().joinpath(*PENDING).read_text().split()
        pid = int(text[0])
        os.kill(pid, 0)
    except (OSError, ValueError, IndexError):
        return None
    try:
        written = datetime.strptime(text[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except (IndexError, ValueError):
        return pid
    try:
        done = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return pid
    elapsed = _elapsed_seconds(done.stdout) if done.returncode == 0 else None
    if elapsed is not None and (time.time() if now is None else now) - elapsed > written + SWITCH_START_SLACK_SECONDS:
        return None  # the pid now belongs to a process that started after the promote wrote the file
    return pid


def _elapsed_seconds(text: str) -> float | None:
    """`ps -o etime=` (`[[DD-]HH:]MM:SS`) as seconds; None when it is not that form."""
    value = text.strip()
    days, _, clock = value.rpartition("-")
    parts = clock.split(":")
    if not value or len(parts) not in (2, 3) or not all(p.isdigit() for p in parts) or (days and not days.isdigit()):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return float(seconds + int(days or 0) * 86400)


def sm_step(words: list[str], start: int) -> tuple[str, ...] | None:
    """The command path (two words; one for a top-level verb in ONE_WORD_STEPS) of an sm call whose program is words[start], skipping `--format X`."""
    rest = words[start + 1:]
    while rest and rest[0].startswith("--format"):
        rest = rest[1:] if "=" in rest[0] else rest[2:]
    if rest and rest[0] in ONE_WORD_STEPS:
        return (rest[0],)
    if len(rest) >= 2 and rest[0] == "release" and EXACT_VERSION.fullmatch(rest[1]):
        return ("release", "run")  # `sm release 0.9.92` is `sm release run 0.9.92`, the default verb of the group
    return (rest[0], rest[1]) if len(rest) >= 2 else None


def switch_refusal(command: str) -> str | None:
    steps = [step for words in segments(command) for i in programs(words) if base(words[i]) in SM_PROGRAMS
             for step in [sm_step(words, i)] if step in WRITE_STEPS]
    if not steps:
        return None
    pid = switch_pending()
    return SWITCH_BLOCKED.format(pid=pid) if pid is not None else None


RULES = (git_refusal, old_tool_refusal, make_pr_refusal, stash_refusal, dispatch_refusal, update_branch_refusal, bead_refusal,
         switch_refusal)


def refusal(command: str) -> str | None:
    """The first floor rule that refuses `command`, as the text to show; None: the floor allows it."""
    for rule in RULES:
        why = rule(command)
        if why:
            return why
    return None
