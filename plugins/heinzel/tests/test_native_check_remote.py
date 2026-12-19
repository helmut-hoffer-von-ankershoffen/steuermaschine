"""`sm check` and `sm check --push-hook` on a validation host (the setting validate_host), on a scripted machine: the
exact tree goes there, the same command runs there, the receipt is written here and names the host; an unreachable host
runs the checks here and says so. No network, no real ssh or git."""

import json

import pytest
from test_native_preflight import HEAD, MAIN, Machine, core, rt  # noqa: F401  (core and rt are fixtures)

from steuermaschine import verdicts
from steuermaschine.preflight import CheckRow
from steuermaschine.protocols import Result
from steuermaschine.testing import invoke
from steuermaschine_heinzel.native import check
from steuermaschine_heinzel.native.check_lib import remote

HOST = "validate.example"
TREE = "c" * 40
SNAP = "d" * 40
POLITE = f"tree={TREE}\nworkers=9\npriority={remote.PRIORITIES['utility'][1]}\n"  # the status lines of a host run that reached the command


class Remote(Machine):
    """A machine whose ssh reaches a scripted validation host; `passthrough` is the streamed host run (or a local hook run)."""

    def __init__(self, *, reachable=True, rc=0, status=None, report=None, dirty=False, **rules):
        super().__init__(**{"remote get-url origin": "https://example.invalid/owner/heinzel.git", "--abbrev-ref HEAD": "feat/thing",
                            "rev-parse HEAD": HEAD, "rev-parse --verify": MAIN, "write-tree": TREE, "rev-parse HEAD^{tree}": "e" * 40 if dirty else TREE,
                            "commit-tree": SNAP, "cat-file -e": Result(1, "", ""), "for-each-ref": "", "test -x": "",
                            "/bin/bash -c true": Result(0 if reachable else 255, "", "" if reachable else "ssh: connect: no route"),
                            "--sm-validate--": "\n--sm-validate--\n".join([status if status is not None else f"{POLITE}rc={rc}", report or ""]) + "\n--sm-validate--\n",
                            **rules})
        self.rc, self.streamed = rc, []

    def passthrough(self, argv, cwd=None, env=None, timeout=None):
        self.streamed.append((argv, cwd, env))
        return self.rc


def ready_report(**more):
    rows = [CheckRow(name=name, status="PASS", detail="ok") for name in ("tree", "ruff", "tests", "bound")]
    rows[2].data = {"tests_ran": 2, "tests_selected": 2}
    return check.HeadCheck(title=f"sm check {HEAD[:9]} (feat/thing) vs origin/main {MAIN[:9]}", ready=True, verdict="READY", steps=rows,
                           worktree="/host/folder", head=HEAD, branch="feat/thing", base=MAIN, **more).model_dump_json()


@pytest.fixture
def wheels(tmp_path):
    folder = tmp_path / "wheels"
    folder.mkdir()
    (folder / "steuermaschine-1.0-py3-none-any.whl").write_bytes(b"wheel")
    return str(folder)


def test_the_check_runs_on_the_host_and_the_receipt_here_names_the_host_and_the_tree(core, rt, wheels):  # noqa: F811
    machine = Remote(report=ready_report())
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core)])
    assert done.exit_code == 0, done
    lines = done.stdout.splitlines()
    assert "READY" in lines and f"ran on {HOST} (taskpolicy -c utility, nice 10, at most 9 test workers): tree {TREE} of this worktree (log paths above are on {HOST})" in lines
    assert lines[-1].startswith(f"receipt: checks {HEAD} (written), measured from {MAIN[:12]}") and lines[-1].endswith(f"checked on {HOST}")
    (argv, _, _), = machine.streamed
    script = argv[-1]
    assert argv[:2] == ["ssh", "-o"] and HOST in argv and "check \"$PWD\" --local --format json" in script and "git checkout -q -f --ignore-other-worktrees -B feat/thing" in script
    assert "read-tree -u --reset" not in script  # a clean worktree: HEAD is the tree
    assert any("pack-objects --revs --thin" in line for line in machine.lines()) and not machine.ran("commit-tree")
    assert not machine.ran("ruff") and not machine.ran("run pytest")  # nothing ran here
    assert f"sm check runs on {HOST}: tree {TREE[:12]}" in done.stderr


def test_the_receipt_written_here_carries_the_host(core, rt, wheels):  # noqa: F811
    machine = Remote(report=ready_report())
    runtime = rt(machine, validate_host=HOST, validate_wheels=wheels)
    assert invoke(runtime, ["check", str(core)]).exit_code == 0
    receipt, _ = verdicts.check_receipt(runtime.providers.store, HEAD)
    assert receipt["host"] == HOST and receipt["tree"] == TREE and receipt["tests_ran"] == 2 and receipt["base"] == MAIN
    assert receipt["host_priority"] == "taskpolicy -c utility, nice 10" and receipt["host_workers"] == 9


def test_an_unreachable_host_runs_the_check_here_and_says_so(core, rt, wheels):  # noqa: F811
    machine = Remote(reachable=False)
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core)])
    assert f"the validation host {HOST} is unreachable" in done.stderr
    assert not machine.streamed and "ran on" not in done.stdout and machine.ran("git merge-base origin/main HEAD")


def test_local_never_reaches_the_host(core, rt, wheels):  # noqa: F811
    machine = Remote(report=ready_report())
    invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--local"])
    assert not machine.ran("ssh") and not machine.streamed


def test_no_wheels_of_this_sm_runs_the_check_here(core, rt, tmp_path):  # noqa: F811
    machine = Remote(report=ready_report())
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=str(tmp_path / "none")), ["check", str(core)])
    assert "no wheels of this sm" in done.stderr and not machine.streamed


def test_a_different_tree_on_the_host_stops_with_a_tool_error(core, rt, wheels):  # noqa: F811
    machine = Remote(rc=remote.NO_TREE, status="error=tree x is not the tree y of the worktree here")
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core)])
    assert done.exit_code == 70 and "did not run: tree x is not the tree y" in done.stderr


def test_a_red_run_on_the_host_is_not_ready_and_writes_no_receipt(core, rt, wheels):  # noqa: F811
    red = json.loads(ready_report())
    red.update(ready=False, verdict="NOT READY: 1 failure(s)", failures=[{"number": 1, "step": "ruff", "message": "E501", "fix": "fix it"}])
    machine = Remote(rc=1, report=json.dumps(red))
    runtime = rt(machine, validate_host=HOST, validate_wheels=wheels)
    done = invoke(runtime, ["check", str(core)])
    assert done.exit_code == 1 and "receipt: none: fix every numbered failure" in done.stdout
    assert verdicts.check_receipt(runtime.providers.store, HEAD)[0] is None


def test_a_wait_on_the_host_is_a_wait_here(core, rt, wheels):  # noqa: F811
    machine = Remote(rc=75, report=json.dumps({"error": "sm check ran nothing: no slot", "code": 75, "hint": ""}))
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core)])
    assert done.exit_code == 75 and f"on {HOST}: sm check ran nothing: no slot" in done.stderr


def test_a_lost_run_runs_the_check_here(core, rt, wheels):  # noqa: F811
    machine = Remote(rc=255, status="")
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core)])
    assert f"{HOST} lost the run (exit 255)" in done.stderr and machine.ran("git merge-base origin/main HEAD")


def test_a_report_that_is_not_json_is_a_refusal_with_the_hosts_exit_code(core, rt, wheels):  # noqa: F811
    machine = Remote(rc=3, report="Traceback")
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core)])
    assert done.exit_code == 3 and "without a report" in done.stderr


def test_the_options_and_the_selection_go_to_the_host(core, rt, wheels, tmp_path):  # noqa: F811
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"python": ["tests/unit/x_test.py"], "vitest": []}))
    machine = Remote(report=ready_report())
    invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--sel", str(sel), "--pytest-exact", "--extended", "--skip", "docs"])
    script = machine.streamed[0][0][-1]
    assert "--pytest-exact --skip docs --extended --sel \"$HOME/sm-validate/heinzel/core.sel.json\"" in script
    assert "base64 -d > sm-validate/heinzel/core.sel.json" in script


def test_push_hook_runs_cores_push_script_on_the_host_with_its_exit_code(core, rt, wheels, monkeypatch):  # noqa: F811
    monkeypatch.setenv("WEB_TEST_FILES", "web/src/a.test.ts")
    machine = Remote(rc=0, status=f"tree={TREE}\nworkers=9\npriority={remote.PRIORITIES['utility'][1]}\nrc=4")
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--push-hook"])
    assert done.exit_code == 4 and f"pre-push check failed (exit 4) on {HOST} (taskpolicy -c utility, nice 10, at most 9 test workers), tree {TREE}" in done.stdout
    script = machine.streamed[0][0][-1]
    assert f"env {remote.DELEGATED}=1 WEB_TEST_FILES=web/src/a.test.ts uv run --no-project --script scripts/scoped_checks.py push --base origin/main" in script


def test_push_hook_replays_uncommitted_changes_on_the_host(core, rt, wheels):  # noqa: F811
    machine = Remote(dirty=True, status=f"tree={TREE}\nrc=0")
    assert invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--push-hook"]).exit_code == 0
    script = machine.streamed[0][0][-1]
    assert f"git read-tree -u --reset {SNAP}\ngit reset -q {HEAD}" in script and f'[ "$there" = {TREE} ]' in script
    (commit, _, _), = machine.ran("commit-tree")
    assert commit[-1] == "validation: the worktree as it is" and HEAD in commit
    assert all(call[2]["GIT_INDEX_FILE"].endswith("index") for call in machine.ran("add -A"))


def test_push_hook_without_a_host_runs_cores_script_here_marked_as_handed_over(core, rt):  # noqa: F811
    machine = Remote(rc=0)
    done = invoke(rt(machine), ["check", str(core), "--push-hook", "--base", "origin/next"])
    (argv, cwd, env), = machine.streamed
    assert argv == ["uv", "run", "--no-project", "--script", "scripts/scoped_checks.py", "push", "--base", "origin/next"]
    assert cwd == str(core) and env[remote.DELEGATED] == "1" and "on this machine" in done.stdout and not machine.ran("ssh")


def test_push_hook_is_never_clamped_even_on_a_runner_vm_host(core, rt, monkeypatch):  # noqa: F811
    """Core's pre-push script has hard limits (120 s sessions, 300 s) and no exit-75 budget: it keeps normal priority."""
    from steuermaschine_heinzel.native.check_lib import slots

    monkeypatch.setattr(slots, "clamp", lambda mode="auto", which=None, exists=None: ["/usr/sbin/taskpolicy", "-c", "utility"])
    monkeypatch.setattr(slots, "startable", lambda argv, cwd=None, env=None: True)
    machine = Remote(rc=0)
    done = invoke(rt(machine), ["check", str(core), "--push-hook"])
    (argv, _, _), = machine.streamed
    assert done.exit_code == 0 and argv[0] == "uv" and not [call for call in machine.calls if "taskpolicy" in call[0][0]]
    assert "taskpolicy" not in done.stdout + done.stderr


def test_push_hook_with_a_reviewed_local_scope_runs_here(core, rt, wheels, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HZ_LOCAL_MIXED_SCOPE", "/packet.json")
    machine = Remote(rc=0)
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--push-hook"])
    assert "HZ_LOCAL_MIXED_SCOPE name files here" in done.stderr and machine.streamed[0][0][0] == "uv"


def test_push_hook_takes_only_base_and_local(core, rt):  # noqa: F811
    done = invoke(rt(Remote()), ["check", str(core), "--push-hook", "--extended"])
    assert done.exit_code == 2 and "--push-hook takes only --base and --local" in done.stderr


def test_the_host_script_holds_a_lock_and_installs_only_when_its_inputs_changed():
    host = remote.Host(HOST, Machine(), "heinzel", "wt")
    tree = remote.Tree(head=HEAD, base=MAIN, tree=TREE, commit=HEAD)
    text = remote.script(host, tree, "feat/x", "make check-fast", setup="make install", files={"wt.cfg": b"x"})
    assert "until mkdir sm-validate/heinzel/wt.lock" in text and "trap 'rm -rf \"$HOME/sm-validate/heinzel/wt.lock\"' EXIT" in text
    assert 'if [ "$(cat "$HOME/sm-validate/heinzel/wt.setup" 2>/dev/null)" != "$stamp" ]' in text
    assert "taskpolicy -c utility nice -n 10 /bin/bash -c 'make install'" in text and "taskpolicy -c utility nice -n 10 /bin/bash -c 'make check-fast'" in text
    assert "workers=$(( $(sysctl -n hw.ncpu) / 2 ))" in text and 'export PYTEST_XDIST_AUTO_NUM_WORKERS="$workers"' in text
    capped = remote.script(host, tree, "feat/x", "true", setup="true", workers=4, priority="background")
    assert "workers=4\n" in capped and "taskpolicy -b nice -n 10 /bin/bash -c true" in capped and 'echo "priority=taskpolicy -b, nice 10"' in capped
    assert "printf %s eA== | base64 -d > sm-validate/heinzel/wt.cfg" in text


def test_names_come_from_the_origin_else_the_common_git_dir(tmp_path):
    wt = tmp_path / "my worktree"
    assert remote.names(Machine(**{"remote get-url origin": "git@example.invalid:owner/core.git"}), wt) == ("core", "my-worktree")
    bare = Machine(**{"remote get-url origin": Result(2, "", "no origin"), "--git-common-dir": "/x/heinzel.git\n"})
    assert remote.names(bare, wt) == ("heinzel", "my-worktree")


def test_a_failed_send_or_install_is_unreachable(tmp_path):
    host = remote.Host(HOST, Machine(**{"for-each-ref": Result(1, "", "denied")}), "heinzel", "wt")
    with pytest.raises(remote.Unreachable, match="cannot be read"):
        remote.send(host, tmp_path, remote.Tree(HEAD, MAIN, TREE, HEAD), "origin/main")
    host = remote.Host(HOST, Machine(**{"pack-objects": Result(1, "", "broken pipe")}), "heinzel", "wt")
    with pytest.raises(remote.Unreachable, match="sending the tree"):
        remote.send(host, tmp_path, remote.Tree(HEAD, MAIN, TREE, HEAD), "origin/main")
    wheel = tmp_path / "a.whl"
    wheel.write_bytes(b"w")
    host = remote.Host(HOST, Machine(**{"test -x": Result(1, "", ""), "tar -cf": Result(1, "", "no uv")}), "heinzel", "wt")
    with pytest.raises(remote.Unreachable, match="installing sm"):
        remote.install_sm(host, [wheel], b"")
    with pytest.raises(remote.Unreachable, match="failed"):
        remote.snapshot(Machine(**{"rev-parse HEAD": Result(128, "", "not a repo")}), tmp_path, "origin/main")


def test_a_refusal_on_the_host_is_a_refusal_here_with_its_code(core, rt, wheels):  # noqa: F811
    machine = Remote(rc=2, report=json.dumps({"error": "unreadable selection", "code": 2, "hint": "sm check --help"}))
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core)])
    assert done.exit_code == 2 and f"on {HOST}: unreadable selection" in done.stderr


def test_the_wheels_of_the_pinned_release_are_installed_when_none_are_set(core, rt, tmp_path, monkeypatch):  # noqa: F811
    release = tmp_path / "release"
    (release / "wheels").mkdir(parents=True)
    (release / "wheels" / "steuermaschine-2.0-py3-none-any.whl").write_bytes(b"w")
    monkeypatch.setenv("STEUERMASCHINE_PINNED", str(release))
    machine = Remote(report=ready_report(), **{"test -x": Result(1, "", "")})
    assert invoke(rt(machine, validate_host=HOST), ["check", str(core)]).exit_code == 0
    (install, _, _), = machine.ran("tar -cf")
    assert f"-C {release / 'wheels'} steuermaschine-2.0-py3-none-any.whl" in install[-1] and "uv pip install" in install[-1]


@pytest.mark.parametrize(("status", "said"), [("", "lost the run (exit 0)"), (f"tree={TREE}", "lost the run (exit 0)")])
def test_push_hook_runs_here_when_the_host_lost_the_run(core, rt, wheels, status, said):  # noqa: F811
    machine = Remote(rc=0, status=status)
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--push-hook"])
    assert said in done.stderr and machine.streamed[-1][0][0] == "uv" and done.exit_code == 0


def test_push_hook_runs_here_when_the_tree_cannot_be_sent(core, rt, wheels):  # noqa: F811
    machine = Remote(**{"pack-objects": Result(1, "", "broken pipe")})
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--push-hook"])
    assert "sending the tree" in done.stderr and [call[0][0] for call in machine.streamed] == ["uv"]


def test_push_hook_stops_when_the_host_cannot_prepare_the_tree(core, rt, wheels):  # noqa: F811
    machine = Remote(rc=remote.NO_TREE, status="error=checkout failed")
    done = invoke(rt(machine, validate_host=HOST, validate_wheels=wheels), ["check", str(core), "--push-hook"])
    assert done.exit_code == 70 and "did not run: checkout failed" in done.stderr and len(machine.streamed) == 1


def test_the_worker_setting_reaches_the_host(core, rt, wheels):  # noqa: F811
    machine = Remote(report=ready_report())
    invoke(rt(machine, validate_host=HOST, validate_wheels=wheels, validate_workers=6), ["check", str(core)])
    invoke(rt(machine, validate_host=HOST, validate_wheels=wheels, validate_workers=6, validate_priority="background"), ["check", str(core), "--push-hook"])
    assert all("\nworkers=6\n" in call[0][-1] for call in machine.streamed)
    assert "taskpolicy -c utility" in machine.streamed[0][0][-1] and "taskpolicy -b nice" in machine.streamed[1][0][-1]


def test_a_status_without_a_worker_count_records_none():
    assert check.workers_of({}) == 0 and check.workers_of({"workers": "x"}) == 0 and check.workers_of({"workers": "9"}) == 9
