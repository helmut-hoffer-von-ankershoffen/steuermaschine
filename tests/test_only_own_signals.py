"""No test of this repository can end a process that it did not start (tests/only_own_signals.py)."""

import ast
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "tests" / "only_own_signals.py"
mac = pytest.mark.skipif(sys.platform != "darwin", reason="Linux has no such lock for an ordinary user; its test machines exist for one job")


@mac
def test_a_process_outside_is_out_of_reach():
    """The outside process was started before the lock was set. It is a `cat` that nobody needs: were the lock open, only it would end."""
    outside = int(os.environ["TEST_PROCESS_OUTSIDE"])
    for kind in (signal.SIGTERM, signal.SIGKILL, signal.SIGSTOP, 0):
        with pytest.raises(PermissionError):
            os.kill(outside, kind)
    for how in (f"kill -TERM {outside}", f"kill -KILL {outside}", f"(kill -TERM {outside})", f"/bin/kill -TERM {outside}"):
        done = subprocess.run(["bash", "-c", how], capture_output=True, text=True, check=False)
        assert done.returncode == 1 and "Operation not permitted" in done.stderr, how
    alone = subprocess.run([sys.executable, "-c", f"import os; os.kill({outside}, 15)"], start_new_session=True, capture_output=True, text=True, check=False)
    assert "PermissionError" in alone.stderr
    listed = subprocess.run(["/bin/ps", "-o", "comm=", "-p", str(outside)], capture_output=True, text=True, check=True)
    assert listed.stdout.strip().endswith("cat")  # it still runs, and `ps` works inside the lock


def test_an_own_child_and_its_session_can_be_ended():
    child = subprocess.Popen(["sleep", "60"], start_new_session=True)
    os.killpg(child.pid, signal.SIGTERM)
    assert child.wait(timeout=10) == -signal.SIGTERM
    grandchild = subprocess.run(["bash", "-c", "sleep 60 & kill -TERM $!; wait $!; echo $?"], capture_output=True, text=True, check=True, timeout=10)
    assert grandchild.stdout.strip() == str(128 + signal.SIGTERM)


@mac
@pytest.mark.parametrize("fault", ["return -1", "return 0"])  # the system refuses, or says yes and nothing is locked
def test_a_run_that_cannot_lock_itself_stops(fault):
    code = f"""
import ctypes, runpy
class System:
    def __init__(self, path): pass
    def sandbox_check(self, *args): return 0
    def sandbox_init(self, *args): {fault}
ctypes.CDLL = System
runpy.run_path({str(LOCK)!r})
print("went on")
"""
    env = {name: value for name, value in os.environ.items() if name != "TEST_PROCESS_OUTSIDE"}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False, env=env)
    assert done.returncode == 1 and "went on" not in done.stdout and "the tests do not run" in done.stderr


def locks_first(conftest: Path) -> bool:
    """Whether CONFTEST runs the lock before it imports anything but what it needs for that."""
    for node in ast.parse(conftest.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if (isinstance(node, ast.Import) and [name.name for name in node.names] == ["runpy"]) or (isinstance(node, ast.ImportFrom) and node.module in ("__future__", "pathlib")):
            continue
        return "runpy.run_path(" in ast.unparse(node) and "only_own_signals.py" in ast.unparse(node)
    return False


def test_every_folder_with_tests_gets_the_lock_before_anything_else():
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard"], capture_output=True, text=True, check=True).stdout.splitlines()
    tests = {(ROOT / name).parent for name in listed if Path(name).name.startswith("test_") or Path(name).stem.endswith("_test") if name.endswith(".py")}
    assert {str(folder.relative_to(ROOT)) for folder in tests} >= {"tests", "plugins/heinzel/tests", "plugins/heinzel/tests/moved", "examples/toy/tests", "examples/layer/tests"}
    for folder in tests:
        above = [parent / "conftest.py" for parent in (folder, *folder.parents) if parent.is_relative_to(ROOT)]
        found = [path for path in above if path.is_file()]
        assert found and found[-1] == ROOT / "conftest.py" and locks_first(found[-1]), f"{folder} runs without the lock"
    assert locks_first(ROOT / "plugins/heinzel/tests/conftest.py")  # also when somebody runs them with another root
    own = [name for name in listed if Path(name).name in ("pytest.ini", "tox.ini", "setup.cfg", ".pytest.ini", "pytest.toml")]
    options = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert not own and "--noconftest" not in options and "confcutdir" not in options  # either would take the lock away


def test_this_very_run_is_locked():
    assert sys.platform != "darwin" or os.environ.get("TEST_PROCESS_OUTSIDE", "").isdigit()
