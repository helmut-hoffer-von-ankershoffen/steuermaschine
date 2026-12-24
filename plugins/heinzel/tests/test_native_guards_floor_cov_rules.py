"""The floor rules of the Bash hook called in process (the subprocess cases in test_native_guards_floor.py go through
`sm-guard` and are not measured): how a command line is split into programs, and each rule on the shapes that only
the splitting reaches (shell -c strings, eval, wrappers, `--`, leading assignments, unbalanced quotes).

Commands are spelled apart (`SKIP`, `MK`, `OLD`) so that no hook that reads this file's text mistakes them for one.
"""

from __future__ import annotations

from datetime import UTC

import pytest

from steuermaschine_heinzel import guard_floor as floor

SKIP = "--no-" + "verify"
MK = "ma" + "ke"
OLD_TOOL = "hz-" + "status"
SHA = "e9c943810ea75cfad155a431a2f168b2a9559828"


def test_words_drop_leading_assignments_and_survive_unbalanced_quotes():
    assert floor.words_of("A=1 B=two git status") == ["git", "status"]
    assert floor.words_of("echo 'unbalanced") == ["echo", "'unbalanced"]  # shlex fails: split on blanks
    assert floor.words_of("X=1") == []


def test_segments_split_shell_c_strings_and_eval_again():
    assert floor.segments("bash -lc 'git status'") == [["bash", "-lc", "git status"]]  # only exactly -c is a command string
    assert floor.segments("zsh -c 'git status'") == [["zsh", "-c", "git status"], ["git", "status"]]
    # separators split the raw line first, so a -c string with `;` reaches the rules as plain segments as well
    assert ["uv", "sync'"] in floor.segments("zsh -c 'git status; uv sync'")
    assert floor.segments("eval git log") == [["eval", "git", "log"], ["git", "log"]]
    assert floor.segments("sh") == [["sh"]]  # a bare shell: nothing to split again
    assert floor.segments(" ; && ") == []


STEP = "sm head apply packet.json"


def runs_the_step(command):
    return any(words[:3] == ["sm", "head", "apply"] for words in floor.segments(command))


@pytest.mark.parametrize("command", [
    f"cat > notes.md <<'M'\n{STEP}\nM",
    f"cat > notes.md <<'M'\nA `{STEP}` waits; so does (it)\nM\ngit status",  # 22 Dec 2026: this blocked an edit of a changelog
    f'tee notes.md <<"END OF IT"\n{STEP}\nEND OF IT',
    f"cd /w; grep x y | head; python3 - <<-'PY'\ntext = \"\"\"\n{STEP}\n\"\"\"\n\t\tPY\nls",
    f"cat > a <<'A' > /dev/null\n{STEP}\nA\ncat > b <<'B'\n{STEP}\nB",
    f"cat <<'A' <<'B'\n{STEP}\nA\n{STEP}\nB",
    f"git commit -m \"$(cat <<'M'\nfix: x\n\n{STEP}\nM\n)\"",
    f"echo it\\'s; cat > a <<'A'  # it's a note\n{STEP}\nA",
    f"# a note first\nset -e; cat > a.sh.txt <<'A'\n{STEP}\nA\ngh pr create --body-file a.sh.txt | tail -1",
])
def test_text_that_a_command_only_writes_is_no_command(command):
    assert not runs_the_step(command) and floor.refusal(command.replace(STEP, "git stash")) is None


@pytest.mark.parametrize("command", [
    STEP, f"git status\n{STEP}", f"cat > notes.md <<'M'\ntext\nM\n{STEP}",
    f"bash <<'M'\n{STEP}\nM", f"cat <<'M' | sh\n{STEP}\nM", f"env -i zsh -s <<'M'\n{STEP}\nM", f"ssh mini <<'M'\n{STEP}\nM",  # it is run
    f"cat > x.sh <<'M'\n{STEP}\nM\nbash x.sh", f"cat > x <<'M'\n{STEP}\nM\n. ./x", f"cat > x <<'M'\n{STEP}\nM\nchmod +x x && ./x",
    f"cat > x <<'M'\n{STEP}\nM\n/tmp/x", f"cat > x <<'M'\n{STEP}\nM\nsm gate run -- bash x", f"cat > x <<'M'\n{STEP}\nM\nbash -c 'date'",
    # review of 2cdeff9, B1: a shell that does not stand where a program is looked for
    f"for h in mini air; do ssh $h <<'M'\n{STEP}\nM\ndone", f"for h in mini air; do ssh $h bash -s <<'M'\n{STEP}\nM\ndone", f"if true; then bash <<'M'\n{STEP}\nM\nfi",
    f"{{ bash <<'M'\n{STEP}\nM\n}}", f"! bash <<'M'\n{STEP}\nM", f"while read -r l; do eval \"$l\"; done <<'M'\n{STEP}\nM", f"env -u X bash <<'M'\n{STEP}\nM",
    f"sudo -u me bash <<'M'\n{STEP}\nM", f"sudo -s <<'M'\n{STEP}\nM", f"timeout -s KILL 9 bash <<'M'\n{STEP}\nM", f"$SHELL <<'M'\n{STEP}\nM", f"ksh <<'M'\n{STEP}\nM",
    f"xargs -L1 env <<'M'\n{STEP}\nM", f"make -f - <<'M'\nall:\n\t{STEP}\nM", f"cat > ~/bin/tidy <<'M'\n{STEP}\nM\ntidy", f"awk '{{system($0)}}' <<'M'\n{STEP}\nM",
    f"$(cat <<'M'\n{STEP}\nM\n)", f"`cat <<'M'\n{STEP}\nM\n`", f"sm gate run -- $(cat <<'M'\n{STEP}\nM\n)", f"ls; \"$(cat <<'M'\n{STEP}\nM\n)\"",  # what it prints is run
    f"cat > cat <<'M'\n{STEP}\nM\n./cat", f"git status; \"$RUN\" <<'M'\n{STEP}\nM", f"nohup zsh <<'M'\n{STEP}\nM",
    f"cat > notes.md <<M\n$({STEP})\nM", f"cat > notes.md <<\\M\n{STEP}\nM",  # the shell runs $(...) in such a body; `\\M` is read as strictly
    f"cat > notes.md <<'M'\n{STEP}", f"cat > notes.md <<'M'\n{STEP}\n M",  # it does not end
    f"echo \"<<'M'\"\n{STEP}\nM", f"echo '<<\"M\"'\n{STEP}\nM", f"cat <<<'M'\n{STEP}\nM", f"ls # <<'M'\n{STEP}\nM", f"echo \"a\nb <<'M'\"\n{STEP}\nM",  # no here-document
])
def test_what_is_run_stays_covered_wherever_the_text_comes_from(command):
    assert runs_the_step(command), floor.segments(command)


def test_the_git_rule_reads_the_whole_text_as_before():
    assert floor.refusal(f"cat > notes.md <<'M'\ngit push {SKIP}\nM") == floor.GIT_BLOCKED


def test_programs_follow_wrappers_their_options_and_every_double_dash():
    words = ["env", "-i", "PATH=/bin", "nice", "-n", "10", "timeout", "30", "pytest", "-q"]
    assert [words[i] for i in floor.programs(words)] == ["env", "nice", "timeout", "pytest"]
    gated = ["sm", "gate", "run", "--", "uv", "run", "pytest"]
    assert [gated[i] for i in floor.programs(gated)] == ["sm", "uv"]
    assert floor.programs(["nohup"]) == [0]  # a wrapper with nothing after it
    assert floor.programs(["sm", "lim", "--"]) == [0]  # a trailing -- names no program


@pytest.mark.parametrize("command", [
    f"git push {SKIP}", "git push --force-with-lease=main", "git commit -n -m x", "cd /r && git push -f origin x",
])
def test_the_git_rule_refuses_skipping_hooks_and_force(command):
    assert floor.git_refusal(command) == floor.GIT_BLOCKED == floor.refusal(command)


@pytest.mark.parametrize("command", ["git commit -f -m x", "git push origin HEAD:refs/heads/fix/x", "git status"])
def test_the_git_rule_allows_a_forced_commit_and_plain_pushes(command):
    assert floor.git_refusal(command) is None


@pytest.mark.parametrize("command", [
    f"nohup {OLD_TOOL} --json",
    f"bash -c '{OLD_TOOL}'",
    f"python3 ~/Code/heinzel-management/tools/{OLD_TOOL}",
    "uv run /x/hz_" + "status.py",
    f"sm gate run -- {OLD_TOOL}",
])
def test_the_old_tool_rule_finds_a_retired_script_wherever_it_runs(command):
    assert floor.old_tool_refusal(command) == floor.OLD_TOOL_BLOCKED


@pytest.mark.parametrize("command", [f"cat ~/.local/bin/{OLD_TOOL}", f"grep {OLD_TOOL} notes.md", f"echo {OLD_TOOL}", "sm tools map"])
def test_the_old_tool_rule_lets_readers_and_mentions_pass(command):
    assert floor.old_tool_refusal(command) is None


def test_the_make_rule_refuses_the_pr_target_behind_wrappers_only():
    assert floor.make_pr_refusal(f"env CI=1 {MK} -j2 pr") == floor.MAKE_PR_BLOCKED
    assert floor.make_pr_refusal(f"sm gate run -- g{MK} pr") == floor.MAKE_PR_BLOCKED
    assert floor.make_pr_refusal(f"{MK} check") is None
    assert floor.make_pr_refusal("echo pr") is None


@pytest.mark.parametrize("command", [
    f"gh workflow run ci.yml --ref {SHA}",
    f"gh workflow run ci.yml -r {SHA[:9]}",
    "gh workflow run ci.yml --ref $(gh pr view 812 --json headRefOid -q .headRefOid)",
    f"gh workflow run ci.yml --ref={SHA}",
    "gh workflow run ci.yml -f ref=refs/pull/812/head",
    "gh api repos/o/r/actions/workflows/ci.yml/dispatches -F sha=$HEAD_SHA",
    f"gh workflow run ci.yml --ref '{SHA}",  # unbalanced quotes are still read
])
def test_the_dispatch_rule_refuses_a_pr_head_sha(command):
    assert floor.dispatch_refusal(command) == floor.DISPATCH_BLOCKED


@pytest.mark.parametrize("command", [
    "gh workflow run ci.yml --ref main",
    "gh workflow run ci.yml -f lanes=web-1",
    "gh api repos/o/r/pulls/812 -F sha=" + SHA,  # not a dispatch
    "gh api repos/o/r/actions/workflows/ci.yml/dispatches --ref " + SHA,  # --ref is not a field of gh api
    "gh workflow run ci.yml --ref",
])
def test_the_dispatch_rule_allows_branches_and_other_api_calls(command):
    assert floor.dispatch_refusal(command) is None


@pytest.mark.parametrize("version, expected", [
    ("0.9.99", ("release", "run")),
    ("0.9.99rc1", ("release", "run")),  # an rc cut is the same write step
    ("1.0.0rc2", ("release", "run")),
    ("0.9.99rc0", ("release", "0.9.99rc0")),  # not an exact version: no shortcut
    ("0.9.99rc01", ("release", "0.9.99rc01")),
    ("0.9.99rc1\uff12", ("release", "0.9.99rc1\uff12")),  # ASCII release numbers only
    ("0.9.99.dev1", ("release", "0.9.99.dev1")),
])
def test_an_exact_release_version_is_the_run_step_for_finals_and_candidates(version, expected):
    assert floor.sm_step(["sm", "release", version], 0) == expected


def test_the_switch_rule_refuses_write_steps_only_while_a_live_promote_switches(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("HOME", str(tmp_path))
    step = "sm --format json head apply /r/packet.json --approved " + "a" * 64
    assert floor.sm_step(step.split(), 0) == ("head", "apply")
    assert floor.sm_step(["sm", "--format=json", "go"], 0) is None
    assert floor.switch_refusal(step) is None  # no pending file
    pending = tmp_path.joinpath(*floor.PENDING)
    pending.parent.mkdir(parents=True)
    pending.write_text(f"{os.getpid()}\n")
    assert floor.switch_refusal(step) == floor.SWITCH_BLOCKED.format(pid=os.getpid()) == floor.refusal(step)
    assert floor.switch_refusal("sm head status") is None  # a read is never held
    pending.write_text("not-a-pid")
    assert floor.switch_pending() is None and floor.switch_refusal(step) is None
    assert floor.refusal("git status") is None


def test_the_switch_rule_ignores_a_pending_file_whose_pid_was_reused(tmp_path, monkeypatch):
    import os
    import subprocess
    from datetime import datetime

    monkeypatch.setenv("HOME", str(tmp_path))
    step = "sm head apply /r/packet.json --approved " + "a" * 64
    pending = tmp_path.joinpath(*floor.PENDING)
    pending.parent.mkdir(parents=True)
    now = datetime(2026, 11, 13, 16, 10, tzinfo=UTC).timestamp()
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")

    def ps(etime, rc=0):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, rc, etime, ""))

    ps("00:05\n")  # the process with that pid started 5 s ago, long after the promote wrote the file: reused
    assert floor.switch_pending(now) is None
    ps("15:00\n")  # started before the file was written: the promote itself
    assert floor.switch_pending(now) == os.getpid()
    ps("", rc=1)  # the start cannot be read: the file holds
    assert floor.switch_pending(now) == os.getpid()
    ps("00:05\n")
    pending.write_text(f"{os.getpid()}\n")  # no time in the file: the pid alone decides, as before
    assert floor.switch_pending(now) == os.getpid() and floor.switch_refusal(step) is not None


def test_the_switch_file_holds_when_ps_cannot_run_or_answers_nonsense(tmp_path, monkeypatch):
    import os
    import subprocess

    monkeypatch.setenv("HOME", str(tmp_path))
    pending = tmp_path.joinpath(*floor.PENDING)
    pending.parent.mkdir(parents=True)
    pending.write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")

    def broken(*_a, **_k):
        raise subprocess.TimeoutExpired("ps", 10)

    monkeypatch.setattr(subprocess, "run", broken)
    assert floor.switch_pending() == os.getpid()  # fail closed
    assert floor._elapsed_seconds("") is None and floor._elapsed_seconds("x-01:02") is None and floor._elapsed_seconds("1-00:00:01") == 86401.0


BD = "b" + "d"  # spelled apart: the hook reads the command lines that write this file


@pytest.mark.parametrize(("command", "verb"), [
    (f"{BD} create 'Logo is cut off' -p 1", "create"), (f"{BD} --db /x/.beads new 'A title here'", "new"), (f"cd /r && {BD} q 'Quick one'", "q"),
    (f"{BD} create-form", "create-form"), (f"{BD} todo add 'Something'", "todo add"), (f"env BEADS_DIR=/x {BD} -C /r create t", "create"),
    (f"zsh -c '{BD} create t'", "create"),
])
def test_the_bead_rule_refuses_every_raw_bd_creation_and_names_sm_work_add(command, verb):
    why = floor.refusal(command)
    assert why == floor.BEAD_BLOCKED.format(verb=verb) and "sm work add" in why


@pytest.mark.parametrize("command", [
    f"{BD} list --json", f"{BD} show abc", f"{BD} create --help", f"{BD} create t --dry-run", f"{BD} close abc --reason done",
    f"{BD} update abc --append-notes x", f"{BD} comments add abc '{BD} create is refused'", f"grep '{BD} create' notes.md", "sm work add 'A title here'",
    f"{BD} label remove abc ui", f"{BD} todo", f"{BD} update abc --remove-label size:s --add-label size:m",
    f"{BD} label remove abc phase:idea && {BD} label add abc phase:clarified",
])
def test_the_bead_rule_allows_reads_other_writes_and_label_swaps(command):
    assert floor.bead_refusal(command) is None


@pytest.mark.parametrize(("command", "label"), [
    (f"{BD} update abc --remove-label size:s", "size:s"), (f"{BD} update abc --remove-label ui,sev:major", "sev:major"),
    (f"{BD} label remove abc phase:idea", "phase:idea"),
])
def test_the_bead_rule_refuses_removing_a_required_label_without_a_replacement(command, label):
    why = floor.refusal(command)
    assert why and label in why and "sm work set" in why


KILL_REFUSED = ["pkill -f 'sleep 300' -P 1", "/usr/bin/pkill hz", "killall node", "sudo -n killall fseventsd", "cd /w && pkill -x hz",
                "zsh -c 'pkill -f hz'", "ls | xargs pkill", "ps -ax | grep x | cut -c1-120; pkill -f \"sleep 300\" -P 1\necho done",
                "python3 - <<PY\nprint(1)\nPY\npkill -f x", "x=$(pkill -f y)", "kill -9 -1", "kill -TERM -- -1", "kill -s TERM -1"]
KILL_ALLOWED = ["kill 4711", 'kill "$p"', "kill -9 4711", "kill -1 4711", "kill -0 $p", "kill -- -4711", "pgrep -f hz", "man pkill",
                "grep -rn pkill src", "git commit -m 'docs: no pkill; no killall'", 'sm note "never pkill; note the PID"']


@pytest.mark.parametrize("command", KILL_REFUSED)
def test_refuses_to_end_processes_by_name_or_all_of_them(command):
    why = floor.refusal(command)
    assert why and why.startswith("Blocked: no ") and "PID" in why


@pytest.mark.parametrize("command", KILL_ALLOWED)
def test_ending_a_known_pid_and_mentions_are_allowed(command):
    assert floor.refusal(command) is None


KILL_REFUSED_TOO = ["if pgrep x; then pkill x; fi", "for p in $P; do pkill -P $p; done", "x || { pkill -P $p; echo ended; }", "! pkill x", "trap 'pkill -f x' EXIT",
                    "ssh mini pkill -f x", "ssh -o BatchMode=yes mini 'cd /w; killall node'", "zsh -lc 'pkill x'", "sudo -u me pkill x", "timeout -s KILL 5 pkill x",
                    "ls | xargs -I {} pkill -f {}", "if a; then kill -9 -1; fi", "kill $(pgrep -f x)", "kill -9 `pgrep x`", "pgrep -f 'sleep 300' -P 1 | xargs kill -9"]
KILL_ALLOWED_TOO = ["git commit -m 'fix(guard): x\n\npkill and killall are refused now.'", 'sm note "a\npkill b"', "command -v pkill", "grep -rn -- pkill src",
                    "kill $(pgrep -P $p) $p", "trap 'kill $p' EXIT", 'kill "$p"; pgrep -fl x', "ssh mini 'pgrep -fl hz'", "sudo -u me kill 4711"]


@pytest.mark.parametrize("command", KILL_REFUSED_TOO)
def test_refuses_it_also_behind_words_of_the_shell_elsewhere_and_by_search(command):
    why = floor.refusal(command)
    assert why and why.startswith("Blocked: no ") and "PID" in why


@pytest.mark.parametrize("command", KILL_ALLOWED_TOO)
def test_texts_of_several_lines_and_children_of_a_known_pid_are_allowed(command):
    assert floor.refusal(command) is None
