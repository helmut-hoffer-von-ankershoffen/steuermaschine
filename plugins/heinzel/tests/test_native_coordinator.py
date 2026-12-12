"""`sm coordinator status|move` and the fencing of the writing jobs (coordinator convention).

The Macs are fictional and no script runs: every `ssh` and `/bin/sh` call is answered and recorded here. Git is real,
against a bare repository in tmp_path as origin."""

import json
import socket
import subprocess
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.engine import Refuse
from steuermaschine.native import NativeRuntime, using
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import fake_providers, invoke
from steuermaschine_heinzel.native import coordinator, driver, fence, release_ci
from steuermaschine_heinzel.plugin import plugin

HOSTS = """# one [[host]] per machine
driver = "build-a"
epoch = 7

[[host]]
name = "build-a"
ssh = "a.example"
hostname = "Build-A"

[[host]]
name = "build-b"
ssh = "b.example"
hostname = "Build-B"

[[host]]
name = "build-c"
ssh = "c.example"
hostname = "Build-C"
"""
JOBS = {"queue": "test.queue", "train": "test.train", "air-broker": "test.broker", "watchdog": "test.watchdog"}
RUNNING = Result(0, "\tstate = running\n", "")


def sh(*argv, cwd):
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout


class Fleet:
    """Git for real; every script of a Mac is recorded as (host, script) and answered by the longest matching needle."""

    def __init__(self):
        self.scripts: list[tuple[str, str]] = []
        self.answers: dict[tuple[str, str], Result] = {}
        self.gh: list[list[str]] = []

    def run(self, argv, cwd=None, timeout=None, env=None):
        if argv[0] == "git":
            done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
            return Result(done.returncode, done.stdout, done.stderr)
        if argv[0] == "gh":
            self.gh.append(argv)
            return Result(0, "", "")
        host, script = (argv[-2], argv[-1]) if argv[0] == "ssh" else ("here", argv[2])
        script = script.removeprefix(coordinator.ENV)
        self.scripts.append((host, script))
        hits = sorted(((len(needle), answer) for (at, needle), answer in self.answers.items() if at in (host, "*") and needle in script), key=lambda hit: hit[0])
        return hits[-1][1] if hits else RUNNING if script.startswith("launchctl print") else Result(0, "", "")

    def did(self, host, needle):
        return [script for at, script in self.scripts if at == host and needle in script]


class Setup:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.monkeypatch = tmp_path, monkeypatch
        self.origin = tmp_path / "origin.git"
        sh("git", "init", "--quiet", "--bare", "-b", "main", str(self.origin), cwd=tmp_path)
        self.records = tmp_path / "home" / "management"
        sh("git", "clone", "--quiet", str(self.origin), str(self.records), cwd=tmp_path)
        for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
            sh("git", "config", key, value, cwd=self.records)
        self.publish(HOSTS)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("STEUERMASCHINE_HOME", str(tmp_path / "state"))
        self.on("Build-B")
        self.fleet = Fleet()
        stack = stack_of(plugin)
        settings, _ = stack.validate({"heinzel": {"queue_records_dir": str(self.records), "coordinator_jobs": JOBS}}, Path("."))
        self.rt = Runtime(Project(name="heinzel", plugin="heinzel", root=Path("."), plugins=["heinzel"], allow_unreviewed=True), stack, settings,
                          _providers=fake_providers(commands=self.fleet))

    def on(self, hostname):
        self.monkeypatch.setattr(socket, "gethostname", lambda: f"{hostname}.local")

    def publish(self, text):
        path = self.records / "config" / "hosts.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        sh("git", "add", "-A", cwd=self.records)
        sh("git", "commit", "--quiet", "--allow-empty", "-m", "record", cwd=self.records)
        sh("git", "push", "--quiet", "origin", "HEAD:main", cwd=self.records)

    def remote(self):
        return sh("git", "show", "main:config/hosts.toml", cwd=self.origin)

    def head(self):
        return sh("git", "rev-parse", "main", cwd=self.origin)

    def sm(self, *args, code=0):
        out = invoke(self.rt, ["--format", "json", "coordinator", *args])
        assert out.exit_code == code, out
        return json.loads(out.stdout)

    def inside(self):
        return using(NativeRuntime(self.rt.providers, self.rt.settings, self.rt.project))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return Setup(tmp_path, monkeypatch)


def names(doc, status=None):
    return [(s["name"], s["host"]) for s in doc["steps"] if status is None or s["status"] == status]


def test_the_record_is_rewritten_above_the_hosts_only():
    moved = coordinator.rewrite(HOSTS, "build-b", 8)
    assert moved == HOSTS.replace('driver = "build-a"\nepoch = 7', 'driver = "build-b"\nepoch = 8')
    first = coordinator.rewrite(HOSTS.replace("epoch = 7\n", ""), "build-b", 1)
    assert 'driver = "build-b"\nepoch = 1\n' in first and driver.parse(first, "f", "Build-B").drives
    assert coordinator.rewrite("", "x", 1) == 'driver = "x"\nepoch = 1\n'


def test_without_yes_a_move_only_checks_and_plans(setup):
    before = setup.head()
    doc = setup.sm("move", "build-b")
    assert (doc["done"], doc["source"], doc["target"], doc["epoch"]) == (False, "build-a", "build-b", 8)
    assert ("push the record", "") in names(doc, "planned") and ("start queue", "build-b") in names(doc, "planned")
    assert setup.head() == before and not [s for _, s in setup.fleet.scripts if "bootout" in s or "kickstart" in s]


def test_a_move_stops_pushes_hands_over_starts_and_verifies_in_that_order(setup):
    order = []
    real = setup.fleet.run

    def watch(argv, *args, **kwargs):
        if argv[0] == "git" and "HEAD:refs/heads/main" in argv:
            order.append("push")
        elif argv[0] in ("ssh", "/bin/sh"):
            order.extend(word for word in ("bootout", "export-state", "kickstart", "--fence") if word in argv[-1])
        return real(argv, *args, **kwargs)

    setup.fleet.run = watch
    doc = setup.sm("move", "build-b", "--yes")
    assert doc["done"] and doc["epoch"] == 8 and not names(doc, "failed")
    assert 'driver = "build-b"\nepoch = 8' in setup.remote()
    assert len(setup.fleet.did("here", "bootout")) == 4 and len(setup.fleet.did("a.example", "bootout")) == 4  # the target first, then the others
    assert len(setup.fleet.did("c.example", "bootout")) == 4
    assert setup.fleet.did("a.example", "sm daemon export-state --by build-a")
    assert len(setup.fleet.did("here", "kickstart")) == 4 and setup.fleet.did("here", "sm coordinator status --fence --epoch 8")
    assert ("import the state", "build-b") in names(doc, "ok")
    compact = [word for i, word in enumerate(order) if i == 0 or order[i - 1] != word]
    assert compact == ["bootout", "push", "bootout", "export-state", "kickstart", "--fence"]
    again = setup.sm("move", "build-b", "--yes")  # the same move again: no new epoch, no second import over newer state
    assert again["done"] and again["epoch"] == 8 and ("push the record", "") not in names(again)
    assert ("import the state", "build-b") in names(again, "skipped") and len(setup.fleet.did("here", "kickstart")) == 8


def test_a_failed_preflight_changes_nothing(setup):
    setup.fleet.answers[("here", "github-app.pem")] = Result(1, "the runner App key is missing\n", "")
    before = setup.head()
    doc = setup.sm("move", "build-b", "--yes", code=2)
    assert doc["error"]["code"] == "refused" and "preflight keys" in doc["error"]["message"] and doc["error"]["fix"]
    assert setup.head() == before and not [s for _, s in setup.fleet.scripts if "bootout" in s or "kickstart" in s]
    assert setup.sm("move", "nobody", "--yes", code=2)["error"]["code"] == "refused"


def test_an_old_mac_that_is_unreachable_does_not_stop_a_move(setup):
    setup.fleet.answers[("a.example", "")] = Result(255, "", "ssh: connect timed out")
    doc = setup.sm("move", "build-b", "--yes")
    assert doc["done"] and ("stop the jobs", "build-a") in names(doc, "skipped") and ("export the state", "build-a") in names(doc, "skipped")
    assert not setup.fleet.did("a.example", "bootout")


def test_an_unreachable_target_changes_nothing(setup):
    setup.fleet.answers[("c.example", "")] = Result(255, "", "ssh: connect timed out")
    before = setup.head()
    doc = setup.sm("move", "build-c", "--yes", code=2)
    assert names(doc, "failed") == [("reachable", "build-c")] and setup.head() == before


def test_a_failed_export_stops_before_any_job_starts_and_the_next_run_continues(setup):
    setup.fleet.answers[("a.example", "export-state")] = Result(1, "", "push refused")
    doc = setup.sm("move", "build-b", "--yes", code=1)
    assert ("export the state", "build-a") in names(doc, "failed") and "--without-state" in doc["error"]["fix"]
    assert not setup.fleet.did("here", "kickstart") and 'driver = "build-b"' in setup.remote()
    again = setup.sm("move", "build-b", "--yes", "--without-state")
    assert again["done"] and again["source"] == "build-a" and again["epoch"] == 8
    assert ("export the state", "build-a") in names(again, "warning") and ("import the state", "build-b") in names(again, "ok")


def test_a_job_that_does_not_run_on_the_target_is_said(setup):
    setup.fleet.answers[("here", "launchctl print gui/$(id -u)/test.watchdog")] = Result(0, "\tstate = not running\n\tlast exit code = 1\n", "")
    doc = setup.sm("move", "build-b", "--yes", code=1)
    assert ("verify watchdog", "build-b") in names(doc, "failed") and "not verified" in doc["error"]["message"]


def test_the_follower_stays_on_the_release_test_mac(setup):
    setup.publish(HOSTS.replace('hostname = "Build-C"', 'hostname = "Build-C"\nroles = ["release-test"]'))
    doc = setup.sm("move", "build-b", "--yes")
    assert doc["done"] and ("start queue", "build-b") not in names(doc, "failed") and ("start train", "build-b") not in names(doc)
    assert not [s for _, s in setup.fleet.scripts if "test.train" in s]


def test_a_push_that_loses_the_race_leaves_the_record(setup):
    hook = setup.origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'fetch first' >&2\nexit 1\n")
    hook.chmod(0o755)
    before = setup.head()
    doc = setup.sm("move", "build-b", "--yes", code=2)
    assert "not pushed" in doc["error"]["message"] and setup.head() == before and not setup.fleet.did("here", "kickstart")


def test_a_move_without_origin_refuses(setup):
    setup.origin.rename(setup.tmp / "gone.git")
    assert setup.sm("move", "build-b", "--yes", code=2)["error"]["code"] == "unreachable" and not setup.fleet.scripts


def test_status_says_who_drives_whether_this_mac_may_act_and_how_its_jobs_are(setup):
    doc = setup.sm("status")
    assert {"tool", "host", "driver", "epoch", "may_act", "status", "checked_at", "areas"} <= set(doc)
    assert (doc["tool"], doc["host"], doc["driver"], doc["epoch"], doc["may_act"], doc["status"]) == ("sm", "build-b", "build-a", 7, False, "up")
    assert doc["error"]["code"] == "not_driver" and doc["checked_at"].startswith("20")
    setup.on("Build-A")
    setup.fleet.answers[("here", "test.broker")] = Result(113, "", "Could not find service")
    mine = setup.sm("status", code=3)
    assert mine["may_act"] and mine["status"] == "degraded"
    assert [a["name"] for a in mine["areas"] if a["status"] == "down"] == ["air-broker"]
    text = invoke(setup.rt, ["coordinator"])  # a bare group shows status
    assert text.stdout.startswith("COORDINATOR  build-a (epoch 7); this Mac build-a may act; degraded")


def test_a_script_asks_before_it_writes(setup):
    assert setup.sm("status", "--fence", code=2)["error"]["code"] == "not_driver"
    setup.on("Build-A")
    assert setup.sm("status", "--fence", "--epoch", "7")["may_act"]
    assert setup.sm("status", "--fence", "--epoch", "6", code=2)["error"]["code"] == "stale_epoch"
    setup.origin.rename(setup.tmp / "gone.git")
    assert setup.sm("status", "--fence", code=2)["error"]["code"] == "unreachable"
    assert setup.sm("status", code=3)["status"] == "down"


def test_a_fenced_job_reads_freely_and_writes_only_while_it_drives(setup):
    writes = (["gh", "pr", "merge", "1", "--auto"], ["gh", "api", "-X", "POST", "repos/o/r/statuses/x"], ["gh", "run", "rerun", "5"])
    reads = (["gh", "pr", "view", "1"], ["gh", "api", "repos/o/r"], ["gh", "release", "list"])
    setup.on("Build-A")
    with setup.inside(), fence.fenced("the queue"):
        commands = setup.rt.providers.commands
        assert all(commands.run(argv).rc == 0 for argv in (*writes, *reads)) and len(setup.fleet.gh) == 6
        setup.publish(HOSTS.replace('driver = "build-a"\nepoch = 7', 'driver = "build-a"\nepoch = 9'))  # moved away and back
        refused = commands.run(writes[0])
        assert refused.rc == 1 and "epoch is 9, this process started with 7" in refused.err
        setup.publish(HOSTS.replace('driver = "build-a"', 'driver = "build-b"'))
        assert all("driver is build-b" in commands.run(argv).err for argv in writes)
        assert all(commands.run(argv).rc == 0 for argv in reads) and len(setup.fleet.gh) == 9
        setup.origin.rename(setup.tmp / "gone.git")  # offline: the Mac cannot act
        assert "cannot be fetched" in commands.run(writes[0]).err and commands.run(["git", "push", "origin", "x"]).rc == 1
    assert setup.rt.providers.commands is setup.fleet


def test_the_moved_queue_code_is_fenced_at_its_process_edge(setup):
    from steuermaschine_heinzel.native.queue_lib import edge

    with setup.inside(), fence.fenced("the queue"):
        done = edge.run(["gh", "pr", "merge", "1"], capture_output=True, text=True)
        assert done.returncode == 1 and "driver is build-a" in done.stderr
        assert edge.run(["git", "push", "origin", "x"], capture_output=True).returncode == 1  # the plain call path too
        with pytest.raises(subprocess.CalledProcessError):
            edge.run(["gh", "pr", "merge", "1"], capture_output=True, text=True, check=True)
    assert not setup.fleet.gh


def test_an_uncoordinated_checkout_is_not_fenced_and_an_unreadable_one_is(setup):
    path = setup.records / "config" / "hosts.toml"
    path.write_text(HOSTS.replace('driver = "build-a"\n', ""))
    with setup.inside():
        assert fence.verdict("x").allowed
        path.write_text("driver = [")
        assert not fence.verdict("x").allowed  # origin still names build-a; this is build-b
    path.unlink()
    assert setup.sm("status")["may_act"]


def test_the_follower_uploads_to_testflight_only_on_the_driver(setup, monkeypatch):
    setup.publish(HOSTS.replace('hostname = "Build-B"', 'hostname = "Build-B"\nroles = ["release-test"]'))
    calls = []
    monkeypatch.setattr(release_ci, "client", lambda: None)
    monkeypatch.setattr(release_ci, "core_repo", lambda: "o/r")
    monkeypatch.setattr(release_ci, "accepted_latest", lambda gh, repo: ("1.2.3", ""))
    monkeypatch.setattr(release_ci, "_ios_state", lambda version, state: (setup.tmp / "ios.json", {}))
    monkeypatch.setattr(release_ci, "world", lambda: None)
    monkeypatch.setattr(release_ci.mini, "update", lambda w, version: calls.append(version) or type("P", (), {"render": lambda s: [], "exit_code": 0})())
    monkeypatch.setattr(release_ci, "call", lambda *a, **k: pytest.fail("an iOS upload off the driver"))
    with setup.inside():
        done = release_ci.follow(False)
    assert calls == ["1.2.3"] and done.lines[-1] == "follow: v1.2.3 is live here; the iOS upload is the driver's"


def test_without_a_release_test_mac_only_the_driver_follows(setup, monkeypatch):
    monkeypatch.setattr(release_ci, "client", lambda: None)
    monkeypatch.setattr(release_ci, "core_repo", lambda: "o/r")
    monkeypatch.setattr(release_ci, "accepted_latest", lambda gh, repo: ("1.2.3", ""))
    monkeypatch.setattr(release_ci, "_ios_state", lambda version, state: (setup.tmp / "ios.json", {}))
    monkeypatch.setattr(release_ci.mini, "update", lambda w, version: pytest.fail("an update off the driver"))
    with setup.inside():
        done = release_ci.follow(False)
    assert done.lines[0].startswith("driver is build-a")


def test_without_named_jobs_a_move_refuses_and_status_says_so(setup):
    setup.rt.settings.of("heinzel")["coordinator_jobs"] = {}
    assert "coordinator_jobs" in setup.sm("move", "build-b", "--yes", code=2)["error"]["message"]
    setup.on("Build-A")
    assert [a["name"] for a in setup.sm("status")["areas"]] == ["record", "jobs"]


def test_a_move_without_a_management_checkout_refuses(setup):
    setup.rt.settings.of("heinzel")["queue_records_dir"] = None
    assert "queue_records_dir" in setup.sm("move", "build-b", code=2)["error"]["message"]


def test_a_record_that_names_no_driver_or_cannot_be_read_stops_every_write(setup):
    setup.publish("driver = [")
    (setup.records / "config" / "hosts.toml").write_text(HOSTS)  # the checkout is older than origin
    assert "is not a record" in setup.sm("status", "--fence", code=2)["error"]["message"]
    setup.publish(HOSTS.replace('driver = "build-a"\n', ""))
    (setup.records / "config" / "hosts.toml").write_text(HOSTS)
    assert setup.sm("status", "--fence", code=2)["error"]["code"] == "refused"
    sh("git", "rm", "--quiet", "--force", "config/hosts.toml", cwd=setup.records)
    sh("git", "commit", "--quiet", "-m", "gone", cwd=setup.records)
    sh("git", "push", "--quiet", "origin", "HEAD:main", cwd=setup.records)
    (setup.records / "config").mkdir(exist_ok=True)
    (setup.records / "config" / "hosts.toml").write_text(HOSTS)
    assert "no readable" in setup.sm("status", "--fence", code=2)["error"]["message"]


def test_a_guard_checks_the_bytes_and_passthrough_edges_too(setup):
    with setup.inside(), fence.fenced("the queue"), fence.fenced("again"):
        commands = setup.rt.providers.commands
        assert commands.inner is setup.fleet  # one fence, not two
        assert commands.passthrough(["git", "push"]) == 1
        assert commands.scripts is setup.fleet.scripts
    binary = fence.BinaryGuard(type("B", (), {"run_bytes": lambda self, *a: (0, b"ok")})(), "x")
    with setup.inside():
        assert binary.run_bytes(["git", "show"], ".", 5, {}) == (0, b"ok") and binary.run_bytes(["git", "push"], ".", 5, {})[0] == 1
    with fence.fenced("a direct call"):
        pass


def test_the_printed_preview_and_refusal_are_readable(setup):
    out = invoke(setup.rt, ["coordinator", "move", "build-b"])
    assert out.stdout.startswith("MOVE  build-a -> build-b (epoch 8): preview (run with --yes)") and "planned  start queue on build-b" in out.stdout
    refused = invoke(setup.rt, ["coordinator", "move", "nobody"])
    assert refused.exit_code == 2 and "not moved" in refused.stdout and "refused: nobody is not a Mac" in refused.stdout


def test_status_says_where_the_follower_runs_when_a_release_test_mac_is_named(setup):
    setup.publish(HOSTS.replace('hostname = "Build-C"', 'hostname = "Build-C"\nroles = ["release-test"]'))
    areas = {a["name"]: a["detail"] for a in setup.sm("status")["areas"]}
    assert areas["train"] == "runs on build-c" and areas["queue"] == "standby: loaded, fenced"


def test_a_job_that_will_not_stop_or_start_is_said(setup):
    setup.fleet.answers[("here", "bootout")] = Result(1, "still loaded\n", "")
    before = setup.head()
    doc = setup.sm("move", "build-b", "--yes", code=2)
    assert "did not stop (still loaded): nothing was pushed" in doc["error"]["message"] and setup.head() == before
    del setup.fleet.answers[("here", "bootout")]
    setup.fleet.answers[("here", "kickstart -k gui/$(id -u)/test.queue")] = Result(1, "", "Could not find service")
    doc = setup.sm("move", "build-b", "--yes", code=1)
    assert ("start queue", "build-b") in names(doc, "failed") and ("verify queue", "build-b") not in names(doc)


def test_a_state_that_cannot_be_exported_or_imported_here_stops_the_move(setup, monkeypatch):
    def refuse(**_):
        raise Refuse("another Mac wrote the driver state", "", code=1)

    setup.on("Build-A")  # this Mac is the old driver: the export runs in process
    monkeypatch.setattr(coordinator.driver_state, "export", refuse)
    doc = setup.sm("move", "build-b", "--yes", code=1)
    assert ("export the state", "build-a") in names(doc, "failed") and "another Mac wrote" in json.dumps(doc["steps"])
    setup.fleet.answers[("b.example", "import-state")] = Result(1, "", "git fetch driver-state failed")
    doc = setup.sm("move", "build-b", "--yes", "--without-state", code=1)
    assert ("import the state", "build-b") in names(doc, "failed") and not setup.fleet.did("b.example", "kickstart")


def test_a_record_that_cannot_be_rewritten_is_not_pushed(setup, monkeypatch):
    monkeypatch.setattr(coordinator, "rewrite", lambda text, to, epoch: text)
    before = setup.head()
    doc = setup.sm("move", "build-b", "--yes", code=2)
    assert "could not be rewritten" in doc["error"]["message"] and setup.head() == before


def test_a_push_behind_the_run_lock_and_the_release_script_are_writes():
    gate = ["python", "-m", "steuermaschine.app", "gate", "run", "--full", "--exclusive", "--"]
    assert fence.is_write([*gate, "git", "push", "--quiet", "origin", "a:b"]) and fence.is_write([*gate, "bash", "scripts/release.sh", "patch"])
    assert not fence.is_write([*gate, "git", "fetch"]) and not fence.is_write(["bash", "-c", "true"])


def test_a_fetch_that_fails_once_is_tried_again(setup):
    setup.on("Build-A")
    real, fetches = setup.fleet.run, []

    def flaky(argv, *args, **kwargs):
        if "fetch" in argv:
            fetches.append(argv)
            if len(fetches) == 1:
                return Result(1, "", "error: cannot lock ref")
        return real(argv, *args, **kwargs)

    setup.fleet.run = flaky
    assert setup.sm("status", "--fence")["may_act"] and len(fetches) == 2


def test_a_move_that_lost_to_another_move_reuses_no_epoch(setup):
    with setup.inside():
        fence.fetch(setup.records)
        setup.publish(HOSTS.replace('driver = "build-a"\nepoch = 7', 'driver = "build-c"\nepoch = 8'))
        with pytest.raises(Refuse, match="moved on origin"):
            coordinator.commit_record(setup.records, "build-b", 8)
    assert 'driver = "build-c"' in setup.remote()
