"""The lock that every test run puts on itself before it imports anything: it can signal nothing but its own processes.

On 23 December 2026 a test sent SIGTERM to every process of the account, because a faulty shell function took all of them for its
own: the desktop, the app and other agents' runs ended with it. No care in a test prevents that; the kernel does. On macOS the
process puts itself into a sandbox that allows everything but signals to processes outside of it. What it starts is inside too:
the workers of pytest-xdist, shells, and children in sessions of their own.

On Linux nothing happens: it has no such lock for an ordinary user, and there the tests run on CI machines that exist for one job.

`conftest.py` of the repository and of the plugin's tests run this file first. A run that cannot lock itself stops.
"""

import ctypes
import os
import sys

# macOS starts no program with root rights from inside a sandbox, so `ps` needs a rule of its own. It only reads.
PROFILE = b"""(version 1)(allow default)(deny signal)(allow signal (target same-sandbox))
(allow process-exec (with no-sandbox) (literal "/bin/ps"))"""
OUTSIDE = "TEST_PROCESS_OUTSIDE"  # environment: a process that was started before the lock, for the proof that it is out of reach


def out_of_reach(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # asks only: signal 0 is never delivered
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    return False


def lock() -> None:
    system = ctypes.CDLL("/usr/lib/libSystem.dylib")
    known = int(os.environ.get(OUTSIDE) or 0)
    if known and system.sandbox_check(os.getpid(), None, 0) == 1 and out_of_reach(known):
        return  # a worker, or a run within a run: the lock came with the process that started it, and it is the same one
    end, _held = os.pipe()  # `cat` ends by itself when this process does, and with it the other end of the pipe
    pid = os.posix_spawn("/bin/cat", ["cat"], {}, file_actions=[(os.POSIX_SPAWN_DUP2, end, 0), (os.POSIX_SPAWN_OPEN, 1, "/dev/null", os.O_WRONLY, 0)])
    os.close(end)
    why = ctypes.c_char_p()
    if system.sandbox_init(PROFILE, ctypes.c_uint64(0), ctypes.byref(why)) != 0 or not out_of_reach(pid):
        raise SystemExit(f"the tests do not run: this process could not lock itself away from the other processes of this Mac ({why.value!r})")
    os.environ[OUTSIDE] = str(pid)


if sys.platform == "darwin":
    lock()
