"""sm self runners apply (bead 0jdgk): the reviewed runner scripts rolled to each VM host, drained, one at a time.

No real ssh, git or gh: the management checkout, GitHub and every host are scripted. A fake host keeps its runner
folder (bin, bin.new, bin.prev, host.env, drain) and its supervisor, and answers the probe and the write steps the way
the shell scripts would."""

import base64
import gzip
import io
import json
import re
import tarfile
from pathlib import Path

import pytest

from steuermaschine.app import Runtime
from steuermaschine.config import Project
from steuermaschine.plugins import stack_of
from steuermaschine.protocols import Result
from steuermaschine.testing import FakeCommands, fake_providers, invoke
from steuermaschine_heinzel.native.runners_apply_lib import host as remote
from steuermaschine_heinzel.native.runners_apply_lib import rollout, source
from steuermaschine_heinzel.plugin import plugin

SHA = "a" * 40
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
FILES = {"config.sh": CONFIG, "supervisor.sh": "#!/bin/bash\necho new\n", "hooks/run-runner.sh": "exit 0\n"}
OLD = {"config.sh": CONFIG, "supervisor.sh": "#!/bin/bash\necho old\n", "hooks/run-runner.sh": "exit 0\n"}


def digest(files):
    return {path: source.hashlib.sha256(text.encode()).hexdigest() for path, text in files.items()}


class Checkout:
    """The management checkout: origin/main holds `files`; `dirty` and `ahead` are its local state."""

    def __init__(self, files=FILES, dirty="", ahead=False, fetch=Result(0, "", "")):
        self.files, self.dirty, self.ahead, self.fetch = dict(files), dirty, ahead, fetch
        self.blobs = {source.blob_id(text.encode()): text for text in self.files.values()}

    def __call__(self, argv):
        args = argv[3:]
        if args[0] == "fetch":
            return self.fetch
        if args[0] == "rev-parse":
            return Result(0, SHA + "\n")
        if args[0] == "status":
            return Result(0, self.dirty)
        if args[0] == "diff":
            return Result(1 if self.ahead else 0)
        if args[0] == "ls-tree":
            rows = [f"{'100755' if p.endswith('.sh') else '100644'} blob {source.blob_id(t.encode())}\t{source.RUNNER_DIR}/{p}" for p, t in sorted(self.files.items())]
            return Result(0, "\n".join(rows) + "\n")
        if args[0] == "cat-file":
            return Result(0, self.blobs[args[2]])
        if args[0] == "show":
            return Result(0, HOSTS)
        return Result(2, "", f"unexpected git {args}")


class Host:
    """One VM host. `jobs`: probes until its running VMs are done after a drain; `comes_back`: the new supervisor starts."""

    def __init__(self, name, files=OLD, host_env=None, vms=0, jobs=0, offline=False, supervisor="up", comes_back=True, drain=False,
                 broken_stage=False, broken_switch=False):
        self.name, self.hostname = name, f"Box-{name.capitalize()}"
        self.dirs = {"bin": dict(files)}
        self.host_env, self.vms, self.jobs, self.offline, self.supervisor = host_env, vms, jobs, offline, supervisor
        self.comes_back, self.drain, self.pid = comes_back, drain, "100"
        self.broken_stage, self.broken_switch = broken_stage, broken_switch
        self.receipt, self.writes, self.log = None, [], []

    def answer(self, script):
        if self.offline:
            return Result(255, "", f"ssh: connect to host {self.name} port 22: Operation timed out")
        if 'echo "hostname=' in script:
            return self.probe()
        self.writes.append(script)
        if "mkdir bin.new" in script:
            return self.stage(script)
        if "mv bin.new bin" in script:
            return self.switch(script)
        if "mv bin bin.failed" in script:
            if "bin.prev" not in self.dirs:
                return Result(1, "", "no bin.prev")
            self.dirs["bin.failed"], self.dirs["bin"] = self.dirs["bin"], self.dirs.pop("bin.prev")
            if getattr(self, "env_prev", None) is not None and self.host_env is None:
                self.host_env, self.env_prev = self.env_prev, None
            self.drain, self.receipt = True, None
            self.log.append("rollback")
            return Result(0)
        if script.endswith("rm -rf bin.new"):
            self.dirs.pop("bin.new", None)
            return Result(0)
        return Result(9, "", "unknown write")

    def probe(self):
        if self.drain and self.supervisor == "up":  # one poll of the drain: a job finishes, idle VMs stop
            if self.jobs:
                self.jobs -= 1
            else:
                self.vms = 0
            if self.vms == 0 and self.comes_back:
                self.drain, self.pid = False, str(int(self.pid) + 1)
                self.log.append(f"restart on {self.dirs['bin']['supervisor.sh'].split()[-1]}")
        lines = [f"hostname={self.hostname}", "installed=yes", f"supervisor={self.supervisor}", f"pid={self.pid if self.supervisor == 'up' else ''}",
                 f"drain={'yes' if self.drain else 'no'}", f"vms={self.vms}"]
        if self.host_env is not None:
            lines += ["--- host.env", self.host_env, ""]
        lines.append("--- files")
        lines += [f"{d}  ./{p}" for p, d in sorted(digest(self.dirs["bin"]).items())]
        return Result(0, "\n".join(lines) + "\n")

    def stage(self, script):
        packed = re.search(r"printf '%s' '?([A-Za-z0-9+/=]+)'? [|] base64", script)[1]
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(base64.b64decode(packed)))) as tar:
            files = {m.name: tar.extractfile(m).read().decode() for m in tar.getmembers()}
        if self.broken_stage:
            files["supervisor.sh"] = "truncated"
        self.dirs["bin.new"] = files
        return Result(0, "--- files\n" + "".join(f"{d}  ./{p}\n" for p, d in sorted(digest(files).items())))

    def switch(self, script):
        self.drain = True
        if "mv host.env host.env.prev" in script and self.host_env is not None:
            self.env_prev, self.host_env = self.host_env, None
        self.dirs["bin.prev"], self.dirs["bin"] = self.dirs["bin"], self.dirs.pop("bin.new")
        if self.broken_switch:
            self.dirs["bin"] = {**self.dirs["bin"], "config.sh": "half"}
        self.receipt = json.loads(re.search(r"printf '%s\\n' '(.*)' > applied.json", script)[1])
        self.log.append("switch")
        return Result(0)


class World:
    def __init__(self, tmp_path, hosts, checkout=None, runs=(), gh_fails=False):
        self.hosts = {h.name: h for h in hosts}
        for name in ("small", "big", "lap"):
            self.hosts.setdefault(name, Host(name, files=FILES))
        self.commands = c = FakeCommands()
        c.on(["git"], checkout or Checkout())
        self.runs, self.gh_fails = list(runs), gh_fails
        c.on(["gh"], self.gh)
        c.on(["ssh"], lambda argv: self.hosts[argv[5]].answer(remote.shlex.split(argv[6])[2]))
        stack = stack_of(plugin)
        table = {"legacy_state_dir": str(tmp_path / "state"), "queue_records_dir": str(tmp_path / "records"), "repo": "example/core"}
        validated, _ = stack.validate({"heinzel": table}, Path("."))
        self.providers = fake_providers(commands=c)
        self.rt = Runtime(Project(name="t", plugin="heinzel", root=Path("."), plugins=["heinzel"]), stack, validated, _providers=self.providers)

    def gh(self, argv):
        if self.gh_fails:
            return Result(1, "", "HTTP 502")
        status = re.search(r"status=(\w+)", argv[2])[1]
        return Result(0, json.dumps({"workflow_runs": [r for r in self.runs if r["status"] == status], "total_count": 0}))

    def run(self, *args):
        return invoke(self.rt, ["self", "runners", "apply", *args])

    def receipts(self):
        return {key: data for (kind, key), data in self.providers.store.receipts.items() if kind == rollout.RECEIPTS}

    def writes(self):
        return [w for h in self.hosts.values() for w in h.writes]


def test_the_dry_run_shows_the_sha_the_diff_and_host_env_and_writes_nothing(tmp_path):
    w = World(tmp_path, [Host("small", host_env="VM_MEM_MB=7168\nMEMORY_RESERVE_MB=1024\nMAX_SWAP_USED_MB=7800", vms=2),
                         Host("big", files=FILES), Host("lap", offline=True)])
    out = w.run()
    assert out.exit_code == 0, out
    text = out.stdout
    assert f"Source: management origin/main {SHA} (3 runner files)" in text
    assert "small (small): Box-Small, supervisor up pid 100, 2 runner VM(s) up, drain no" in text
    assert "  files: ~ supervisor.sh" in text
    assert "host.env: VM_MEM_MB=7168 = git; MEMORY_RESERVE_MB=1024 = git; MAX_SWAP_USED_MB=7800 = git -> moved to host.env.prev" in text
    assert "big (big): Box-Big" in text and "  files: same as origin/main" in text
    assert "lap (lap): offline, not reachable over ssh (ssh: connect to host lap port 22: Operation timed out); skipped" in text
    assert "DRY RUN: nothing changed. To install on small: sm self runners apply --apply" in text
    assert "desk" not in text  # not a runner host
    assert not w.writes()
    data = json.loads(w.run("--format", "json").stdout)
    assert data["sha"] == SHA and data["applied"] is False and [h["name"] for h in data["hosts"]] == ["small", "big", "lap"]


def test_host_env_that_differs_from_git_is_shown_and_refuses_apply(tmp_path):
    w = World(tmp_path, [Host("small", host_env="MEMORY_RESERVE_MB=512")])
    assert "MEMORY_RESERVE_MB=512 != git '1024'" in w.run().stdout and "--apply refuses this host" in w.run().stdout
    out = w.run("--apply")
    assert out.exit_code == 1 and "small: host.env on Box-Small differs from config.sh's values" in out.stderr and "nothing was changed" in out.stderr
    assert not w.writes()


@pytest.mark.parametrize("checkout, said", [
    (Checkout(dirty=" M research/mini-pro-runner/config.sh\n"), "has uncommitted changes; only reviewed origin/main"),
    (Checkout(ahead=True), "differs from origin/main"),
    (Checkout(fetch=Result(128, "", "fatal: unable to access")), "git fetch -q failed (fatal: unable to access)"),
])
def test_a_dirty_or_unreviewed_source_is_refused_before_any_host_is_read(tmp_path, checkout, said):
    w = World(tmp_path, [], checkout=checkout)
    for args in ((), ("--apply",)):
        out = w.run(*args)
        assert out.exit_code == 1 and said in out.stderr, out
    assert not [c for c in w.commands.calls if c[0] == "ssh"]


def test_bytes_that_do_not_match_their_git_blob_are_refused(tmp_path):
    checkout = Checkout()
    checkout.blobs = {blob: text.replace("new", "NEW") for blob, text in checkout.blobs.items()}
    out = World(tmp_path, [], checkout=checkout).run()
    assert out.exit_code == 1 and "was not read byte for byte" in out.stderr


def test_apply_installs_one_host_after_its_drain_folds_host_env_and_writes_receipts(tmp_path):
    small = Host("small", host_env="MEMORY_RESERVE_MB=1024", vms=2, jobs=2)
    w = World(tmp_path, [small])
    out = w.run("--apply")
    assert out.exit_code == 0, out
    assert small.log == ["switch", "restart on new"] and small.dirs["bin"] == FILES and small.dirs["bin.prev"] == OLD
    assert small.host_env is None and small.env_prev == "MEMORY_RESERVE_MB=1024"
    assert small.receipt["sha"] == SHA and small.pid == "101"
    assert "small: draining; running jobs finish" in out.stderr
    assert "  result: installed (receipt small-" in out.stdout and "big" in out.stdout and "result: unchanged" in out.stdout
    assert not w.hosts["big"].writes  # nothing to do there
    (key, receipt), = w.receipts().items()
    assert key.startswith("small-") and receipt["outcome"] == "installed" and receipt["sha"] == SHA and receipt["folded_host_env"] is True
    assert receipt["old_pid"] == "100" and receipt["new_pid"] == "101" and receipt["changed"] == ["~ supervisor.sh"]
    switch = next(s for s in small.writes if "mv bin.new bin" in s)
    assert switch.index("touch drain") < switch.index("mv bin bin.prev")  # the drain first


def test_jobs_running_past_the_wait_stop_the_rollout_without_cancelling_and_the_next_host_waits(tmp_path):
    small = Host("small", vms=2, jobs=50)
    big = Host("big", files=OLD)
    w = World(tmp_path, [small, big])
    out = w.run("--apply", "--wait", "60")
    assert out.exit_code == 75, out
    assert "small drains: 2 runner VM(s) finish their jobs (none is cancelled)" in out.stderr and "The next host waits for it" in out.stderr
    assert small.drain and small.dirs["bin"] == FILES and not big.writes  # never two hosts at once
    for script in w.writes():
        assert not re.search(r"\bkill\b|kickstart|bootout|tart (stop|delete)|\bhz\b", script)  # nothing stops a job or the live service
    small.jobs = 0
    out = w.run("--apply")  # the same command again: small restarts first, then big
    assert out.exit_code == 0, out
    assert small.log[-1] == "restart on new" and big.log == ["switch", "restart on new"]


def test_another_host_draining_holds_the_selected_one_back(tmp_path):
    w = World(tmp_path, [Host("small"), Host("big", files=FILES, drain=True, jobs=9, vms=1)])
    out = w.run("--apply", "--host", "small")
    assert out.exit_code == 1 and "big drain(s) now: one host at a time" in out.stderr and not w.writes()


def test_main_ci_or_a_release_in_flight_waits_and_drains_nothing(tmp_path):
    for runs in ([{"id": 7, "name": "CI", "head_branch": "main", "status": "in_progress", "event": "push"}],
                 [{"id": 8, "name": "Release", "head_branch": "feature", "status": "queued", "event": "workflow_dispatch"}],
                 [{"id": 9, "name": "Publish", "head_branch": "v1.2.3", "status": "queued", "event": "push"}]):
        w = World(tmp_path, [Host("small")], runs=runs)
        out = w.run("--apply")
        assert out.exit_code == 75 and "Core runs are in flight" in out.stderr and "nothing was changed" in out.stderr, out
        assert not w.writes()
        assert f"{runs[0]['name']} {runs[0]['id']} on" in w.run().stdout
    pr_only = [{"id": 10, "name": "Release freeze", "head_branch": "fix/x", "status": "queued", "event": "pull_request"}]
    assert World(tmp_path, [Host("small")], runs=pr_only).run("--apply").exit_code == 0


def test_github_unreadable_refuses_apply_but_not_the_dry_run(tmp_path):
    w = World(tmp_path, [Host("small")], gh_fails=True)
    assert "in flight: unknown (" in w.run().stdout
    out = w.run("--apply")
    assert out.exit_code == 1 and "cannot tell whether Core's main CI or a release run is in flight" in out.stderr and not w.writes()


def test_an_offline_host_is_skipped_and_said_and_refused_when_named(tmp_path):
    w = World(tmp_path, [Host("lap", offline=True), Host("small")])
    out = w.run("--apply")
    assert out.exit_code == 0 and "lap (lap): offline" in out.stdout and "skipped, nothing changed there" in out.stdout
    assert "result: installed" in out.stdout and not w.hosts["lap"].writes
    out = w.run("--apply", "--host", "lap")
    assert out.exit_code == 1 and "lap is offline (not reachable over ssh" in out.stderr and "nothing was changed" in out.stderr
    assert len([c for c in w.commands.calls if c[0] == "ssh" and c[5] == "lap"]) == 2  # one probe per run, no retry loop
    assert w.run("--host", "nope").exit_code == 2


def test_diff_empty_changes_nothing(tmp_path):
    w = World(tmp_path, [Host("small", files=FILES), Host("big", files=FILES)])
    out = w.run("--apply")
    assert out.exit_code == 0 and out.stdout.count("result: unchanged") == 3 and not w.writes() and not w.receipts()
    assert "Nothing to install." in w.run().stdout


def test_a_failed_switch_proof_rolls_back_to_the_old_bin(tmp_path):
    small = Host("small", broken_switch=True, host_env="MEMORY_RESERVE_MB=1024")
    w = World(tmp_path, [small, Host("big", files=OLD)])
    out = w.run("--apply")
    assert out.exit_code == 1 and "small: the installed files differ from origin/main; the old bin is back (bin.prev)" in out.stderr, out
    assert small.dirs["bin"] == OLD and small.host_env == "MEMORY_RESERVE_MB=1024" and small.drain
    assert not w.hosts["big"].writes  # the rollout stops at the failure


def test_a_supervisor_that_does_not_come_back_is_rolled_back(tmp_path):
    small = Host("small", comes_back=False, vms=1)
    out = World(tmp_path, [small]).run("--apply", "--wait", "30")
    assert out.exit_code == 1 and f"did not come back within {rollout.GRACE} s" in out.stderr and small.dirs["bin"] == OLD


def test_a_failed_stage_removes_bin_new_and_changes_nothing_else(tmp_path):
    small = Host("small", broken_stage=True)
    out = World(tmp_path, [small]).run("--apply")
    assert out.exit_code == 1 and "small: staging failed (the staged files differ" in out.stderr
    assert "bin.new" not in small.dirs and small.dirs["bin"] == OLD and not small.drain


def test_a_host_without_a_running_supervisor_is_refused(tmp_path):
    out = World(tmp_path, [Host("small", supervisor="down")]).run("--apply")
    assert out.exit_code == 1 and "its supervisor is not running" in out.stderr


def test_the_settings_must_name_the_checkout(tmp_path):
    w = World(tmp_path, [])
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
            assert "stage_script" not in text and "switch_script" not in text and "rollback_script" not in text, path
