# promote_lib.sh: the parts of bin/promote that decide when to switch, sourced by it (and by its tests).
# Functions only; nothing runs when this file is sourced.

# These three bounds are for a switch that moves state (state_to_move); any other switch waits for nobody.
# How long a switch may hold new write commands back once it has announced itself (mark_switch_pending): seconds, for the
# announcement comes only after the wait. A write command that meets it waits it out (native.SWITCH_SECONDS, above this).
SM_SWITCH_HOLD="${SM_SWITCH_HOLD:-20}"
# How long the follower's switch and a rollback look for a quiet moment before that, with nobody held back.
SM_SWITCH_WAIT="${SM_SWITCH_WAIT:-120}"
# How long such a switch waits for a check of `sm ship` (native.SWITCH_LATER_LOCK, held shared while it runs). A check that ends
# under another version has to be adopted by it: on 23 December 2026 that cost seven minutes, and the push repeated the check.
SM_SWITCH_LATER="${SM_SWITCH_LATER:-600}"

# The admission and release steps that must not see the live `sm` change under them, as `ps` lines (at most 5).
# The same steps as WRITE_STEPS of the plugin's guard_floor.py; tests/test_promote_script.py holds the two equal.
busy_steps() {
  ps -axo pid=,command= | grep -E '(steuermaschine|/sm|sm-dev)( --format[ =][a-z]+)? (head (prepare|apply|admit|validate)|release (admit|resume|cut|drive|run))|hz-focused-admit (prepare|apply)|hz-release( |$)|hz_focused_admit' | grep -v grep | head -5
}

# wait_idle MAX_SECONDS POLL_SECONDS: 0 once no step runs; 1 when one still runs after MAX_SECONDS (its lines on stdout).
# A running step is waited for, not refused: the gate, build and smoke already passed and stay valid for this commit.
wait_idle() {
  local max="$1" poll="$2" waited=0 told=0 busy
  while busy="$(busy_steps)"; [ -n "$busy" ]; do
    if [ "$waited" -ge "$max" ]; then echo "$busy"; return 1; fi
    if [ "$told" = 0 ]; then told=1; echo "promote: a write step is running; waiting up to ${max}s for it to end, then switching:" >&2; echo "$busy" | sed 's/^/    /' >&2; fi
    sleep "$poll"; waited=$((waited + poll))
  done
  [ "$told" = 0 ] || echo "promote: the write step ended after ${waited}s" >&2
  return 0
}

# hold_writers PYTHON LOCKFILE MAX_SECONDS: 0 once this shell holds the writers' lock (native.WRITERS_LOCK) exclusively
# on fd 9; 1 when a write command still holds it after MAX_SECONDS. Every write command holds it shared for its whole
# run, so no writer runs under the switch, whatever its name (ngjd). The lock belongs to the open file of fd 9: it is
# held until release_writers or the end of the promote, and the kernel frees it if the promote dies.
hold_writers() {
  local py="$1" lock="$2" max="$3"
  mkdir -p "$(dirname "$lock")" && exec 9>>"$lock" || { echo "promote: cannot open the writers' lock $lock" >&2; return 1; }
  "$py" -c '
import fcntl, sys, time
deadline = time.monotonic() + float(sys.argv[1])
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.25)
' "$max" && return 0
  exec 9>&-
  echo "promote: a write command still holds the writers' lock $lock after ${max}s" >&2
  return 1
}
release_writers() { exec 9>&-; }

# wait_quiet PYTHON LOCKFILE MAX_SECONDS: 0 at the first moment in which no write command holds the writers' lock; 1 when
# there was none in MAX_SECONDS. It only looks: the lock is taken for no time at all and nothing is announced, so every
# other command runs on while a switch waits. A caller goes on after 1 too: with new writers held back for
# SM_SWITCH_HOLD seconds the running ones end, unless one of them is really long; then the switch gives up.
wait_quiet() {
  [ -e "$2" ] || return 0
  "$1" -c '
import fcntl, sys, time
deadline = time.monotonic() + float(sys.argv[2])
with open(sys.argv[1], "a") as handle:
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            sys.exit(0)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                sys.exit(1)
            time.sleep(0.1)
' "$2" "$3"
}

# wait_checks PYTHON STATE_DIR: wait until no `sm ship` checks a head any more, at most SM_SWITCH_LATER seconds. The lock says so,
# not the text of a command line: a shell whose text only names the command is no check.
wait_checks() {
  wait_quiet "$1" "$2/switch-later.lock" "$SM_SWITCH_LATER" || echo "promote: a check of sm ship has run for ${SM_SWITCH_LATER}s; switching beside it" >&2
}

# The switch-pending file: while it names a live promote, a write command waits (and the Bash hook,
# guard_floor.switch_refusal, refuses new admission and release steps), so none starts under the switch. Write it only
# after wait_idle and wait_quiet: from here on everybody else waits.
pending_file() { echo "${HOME}/.cache/sm-promote-switch-pending"; }
mark_switch_pending() { mkdir -p "$(dirname "$(pending_file)")" && echo "$$ $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$(pending_file)"; }
clear_switch_pending() {  # only our own file: another promote's is not ours to remove
  local f; f="$(pending_file)"
  [ -f "$f" ] && [ "$(cut -d' ' -f1 "$f")" = "$$" ] && rm -f "$f"
  return 0
}

# The quality gate's receipt for one commit: written only when bin/check was green, so a retry of the same candidate
# (after a refused switch) does not repeat the 7-minute gate. Keyed by the full commit SHA of a clean checkout.
gate_receipt() { echo "$1/gate-passed/$2"; }           # gate_receipt STABLE SHA
gate_passed() { [ -f "$(gate_receipt "$1" "$2")" ]; }  # gate_passed STABLE SHA
record_gate() {                                         # record_gate STABLE SHA
  mkdir -p "$1/gate-passed" && date -u +%Y-%m-%dT%H:%M:%SZ > "$(gate_receipt "$1" "$2")"
}

# A red gate let through with --red-gate-ok: its reason, kept next to the receipts (one line per acceptance: when, the
# commit, the reason, the red gates). It is evidence, not a receipt: gate_passed never reads it, so a retry runs the gate.
red_gate_log() { echo "$1/gate-red-accepted"; }        # red_gate_log STABLE
record_red_gate() {                                     # record_red_gate STABLE SHA REASON RED_GATES
  mkdir -p "$1" && printf '%s %s reason=%s red=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$2" "$3" "$4" >> "$(red_gate_log "$1")"
}

# verdict_holds PYTHON STABLE REPO SHA CANDIDATE_CHECKER: 0 when the promote verdict on SHA holds. The candidate's own
# checker decides, and so does the live release's checker (STABLE/current/src/bin/promote_verdict.py) when it has one:
# a candidate that weakens or breaks its own checker is still judged by the reviewed one. Only before the first release
# with a checker does the candidate's copy decide alone (bootstrap; it says so). Messages go to stderr.
verdict_holds() {
  local python="$1" stable="$2" repo="$3" sha="$4" cand="$5" live="$2/current/src/bin/promote_verdict.py" rc=0
  "$python" -I "$cand" check "$stable" "$repo" "$sha" || rc=1
  if [ -f "$live" ]; then
    "$python" -I "$live" check "$stable" "$repo" "$sha" || { echo "verdict: the live release's checker refuses it" >&2; rc=1; }
  else
    echo "verdict: the live release has no promote_verdict.py: the candidate's checker alone decides (bootstrap)" >&2
  fi
  return "$rc"
}

# The failing test ids of a bin/check output (pytest's short summary), so a refused promote names them (bead t84w:
# a refusal that said only "check: FAIL tests" left the flaky test unknown). At most 20.
failed_tests() { grep -oE '(FAILED|ERROR) [^ ]+::[^ ]+' "$1" | head -20; }

# migrate_state_to TARGET TARGET_CONFIG [LIVE LIVE_CONFIG]: move the state files to the names the TARGET release uses,
# before the switch to it. TARGET and LIVE are the `steuermaschine` programs of two releases, each run with its own
# user config. LIVE (the release that runs now) first moves back what only it knows (`--back --keep` the target's
# list), then TARGET moves forward what it knows. A release without `self migrate-state` knows no moves. Each step
# logs every rename (also to state-migrations.log in the project's state directory); any refusal returns 1.
# Run it only while the switch-pending file is written and no write step runs (wait_idle). It waits SM_SWITCH_HOLD
# seconds for the write commands that still run, then it refuses and nothing moved.
knows_moves() {  # also sets hold: the options that bound this release's wait (none for one that has no such option)
  local help; hold=()
  [ -x "$1" ] && help="$(STEUERMASCHINE_USER_CONFIG="$2" "$1" self migrate-state --help 2>/dev/null)" || return 1
  case "$help" in *--wait*) hold=(--wait "$SM_SWITCH_HOLD") ;; esac
}
migrate_state_to() {
  local target="$1" target_config="$2" live="${3:-}" live_config="${4:-}" keep
  keep="$(mktemp)" || return 1
  if knows_moves "$target" "$target_config"; then
    STEUERMASCHINE_USER_CONFIG="$target_config" "$target" --format json self migrate-state --list > "$keep" || { rm -f "$keep"; return 1; }
  else echo '{"moves": []}' > "$keep"; fi
  if [ -n "$live" ] && [ "$live" != "$target" ] && knows_moves "$live" "$live_config"; then
    STEUERMASCHINE_USER_CONFIG="$live_config" "$live" self migrate-state --back --keep "$keep" ${hold[@]+"${hold[@]}"} || { rm -f "$keep"; return 1; }
  fi
  rm -f "$keep"
  if knows_moves "$target" "$target_config"; then STEUERMASCHINE_USER_CONFIG="$target_config" "$target" self migrate-state ${hold[@]+"${hold[@]}"} || return 1; fi
  return 0
}

# state_to_move TARGET TARGET_CONFIG [LIVE LIVE_CONFIG]: what the state needs for a switch to TARGET, one line each; nothing
# when both releases read it under the same names. Only then a switch waits for anybody: every release has its own directory, a
# process that runs keeps its own (STEUERMASCHINE_PINNED), and in the canary's tick both releases write the same state already.
# A release that cannot name its moves counts as one that moves.
state_to_move() {
  local dir; dir="$(mktemp -d)" || { echo "unknown: no temporary directory"; return 0; }
  [ -z "${3:-}" ] || ask_moves "$3" "$4" "$dir/live"   # the live one first: a file that appears in between is in both lists
  ask_moves "$1" "$2" "$dir/target"
  python3 - "$dir" "${3:+live}" <<'PY'
import json, os, sys
folder, live_too = sys.argv[1], sys.argv[2]
def moves(name):
    path = os.path.join(folder, name + ".json")
    if not os.path.exists(path):
        return {}  # a release that knows no moves
    try:
        with open(path) as stream:
            return {row["old"]: row for row in json.load(stream)["moves"]}
    except (ValueError, KeyError, TypeError):
        print(f"unknown: the {name} release does not list its moves")
        return {}
live, target = moves("live"), moves("target")
for old, row in target.items():
    if row.get("state") == "old":
        print(f"{old} -> {row.get('new')}")
for old, row in live.items():
    if old not in target and row.get("state") in ("moved", "new") and os.path.lexists(str(row.get("new"))):
        print(f"{row['new']} -> {old}")
if live_too and len({os.path.exists(os.path.join(folder, name + ".journals")) for name in ("live", "target")}) == 2:
    print("the run states: files <-> journals")
PY
  rm -rf "$dir"
}
ask_moves() {  # ask_moves PROGRAM CONFIG FILE: FILE.json: its moves, FILE.journals: it keeps the runs in journals
  local help; help="$(STEUERMASCHINE_USER_CONFIG="$2" "$1" self migrate-state --help 2>/dev/null)" || return 0
  case "$(tr -s '[:space:]' ' ' <<<"$help")" in *"subject journals"*) : > "$3.journals" ;; esac
  STEUERMASCHINE_USER_CONFIG="$2" "$1" --format json self migrate-state --list > "$3.json" 2>/dev/null || : > "$3.json"
}

# tidy_state TARGET TARGET_CONFIG: after a switch that moved nothing, what `self migrate-state` also does (it makes the alarm
# journal small). It needs a moment without a write command; when there is none, the next switch does it.
tidy_state() {
  knows_moves "$1" "$2" || return 0
  STEUERMASCHINE_USER_CONFIG="$2" "$1" self migrate-state ${hold[@]+"${hold[@]}"} 2>/dev/null || echo "the journals are made smaller at a later switch"
}

# install_launcher STABLE: write STABLE/bin/sm, the launcher every `sm` call goes through (atomic rename). It resolves
# `current` once per process tree and carries the release and its user config to every sm that sm starts.
install_launcher() {
  mkdir -p "$1/bin" || return 1
  cat > "$1/bin/.sm.$$" <<'SH'
#!/bin/sh
# sm: the STABLE steuermaschine. It changes only through bin/promote (and bin/rollback) of the development checkout.
# `current` is resolved ONCE per process tree: STEUERMASCHINE_PINNED carries the release to every sm a running sm starts,
# so a switch never mixes two releases (or a new config with old code) in one tree. STEUERMASCHINE_LIVE is what `current`
# named now, for each sm anew, also under a pin: a write command that finds another one there was started before a switch.
root="$(cd "$(dirname "$(readlink -f "$0" 2>/dev/null || python3 -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$0")")/.." && pwd)"
# A pin counts only when it is one release of THIS install (a direct child of releases/): anything else is ignored.
live="$(cd "$root/current" 2>/dev/null && pwd -P)"
rel=""; releases="$(cd "$root/releases" 2>/dev/null && pwd -P)"
if [ -n "${STEUERMASCHINE_PINNED:-}" ] && [ -n "$releases" ]; then
  pin="$(cd "$STEUERMASCHINE_PINNED" 2>/dev/null && pwd -P)"
  case "$pin" in "$releases"/*/*|"") ;; "$releases"/*) [ -x "$pin/venv/bin/steuermaschine" ] && rel="$pin" ;; esac
fi
[ -n "$rel" ] || rel="$live"
[ -n "$rel" ] || { echo "sm: $root/current names no release" >&2; exit 70; }
export STEUERMASCHINE_PINNED="$rel" STEUERMASCHINE_LIVE="$live"
if [ -f "$rel/user-config.toml" ]; then export STEUERMASCHINE_USER_CONFIG="$rel/user-config.toml"; fi   # code and config switch together
export STEUERMASCHINE_RELEASE="$root/current"   # a running loop ends when this pointer names another release
exec "$rel/venv/bin/steuermaschine" "$@"
SH
  chmod +x "$1/bin/.sm.$$" && mv -f "$1/bin/.sm.$$" "$1/bin/sm"
}

# link_sm STABLE: ~/.local/bin/sm leads to the launcher. Commands that run meanwhile call this name, and `ln` takes it away for a
# moment: it is written only when it leads elsewhere.
link_sm() {
  [ "$(readlink "$HOME/.local/bin/sm")" = "$1/bin/sm" ] || { mkdir -p "$HOME/.local/bin" && ln -sfn "$1/bin/sm" "$HOME/.local/bin/sm"; }
}

# point_current STABLE ID: current -> releases/ID; previous -> what current named before (unless it is the same).
# Each pointer is a new symlink renamed over the old one: a reader sees the old or the new release, never none.
point_current() {
  python3 - "$1" "$2" <<'PY'
import os, sys
stable, new = sys.argv[1], sys.argv[2]
cur = os.path.join(stable, "current")
old = os.readlink(cur) if os.path.islink(cur) else None
def point(name, target):  # atomic: a new symlink renamed over the old one
    tmp = os.path.join(stable, f".{name}.{os.getpid()}")
    os.symlink(target, tmp)
    os.replace(tmp, os.path.join(stable, name))
if old and old != f"releases/{new}":
    point("previous", old)
point("current", f"releases/{new}")
PY
}
