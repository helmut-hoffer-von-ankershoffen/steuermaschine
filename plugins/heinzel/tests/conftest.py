"""Plugin-wide test defaults.

The merge rule (`queue_lib/main_plan.gap`) needs GitHub and the verdict store; every queue test that is
not about it sees a PR for which the rule holds. Tests of the check itself request `real_main_plan`.

Main's state is judged from main's tip first (`queue_lib/main_tip`); the queue tests written before it script only main's
run history, so they read `history_state`, the layer below the tip. Tests of the tip rule request `real_main_tip`.
"""

# ruff: noqa: E402 - the lock comes before every other import
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[3] / "tests" / "only_own_signals.py"))  # before anything else is imported

import tempfile

import pytest

from steuermaschine import config
from steuermaschine_heinzel import state as statedir
from steuermaschine_heinzel.native.queue_lib import main_plan

_SANDBOX_RECORDS = Path(tempfile.mkdtemp(prefix="sm-test-records-"))  # one empty sandbox per test session, never a real checkout


def _records_for_tests():
    """The setting queue_records_dir has no default (a machine's checkout; production refuses, naming the key). The
    moved tests compute their paths when a module loads, as before: the configured checkout, else the session's empty
    sandbox, so that no test reads or writes the records of this machine."""
    from steuermaschine_heinzel.native.queue_lib import wire

    return wire._records[0] if wire._records else _SANDBOX_RECORDS


def _install_records_default():
    import importlib

    from steuermaschine_heinzel.native.queue_lib import wire

    wire.REFUSING_RECORDS_DIR = wire.records_dir  # the production function, for the test of its refusal
    for name in ("queue_lib", "ship_lib", "train_lib", "release_lib", "release_read_lib"):
        importlib.import_module(f"steuermaschine_heinzel.native.{name}.wire").records_dir = _records_for_tests


_install_records_default()


@pytest.fixture(autouse=True)
def gh_alarms(tmp_path, monkeypatch):
    """No test reads or writes this machine's GitHub rate-limit file; the counter starts empty."""
    from steuermaschine_heinzel.native.queue_lib import gh_budget

    monkeypatch.setattr(gh_budget, "LIMIT_FILE", tmp_path / "gh-limit.json")
    gh_budget.CALLS.clear()
    alarms: list[tuple[str, str]] = []
    monkeypatch.setattr(gh_budget, "alarm", lambda key, level, text: alarms.append(("raise", key)))
    monkeypatch.setattr(gh_budget, "clear_alarm", lambda key: alarms.append(("clear", key)))
    return alarms


@pytest.fixture(autouse=True)
def _checked_on_linux(monkeypatch):
    """`sm check` runs each type checker once, as on a runner; the tests of the second run, on a Mac, set the platform themselves."""
    from steuermaschine_heinzel.native.check_lib import cheap

    monkeypatch.setattr(cheap, "PLATFORM", "linux")


@pytest.fixture(autouse=True)
def _no_local_notification(monkeypatch):
    """No test shows a notification on this machine; the test of the fallback names its own path."""
    from steuermaschine_heinzel.native.queue_lib import stall

    monkeypatch.setattr(stall, "OSASCRIPT", "")


@pytest.fixture(autouse=True)
def pr_without_a_hold(request, monkeypatch):
    """The merge calls ask GitHub whether `sm ship --hold` holds the PR; every test that is not about it sees one without
    the label. Tests of the hold request `real_hold`."""
    from steuermaschine_heinzel.native.queue_lib import direct

    if "real_hold" not in request.fixturenames:
        monkeypatch.setattr(direct, "read", lambda repo, number: {"labels": [], "headRefName": "fix/x", "headRefOid": "a" * 40})


@pytest.fixture(autouse=True)
def github_takes_the_author(request, monkeypatch):
    """GitHub takes the owner's noreply address in every test that is not about that question; those request `real_author`."""
    from steuermaschine_heinzel.native.queue_lib import merge_author

    merge_author.begin()
    if "real_author" not in request.fixturenames:
        monkeypatch.setattr(merge_author, "closed", lambda repo, email: "")


@pytest.fixture(autouse=True)
def merge_into_a_branch(request, monkeypatch):
    """A merge into a branch reads no clone: it is one call of the test's own `gh`, `("into", "base=…", "head=…", "message=…",
    "email=…")`, which answers with the commit or with why not. Its own tests request `real_merge`."""
    from steuermaschine_heinzel.native.queue_lib import made_merge

    def merge(gh, repo, base, head, message, email):
        code, out = gh("into", f"base={base}", f"head={head}", f"message={message}", f"email={email}")
        return code, out, out if code == 0 and made_merge.SHA.fullmatch(out) else ""

    if "real_merge" not in request.fixturenames:
        monkeypatch.setattr(made_merge, "merge", merge)


@pytest.fixture
def real_merge():
    """Opt out of the merge without a clone."""


@pytest.fixture
def real_author():
    """Opt out of the taken address: the test scripts GitHub's answer itself."""


@pytest.fixture
def real_hold():
    """Opt out of the not-held default: the test scripts the PR's labels itself."""


@pytest.fixture
def real_main_plan():
    """Opt out of the rule-holds default: the test drives main_plan itself."""
    return main_plan


@pytest.fixture
def real_main_tip():
    """Opt out of the history-only default: main_state reads main's tip first, as in production."""
    from steuermaschine_heinzel.native.queue_lib import main_tip

    main_tip.LAST.clear()
    return main_tip


@pytest.fixture(autouse=True)
def _main_by_history(request, monkeypatch):
    from steuermaschine_heinzel.native.queue_lib import auto_arm, beside_lane, bump_gain, candidate_main, main_tip

    bump_gain.forget()
    candidate_main.forget()
    for memory in (main_tip.NAMED, main_tip.LAST, main_tip.READ, main_tip.BLAME, beside_lane.SAID, beside_lane.FILES, auto_arm.WENT,
                   main_plan._checked, main_plan._unreviewed, main_plan.BUMPED):
        memory.clear()
    if "real_main_tip" not in request.fixturenames:
        monkeypatch.setattr(main_tip, "state", lambda q: q.history_state())
    yield
    main_tip.LAST.clear()


@pytest.fixture
def native_receipts(tmp_path):
    """Give direct train calls the same receipt reader as the native queue, over isolated state."""
    from steuermaschine.defaults import FileStore
    from steuermaschine.native import NativeRuntime, using
    from steuermaschine.testing.fakes import fake_providers

    store = FileStore(tmp_path / "receipts-state")
    with using(NativeRuntime(fake_providers(store=store), {}, None)):
        yield store


@pytest.fixture(autouse=True)
def _planned_main(request, monkeypatch):
    if "real_main_plan" not in request.fixturenames:
        monkeypatch.setattr(main_plan, "gap", lambda pr, head="", **_options: "")
    yield


@pytest.fixture
def real_disarm():
    """Opt out of the no-armed-PR default: the test drives auto_arm.disarm_all (the release cut's 8i4oi step) itself."""
    from steuermaschine_heinzel.native.queue_lib import auto_arm

    return auto_arm


@pytest.fixture(autouse=True)
def _no_armed_prs(request, monkeypatch):
    """Release tests script GitHub without the open-PR list: by default no Core PR has auto-merge on."""
    if "real_disarm" not in request.fixturenames:
        from steuermaschine_heinzel.native.queue_lib import auto_arm

        monkeypatch.setattr(auto_arm, "disarm_all", lambda repo=None: [])
    yield


@pytest.fixture
def real_settle():
    """Keep `sm queue add`'s wait for a just pushed head (60 s); the test then scripts the clock and the sleep."""


@pytest.fixture(autouse=True)
def _no_settle_wait(request, monkeypatch):
    """A moved or unreadable PR head is refused at once in tests: no 60 s wait for GitHub to settle."""
    if "real_settle" not in request.fixturenames:
        from steuermaschine_heinzel.native.queue_lib import hzlib

        monkeypatch.setattr(hzlib, "HEAD_SETTLE_SECONDS", 0)
    yield


@pytest.fixture(autouse=True)
def _fresh_rules(monkeypatch):
    """Each test reads the rulesets afresh: the per-tick cache of hzlib.required_checks never carries over."""
    from steuermaschine_heinzel.native.queue_lib import hzlib

    monkeypatch.setattr(hzlib, "_RULES", {})
    yield


@pytest.fixture
def real_state_root():
    """Opt out of the state directory under HOME: the test drives statedir.root itself."""
    return statedir.root


@pytest.fixture(autouse=True)
def _state_under_home(request, monkeypatch):
    """The plugin's state directory under the test's HOME, resolved at each call (a test that moves HOME moves it), so
    a test lays out state files with `statedir.root() / NAME` exactly where the code reads them."""
    if "real_state_root" not in request.fixturenames:
        def root():
            base = config.state_home() / "heinzel"
            base.mkdir(parents=True, exist_ok=True)
            return base

        monkeypatch.setattr(statedir, "root", root)
    yield


@pytest.fixture(autouse=True)
def core_policy_at_main(monkeypatch):
    """Core's release policy as the readers see it on GitHub: the kit's (old CI shape) at any commit, never a network
    read. A test of the readers themselves calls `core_facts.real` or patches these again."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import policy_kit as kit

    from steuermaschine_heinzel.native.queue_lib import core_facts

    core_facts.forget()
    monkeypatch.setattr(core_facts, "main_sha", lambda: "c" * 40)
    monkeypatch.setattr(core_facts, "at", lambda commit: kit.policy(commit=commit))
