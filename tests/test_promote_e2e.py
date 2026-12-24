"""Promote and rollback end to end in a throwaway install: HOME and SM_STABLE in a temporary directory (R7 of the
dod13 review: no test ran them against a real layout).

The two releases are stubs that log every call (no build, no network, and no review gate: the real `self
migrate-state` is a gated writer, tested in test_core_statemove.py). Everything else runs for real: the switch-pending
file, the order of the state moves of both releases, the launcher, the atomic pointers, the link in ~/.local/bin, and
bin/rollback itself, back and forward again. Build, smoke and the review gate of bin/promote are not run here;
tests/test_promote_script.py covers their decisions.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "bin" / "promote_lib.sh"
ROLLBACK = REPO / "bin" / "rollback"
STUB = """#!/bin/sh
echo "{name} $*" >> "$HOME/calls.log"
case "$*" in
  "self migrate-state --help") exit 0 ;;
  "--format json self migrate-state --list") cat "$(dirname "$STEUERMASCHINE_USER_CONFIG")/moves.json" ;;
  ship) echo started; read -r go; echo "$(cat "$STEUERMASCHINE_PINNED/words") $go" ;;
  "self config") echo "user file $STEUERMASCHINE_USER_CONFIG pinned $STEUERMASCHINE_PINNED" ;;
  "--format json self config") [ -f "$STEUERMASCHINE_PINNED/broken" ] && exit 70; echo '{{"plugin_loaded": true}}' ;;
esac
"""


def env_for(tmp_path: Path) -> dict[str, str]:
    """A temporary HOME, the throwaway SM_STABLE, and a `ps` that shows no running step (other builders' real steps on
    this machine must not make the test wait)."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    (fake / "ps").write_text("#!/bin/sh\necho '1 /sbin/launchd'\n")
    (fake / "ps").chmod(0o755)
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("STEUERMASCHINE_", "SM_", "HZ_", "XDG_"))}
    return {**keep, "HOME": str(home), "SM_STABLE": str(tmp_path / "stable"), "PATH": f"{fake}:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(home / ".config"), "XDG_STATE_HOME": str(home / ".local" / "state"), "XDG_CACHE_HOME": str(home / ".cache")}


def release(stable: Path, name: str, *old: str) -> Path:
    """releases/NAME with its own user config and a stub `steuermaschine` that logs its calls to $HOME/calls.log. It knows
    the move of each file in OLD, which is still at its old name."""
    rel = stable / "releases" / name
    (rel / "venv" / "bin").mkdir(parents=True)
    (rel / "moves.json").write_text(json.dumps({"moves": [{"old": path, "new": f"{path}.new", "state": "old"} for path in old]}) + "\n")
    (rel / "user-config.toml").write_text(f'# release {name}\n[project]\nname = "p"\nplugin = "heinzel"\n')
    entry = rel / "venv" / "bin" / "steuermaschine"
    entry.write_text(STUB.format(name=name))
    entry.chmod(0o755)
    return rel


def promote(env: dict[str, str], name: str) -> subprocess.CompletedProcess[str]:
    """The switch half of bin/promote, step for step: what moves, pending file, wait for running steps, state, launcher, pointers."""
    script = f'''
set -u
. "{LIB}"
stable="$SM_STABLE"; rel="$stable/releases/{name}"; cand="$rel/venv/bin/steuermaschine"
live_rel=""; [ -x "$stable/current/venv/bin/steuermaschine" ] && live_rel="$(cd "$stable/current" && pwd -P)"
releases=("$cand" "$rel/user-config.toml" "${{live_rel:+$live_rel/venv/bin/steuermaschine}}" "${{live_rel:+$live_rel/user-config.toml}}")
moves="$(state_to_move "${{releases[@]}}")"
if [ -n "$moves" ]; then
  mark_switch_pending; trap clear_switch_pending EXIT
  wait_idle 0 0 >/dev/null || exit 3
  migrate_state_to "${{releases[@]}}" || exit 4
fi
install_launcher "$stable" || exit 5
point_current "$stable" "{name}" || exit 6
link_sm "$stable" || exit 7
'''
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=120)


def live(env: dict[str, str]) -> str:
    """Which release's user config the live `sm` runs with, as `sm self config` reports it (the launcher sets it)."""
    out = subprocess.run([str(Path(env["HOME"]) / ".local" / "bin" / "sm"), "self", "config"],
                         capture_output=True, text=True, env=env, timeout=60, cwd=env["HOME"])
    assert out.returncode == 0, out.stderr
    words = out.stdout.split()
    config, pinned = Path(words[2]), Path(words[4])
    assert config == pinned / "user-config.toml", out.stdout  # code and config switch together
    return pinned.name


def calls(env: dict[str, str]) -> list[str]:
    log = Path(env["HOME"]) / "calls.log"
    lines = log.read_text().splitlines() if log.exists() else []
    log.unlink(missing_ok=True)
    return [line for line in lines if "--help" not in line and "self config" not in line and "--list" not in line]


def pointers(stable: Path) -> tuple[str, str | None]:
    previous = stable / "previous"
    return os.readlink(stable / "current"), os.readlink(previous) if previous.is_symlink() else None


def test_promote_twice_then_rollback_back_and_forward(tmp_path):
    env = env_for(tmp_path)
    stable = Path(env["SM_STABLE"])
    queue = tmp_path / "queue"
    release(stable, "r1")
    release(stable, "r2", str(queue))
    pending = Path(env["HOME"]) / ".cache" / "sm-promote-switch-pending"

    first = promote(env, "r1")
    assert first.returncode == 0, first.stderr
    assert pointers(stable) == ("releases/r1", None) and live(env) == "r1"
    calls(env)
    second = promote(env, "r2")
    assert second.returncode == 0, second.stderr
    # the live release moves back what only it knows, then the new one moves forward; both before the switch
    moves = calls(env)
    assert len(moves) == 2 and moves[0].startswith("r1 self migrate-state --back --keep ") and moves[1] == "r2 self migrate-state"
    assert pointers(stable) == ("releases/r2", "releases/r1") and live(env) == "r2"
    assert not pending.exists()  # each switch removed its own pending file
    (tmp_path / "queue.new").touch()  # what the move made; r1 does not know this name
    (stable / "releases" / "r2" / "moves.json").write_text(json.dumps({"moves": [{"old": str(queue), "new": f"{queue}.new", "state": "moved"}]}) + "\n")

    back = subprocess.run(["bash", str(ROLLBACK)], capture_output=True, text=True, env=env, timeout=120)
    assert back.returncode == 0, back.stderr
    assert "rollback: live is now releases/r1 (was releases/r2)" in back.stderr
    assert f"r1 reads the state under other names, so the switch waits for the commands that write: {queue}.new -> {queue}" in back.stderr
    moves = calls(env)  # the same order towards the previous release
    assert len(moves) == 2 and moves[0].startswith("r2 self migrate-state --back --keep ") and moves[1] == "r1 self migrate-state"
    assert pointers(stable) == ("releases/r1", "releases/r2") and live(env) == "r1" and not pending.exists()

    forward = subprocess.run(["bash", str(ROLLBACK)], capture_output=True, text=True, env=env, timeout=120)
    assert forward.returncode == 0, forward.stderr
    assert pointers(stable) == ("releases/r2", "releases/r1") and live(env) == "r2"


def test_two_releases_that_read_the_same_state_switch_at_once_and_a_running_command_ends_in_its_own(tmp_path):
    """24 Dec 2026: v0.74.0 passed its canary at 17:35 and was not live an hour later, for some command always wrote."""
    env, stable = three_releases(tmp_path)
    (stable / "releases" / "r3" / "words").write_text("from r3")  # `ship` reads it only when it is told to go on, after the switch
    running = subprocess.Popen([str(Path(env["HOME"]) / ".local" / "bin" / "sm"), "ship"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    assert running.stdout is not None and running.stdout.readline() == "started\n"  # on a busy machine it is else not yet in r3 when the switch comes
    (tmp_path / "fakebin" / "ps").write_text("#!/bin/sh\necho '4242 /x/python /x/steuermaschine head apply prepare.out'\n")
    done = rollback(env, "--to", "r1")  # a step that writes runs, and nobody waits for it
    assert done.returncode == 0, done.stderr
    assert "waits" not in done.stderr and pointers(stable) == ("releases/r1", "releases/r3") and running.poll() is None
    assert not [call for call in calls(env) if "--back" in call]
    assert running.communicate("after the switch\n", timeout=30)[0] == "from r3 after the switch\n" and running.returncode == 0


def test_rollback_without_a_previous_release_refuses_and_switches_nothing(tmp_path):
    env = env_for(tmp_path)
    stable = Path(env["SM_STABLE"])
    release(stable, "r1")
    assert promote(env, "r1").returncode == 0
    done = subprocess.run(["bash", str(ROLLBACK)], capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 1 and "no previous release" in done.stderr and pointers(stable) == ("releases/r1", None)


def three_releases(tmp_path: Path) -> tuple[dict[str, str], Path]:
    env = env_for(tmp_path)
    stable = Path(env["SM_STABLE"])
    for name in ("r1", "r2", "r3"):
        release(stable, name)
        assert promote(env, name).returncode == 0
    calls(env)
    return env, stable


def rollback(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(ROLLBACK), *args], capture_output=True, text=True, env=env, timeout=120)


def test_rollback_to_a_named_release_switches_there_and_keeps_the_live_one_as_previous(tmp_path):
    """mbxo: --to RELEASE_ID picks any installed release, not only the previous one."""
    env, stable = three_releases(tmp_path)
    assert pointers(stable) == ("releases/r3", "releases/r2")
    done = rollback(env, "--to", "r1")
    assert done.returncode == 0, done.stderr
    assert "rollback: live is now releases/r1 (was releases/r3)" in done.stderr
    assert pointers(stable) == ("releases/r1", "releases/r3") and live(env) == "r1"
    for bad, code, text in ((["--to", "r9"], 1, "no release r9"), (["--to", "../r1"], 2, "not a release id"), (["--to"], 2, "takes a release id"),
                            (["--to", "r1"], 1, "already live"), (["--bogus"], 2, "unknown argument")):
        refused = rollback(env, *bad)
        assert refused.returncode == code and text in refused.stderr, (bad, refused.stderr)
    assert pointers(stable) == ("releases/r1", "releases/r3")


def test_rollback_refuses_a_target_release_that_does_not_start_and_moves_nothing(tmp_path):
    """mbxo: the start check of the target release runs before any state move or switch."""
    env, stable = three_releases(tmp_path)
    (stable / "releases" / "r2" / "broken").write_text("")
    done = rollback(env)
    assert done.returncode == 1 and "does not start" in done.stderr
    assert pointers(stable) == ("releases/r3", "releases/r2") and not [c for c in calls(env) if "migrate-state" in c]


def test_rollback_force_during_run_does_not_wait_for_a_running_step(tmp_path):
    """mbxo: --force-during-run switches although an admission or release step runs; without it the wait refuses."""
    env, stable = three_releases(tmp_path)
    fake = tmp_path / "fakebin" / "ps"
    fake.write_text("#!/bin/sh\necho '4242 /usr/local/bin/sm head admit /tmp/x'\n")
    busy = subprocess.run(["bash", "-c", f'. "{REPO / "bin" / "promote_lib.sh"}"; busy_steps'], capture_output=True, text=True, env=env, timeout=30)
    assert "4242" in busy.stdout  # the fake running step is one the wait would wait for
    done = rollback(env, "--force-during-run")
    assert done.returncode == 0, done.stderr
    assert pointers(stable) == ("releases/r2", "releases/r3")
