"""7is8: the start bars read one load: raw (the 1-minute load) or attributed (our own process trees only)."""

from types import SimpleNamespace

from steuermaschine.protocols import Result
from steuermaschine_heinzel.native import startload

CODE = "/Users/someone/Code"
PS = "\n".join([
    "    1     0   2.0 /sbin/launchd",
    "  100     1 8000.0 /System/Library/Frameworks/CoreServices.framework/mds_stores",  # Spotlight at 80 cores
    "  101     1 900.0 /Applications/Google Drive.app/Contents/MacOS/Google Drive",
    "  200     1   1.0 /Users/someone/.local/bin/uv run --quiet pytest tests/x.py",  # in a worktree under ~/Code? see args
    "  201   200 350.0 /Users/someone/Code/sm-wt/.venv/bin/python -m pytest -n 4",
    "  202   201 150.0 /Users/someone/Code/sm-wt/.venv/bin/python -c worker",
    "  300     1  50.0 node /Users/someone/Code/heinzel/web/node_modules/.bin/vitest",
    "  400     1  99.0 /usr/bin/python3 /tmp/elsewhere.py",  # not ours: outside ~/Code
])


class Ps:
    def __init__(self, out=PS, rc=0):
        self.out, self.rc, self.calls = out, rc, []

    def run(self, argv, cwd=None, timeout=None, env=None):
        self.calls.append(list(argv))
        return Result(self.rc, self.out, "")


def test_attributed_load_counts_our_trees_and_not_spotlight_or_sync():
    load = startload.attributed(Ps(), CODE)
    assert load == (350 + 150 + 50) / 100  # the pytest tree under ~/Code and vitest; uv's own parent row has no ~/Code path


def test_start_load_raw_is_todays_one_minute_load_and_attributed_is_the_default():
    raw = startload.start_load({"lock_load_source": "raw"}, Ps(), raw=lambda: 42.0)
    assert raw == 42.0
    assert startload.start_load({"lock_load_root": CODE}, Ps(), raw=lambda: 42.0) == 5.5
    assert startload.LockLoadSettings().lock_load_source == "attributed"


def test_an_unreadable_process_table_falls_back_to_the_raw_load():
    assert startload.start_load({"lock_load_root": CODE}, Ps(rc=1), raw=lambda: 42.0) == 42.0
    assert startload.start_load({"lock_load_root": CODE}, Ps(out="garbage"), raw=lambda: 42.0) == 42.0


def test_the_run_lock_reads_the_start_load(monkeypatch, tmp_path):
    from steuermaschine_heinzel.native import lock

    rt = SimpleNamespace(settings={"lock_load_source": "attributed", "lock_load_root": CODE, "lock_directory": str(tmp_path)},
                         providers=SimpleNamespace(commands=Ps(), clock=SimpleNamespace(now=lambda: 0.0), store=None), say=lambda text: None)
    monkeypatch.setattr(lock, "runtime", lambda: rt)
    monkeypatch.setattr(lock, "with_focus", lambda policy, store: policy)
    assert lock.lock_of().load() == 5.5
