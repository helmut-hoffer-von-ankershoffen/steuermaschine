"""The floor of the Bash hook: the refusals that hold even when sm or this plugin cannot load.

Standard library only, and nothing from this package: `sm-guard --floor steuermaschine_heinzel.guard_floor` loads this
file by its path (the package's `__init__` is not run), on every Bash call of an agent. Keep it small and fast.

The floor is:
- every refusal of the former git hook, unchanged (`git_refusal`): a git push or commit with --no-verify, --force,
  --force-with-lease, -f or -n (-f on a commit is allowed);
- never `make pr` (`make_pr_refusal`), gated or not;
- never `git stash` except its reads `list` and `show` (`stash_refusal`): the stash stack is shared by every worktree
  of a repository, and two builders swapped their uncommitted work through it (bead cwjn);
- never end processes by name, or all of them (`kill_refusal`): `pkill`, `killall`, `kill -1`-style targets of every
  process. On 24 Dec one mistyped `pkill` stopped the live hz, the merge queue, a test machine and other agents' runs;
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
  bin/promote is switching the live sm (`switch_refusal`): promote writes PENDING with its pid when the running steps
  have ended, for the seconds of the switch, and removes it after it. A file whose pid is gone, or was reused by a process that
  started after the file was written, is stale and ignored.

What a search looks for is no command: `without_searches` takes the words of a `grep` (rg, git grep, git log) out of the line
before any rule reads it, where it is sure that the search only prints.

`FULL` names the full rule set that `sm-guard` tries as well; when it cannot load, the floor alone decides.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

FULL = "steuermaschine_heinzel.native.guards_lib.hooks:git_refusal"

GIT_BLOCKED = "Blocked: no --no-verify or force push. If pre-push fails, wait for lower load or report it."
MAKE_PR_BLOCKED = ("Blocked: never `make pr` on this machine; run focused tests with `sm gate run -- pytest PATH` and let hosted CI "
                   "run the full gate.")
DISPATCH_BLOCKED = "Blocked: never dispatch a workflow on a PR head SHA; dispatch on a branch, or use the sm command that validates a head."
STASH_BLOCKED = ("Blocked: no git stash; its stack is shared by every worktree of the repository, so another agent can pop your work. "
                 "Commit the work in progress on your own branch instead, with a conventional subject, and continue from that commit.")
KILL_BLOCKED = ("Blocked: no {what}; it ends every process that matches, those of the owner and of other agents too. Note the PID of what "
                "you start (`cmd & p=$!`), look at it (`ps -p \"$p\"`), and end that one: `kill \"$p\"`. Give a test command that may hang a "
                "limit of its own (`timeout 60 cmd`).")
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
EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+(?:rc[1-9]\d*)?", re.ASCII)  # a final X.Y.Z or a release candidate X.Y.ZrcN
WRITE_STEPS = {("head", "prepare"), ("head", "apply"), ("head", "admit"), ("head", "validate"), ("release", "admit"), ("release", "resume"),
               ("release", "cut"), ("release", "drive"), ("release", "run")}  # the same steps as busy_steps in bin/promote_lib.sh (a test holds them equal)

# The former git hook, verbatim.
GIT = re.compile(r"\bgit\b[^;&|\n]*?\b(push|commit)\b[^;&|\n]*")
SKIPPING = re.compile(r"(^|\s)(--no-verify|--force|--force-with-lease|-f|-n)(\s|$|=)")
COMMIT_F = re.compile(r"\s-f\b")

WRAPPERS = {"env", "exec", "nohup", "time", "nice", "command", "builtin", "sudo", "xargs", "caffeinate", "timeout", "gtimeout"}
SHELLS = {"sh", "bash", "zsh", "dash", "eval"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
ONLY_TEXT = {"cat", "tee", "head", "tail", "sed", "grep", "egrep", "rg", "wc", "diff", "cmp", "ls", "file", "stat", "echo", "printf", "cd", "pushd", "readlink", "realpath",
             "which", "type", "cp", "mv", "rm", "ln", "chmod", "touch", "mkdir", "rmdir", "shasum", "sha256sum", "md5", "jq", "sort", "uniq", "tr", "cut", "basename", "dirname",
             "test", "[", "true", "false", "pwd", "date", "sleep", "export", "set", "exit", "git", "gh", "sm", "bd", "python3"}
"""The programs beside which a here-document is only text: none of them runs its input, or a file, as shell commands."""
RUNS_TEXT = re.compile(r"(?:^|[^\w.-])(?:(?:ba|z|da|k|fi|tc|c|a|s|mo|pw)?sh|eval|source)(?![\w.-])")
"""A word of a command line that may hand text to a shell, wherever it stands."""
PRINTED = re.compile(r"""(?:^|[;&|(\n]|\ --)[ \t]*["']?(?:\$\(|`)""", re.VERBOSE)
"""A substitution where a command begins: what it prints is run."""
HEREDOC = re.compile(r"""<<(-?)[ \t]*(?:'([^'\n]+)'|"([^"\n]+)"|(\\?[\w.-]+))""")
SEGMENT = re.compile(r"&&|\|\||[;|&\n()`]|\$\(")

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


def _heredocs(line: str, open_: list[str]) -> list[tuple[bool, str, bool]]:
    """The here-documents LINE opens, in order: (tabs before the end word are ignored, end word, the word is quoted). OPEN_:
    the quotes and brackets still open from the lines before, kept up to date here. A `<<` inside quotes opens none."""
    found, at = [], 0
    while at < len(line):
        inside, char = open_[-1] if open_ else "", line[at]
        if inside == "'":
            if char == "'":
                open_.pop()
        elif char == "\\":
            at += 1
        elif line.startswith("$(", at):
            open_.append("(")
            at += 1
        elif char == '"':
            if inside == '"':
                open_.pop()
            else:
                open_.append('"')
        elif inside == '"':
            pass
        elif char in "'(":
            open_.append(char)
        elif char == ")" and inside == "(":
            open_.pop()
        elif char == "#" and (at == 0 or line[at - 1] in " \t;"):
            break
        elif line.startswith("<<<", at):
            at += 2
        elif match := HEREDOC.match(line, at):
            found.append((bool(match[1]), match[2] or match[3] or match[4], match[4] is None))
            at = match.end() - 1
        at += 1
    return found


def commands_only(command: str) -> str:
    """COMMAND without the text it only writes into a file: the body of a here-document whose end word is quoted, for the shell
    runs nothing in such a body. Everything stays when that text could be run after all, and that is so unless it is sure: every
    program of the command line is one of ONLY_TEXT, by its bare name, no word anywhere is a shell or the like, and every
    here-document ends. (Asked the other way round, "does a shell stand where a program stands?", a loop, an `if`, `sudo -u me
    bash` and `$SHELL` slipped through.)"""
    lines, kept, open_, at = command.split("\n"), list[str](), list[str](), 0
    while at < len(lines):
        opened = _heredocs(lines[at], open_)
        kept.append(lines[at])
        at += 1
        for tabs, word, quoted in opened:
            end = next((n for n in range(at, len(lines)) if (lines[n].lstrip("\t") if tabs else lines[n]) == word), None)
            if end is None:
                return command
            if not quoted:
                kept += lines[at:end]
            at = end + 1
    rest = "\n".join(kept)
    if len(rest) == len(command):
        return command
    started = [words[i] for words in _split(rest) if not words[0].startswith("#") and set(words[0]) - set("\"')") for i in programs(words)]
    return rest if all(word in ONLY_TEXT for word in started) and not RUNS_TEXT.search(rest) and not PRINTED.search(rest) else command


def segments(command: str, started_only: bool = False) -> list[list[str]]:
    """The simple commands of a command line, each as words (leading VAR=value dropped), without the text it only writes
    (`commands_only`); a shell's -c string and eval's arguments are split again. STARTED_ONLY: text inside quotes is not split
    (it starts nothing) unless a shell runs it (`_line_parts`); the other rules split everywhere and fail closed."""
    return _split(commands_only(command), started_only)


def _quotes_close(line: str) -> bool:
    """Whether every quote of LINE is closed at its end (a backslash escapes the next character outside single quotes)."""
    inside, at = "", 0
    while at < len(line):
        char = line[at]
        if char == "\\" and inside != "'":
            at += 1
        elif inside:
            inside = "" if char == inside else inside
        elif char in "'\"":
            inside = char
        at += 1
    return not inside


def _substitution(line: str, at: int) -> tuple[str, int]:
    """The text of the `$(...)` or backtick substitution that starts at LINE[AT] inside double quotes, and where it ends."""
    if line[at] == "`":
        end = at + 1
        while end < len(line) and line[end] != "`":
            end += 2 if line[end] == "\\" else 1
        return line[at + 1:end], end + 1
    depth, end = 1, at + 2
    while end < len(line) and depth:
        depth += {"(": 1, ")": -1}.get(line[end], 0)
        end += 1
    return line[at + 2:end - 1 if depth == 0 else end], end


def _line_parts(line: str) -> list[str]:
    """The pieces of one LINE at the places SEGMENT names, but not inside quotes: text in a quoted argument starts nothing. What a
    shell runs inside double quotes after all (`$(...)`, backticks) is a piece of its own. A line that ends inside a quote is cut
    everywhere, as before (a here-document body with an apostrophe, a command that is not whole)."""
    if not _quotes_close(line):
        return SEGMENT.split(line)
    parts, current, inside, at = list[str](), "", "", 0
    while at < len(line):
        char = line[at]
        if char == "\\" and inside != "'":
            current, at = current + line[at:at + 2], at + 2
        elif inside == "'":
            current, at, inside = current + char, at + 1, "" if char == "'" else inside
        elif inside == '"' and (char == "`" or line.startswith("$(", at)):
            text, at = _substitution(line, at)
            parts.extend(_parts(text))
        elif inside == '"':
            current, at, inside = current + char, at + 1, "" if char == '"' else inside
        elif char in "'\"":
            current, at, inside = current + char, at + 1, char
        elif match := SEGMENT.match(line, at):
            parts, current, at = [*parts, current], "", match.end()
        else:
            current, at = current + char, at + 1
    return [*parts, current]


def _parts(command: str) -> list[str]:
    """The pieces of all lines. A quoted text of several lines (a commit message) starts nothing either; beside a here-document or
    a comment an apostrophe may open no quote, so there each line stands for itself."""
    if "<<" not in command and not re.search(r"(?:^|\s)#", command) and _quotes_close(command):
        return _line_parts(command)
    return [piece for line in command.split("\n") for piece in _line_parts(line)]


def _split(command: str, started_only: bool = False) -> list[list[str]]:
    out: list[list[str]] = []
    for part in _parts(command) if started_only else SEGMENT.split(command):
        words = words_of(part)
        if not words:
            continue
        out.append(words)
        if base(words[0]) in SHELLS:
            inner = words[words.index("-c") + 1] if "-c" in words[:-1] else " ".join(words[1:]) if base(words[0]) == "eval" else ""
            if inner:
                out.extend(segments(inner, started_only))
    return out


GREPS = {"grep", "egrep", "fgrep"}  # none of their options runs a program
DEFINES = {"alias", "unalias", "hash", "enable", "disable", "eval", "source", "function", "builtin", "autoload", "zmodload", "emulate", "setopt", "unsetopt", "shopt",
           "export", "typeset", "declare", "local", "readonly", "integer", "float", "private", "set", "unset", "let", "read", "getopts", "mapfile", "readarray",
           "vared", "sysread", "zparseopts", "zstyle", "history", "fc", "getln", "nameref", "jobs"}
"""Words anywhere in another command of the line after which a `grep` may be another program, or its words may be run."""
LEADS_ON = {".", "trap", "exec", "coproc", "if", "then", "elif", "else", "fi", "while", "until", "do", "done", "for", "foreach", "end", "select", "case", "esac",
            "repeat", "always"}
"""Words at the start of a command with which the output of a `grep` may go where the line does not show it."""
BEFORE = {"command", "noglob", "nocorrect", "time", "!", "-"}  # what may stand before the first word of a command
ASSIGNS = re.compile(r"(\w+)\+?=")
PLAIN_NAMES = re.compile(r"[A-Za-z]\d?|file|dir|out|name|text|LANG|LC_ALL|NO_COLOR|TZ")
"""The variables that mean nothing to a shell, grep, rg or git; any other may (`path`, `PATH`, `GIT_PAGER`, `RIPGREP_CONFIG_PATH`)."""
SAID_BEFORE = re.compile(r"\$[^\w\s]*_(?!\w)|EXECUTION_STRING|BASH_COMMAND|jobtexts")
"""The variables in which a shell keeps the words of the line: `$_` (also `${_}`, `$=_`) is the last word of the command before."""
READER_OPTIONS = {"head": r".*", "tail": r".*", "wc": r".*", "cut": r".*", "tr": r".*", "cat": r".*", "sort": r"-[bdfghinruV]+|-[kt]\S*|[\d.,]+", "uniq": r"-[cdui]+",
                  "sed": r"-n|[\d,$]+p"}
"""The programs that only print what a search hands them, and the arguments with which they do nothing else (`sort -o FILE` writes)."""
SEPARATOR = re.compile(r"&&|\|\||\|&|[;|&\n]")
SILENT = re.compile(r">(?:&[12](?![\w.-])|[ \t]*/dev/null(?![\w./-]))")  # the redirections that write no file
EXPANDS = re.compile(r"\$[\w@*?!#{\[=~^+-]")
ESCAPES = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.""", re.DOTALL)


def _joined(command: str) -> str:
    """COMMAND without its continued lines, as a shell reads it: a backslash and the newline behind it are nothing, except in single
    quotes and where the backslash is itself escaped. (shlex keeps that newline in the word: `rg \\` + `--pre=sh` hid its option.)"""
    def part(found: re.Match[str]) -> str:
        return found[0] if found[0][0] == "'" else re.sub(r"\\(.)", lambda pair: "" if pair[1] == "\n" else pair[0], found[0], flags=re.DOTALL)

    return ESCAPES.sub(part, command)


def _simple_commands(command: str) -> list[tuple[str, str, bool]] | None:
    """The commands of a plain line, each as (text, the separator after it, whether a variable is in it); None unless the line is
    plain: every quote ends, and there is no substitution, group, here-document, comment and no redirection that writes a file."""
    found, begin, at, expands = list[tuple[str, str, bool]](), 0, 0, False
    while at < len(command):
        char = command[at]
        if char == "\\":
            at += 2
        elif char == "'":
            if (end := command.find("'", at + 1)) < 0:
                return None
            at = end + 1
        elif char == '"':
            at += 1
            while at < len(command) and command[at] != '"':
                if command[at] == "`" or command.startswith(("$(", "${"), at):
                    return None
                expands = expands or EXPANDS.match(command, at) is not None
                at += 2 if command[at] == "\\" else 1
            if at >= len(command):
                return None
            at += 1
        elif char in "`(){}" or command.startswith(("$'", '$"', "<<", "<&", "<>"), at) or (char == "#" and (at == 0 or command[at - 1] in " \t\n;&|")):
            return None
        elif char == ">" or command.startswith("&>", at):
            if (silent := SILENT.match(command, at + (char == "&"))) is None:
                return None
            at = silent.end()
        elif separator := SEPARATOR.match(command, at):
            found.append((command[begin:at], separator[0], expands))
            begin = at = separator.end()
            expands = False
        else:
            expands = expands or EXPANDS.match(command, at) is not None
            at += 1
    return [*found, (command[begin:], "", expands)]


def _search(text: str, expands: bool) -> str:
    """The name of the search TEXT is, when no word of it can make it run a program or write a file; else ""."""
    try:
        words = shlex.split(text)
    except ValueError:
        return ""
    if not words or words[0] in GREPS:
        return words[0] if words else ""
    if expands:  # a variable may hold an option
        return ""
    if words[0] == "rg":
        return "" if any(word.startswith(("--pre", "--hostname-bin")) for word in words) else "rg"
    i = 1
    while words[0] == "git" and i < len(words) and words[i] in ("-C", "--no-pager"):
        i += 2 if words[i] == "-C" else 1
    if words[0] != "git" or words[i:i + 1] not in (["grep"], ["log"]):
        return ""
    runs = any(re.match(r"--o(?!n|r)|-[^-]*O", word) for word in words[i + 1:])  # --open-files-in-pager=PROGRAM, --output=FILE, also cut short
    return "" if runs else f"git {words[i]}"


def _only_prints(text: str) -> bool:
    """Whether the command TEXT, given the lines of a search, does nothing but print them."""
    try:
        words = shlex.split(text)
    except ValueError:
        return False
    return bool(words) and words[0] in READER_OPTIONS and all(re.fullmatch(READER_OPTIONS[words[0]], word) for word in words[1:])


def _may_change_a_search(text: str) -> bool:
    """Whether the command TEXT may make the `grep` beside it another program, or run the words that `grep` was given."""
    text = re.sub(r"[\\'\"]", "", text)  # `\\alias` is alias
    words = text.split()
    if DEFINES.intersection(words) or SAID_BEFORE.search(text) or re.search(r"\]\+?=", text):  # `commands[grep]=/bin/sh`
        return True
    if any((given := ASSIGNS.match(word)) and not PLAIN_NAMES.fullmatch(given[1]) for word in words):
        return True
    while words and (words[0] in BEFORE or ASSIGNS.match(words[0])):
        del words[0]
    if not words:
        return False
    sets = words[0] in ("printf", "print") and words[1:] and words[1][0] in "-$"  # `printf -v path /x`
    return bool(words[0] in LEADS_ON or words[0][0] == "$" or sets)


def without_searches(command: str) -> str:
    """COMMAND with only the name of each search left (`grep -rn 'git push' -n docs | head` is `grep | head`): what is looked for is no
    command. A search stays whole, and with it all that was refused, unless it is sure that it and all it hands its lines to
    only print: a plain line (`_simple_commands`), no command beside it that gives `grep` another meaning or takes up
    its words (`_may_change_a_search`), no option that runs a program, and behind it in the pipe only searches and programs that print. Every other command of the line stays as it is."""
    if not re.search(r"grep|\brg\b|\blog\b", command) or (parts := _simple_commands(_joined(command))) is None:
        return command
    names = [_search(text, expands) for text, _, expands in parts]
    if not any(names) or any(not name and _may_change_a_search(text) for (text, _, _), name in zip(parts, names, strict=True)):
        return command
    kept, prints = list[str](), True
    for index in range(len(parts) - 1, -1, -1):
        text, separator, _ = parts[index]
        prints = prints if separator in ("|", "|&") else True  # all that is behind it in the same pipe
        kept.append((f" {names[index]} " if names[index] and prints else text) + separator)
        prints = prints and (bool(names[index]) or _only_prints(text))
    return "".join(reversed(kept))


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


LEADS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "noglob"}
"""Words of the shell before which a command stands as well: `if x; then CMD`, `do CMD`, `{ CMD; }`."""
VALUE_OPTIONS = {"sudo": "ugpCUh", "doas": "uC", "timeout": "sk", "gtimeout": "sk", "xargs": "InPLsEJR", "env": "uCSP", "nice": "n", "caffeinate": "tw",
                 "ssh": "bcDEeFIiJLlmOopQRSWw"}
"""The one-letter options of these programs whose value is the next word."""
SHELL_TEXT = re.compile(r"-[a-z]*c")  # -c, also as -lc or -fc
BY_SEARCH = re.compile(r"""\bkill\s[^;&|\n]*(?:\$\(|`)\s*pgrep\s+(?!-P\s+[\w"$]+\s*[)`])|\bpgrep\s+(?!-P\s+[\w"$]+\s*\|)[^;&\n]*\|\s*xargs\s[^;&|\n]*\bkill\b""")
"""`kill` of what `pgrep` finds by a pattern; the children of one PID (`pgrep -P PID`) may be ended."""


def _after_options(words: list[str], i: int) -> int:
    """Where the first word after the options of the program words[i] stands."""
    values = VALUE_OPTIONS.get(base(words[i]), "")
    i += 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if len(words[i]) == 2 and words[i][1] in values else 1
    return i


def _started(command: str) -> list[list[str]]:
    """The commands a command line starts, each from its program on: also those behind a word of the shell or a wrapper, and what
    `trap`, `ssh` and a shell's `-lc` run later, elsewhere or inside."""
    found = list[list[str]]()
    for words in segments(command, started_only=True):
        i = 0
        while i < len(words):
            if words[i] in LEADS or ASSIGNMENT.match(words[i]):
                i += 1
            elif base(words[i]) in WRAPPERS or words[i] == "doas":
                looks = words[i:i + 2] in (["command", "-v"], ["command", "-V"])
                i = len(words) if looks else _after_options(words, i)
                while i < len(words) and re.fullmatch(r"[\d.]+[smhd]?", words[i]):  # the time of `timeout`
                    i += 1
            else:
                break
        words = words[i:]
        if not words:
            continue
        found.append(words)
        found += [words[j + 1:] for j, word in enumerate(words) if word == "--" and words[j + 1:] and base(words[0]) in SM_PROGRAMS]
        name, text = base(words[0]), ""
        if name == "trap" and len(words) > 1:
            text = words[1]
        elif name == "ssh":
            text = " ".join(words[_after_options(words, 0) + 1:])
        elif name in SHELLS:
            text = next((words[j + 1] for j, word in enumerate(words[:-1]) if SHELL_TEXT.fullmatch(word)), "")
        if text:
            found += _started(text)
    return found


def kill_refusal(command: str) -> str | None:
    started = _started(command)
    for words in started:
        name = base(words[0])
        if name in ("pkill", "killall"):
            return KILL_BLOCKED.format(what=name)
        # The first word after kill may be the signal 1 (`kill -1 PID`); anywhere later -1 means every process.
        if name == "kill" and "-1" in words[2:]:
            return KILL_BLOCKED.format(what="kill of -1")
    if any(base(words[0]) == "kill" for words in started) and BY_SEARCH.search(commands_only(command)):
        return KILL_BLOCKED.format(what="kill of what pgrep finds")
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
    """The command path (two words) of an sm call whose program is words[start], skipping `--format X`."""
    rest = words[start + 1:]
    while rest and rest[0].startswith("--format"):
        rest = rest[1:] if "=" in rest[0] else rest[2:]
    if len(rest) >= 2 and rest[0] == "release" and EXACT_VERSION.fullmatch(rest[1]):
        return ("release", "run")  # `sm release 0.9.92` is `sm release run 0.9.92`, the default verb of the group
    return (rest[0], rest[1]) if len(rest) >= 2 else None


def switch_refusal(command: str) -> str | None:
    steps = [step for words in segments(command, started_only=True) for i in programs(words) if base(words[i]) in SM_PROGRAMS
             for step in [sm_step(words, i)] if step in WRITE_STEPS]
    if not steps:
        return None
    pid = switch_pending()
    return SWITCH_BLOCKED.format(pid=pid) if pid is not None else None


RULES = (git_refusal, make_pr_refusal, stash_refusal, kill_refusal, dispatch_refusal, update_branch_refusal,
         bead_refusal, switch_refusal)


def refusal(command: str) -> str | None:
    """The first floor rule that refuses `command`, as the text to show; None: the floor allows it."""
    command = without_searches(command)
    for rule in RULES:
        why = rule(command)
        if why:
            return why
    return None
