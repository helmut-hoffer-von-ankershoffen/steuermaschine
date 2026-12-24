"""sm self runners apply (bead 0jdgk): the reviewed runner scripts rolled to each VM host, drained, one at a time.

No real ssh, git or gh: the management checkout and GitHub are scripted. A fake host keeps its runner folder as a real
directory under a temporary HOME and runs every write step (stage, switch, finish, rollback, cleanup) with /bin/sh
there, so the scripts themselves are tested; only the probe (launchctl, tart) and the supervisor are simulated."""

import fcntl
import hashlib
import json
import shlex
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.deadruns import DeadRuns
from steuermaschine.github import Gh
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native.runners_apply_lib import host as remote
from steuermaschine_heinzel.native.runners_apply_lib import rollout, source
from steuermaschine_heinzel.plugin import plugin

SHA = "a" * 40
OTHER = "b" * 40
ORIGIN = "git@github.com:example/management.git"
CONFIG = """REPO=example/core
LABEL=local.example-runner
VM_PREFIX=ghr-
TART=/opt/example/bin/tart
JQ=/usr/bin/jq
APP_ID=${APP_ID:-42}
case "$(hostname -s)" in
  *-Big) HOST_LABEL=big
    SLOTS=2
    VM_CPU=6; VM_MEM_MB=7168
    MEMORY_RESERVE_MB=-1        # none
    QOS="" ;;
  *-Small) HOST_LABEL=small     # the busy one
    SLOTS=2
    VM_CPU=3; VM_MEM_MB=7168
    MEMORY_RESERVE_MB=1024
    MAX_SWAP_USED_MB=7800
    QOS=background ;;
  *) echo "unknown runner host $(hostname -s)" >&2; exit 64 ;;
esac
"""
HOSTS = """driver = "big"
[[host]]
name = "small"
ssh = "small"
hostname = "Box-Small"
roles = ["runner-ci", "runner-release"]
[[host]]
name = "big"
ssh = "big"
hostname = "Box-Big"
roles = ["runner-ci"]
[[host]]
name = "lap"
ssh = "lap"
hostname = "Box-Lap"
roles = ["runner-ci"]
[[host]]
name = "desk"
ssh = "desk"
hostname = "Box-Desk"
roles = []
"""
FILES = {"config.sh": CONFIG, "supervisor.sh": "#!/bin/bash\necho new\n", "hooks/run-runner.sh": "exit 0\n", "air-broker.sh": "broker 1\n"}
OLD = {**FILES, "supervisor.sh": "#!/bin/bash\necho old\n"}
STALE = {**FILES, "supervisor.sh": "#!/bin/bash\necho stale\n"}


def digest(files):
    return {path: hashlib.sha256(text.encode()).hexdigest() for path, text in files.items()}


class Checkout:
    """The management checkout: origin/main holds `files`."""

    def __init__(self, files=FILES, dirty="", ahead=False, fetch=Result(0, "", ""), origin=ORIGIN, head=SHA, hosts=HOSTS, mode=None):
        self.files, self.dirty, self.ahead, self.fetch, self.origin, self.head, self.hosts, self.mode = dict(files), dirty, ahead, fetch, origin, head, hosts, mode
        self.blobs = {source.blob_id(text.encode()): text for text in self.files.values()}

    def __call__(self, argv):
        args = argv[3:]
        if args[:2] == ["remote", "get-url"]:
            return Result(0, self.origin + "\n")
        if args[0] == "fetch":
            return self.fetch
        if args[0] == "rev-parse":
            return Result(0, self.head + "\n")
        if args[0] == "status":
            return Result(0, self.dirty)
        if args[0] == "diff":
            return Result(1 if self.ahead else 0)
        if args[0] == "ls-tree":
            rows = [f"{self.mode or ('100755' if p.endswith('.sh') else '100644')} blob {source.blob_id(t.encode())}\t{source.RUNNER_DIR}/{p}"
                    for p, t in sorted(self.files.items())]
            return Result(0, "\n".join(rows) + "\n")
        if args[0] == "cat-file":
            return Result(0, self.blobs[args[2]])
        if args[0] == "show":
            return Result(0, self.hosts)
        return Result(2, "", f"unexpected git {args}")


def put(folder: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text)


def tree(folder: Path) -> dict[str, str] | None:
    if not folder.is_dir():
        return None
    return {p.relative_to(folder).as_posix(): p.read_text() for p in sorted(folder.rglob("*")) if p.is_file()}


class Host:
    """One VM host: a real runner folder under its own HOME; the supervisor is simulated from the `drain` file.
    jobs: probes until the running VMs finish after a drain. restart: how the supervisor comes back (ok, never,
    same-pid, drain-stays, down, flapping). fail: {step: 'before'|'after'} an ssh failure before or after the script ran.
    corrupt: {step} a file changed after the step ran."""

    def __init__(self, tmp, name, files=OLD, host_env=None, vms=0, jobs=0, offline=False, supervisor="up", restart="ok", drain=False,
                 prev=None, switched=None, fail=None, corrupt=(), vms_known=True, probe_rc=0):
        self.name, self.hostname = name, f"Box-{name.capitalize()}"
        self.home = tmp / "homes" / name
        self.root = self.home / "Library" / "Application Support" / "gh-vm-runner"
        put(self.root / "bin", files)
        if prev is not None:
            put(self.root / "bin.prev", prev)
        if host_env is not None:
            (self.root / "host.env").write_text(host_env + "\n")
        if drain:
            (self.root / "drain").touch()
        if switched:
            (self.root / "switched").write_text(switched + "\n")
        self.vms, self.jobs, self.offline, self.supervisor, self.mode = vms, jobs, offline, supervisor, restart
        self.pid, self.fail, self.corrupt, self.vms_known, self.probe_rc = 100, dict(fail or {}), set(corrupt), vms_known, probe_rc
        self.writes, self.log = [], []

    @staticmethod
    def step(script):
        for marker, name in (("mkdir bin.new", "stage"), ("mv bin.new bin", "switch"), ("bin.failed", "rollback"), ("rm -f switched\nexit 0", "finish"),
                             ("rm -rf bin.new", "cleanup")):
            if marker in script:
                return name
        return "?"

    def answer(self, script):
        if self.offline:
            return Result(255, "", f"ssh: connect to host {self.name} port 22: Operation timed out")
        if 'echo "hostname=' in script:
            return self.probe()
        name = self.step(script)
        self.writes.append(script)
        self.log.append(name)
        if self.fail.get(name) == "timeout":
            return Result(124, "", "timed out after 60s: ssh")
        if self.fail.get(name) == "before":
            return Result(255, "", "Connection reset by peer")
        res = subprocess.run(["/bin/sh", "-c", script], env={"HOME": str(self.home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
                             capture_output=True, text=True, check=False, timeout=60)
        out = res.stdout
        if name in self.corrupt and name == "stage":
            out += "0000  ./extra\n"  # the staged listing does not match
        elif name in self.corrupt:
            (self.root / "bin" / "supervisor.sh").write_text("half")
        if self.fail.get(name) == "after":
            return Result(255, "", "Connection reset by peer")
        if self.fail.get(name) == "exit":
            return Result(1, out, "tar: write error")  # the listing looks right, the step failed
        return Result(res.returncode, out, res.stderr)

    def probe(self):
        if self.probe_rc:
            return Result(self.probe_rc, "", "launchctl: broken")
        drain = self.root / "drain"
        if drain.exists() and self.supervisor == "up":  # one poll of the drain: a job finishes, idle VMs stop
            if self.jobs:
                self.jobs -= 1
            else:
                self.vms = 0
            if self.vms == 0:
                if self.mode in ("ok", "flapping"):
                    drain.unlink()
                    self.pid += 1
                    self.log.append(f"restart on {(self.root / 'bin' / 'supervisor.sh').read_text().split()[-1]}")
                elif self.mode == "drain-stays" and self.pid == 100:
                    self.pid += 1  # a new supervisor that never clears the drain
                elif self.mode == "same-pid":
                    drain.unlink()  # the drain went, but the old supervisor still runs
                elif self.mode == "down":
                    drain.unlink()  # the new supervisor cleared the drain, then died
                    self.supervisor, self.pid = "down", self.pid + 1
        elif self.mode == "flapping" and self.pid > 100:
            self.pid += 1  # a crash loop: launchd starts it again and again
        lines = [f"hostname={self.hostname}", "installed=yes", f"supervisor={self.supervisor}", f"pid={self.pid}",
                 f"drain={'yes' if drain.exists() else 'no'}", f"vms={self.vms if self.vms_known else ''}",
                 f"switched={(self.root / 'switched').read_text().strip() if (self.root / 'switched').exists() else ''}"]
        applied = self.root / "applied.json"
        lines.append(f"applied={json.loads(applied.read_text())['sha'] if applied.exists() else ''}")
        if (self.root / "host.env").exists():
            lines += ["--- host.env", (self.root / "host.env").read_text()]
        lines.append("--- files")
        lines += [f"{d}  ./{p}" for p, d in sorted(digest(tree(self.root / "bin")).items())]
        return Result(0, "\n".join(lines) + "\n")

    def bin(self, name="bin"):
        return tree(self.root / name)


class World:
    def __init__(self, tmp_path, hosts=(), checkout=None, runs=(), gh_fails=False, truncated=False):
        self.hosts = {h.name: h for h in hosts}
        for name in ("small", "big", "lap"):
            if name not in self.hosts:
                self.hosts[name] = Host(tmp_path, name, files=FILES)
        self.commands = c = FakeCommands()
        c.on(["git"], checkout or Checkout())
        self.runs, self.gh_fails, self.truncated = list(runs), gh_fails, truncated
        c.on(["gh"], self.gh)
        c.on(["ssh"], lambda argv: self.hosts[argv[5]].answer(shlex.split(argv[6])[2]))
        stack = stack_of(plugin)
        table = {"legacy_state_dir": str(tmp_path / "state"), "queue_records_dir": str(tmp_path / "records"), "repo": "example/core",
                 "runners_source_repo": "example/management"}
        validated, _ = stack.validate({"heinzel": table}, Path("."))
        self.providers = fake_providers(commands=c)
        self.rt = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, validated, _providers=self.providers)

    def gh(self, argv):
        if self.gh_fails:
            return Result(1, "", "HTTP 502")
        status = argv[2].split("status=")[1].split("&")[0]
        rows = [r for r in self.runs if r["status"] == status]
        if self.truncated and status == "queued":
            rows = [{"id": n, "status": "queued", "head_branch": "pr"} for n in range(100)]
        return Result(0, json.dumps({"workflow_runs": rows, "total_count": len(rows)}))

    def run(self, *args):
        return invoke(self.rt, ["self", "runners", "apply", *args])

    def apply(self, *args):
        return self.run("--apply", "--sha", SHA, *args)

    def receipts(self):
        return {key: data for (kind, key), data in self.providers.store.receipts.items() if kind == rollout.RECEIPTS}

    def writes(self):
        return [w for h in self.hosts.values() for w in h.writes]

    def probed(self):
        return [c[5] for c in self.commands.calls if c[0] == "ssh" and 'echo "hostname=' in c[6]]


# ----------------------------------------------------------------------------- the dry run
def test_the_dry_run_shows_the_sha_the_diff_and_host_env_and_writes_nothing(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small", host_env="VM_MEM_MB=7168\nMEMORY_RESERVE_MB=1024\nMAX_SWAP_USED_MB=7800", vms=2),
                         Host(tmp_path, "big", files=FILES), Host(tmp_path, "lap", offline=True)])
    w.hosts["small"].root.joinpath("applied.json").write_text(json.dumps({"sha": OTHER}))
    out = w.run()
    assert out.exit_code == 0, out
    text = out.stdout
    assert f"Source: management origin/main {SHA} (4 runner files)" in text
    assert f"small (small): Box-Small, supervisor up pid 100, 2 runner VM(s) up, drain no, applied {OTHER[:12]}" in text
    assert "  files: ~ supervisor.sh" in text
    assert "host.env: VM_MEM_MB=7168 = git; MEMORY_RESERVE_MB=1024 = git; MAX_SWAP_USED_MB=7800 = git -> moved to host.env.prev" in text
    assert "big (big): Box-Big" in text and "  files: same as origin/main" in text
    assert "lap (lap): offline, not reachable over ssh (ssh: connect to host lap port 22: Operation timed out); skipped" in text
    assert f"Content: git diff {OTHER}..{SHA} -- research/mini-pro-runner" in text
    assert f"DRY RUN: nothing changed on a host. To install on small: sm self runners apply --apply --sha {SHA}" in text
    assert "desk" not in text  # not a runner host
    assert not w.writes()
    data = json.loads(w.run("--format", "json").stdout)
    assert data["sha"] == SHA and data["applied"] is False and [h["name"] for h in data["hosts"]] == ["small", "big", "lap"]
    assert data["hosts"][0]["fold"] is True and data["hosts"][1]["fold"] is False


def test_a_named_host_is_the_only_one_the_dry_run_reads(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small")])
    out = w.run("--host", "small")
    assert out.exit_code == 0 and w.probed() == ["small"]
    assert f"--apply --sha {SHA} --host small" in out.stdout


def test_host_env_that_differs_from_git_is_shown_masked_and_refuses_apply(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small", host_env="MEMORY_RESERVE_MB=512\nAPP_KEY_PASS=hunter2")])
    text = w.run().stdout
    assert "MEMORY_RESERVE_MB=512 != git '1024'" in text and "APP_KEY_PASS=*** != git '***'" in text and "hunter2" not in text
    assert "--apply refuses this host" in text
    out = w.apply()
    assert out.exit_code == 1 and "small: host.env on Box-Small differs from config.sh's values" in out.stderr and "nothing was changed" in out.stderr
    assert not w.writes()
    assert json.loads(w.run("--format", "json").stdout)["hosts"][0]["fold"] is False


def test_a_long_running_script_that_changes_is_named_as_not_restarted(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small", files={**FILES, "air-broker.sh": "broker 0\n"})])
    assert "not restarted by this verb: air-broker.sh" in w.run().stdout
    out = w.apply()
    assert out.exit_code == 0 and next(iter(w.receipts().values()))["not_restarted"] == ["air-broker.sh"]


def lock_free(rt):
    """Whether a switch of the live sm would get the writers' lock now."""
    with (Path(rt.project.home) / "writers.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def test_a_drain_is_waited_for_without_the_writers_lock(tmp_path):
    """The hosts drain for as long as their jobs run; on 24 December 2026 no switch of the live sm found a gap."""
    w = World(tmp_path, [Host(tmp_path, "small", vms=2, jobs=3)])
    seen, sleep, answer = [], w.providers.clock.sleep, w.hosts["small"].answer
    w.providers.clock.sleep = lambda seconds: (seen.append(("wait", lock_free(w.rt))), sleep(seconds))[1]
    w.hosts["small"].answer = lambda script: (seen.append((Host.step(script), lock_free(w.rt))), answer(script))[1]
    assert w.apply().exit_code == 0 and w.hosts["small"].bin() == FILES
    assert {free for step, free in seen if step == "wait"} == {True} and {free for step, free in seen if step != "wait"} == {False}


# ----------------------------------------------------------------------------- the source
@pytest.mark.parametrize("checkout, said", [
    (Checkout(dirty=" M research/mini-pro-runner/config.sh\n"), "has uncommitted changes; only reviewed origin/main"),
    (Checkout(ahead=True), "differs from origin/main"),
    (Checkout(fetch=Result(128, "", "fatal: unable to access")), "git fetch -q failed (fatal: unable to access)"),
    (Checkout(head="deadbeef"), "origin/main is not one commit"),
    (Checkout(origin="git@github.com:someone/else.git"), "not the management repository example/management"),
    (Checkout(origin="git@gitlab.example:example/management.git"), "not the management repository"),
    (Checkout(mode="120000"), "is a blob of mode 120000; only plain files"),
    (Checkout(files={**FILES, "config.sh": "LABEL=x\nVM_PREFIX=y\n"}), "no config.sh with TART, JQ"),
])
def test_a_dirty_foreign_or_odd_source_is_refused_before_any_host_is_read(tmp_path, checkout, said):
    w = World(tmp_path, checkout=checkout)
    for args in ((), ("--apply", "--sha", SHA)):
        out = w.run(*args)
        assert out.exit_code == 1 and said in out.stderr, out
    assert not w.probed()


def test_bytes_that_do_not_match_their_git_blob_are_refused(tmp_path):
    checkout = Checkout()
    checkout.blobs = {blob: text.replace("new", "NEW") for blob, text in checkout.blobs.items()}
    out = World(tmp_path, checkout=checkout).run()
    assert out.exit_code == 1 and "was not read byte for byte" in out.stderr


def test_the_origin_url_forms():
    for url in ("https://github.com/Example/Management.git", "ssh://git@github.com/example/management", "git@github.com:example/management.git"):
        assert source.github_slug(url) == "example/management"
    assert source.github_slug("https://example.com/example/management") == ""


# ----------------------------------------------------------------------------- pinning, lock, destinations
def test_apply_needs_the_sha_of_its_dry_run(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small")])
    out = w.run("--apply")
    assert out.exit_code == 2 and f"--apply needs --sha {SHA}" in out.stderr and not w.writes()
    out = w.run("--apply", "--sha", OTHER)
    assert out.exit_code == 1 and f"--sha {OTHER} is not origin/main any more (now {SHA})" in out.stderr and not w.writes()


def test_origin_main_moving_between_the_dry_run_and_apply_refuses(tmp_path):
    checkout = Checkout()
    w = World(tmp_path, [Host(tmp_path, "small")], checkout=checkout)
    assert f"--sha {SHA}" in w.run().stdout
    checkout.head = OTHER
    out = w.apply()
    assert out.exit_code == 1 and "is not origin/main any more" in out.stderr and not w.writes()


def test_a_second_apply_waits(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small")])
    w.providers.store.held.add("runners.apply")
    out = w.apply()
    assert out.exit_code == 75 and "another `sm self runners apply --apply` runs" in out.stderr and not w.writes()


@pytest.mark.parametrize("ssh", ["-oProxyCommand=x", "localhost", "user@box", "box;rm"])
def test_an_ssh_destination_that_is_not_a_plain_alias_is_refused(tmp_path, ssh):
    w = World(tmp_path, checkout=Checkout(hosts=HOSTS.replace('ssh = "big"', f"ssh = {json.dumps(ssh)}")))
    out = w.run()
    assert out.exit_code == 1 and "is not a plain alias" in out.stderr and not w.probed()
    assert remote.valid_destination("mini-pro.example") and not remote.valid_destination("local")


# ----------------------------------------------------------------------------- the rollout
def test_apply_installs_one_host_after_its_drain_folds_host_env_and_writes_receipts(tmp_path):
    small = Host(tmp_path, "small", host_env="MEMORY_RESERVE_MB=1024", vms=2, jobs=2, prev=STALE)
    w = World(tmp_path, [small])
    out = w.apply()
    assert out.exit_code == 0, out
    assert small.bin() == FILES and small.bin("bin.prev") == OLD  # the stale bin.prev of an earlier rollout is gone
    assert not (small.root / "host.env").exists() and (small.root / "host.env.prev").read_text() == "MEMORY_RESERVE_MB=1024\n"
    assert not (small.root / "switched").exists() and not (small.root / "drain").exists() and small.bin("bin.new") is None
    assert json.loads((small.root / "applied.json").read_text())["sha"] == SHA
    assert small.log == ["stage", "switch", "restart on new", "finish"]
    assert "small: draining; running jobs finish" in out.stderr
    assert "  result: installed (receipt small-" in out.stdout and "result: unchanged" in out.stdout
    assert not w.hosts["big"].writes  # nothing to do there
    (key, receipt), = w.receipts().items()
    assert key.startswith("small-") and receipt["outcome"] == "installed" and receipt["sha"] == SHA and receipt["folded_host_env"] is True
    assert receipt["old_pid"] == "100" and receipt["new_pid"] == "101" and receipt["changed"] == ["~ supervisor.sh"]
    switch = next(s for s in small.writes if "mv bin.new bin" in s)
    assert switch.index("touch drain") < switch.index("mv bin bin.prev") < switch.index("> switched") < switch.index("mv bin.new bin")


def test_jobs_running_past_the_wait_stop_the_rollout_without_cancelling_and_the_next_host_waits(tmp_path):
    small = Host(tmp_path, "small", vms=2, jobs=50)
    big = Host(tmp_path, "big", files=OLD)
    w = World(tmp_path, [small, big])
    out = w.apply("--wait", "60")
    assert out.exit_code == 75, out
    assert "small drains: 2 runner VM(s) finish their jobs (none is cancelled)" in out.stderr and "The next host waits for it" in out.stderr
    assert (small.root / "drain").exists() and small.bin() == FILES and not big.writes  # never two hosts at once
    for script in w.writes():
        assert "kill" not in script.split()
        for word in ("kickstart", "bootout", "sudo", "tart stop", "tart delete", "launchctl"):
            assert word not in script
    small.jobs = 0
    out = w.apply()  # the same command again: small restarts first (marker), then big
    assert out.exit_code == 0, out
    assert small.log[-2:] == ["restart on new", "finish"] and not (small.root / "switched").exists()
    assert big.log == ["stage", "switch", "restart on new", "finish"]


def test_a_draining_host_is_rolled_first(tmp_path):
    small = Host(tmp_path, "small")
    big = Host(tmp_path, "big", files=FILES, drain=True, vms=1, jobs=1)
    w = World(tmp_path, [small, big])
    out = w.apply()
    assert out.exit_code == 0, out
    order = [c[5] for c in w.commands.calls if c[0] == "ssh" and 'echo "hostname=' not in c[6]]
    assert order[0] == "small" and big.log == ["restart on new"]  # big only restarts; it writes nothing (no switch of ours)
    restarted = [line for line in out.stderr.splitlines() if "draining" in line]
    assert restarted[0].startswith("big:") and restarted[1].startswith("small:")


def test_another_host_draining_holds_the_selected_one_back(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small"), Host(tmp_path, "big", files=FILES, drain=True, jobs=9, vms=1)])
    out = w.apply("--host", "small")
    assert out.exit_code == 1 and "big drain(s) now: one host at a time" in out.stderr and not w.writes()


@pytest.mark.parametrize("host, said, code", [
    (dict(supervisor="down"), "its supervisor is not running", 1),
    (dict(vms_known=False), "its runner VMs could not be counted", 1),
    (dict(drain=True, vms=1, jobs=5), "it is draining for another restart already", 1),
    (dict(drain=True, supervisor="down"), "the supervisor is between its drain and its restart", 75),
    (dict(probe_rc=1), "small is offline (probe failed (launchctl: broken))", 1),
])
def test_a_host_that_cannot_be_rolled_now_changes_nothing(tmp_path, host, said, code):
    w = World(tmp_path, [Host(tmp_path, "small", **host)])
    out = w.apply("--host", "small")
    assert out.exit_code == code and said in out.stderr, out
    assert not w.writes()


@pytest.mark.parametrize("run", [
    {"id": 7, "name": "CI", "head_branch": "main", "status": "in_progress", "event": "push"},
    {"id": 8, "name": "Release", "head_branch": "feature", "status": "queued", "event": "workflow_dispatch"},
    {"id": 9, "name": "Publish", "head_branch": "v1.2.3", "status": "queued", "event": "push"},
    {"id": 10, "name": "CI", "head_branch": "release/v1.2.3", "status": "queued", "event": "push"},
    {"id": 11, "name": "Release", "head_branch": "main", "status": "waiting", "event": "push"},
])
def test_main_ci_or_a_release_in_flight_waits_and_drains_nothing(tmp_path, run):
    w = World(tmp_path, [Host(tmp_path, "small")], runs=[run])
    out = w.apply()
    assert out.exit_code == 75 and "Core runs are in flight" in out.stderr and "nothing was changed" in out.stderr, out
    assert not w.writes()
    assert f"{run['name']} {run['id']} on {run['head_branch']}" in w.run().stdout


MAIN_CI = {"id": 7, "name": "CI", "head_branch": "main", "status": "in_progress", "event": "push"}


def test_with_another_host_at_work_main_ci_holds_no_drain_back(tmp_path):
    """24 Dec 2026: main's CI ran without a pause for hours, so scripts reviewed in the morning reached no host."""
    small, big = Host(tmp_path, "small", vms=2, jobs=1), Host(tmp_path, "big", vms=1, jobs=1)
    w = World(tmp_path, [small, big], runs=[MAIN_CI])
    out = w.apply()
    assert out.exit_code == 0, out
    assert "small: big keeps working for the 1 Core run(s) in flight" in out.stderr
    assert "big: small keeps working for" in out.stderr  # restarted a moment ago: its VMs are still starting
    assert small.log == big.log == ["stage", "switch", "restart on new", "finish"]


@pytest.mark.parametrize("other", [
    dict(vms=0),  # up, but it offers no VM (a laptop on battery)
    dict(vms=2, supervisor="down"),
    dict(vms=2, offline=True),
    dict(vms_known=False),
])
def test_a_host_that_takes_no_jobs_lets_no_other_drain_during_main_ci(tmp_path, other):
    w = World(tmp_path, [Host(tmp_path, "small", vms=2), Host(tmp_path, "big", files=FILES, **other)], runs=[MAIN_CI])
    out = w.apply("--host", "small")
    assert out.exit_code == 75 and "no other runner host is at work: small does not drain now" in out.stderr, out
    assert not w.writes()


def test_a_pull_requests_own_run_does_not_hold_a_drain_back(tmp_path):
    pr_only = [{"id": 10, "name": "Release freeze", "head_branch": "fix/x", "status": "queued", "event": "pull_request"}]
    assert World(tmp_path, [Host(tmp_path, "small")], runs=pr_only).apply().exit_code == 0


@pytest.mark.parametrize("kwargs, said", [(dict(gh_fails=True), "HTTP 502"), (dict(truncated=True), "the queued runs were cut short")])
def test_github_unreadable_or_cut_short_refuses_apply_but_not_the_dry_run(tmp_path, kwargs, said):
    w = World(tmp_path, [Host(tmp_path, "small")], **kwargs)
    assert "hold the last working host back: unknown (" in w.run().stdout
    out = w.apply()
    assert out.exit_code == 1 and "cannot tell whether Core's main CI or a release run is in flight" in out.stderr and said in out.stderr
    assert not w.writes()


def test_an_offline_host_is_skipped_and_said_and_refused_when_named(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "lap", offline=True), Host(tmp_path, "small")])
    out = w.apply()
    assert out.exit_code == 0 and "lap (lap): offline" in out.stdout and "skipped, nothing changed there" in out.stdout
    assert "result: installed" in out.stdout and not w.hosts["lap"].writes
    out = w.apply("--host", "lap")
    assert out.exit_code == 1 and "lap is offline (not reachable over ssh" in out.stderr and "nothing was changed" in out.stderr
    assert w.probed().count("lap") == 2  # one probe per run, no retry loop
    assert w.run("--host", "nope").exit_code == 2


def test_diff_empty_changes_nothing(tmp_path):
    w = World(tmp_path, [Host(tmp_path, "small", files=FILES), Host(tmp_path, "big", files=FILES)])
    out = w.apply()
    assert out.exit_code == 0 and out.stdout.count("result: unchanged") == 3 and not w.writes() and not w.receipts()
    assert "Nothing to install." in w.run().stdout


# ----------------------------------------------------------------------------- failures and rollback
def test_a_failed_switch_proof_rolls_back_to_the_old_bin(tmp_path):
    small = Host(tmp_path, "small", corrupt={"switch"}, host_env="MEMORY_RESERVE_MB=1024", prev=STALE)
    w = World(tmp_path, [small, Host(tmp_path, "big", files=OLD)])
    out = w.apply()
    assert out.exit_code == 1 and "small: the installed files differ from origin/main; the old bin is back (bin.prev)" in out.stderr, out
    assert small.bin() == OLD and (small.root / "host.env").read_text() == "MEMORY_RESERVE_MB=1024\n" and (small.root / "drain").exists()
    assert not (small.root / "switched").exists() and not (small.root / "applied.json").exists()
    assert not w.hosts["big"].writes  # the rollout stops at the failure


def test_a_switch_that_never_ran_rolls_nothing_back_and_never_puts_a_stale_bin_live(tmp_path):
    small = Host(tmp_path, "small", fail={"switch": "before"}, prev=STALE)
    out = World(tmp_path, [small]).apply()
    assert out.exit_code == 1 and "switch failed (Connection reset by peer)" in out.stderr
    assert "missing matching switch marker or bin.prev, so nothing was rolled back" in out.stderr
    assert small.bin() == OLD and small.log == ["stage", "switch", "rollback"]


def test_a_switch_whose_answer_was_lost_is_rolled_back_by_its_marker(tmp_path):
    small = Host(tmp_path, "small", fail={"switch": "after"})
    out = World(tmp_path, [small]).apply()
    assert out.exit_code == 1 and "the old bin is back (bin.prev)" in out.stderr and small.bin() == OLD


def test_a_failed_switch_script_puts_the_old_bin_back_itself(tmp_path):
    small = Host(tmp_path, "small")
    script = remote.switch_script(SHA, False, {"sha": SHA})
    (small.root / "bin.new").mkdir()
    (small.root / "bin.prev").mkdir()  # the stage did not clear it: the switch refuses before any change
    assert small.answer(script).rc == 1 and small.bin() == OLD and not (small.root / "drain").exists()


@pytest.mark.parametrize("fault", [{"fail": {"stage": "before"}}, {"fail": {"stage": "exit"}}, {"corrupt": {"stage"}}])
def test_a_failed_stage_removes_bin_new_and_changes_nothing_else(tmp_path, fault):
    small = Host(tmp_path, "small", prev=STALE, **fault)
    out = World(tmp_path, [small]).apply()
    assert out.exit_code == 1 and "small: staging failed" in out.stderr
    assert small.bin("bin.new") is None and small.bin() == OLD and not (small.root / "drain").exists()


@pytest.mark.parametrize("mode", ["never", "same-pid", "drain-stays", "down", "flapping"])
def test_a_supervisor_that_does_not_come_back_is_rolled_back(tmp_path, mode):
    small = Host(tmp_path, "small", restart=mode, vms=1)
    out = World(tmp_path, [small]).apply("--wait", "30")
    assert out.exit_code == 1 and f"did not come back within {rollout.GRACE} s" in out.stderr, out
    assert "the old bin is back" in out.stderr and small.bin() == OLD


def test_a_drain_without_changes_that_does_not_come_back_rolls_nothing_back(tmp_path):
    big = Host(tmp_path, "big", files=FILES, drain=True, restart="never", prev=STALE)
    out = World(tmp_path, [big]).apply("--host", "big")
    assert out.exit_code == 1 and "this run switched nothing there, so nothing was rolled back" in out.stderr, out
    assert big.bin() == FILES and big.writes == []


def test_the_rollback_script_needs_the_marker_of_its_sha(tmp_path):
    small = Host(tmp_path, "small", prev=STALE)
    assert small.answer(remote.rollback_script(SHA)).rc == remote.NOT_OURS and small.bin() == OLD
    (small.root / "switched").write_text(OTHER + "\n")
    assert small.answer(remote.rollback_script(SHA)).rc == remote.NOT_OURS and small.bin() == OLD
    (small.root / "switched").write_text(SHA + "\n")
    assert small.answer(remote.rollback_script(SHA)).rc == 0 and small.bin() == STALE and small.bin("bin.failed") == OLD


# ----------------------------------------------------------------------------- pieces
def test_the_settings_must_name_the_checkout(tmp_path):
    w = World(tmp_path)
    w.rt.settings["queue_records_dir"] = None
    out = w.run()
    assert out.exit_code == 1 and "queue_records_dir" in out.stderr


def test_config_parsing_and_host_env_lines():
    assert source.arm_values(CONFIG, "Box-Small")["MAX_SWAP_USED_MB"] == "7800"
    assert source.arm_values(CONFIG, "Box-Big")["QOS"] == "" and source.arm_values(CONFIG, "Box-Other") == {}
    assert source.top_values(CONFIG)["APP_ID"] == "42" and "HOST_LABEL" not in source.top_values(CONFIG)
    assert source.arm_values("no case here", "x") == {}
    assert remote.env_lines("# c\nexport A=1\nB='2'\n") == {"A": "1", "B": "2"}
    assert remote.env_lines("A=$(rm -rf /)") is None and remote.env_lines("nonsense") is None
    assert remote.argv("localhost", "true") == ["/bin/sh", "-c", "true"]
    assert remote.parse("").error and remote.parse("hostname=x\nvms=?\n").vms is None


def test_only_this_verb_writes_to_a_runner_host():
    """The write steps live in runners_apply_lib/host.py and are called from rollout.py only."""
    root = Path(rollout.__file__).parents[1]
    for path in root.rglob("*.py"):
        text = path.read_text()
        if path.parent.name != "runners_apply_lib":
            for name in ("stage_script", "switch_script", "rollback_script", "finish_script"):
                assert name not in text, path


@pytest.mark.parametrize("rollback", ["", "timeout"])
def test_a_switch_timeout_without_a_proven_rollback_leaves_the_host_state_unknown(tmp_path, rollback):
    small = Host(tmp_path, "small", fail={"switch": "timeout", "rollback": rollback}, prev=STALE)
    out = World(tmp_path, [small]).apply()
    assert out.exit_code == 1 and "state unknown" in out.stderr and "rerun the dry run" in out.stderr
    assert "--apply --sha " + SHA in out.stderr and "keeps what it has" not in out.stderr
    assert small.bin() == OLD and small.log == ["stage", "switch", "rollback"]


def test_a_run_github_never_starts_does_not_hold_the_rollout():
    """Run 47899874103 of 7 Dec 2026 (recorded, without the people and the links): queued for two weeks, no job, and GitHub refuses to cancel it."""
    dead = json.loads((Path(__file__).parents[3] / "tests" / "recorded" / "queued-run-47899874103.json").read_text())
    listed = json.dumps({"total_count": 1, "workflow_runs": [dead]})
    none = json.dumps({"total_count": 0, "workflow_runs": [], "jobs": []})

    def github(argv, **_kw):
        return Result(0, listed if "status=queued" in argv[-1] else none)

    plain, behind = SimpleNamespace(run=github), DeadRuns(github, lambda: datetime.fromisoformat("2026-12-23T00:00:00Z").timestamp())
    assert rollout.in_flight(Gh(plain, "example-org/heinzel")) == ([f"{dead['name']} 47899874103 on main (queued)"], "")
    assert rollout.in_flight(Gh(behind, "example-org/heinzel")) == ([], "")
