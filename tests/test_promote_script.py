"""bin/promote's switch decisions (bin/promote_lib.sh), run in bash with a fake `ps` on PATH and a temporary stable dir.

- a running admission or release step is waited for (bounded), then the switch goes on; still running: refused
- the quality gate's receipt is per commit: a retry of the same candidate does not repeat the gate
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "bin" / "promote_lib.sh"
PROMOTE = LIB.with_name("promote")


def bash(script: str, tmp_path: Path, ps_lines: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run `script` after sourcing the library. `ps_lines`: one listing per `ps` call (the last one repeats)."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    listings = ps_lines or [""]
    for number, text in enumerate(listings):
        (fake / f"ps.{number}").write_text(text)
    (fake / "ps").write_text(
        "#!/bin/bash\n"
        f'n="$(cat "{fake}/count" 2>/dev/null || echo 0)"; echo $((n + 1)) > "{fake}/count"\n'
        f'[ -f "{fake}/ps.$n" ] || n={len(listings) - 1}\n'
        f'cat "{fake}/ps.$n"\n')
    (fake / "ps").chmod(0o755)
    return subprocess.run(["bash", "-c", f'. "{LIB}"; {script}'], capture_output=True, check=False, text=True, timeout=60,
                          env={"PATH": f"{fake}:/usr/bin:/bin", "HOME": str(tmp_path)})


APPLY = "4242 /x/venv/bin/python /x/venv/bin/steuermaschine head apply prepare.out\n"


def test_no_running_step_switches_at_once(tmp_path):
    done = bash("wait_idle 60 0; echo rc=$?", tmp_path, ["123 /bin/zsh\n"])
    assert done.stdout.strip() == "rc=0" and "waiting" not in done.stderr


def test_a_running_step_is_waited_for_and_then_the_switch_goes_on(tmp_path):
    done = bash("wait_idle 60 0; echo rc=$?", tmp_path, [APPLY, APPLY, "123 /bin/zsh\n"])
    assert done.stdout.strip() == "rc=0"
    assert "waiting up to 60s" in done.stderr and "head apply" in done.stderr and "ended after" in done.stderr


def test_a_step_still_running_after_the_bound_refuses_and_names_it(tmp_path):
    done = bash("wait_idle 0 0; echo rc=$?", tmp_path, [APPLY])
    assert done.stdout.splitlines() == [APPLY.strip(), "rc=1"]


def test_read_commands_and_the_grep_itself_are_not_steps(tmp_path):
    listing = "1 /x/venv/bin/steuermaschine head size wt\n2 grep -E head apply\n3 sm release status\n"
    assert bash("busy_steps", tmp_path, [listing]).stdout == ""
    assert "release admit" in bash("busy_steps", tmp_path, ["5 /s/bin/sm release admit 0.9.41\n"]).stdout
    assert "release cut" in bash("busy_steps", tmp_path, ["6 /s/bin/sm release cut 0.9.42 --live\n"]).stdout  # a pipeline


def test_the_gate_receipt_is_per_commit(tmp_path):
    stable = tmp_path / "stable"
    done = bash(f'gate_passed "{stable}" abc && echo before; record_gate "{stable}" abc; gate_passed "{stable}" abc && echo after;'
                f' gate_passed "{stable}" def || echo other', tmp_path)
    assert done.stdout.split() == ["after", "other"]
    assert (stable / "gate-passed" / "abc").read_text().strip().endswith("Z")


def test_promote_sources_the_library_and_offers_the_new_options():
    text = PROMOTE.read_text()
    assert '. "$here/bin/promote_lib.sh"' in text and "wait_idle $((wait_min * 60))" in text
    assert "gate_passed \"$stable\" \"$sha\"" in text and "record_gate \"$stable\" \"$sha\"" in text
    help_text = subprocess.run(["bash", str(PROMOTE), "--help"], capture_output=True, check=False, text=True, timeout=30).stdout
    assert "--wait-idle MIN" in help_text and "--recheck" in help_text


def test_the_gate_receipt_is_written_only_after_head_and_tree_are_checked_unchanged():
    text = PROMOTE.read_text()
    moved = text.index("the checkout moved while the gate ran")
    assert text.index('record_gate "$stable" "$sha"') > moved  # a commit landing during the gate gets no receipt
    assert 'sha="$full"' in text and 'git archive "$full"' in text  # the checked commit is the one built


def test_an_option_without_its_value_is_refused():
    for option in ("--wait-idle", "--red-gate-ok"):
        done = subprocess.run(["bash", str(PROMOTE), option], capture_output=True, check=False, text=True, timeout=30)
        assert done.returncode == 2 and "takes" in done.stderr, option


def test_a_refused_gate_names_the_failing_tests(tmp_path):
    out = tmp_path / "check.out"
    out.write_text("check: FAIL tests\n    =========== short test summary info ===========\n"
                   "    FAILED plugins/heinzel/tests/test_a.py::test_one - AssertionError\n"
                   "    ERROR examples/layer/tests/test_layer.py::test_two\ncheck: PASS typos\n")
    assert bash(f'failed_tests "{out}"', tmp_path).stdout.splitlines() == [
        "FAILED plugins/heinzel/tests/test_a.py::test_one", "ERROR examples/layer/tests/test_layer.py::test_two"]
    assert 'failed_tests "$gate_log"' in PROMOTE.read_text()


def test_the_switch_pending_file_names_this_promote_and_only_it_removes_it(tmp_path):
    pending = tmp_path / ".cache" / "sm-promote-switch-pending"
    done = bash('mark_switch_pending; echo "$$"; cat "$(pending_file)"; clear_switch_pending; [ -f "$(pending_file)" ] || echo gone', tmp_path)
    me, written, gone = done.stdout.splitlines()
    assert written.split()[0] == me and gone == "gone"
    pending.write_text("1 other\n")  # another promote's file
    bash("clear_switch_pending", tmp_path)
    assert pending.read_text() == "1 other\n"
    text = PROMOTE.read_text()
    assert "trap clear_switch_pending EXIT" in text
    for path in (PROMOTE, PROMOTE.with_name("rollback"), PROMOTE.with_name("release_ci.py")):  # it announces itself only when it has waited
        text = path.read_text()
        assert text.index("wait_idle ") < text.index("wait_quiet ") < text.index("mark_switch_pending ||") < text.index("migrate_state_to ")


def test_a_switch_waits_for_a_check_of_sm_ship_by_its_lock_and_not_forever(tmp_path):
    """#1481's successor, 23 December 2026: 0.69.0 went live seven minutes into its check, and the push then repeated the check."""
    import sys
    import time

    lock = tmp_path / "switch-later.lock"
    assert bash(f'wait_checks "{sys.executable}" "{tmp_path}"; echo rc=$?', tmp_path).stdout.strip() == "rc=0"  # nobody ever checked
    holder = subprocess.Popen([sys.executable, "-c", HOLD_SHARED, str(lock), "3"])
    try:
        for _ in range(100):
            if Path(str(lock) + ".held").exists():
                break
            time.sleep(0.05)
        given_up = bash(f'SM_SWITCH_LATER=0; wait_checks "{sys.executable}" "{tmp_path}"; echo rc=$?', tmp_path)
        assert given_up.stdout.strip() == "rc=0" and "has run for 0s; switching beside it" in given_up.stderr
        waited = bash(f'wait_checks "{sys.executable}" "{tmp_path}"; echo rc=$?', tmp_path)
        assert waited.stdout.strip() == "rc=0" and waited.stderr == "" and holder.wait(timeout=1) == 0  # it had let go
    finally:
        holder.wait(timeout=30)
    assert bash('echo "$SM_SWITCH_LATER"', tmp_path).stdout.strip() == "600"
    for path in (PROMOTE, PROMOTE.with_name("release_ci.py")):  # before it announces itself; a rollback is in a hurry and does not wait
        text = path.read_text()
        assert text.index("wait_checks ") < text.index("wait_quiet ") < text.index("mark_switch_pending ||")


def test_a_red_gate_let_through_records_its_reason_next_to_the_receipts(tmp_path):
    stable = tmp_path / "stable"
    done = bash(f'record_red_gate "{stable}" abc "plugin coverage is a known item" "coverage plugin >= 90"; red_gate_log "{stable}";'
                f' gate_passed "{stable}" abc || echo no-receipt', tmp_path)
    log = stable / "gate-red-accepted"
    assert done.stdout.split() == [str(log), "no-receipt"]  # evidence only: a retry still runs the gate
    line = log.read_text().strip()
    assert line.endswith(" abc reason=plugin coverage is a known item red=coverage plugin >= 90") and line[:20].endswith("Z")


def test_promote_records_the_red_gate_reason_and_names_it_in_its_log():
    text = PROMOTE.read_text()
    accepted = text.index("RED GATE ACCEPTED: $redok")
    assert text.index('record_red_gate "$stable" "$sha" "$redok"') > accepted and "reason recorded in $(red_gate_log" in text


def release(tmp_path: Path, name: str, knows: bool = True, fails: str = "") -> Path:
    """A fake `steuermaschine` of one release: logs every call (with its user config) and knows the state moves or not."""
    program = tmp_path / name / "steuermaschine"
    program.parent.mkdir(parents=True)
    program.write_text(
        "#!/bin/bash\n"
        f'echo "{name} $STEUERMASCHINE_USER_CONFIG $*" >> "{tmp_path}/calls"\n'
        + ("" if knows else 'case "$*" in *migrate-state*) exit 2 ;; esac\n')
        + 'case "$*" in *--help) exit 0 ;; esac\n'
        + (f'case "$*" in "{fails}"|"{fails} "*) exit 70 ;; esac\n' if fails else "")
        + 'case "$*" in *--list*) echo \'{"moves": [{"old": "/o/q"}]}\' ;; esac\n')
    program.chmod(0o755)
    return program


def calls(tmp_path: Path) -> list[str]:
    return [line.split(" ", 2)[0] + " " + line.split(" ", 2)[2].replace(" --help", "?") for line in (tmp_path / "calls").read_text().splitlines()]


def test_the_target_moves_forward_after_the_live_release_moved_back_what_only_it_knows(tmp_path):
    new, old = release(tmp_path, "new"), release(tmp_path, "old")
    done = bash(f'migrate_state_to "{new}" new.toml "{old}" old.toml; echo rc=$?', tmp_path)
    assert done.stdout.strip().endswith("rc=0"), done.stderr
    assert calls(tmp_path) == ["new self migrate-state?", "new --format json self migrate-state --list", "old self migrate-state?",
                               f"old self migrate-state --back --keep {calls(tmp_path)[3].rsplit(' ', 1)[1]}", "new self migrate-state?", "new self migrate-state"]
    assert all(line.split()[1] == f"{line.split()[0]}.toml" for line in (tmp_path / "calls").read_text().splitlines())  # each with its own config


def test_a_target_that_knows_no_moves_only_moves_the_live_release_back(tmp_path):
    old, new = release(tmp_path, "old", knows=False), release(tmp_path, "new")
    done = bash(f'migrate_state_to "{old}" old.toml "{new}" new.toml; echo rc=$?', tmp_path)
    assert done.stdout.strip().endswith("rc=0")
    assert [c for c in calls(tmp_path) if not c.endswith("?")] == [calls(tmp_path)[2]] and "--back --keep" in calls(tmp_path)[2]


def test_a_refused_move_stops_the_switch(tmp_path):
    new = release(tmp_path, "new", fails="self migrate-state")
    done = bash(f'migrate_state_to "{new}" new.toml; echo rc=$?', tmp_path)
    assert done.stdout.strip().endswith("rc=1")
    new2 = release(tmp_path, "new2", fails="self migrate-state --back --keep")
    old = release(tmp_path, "old2")
    done = bash(f'migrate_state_to "{old}" old.toml "{new2}" new.toml; echo rc=$?', tmp_path)
    assert done.stdout.strip().endswith("rc=1")


def knowing(tmp_path: Path, name: str, *moves: tuple[str, str], journals: bool = True, answer: str = "") -> str:
    """A fake release with these MOVES, (path, state) each: the two words `state_to_move` takes for it."""
    program = tmp_path / name / "steuermaschine"
    program.parent.mkdir(parents=True)
    rows = [{"old": f"/old/{path}", "new": str(tmp_path / "new" / path), "state": state} for path, state in moves]
    (tmp_path / name / "moves.json").write_text(answer or json.dumps({"action": "list", "moves": rows}))
    program.write_text(f"""#!/bin/sh
case "$*" in
  "self migrate-state --help") echo "{'run states move into their subject' if journals else 'state files'}"; echo "    journals (--back)" ;;
  "--format json self migrate-state --list") cat "{tmp_path / name / 'moves.json'}" ;;
  *) echo "{name} $*" >> "$HOME/calls" ;;
esac
""")
    program.chmod(0o755)
    return f'"{program}" "{tmp_path / name}.toml"'


def test_a_switch_moves_state_only_when_the_two_releases_read_it_under_other_names(tmp_path):
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / "gone").touch()
    done = [("queue", "new"), ("lock", "none"), ("log", "moved")]
    live = knowing(tmp_path, "live", *done)
    ask = lambda target, other=live: bash(f"state_to_move {target} {other}", tmp_path)  # noqa: E731
    assert (ask(knowing(tmp_path, "same", *done, ("fresh", "none"))).stdout, ask(live, "").stdout) == ("", "")
    assert ask(knowing(tmp_path, "forward", *done, ("focus", "old"))).stdout == f"/old/focus -> {tmp_path / 'new' / 'focus'}\n"
    more = knowing(tmp_path, "more", *done, ("gone", "new"), ("deleted", "new"), ("never", "none"))  # `deleted` is no file any more
    assert ask(knowing(tmp_path, "fewer", *done), more).stdout == f"{tmp_path / 'new' / 'gone'} -> /old/gone\n"
    files = knowing(tmp_path, "files", *done, journals=False)
    assert ask(files).stdout == ask(live, files).stdout == "the run states: files <-> journals\n"
    assert ask(files, "").stdout == ""  # a first install: no run has a state
    assert ask(knowing(tmp_path, "mute", answer="Traceback")).stdout == "unknown: the target release does not list its moves\n"
    assert not (tmp_path / "calls").exists()  # it only asked


RELEASED = (  # the state names of the Heinzel plugin in v0.74.0; a name a later release adds is written here too
    "queue.json", "queue.lock", "queue.log", "train", "release.json", "release.json.*", "release.lock", "release", "release-holds", "release-flow",
    "release-tag-on-main", "release-dropped", "release-rejections", "release-plugins.json", "release-waiver.json", "release-main-gate.json", "merge-freeze",
    "gate.*", "gate-allow-full.log", "alarm.json", "alarm.lock", "note.lock", "ask.lock", "ask-watermark.json", "flakes", "ci-deferred.txt",
    "assets-health.json", "focused-pr-registry.lock", "focused-admission-receipts", "focused-release-admission-attempts", "focused-admission-work",
    "focused-validator", "go-focus.json", "governor.json", "status-slots.json", "next-claims.json", "next.json", "rehearse.json", "live-uv.log",
    "crash-ack.ts", "uv-ack.ts")
SAFE_TO_LOSE: set[str] = set()  # names that left the list after the last release that knew them was gone from every host


def test_no_state_name_of_a_released_version_is_lost():
    from steuermaschine_heinzel import state

    assert set(RELEASED) - SAFE_TO_LOSE == set(state.NAMES)


def test_a_switch_from_the_last_release_moves_nothing_with_every_state_file_present(tmp_path, monkeypatch):
    from steuermaschine.app import Runtime
    from steuermaschine.config import Project
    from steuermaschine.plugins import stack_of
    from steuermaschine.testing import fake_providers, invoke
    from steuermaschine_heinzel import state
    from steuermaschine_heinzel.plugin import plugin

    stack = stack_of(plugin)
    settings, _ = stack.validate({}, tmp_path)
    rt = Runtime(Project(name="heinzel", plugin="heinzel", root=tmp_path, plugins=["heinzel"]), stack, settings, _providers=fake_providers())
    for name in (n.replace("*", "x") for n in RELEASED):  # as an older release left them: the file here, a link at its first name
        new, old = rt.project.home / name, state.old_of(name)
        new.parent.mkdir(parents=True, exist_ok=True)
        old.parent.mkdir(parents=True, exist_ok=True)
        new.write_text("{}")
        old.symlink_to(new)

    def knows(names: tuple[str, ...], word: str) -> str:
        monkeypatch.setattr(state, "NAMES", names)
        listed = invoke(rt, ["--format", "json", "self", "migrate-state", "--list"])
        assert (listed.exit_code == 0 and "status-slots.json" in listed.stdout) or word == "forgetful"
        return knowing(tmp_path, word, answer=listed.stdout)

    now = state.NAMES
    live = knows(RELEASED, "live")
    assert bash(f"state_to_move {knows(now, 'target')} {live}", tmp_path).stdout == ""
    forgetful = knows(tuple(n for n in now if n != "status-slots.json"), "forgetful")
    slots = rt.project.home / "status-slots.json"
    assert bash(f"state_to_move {forgetful} {live}", tmp_path).stdout == f"{slots} -> {state.old_of('status-slots.json')}\n"


def test_what_a_switch_without_moves_leaves_for_later_never_fails_it(tmp_path):
    ran = bash(f"tidy_state {knowing(tmp_path, 'live')}; echo rc=$?", tmp_path)
    assert ran.stdout == "rc=0\n" and (tmp_path / "calls").read_text() == "live self migrate-state\n"
    busy = release(tmp_path, "busy", fails="self migrate-state")
    later = bash(f'tidy_state "{busy}" c.toml; echo rc=$?', tmp_path)
    assert later.stdout == "the journals are made smaller at a later switch\nrc=0\n"


def test_the_name_every_running_command_calls_is_written_only_when_it_leads_elsewhere(tmp_path):
    link = tmp_path / ".local" / "bin" / "sm"
    assert bash(f'link_sm "{tmp_path}/a"', tmp_path).returncode == 0 and link.readlink() == tmp_path / "a" / "bin" / "sm"
    kept = link.lstat().st_ino
    assert bash(f'link_sm "{tmp_path}/a"', tmp_path).returncode == 0 and link.lstat().st_ino == kept
    assert bash(f'link_sm "{tmp_path}/b"', tmp_path).returncode == 0 and link.readlink() == tmp_path / "b" / "bin" / "sm"


def test_promote_and_rollback_migrate_the_state_before_they_switch():
    promote, rollback = PROMOTE.read_text(), PROMOTE.with_name("rollback").read_text()
    assert promote.index("migrate_state_to") < promote.index('say "5/5 switch"') and promote.index("wait_idle $((wait_min") < promote.index("migrate_state_to")
    assert rollback.index("wait_idle") < rollback.index("migrate_state_to") < rollback.index("python3 - ")


# ngjd: the switch holds the writers' lock exclusively, so no write command (they hold it shared) runs under it
HOLD_SHARED = ("import fcntl, sys, time; f = open(sys.argv[1], 'a'); fcntl.flock(f, fcntl.LOCK_SH); "
               "open(sys.argv[1] + '.held', 'w').close(); time.sleep(float(sys.argv[2]))")
TRY_SHARED = "import fcntl, sys; f = open(sys.argv[1], 'a')\ntry:\n    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB); print('free')\nexcept BlockingIOError:\n    print('held')"


def test_promote_holds_the_writers_lock_until_it_releases_it(tmp_path):
    import sys

    lock = tmp_path / "state" / "writers.lock"
    probe = tmp_path / "probe.py"
    probe.write_text(TRY_SHARED)
    done = bash(f'hold_writers "{sys.executable}" "{lock}" 5; echo rc=$?; "{sys.executable}" "{probe}" "{lock}"; '
                f'release_writers; "{sys.executable}" "{probe}" "{lock}"', tmp_path)
    assert done.stdout.split() == ["rc=0", "held", "free"], done.stderr


def test_promote_waits_while_a_writer_holds_the_lock_shared_and_times_out_cleanly(tmp_path):
    import sys
    import time

    lock = tmp_path / "writers.lock"
    holder = subprocess.Popen([sys.executable, "-c", HOLD_SHARED, str(lock), "2"])
    try:
        for _ in range(100):
            if Path(str(lock) + ".held").exists():
                break
            time.sleep(0.05)
        timed_out = bash(f'hold_writers "{sys.executable}" "{lock}" 0; echo rc=$?', tmp_path)
        assert timed_out.stdout.strip() == "rc=1" and "a write command still holds" in timed_out.stderr
        started = time.monotonic()
        waited = bash(f'hold_writers "{sys.executable}" "{lock}" 30; echo rc=$?', tmp_path)
        assert waited.stdout.strip() == "rc=0" and time.monotonic() - started > 0.5, waited.stderr
    finally:
        holder.wait(timeout=30)


def test_the_wait_for_a_quiet_moment_announces_nothing_and_lets_every_other_writer_run(tmp_path):
    import sys
    import time

    lock, pending = tmp_path / "writers.lock", tmp_path / ".cache" / "sm-promote-switch-pending"
    assert bash(f'wait_quiet "{sys.executable}" "{lock}" 0; echo rc=$?', tmp_path).stdout.strip() == "rc=0"  # no lock file: nobody ever wrote
    holder = subprocess.Popen([sys.executable, "-c", HOLD_SHARED, str(lock), "3"])
    try:
        for _ in range(100):
            if Path(str(lock) + ".held").exists():
                break
            time.sleep(0.05)
        assert bash(f'wait_quiet "{sys.executable}" "{lock}" 0; echo rc=$?', tmp_path).stdout.strip() == "rc=1"
        waiting = subprocess.Popen(["bash", "-c", f'. "{LIB}"; wait_quiet "{sys.executable}" "{lock}" 30; echo rc=$?'], stdout=subprocess.PIPE, text=True,
                                   env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
        time.sleep(0.5)
        for _ in range(3):  # `sm queue add` and others, while the switch waits
            other = subprocess.run([sys.executable, "-c", TRY_SHARED, str(lock)], capture_output=True, text=True, check=False, timeout=30)
            assert other.stdout.strip() == "free" and not pending.exists()
        assert waiting.poll() is None
        assert (waiting.communicate(timeout=30)[0] or "").strip() == "rc=0"
    finally:
        holder.wait(timeout=30)


def test_the_switch_bounds_the_wait_of_a_release_that_knows_the_option(tmp_path):
    entry = tmp_path / "sm"
    entry.write_text('#!/bin/sh\ncase "$*" in "self migrate-state --help") echo "  --wait SECONDS" ;; *--list*) echo "{}" ;; *) echo "$*" >> "$HOME/calls" ;; esac\n')
    entry.chmod(0o755)
    done = bash(f'SM_SWITCH_HOLD=7; migrate_state_to "{entry}" c.toml; echo rc=$?', tmp_path)
    assert done.stdout.strip() == "rc=0" and (tmp_path / "calls").read_text() == "self migrate-state --wait 7\n"


def test_promote_takes_the_writers_lock_before_it_switches():
    text = PROMOTE.read_text()
    assert text.index("hold_writers ") < text.index('say "5/5 switch"') < text.index("release_writers")


def test_a_new_write_command_holds_the_switch_back_with_no_list_edit(tmp_path):
    """ngjd: the writers' lock covers every `writes=True` command by its declaration, not by a name in busy_steps."""
    import sys
    import threading
    from types import SimpleNamespace

    from steuermaschine import native

    rt = SimpleNamespace(project=SimpleNamespace(home=tmp_path / "state"))
    brand_new = SimpleNamespace(path="brand new-writer", writes=True)
    inside, leave = threading.Event(), threading.Event()

    def run() -> None:
        with native.writers_lock(rt, brand_new):
            inside.set()
            leave.wait(30)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert inside.wait(10)
        done = bash(f'hold_writers "{sys.executable}" "{tmp_path / "state" / native.WRITERS_LOCK}" 0; echo rc=$?', tmp_path)
        assert done.stdout.strip() == "rc=1"
    finally:
        leave.set()
        worker.join(30)
    assert bash(f'hold_writers "{sys.executable}" "{tmp_path / "state" / native.WRITERS_LOCK}" 0; echo rc=$?', tmp_path).stdout.strip() == "rc=0"
