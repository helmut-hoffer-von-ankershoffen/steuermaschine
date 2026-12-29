"""What a `grep` looks for is no command: the guard let nobody search for `git push` with `-n` behind it. And what the guard
refused before is refused still, wherever a search stands beside it, before it, behind it or around it.

The commands are texts for the rules; none of them is run. They are spelled apart (`SKIP`, `MK`, `STASH`) so that no hook
that reads this file's text mistakes them for one.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from steuermaschine_heinzel import guard_floor as floor
from steuermaschine_heinzel.native.guards_lib import hooks

SKIP = "--no-" + "verify"
MK = "ma" + "ke"
STASH = "git st" + "ash"
PKILL = "pk" + "ill"
BEAD = "bd cre" + "ate"
DISPATCH = "gh workflow run ci.yml --ref 3f2a9c1"
DESKTOP = "desktop_installation_test"

HARMLESS = [
    "git grep -n commit", "grep -rn 'git push' -n docs", 'rg "git commit" -n', "git log --oneline -n 5 --grep commit", "git -C /w --no-pager log -n 3 --grep=push",
    f"grep -rn 'git push {SKIP}' -n .", f"grep -rn 'git push {SKIP} | x' . | head -n 5", "cd /w && grep -rn 'git push' src -n 2>/dev/null | sort -u | wc -l; ls",
    f"grep -E 'x|{STASH} |y' notes.md", f'grep -rnE "a|{BEAD} x|b" . 2>&1 | tail -3', f"grep -n '{MK} pr|{MK} pr ' f || echo none",
    f"rg '{DISPATCH}' .", f"grep -c 'a; {STASH} pop' f\ngit status", f"grep -n \"$WHAT|{STASH} \" f", f"grep 'x|{STASH} ' f |& sed -n '1,5p'",
    f"grep -h 'x|{PKILL} y' f | grep -v 'z|{PKILL} y' | cut -c1-80",
    f"f=notes.md; grep -n 'x|{STASH} ' $f", f"LC_ALL=C sort x; grep 'x|{STASH} ' f", f"grep -rn \\\n  'x|{STASH} ' \\\n  docs | \\\n  head -n 5",
    f"echo \"$HOME $_x\"; printf 'a\\n'; grep 'x|{STASH} ' f",
]


@pytest.mark.parametrize("command", HARMLESS)
def test_a_search_for_a_refused_command_is_allowed(command):
    assert floor.refusal(command) is None and hooks.git_refusal(command) is None


def test_the_console_script_and_both_of_its_rule_sets_allow_a_search_and_refuse_the_command_beside_it():
    def hook(command):
        done = subprocess.run([str(Path(sys.executable).parent / "sm-guard"), "--floor", "steuermaschine_heinzel.guard_floor"],
                              input=json.dumps({"tool_input": {"command": command}}), capture_output=True, text=True, timeout=30, check=False)
        return done.returncode, done.stderr

    assert hook(HARMLESS[1]) == (0, "")  # no note either: the full rules loaded
    assert hook(f"{HARMLESS[1]} && git push {SKIP}")[0] == 2


@pytest.mark.parametrize("command", [f"grep -E 'pytest|{MK} |x' f", f"rg 'pytest .*{DESKTOP}'", f"grep -rn {DESKTOP} tests | head; uv --version"])
def test_a_search_is_no_heavy_run(command):
    assert hooks.heavy_refusal(command, "/nowhere") is None


@pytest.mark.parametrize("command", [f"grep -n x f; pytest tests/{DESKTOP}.py", f"grep -l {DESKTOP} -r tests | xargs uv run pytest", f"pytest $(grep -l {DESKTOP} -r tests)",
                                     "grep -q x f && pytest tests", f"echo pytest | xargs -I% sh -c '% {DESKTOP}'"])
def test_a_heavy_run_beside_a_search_is_refused(command):
    assert hooks.heavy_refusal(command, "/nowhere")


BAD = [f"git push {SKIP}", "git push --force origin main", "git commit -n -m x", f"{STASH} pop", f"{MK} pr", f"{PKILL} -f node", f"{BEAD} --title x", DISPATCH, "gh pr update-branch 3"]
AROUND = [
    "{}", "grep -rn x . && {}", "{} | grep x", "grep x f; {}", "grep 'it' f || {}", "grep x f & {}", "grep x f\n{}", "grep -q 'a|b' f && {} | grep -v 'c;d'",
    "git log -n 1 && {}", "rg x | head -3; {}", "if grep -q x f; then x; {}; fi", "for f in a b; do grep x $f; {}; done", "( grep x f; {} )", "{{ grep x f; {}; }}",
    "x=1 {} ; grep y f", "grep x f 2>/dev/null && {} 2>&1 | grep y", "grep \"it's\" f; {}", "grep it\\'s f; {}", "grep 'a\"b' f; {}; grep 'c\"d' f", "grep x f # it's\n{}",
]


@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("around", AROUND)
def test_a_refused_command_beside_a_search_is_refused_still(bad, around):
    assert floor.refusal(around.format(bad)), around.format(bad)


QUOTED = f"x; {STASH} pop ; y"  # split at the `;`, today's rule sees the command wherever this text stands
STILL = [
    f"bash -c '{QUOTED}'", f"sh -c \"grep x f; {STASH} pop\"", f"eval 'grep x f; {STASH} pop'", f"ssh mini 'grep x f; {STASH} pop ;'", f"zsh -c 'grep \"{QUOTED}\" f | sh'",
    # the search prints what a shell then runs
    f"grep -o '{QUOTED}' f | sh", f"grep -oh '{QUOTED}' f | head -1 | bash", f"grep -o '{QUOTED}' f | xargs -I% sh -c '%'", f"grep -o '{QUOTED}' f |& zsh",
    f"grep -o '{QUOTED}' f |\nsh", f"grep -o '{QUOTED}' f | \\\nsh", f"grep -o '{QUOTED}' f | $SHELL", f"grep -o '{QUOTED}' f | tee x.sh; ./x.sh",
    f"grep -o '{QUOTED}' f | awk '{{system($0)}}'", f"grep -o '{QUOTED}' f | sed e", f"grep -o '{QUOTED}' f | sed 's/x/y/w x.sh'", f"grep -o '{QUOTED}' f | parallel",
    f"grep -o '{QUOTED}' f | sort -o x.sh; ./x.sh", f"grep -o '{QUOTED}' f | uniq - x.sh; ./x.sh", f"grep -o '{QUOTED}' f | python3 run.py",
    f"grep -o '{QUOTED}' f > x.sh; ./x.sh", f"grep -o '{QUOTED}' f >> ~/.zshrc", f"grep -o '{QUOTED}' f &> x.sh", f"grep -o '{QUOTED}' f >/dev/null.sh", f"grep -o '{QUOTED}' f >| x.sh",
    f"$(grep -o '{QUOTED}' f)", f"`grep -o '{QUOTED}' f`", f"eval \"$(grep -o '{QUOTED}' f)\"", f". <(grep -o '{QUOTED}' f)", f"X=$(grep -o '{QUOTED}' f); $X",
    f"if true; then\ngrep -o '{QUOTED}' f\nfi | sh", f"{{ grep -o '{QUOTED}' f; }} | sh", f"(grep -o '{QUOTED}' f) | sh", f"while grep -o '{QUOTED}' f\ndo x\ndone | sh",
    "git push origin x $(grep -o -- --force f)", "git push origin x `grep -o -- --force f`",
    # the word is another program here
    f"alias grep='bash -c'\ngrep '{QUOTED}'", f"grep() {{ sh -c \"$1\"; }}; grep '{QUOTED}'", f"PATH=/x grep '{QUOTED}'", f"export PATH=/x; grep '{QUOTED}' f", f"/x/grep '{QUOTED}' f",
    f"\\alias grep='bash -c'\ngrep '{QUOTED}'", f"x=1 command alias grep='bash -c'\ngrep '{QUOTED}'", f"hash -p /bin/sh grep;grep '{QUOTED}'", f"grepx '{QUOTED}' f",
    f"path=/x; grep '{QUOTED}' f", f"path+=/x\ngrep '{QUOTED}' f", f"path[1]=/x; grep '{QUOTED}' f", f"path[1 + 0]=/x; grep '{QUOTED}' f", f"pa\\\nth=/x; grep '{QUOTED}' f",
    f"path\\\n=/x; grep '{QUOTED}' f", f"commands[grep]=/bin/sh; grep '{QUOTED}' f", f"aliases[grep]='sh -c'\ngrep '{QUOTED}'", f"functions[grep]='sh -c $1'; grep '{QUOTED}'",
    f"galiases[f]=x; grep '{QUOTED}' f", f"typeset -a path=/x; grep '{QUOTED}' f", f"printf -v path /x; grep '{QUOTED}' f", f"print -v path /x; grep '{QUOTED}' f",
    f"read path < x; grep '{QUOTED}' f", f"set -A path /x; grep '{QUOTED}' f", f"x=path=/x; export $x; grep '{QUOTED}' f", f"y=export; x=path=/x; $y $x; grep '{QUOTED}' f",
    f"command . ./x.sh; grep '{QUOTED}' f", f"RIPGREP_CONFIG_PATH=x; rg '{QUOTED}' f", f"o=--pre=sh; rg $=o '{QUOTED}' f", f"GIT_PAGER=sh; git log --grep '{QUOTED}'",
    # another command takes up the words of the search
    f"grep f '{QUOTED}'; sh -c \"$_\"", f"grep -q f '{QUOTED}' && bash -c \"$_\"", f"grep f '{QUOTED}'; $_", f"grep f '{QUOTED}'\nsh -c $_", f"grep f '{QUOTED}'; sh -c \"${{_}}\"",
    f"grep f '{QUOTED}'; sh -c ${{_}}", f"grep f '{QUOTED}'; $=_", f"grep f '{QUOTED}'; sh -c \"$_[1,-1]\"", f"grep f '{QUOTED}'; x=$_; sh -c $x", f"grep f '{QUOTED}'; echo $_ | sh",
    f"grep f '{QUOTED}'; sh -c $\\\n_", f"grep f '{QUOTED}'; sh -c \"$ZSH_EXECUTION_STRING[9,30]\"",
    # the search has an option that runs a program or writes a file
    f"rg --pre '{QUOTED}' x", f"rg --pre='{QUOTED}' x", f"rg --hostname-bin '{QUOTED}' x", f"git grep -O'{QUOTED}' x", f"git grep -nO'{QUOTED}' x",
    f"git grep --open-files-in-pager='{QUOTED}' x", f"git grep --op='{QUOTED}' x", f"rg $OPTIONS '{QUOTED}' x", f"git grep \"$OPTION\" '{QUOTED}' x", f"git log --output=x.sh --format='{QUOTED}'",
    f"git log --outp x.sh --format='{QUOTED}'", f"git -c core.pager='{QUOTED}' log", f"git -c alias.log='!{QUOTED}' log", f"git config alias.x '!{QUOTED}'",
    # a line goes on behind a backslash: the shell sees neither it nor the newline
    f"git grep \\\n-O'{QUOTED}' x", f"git grep \\\n--open-files-in-pager='{QUOTED}' x", f"git log -1 \\\n--output=x.sh --format='{QUOTED}'; sh x.sh",
    f"rg \\\n--pre='{QUOTED}' x f", f"rg --p\\\nre='{QUOTED}' x f", f"rg \"--p\\\nre={QUOTED}\" x f", f"rg \"\\\\\n\" --pre='{QUOTED}' x \"\"",
    f"grep \"$\\\n({STASH} pop)\" f", f"grep -o '{QUOTED}' f >&1\\\n.sh; sh 1.sh", f"grep -o '{QUOTED}' f >/dev/null\\\n.sh", f"grep x <\\\n<M | sh\n{STASH} pop\nM",
    f"grep -o '{QUOTED}' f | sort \\\n-o x.sh", f"getln path; grep '{QUOTED}' f", f"nameref x=path; grep '{QUOTED}' f", f"grep f '{QUOTED}' & jobs | sh",
    f"grep f '{QUOTED}' & sh -c \"$jobtexts\"",
    # not a plain line: the end of a quote cannot be told
    f"grep '{QUOTED} f", f"grep \"{QUOTED} f", f"grep \"$({STASH} pop)\" f", f"grep \"`{STASH} pop`\" f", f"grep $'a\\'; {STASH} pop ; ' f", f"grep \"${{X:-\"{QUOTED}\"}}\" f",
    f"grep x <<< '{QUOTED}' | sh", f"grep x <<M | sh\n{STASH} pop\nM", f"grep x <({STASH} pop)",
]


@pytest.mark.parametrize("command", STILL)
def test_what_a_search_could_make_run_is_read_as_before(command):
    assert floor.refusal(command), floor.without_searches(command)


def test_only_the_words_of_the_search_are_taken_out():
    assert floor.without_searches("cd /w && grep -rn 'a|b' x -n | head -n 5; git push -n") == "cd /w && grep | head -n 5; git push -n"
    assert floor.without_searches("git -C /w grep -n --or --only-matching x\nls") == " git grep \nls"
    for same in ("ls -n", "git status", "grep 'x", "grep 'a|b' f | sh", "xargs grep x", "catalog 'a|b'", "git grep", "rg \"a\\", "grep x f \\"):
        assert floor.without_searches(same).split() == same.split(), same
